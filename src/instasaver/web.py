"""Interface web local para o instagram-saver."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import secrets
import sys
import threading
from typing import Any, Callable
import webbrowser

from .downloader import DownloadResult, format_report, process_urls, write_report
from .urls import ParsedUrl, collect_and_validate_urls

MAX_BODY_BYTES = 1024 * 1024  # 1 MB


class InputValidationError(ValueError):
    """Erro de validação de entrada da interface web (mapeado para HTTP 400)."""


class PickerUnavailableError(RuntimeError):
    """Erro quando o seletor nativo (tkinter) não está disponível neste ambiente."""


def _run_tk_dialog(dialog_fn: Callable[[Any], Any]) -> str:
    """Executa um diálogo tkinter em thread própria e retorna o caminho absoluto ou ''."""
    result: dict[str, Any] = {"path": "", "error": None, "cause": None}

    def _worker() -> None:
        try:
            import tkinter as tk
            from tkinter import filedialog
        except ImportError as exc:
            result["error"] = PickerUnavailableError(
                "Seletor nativo indisponível neste ambiente; informe o caminho manualmente."
            )
            result["cause"] = exc
            return

        root = None
        try:
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            selected = dialog_fn(filedialog)
            if selected:
                result["path"] = os.path.abspath(str(selected))
        except tk.TclError as exc:
            result["error"] = PickerUnavailableError(
                "Seletor nativo indisponível sem interface gráfica; informe o caminho manualmente."
            )
            result["cause"] = exc
        finally:
            if root is not None:
                try:
                    root.destroy()
                except Exception:  # noqa: BLE001
                    pass

    thread = threading.Thread(target=_worker, daemon=True, name="instasaver-tk-picker")
    thread.start()
    thread.join()

    if result["error"] is not None:
        raise result["error"] from result["cause"]
    return str(result["path"])


class NativePicker:
    """Seletor nativo de pastas e arquivos usando tkinter.filedialog."""

    def pick_folder(self) -> str:
        """Abre o seletor nativo de pasta e retorna o caminho absoluto (ou '' se cancelado)."""
        return _run_tk_dialog(
            lambda fd: fd.askdirectory(title="Escolher pasta de saída")
        )

    def pick_file(self) -> str:
        """Abre o seletor nativo de arquivo (.txt) e retorna o caminho absoluto (ou '' se cancelado)."""
        return _run_tk_dialog(
            lambda fd: fd.askopenfilename(
                title="Escolher arquivo cookies.txt",
                filetypes=[("Arquivos de texto", "*.txt"), ("Todos os arquivos", "*.*")],
            )
        )


@dataclass
class JobRequest:
    """Parâmetros validados para execução de um job de download."""

    items: list[ParsedUrl]
    output_dir: Path
    cookies: Path | None
    sleep_seconds: float
    retries: int


def _parse_links(raw_links: Any) -> list[str]:
    """Extrai linhas de links ignorando linhas vazias e comentários (#)."""
    if isinstance(raw_links, str):
        lines = raw_links.splitlines()
    elif isinstance(raw_links, list) and all(isinstance(x, str) for x in raw_links):
        lines = raw_links
    else:
        raise InputValidationError("Campo 'links' deve ser um texto com um link por linha.")

    cleaned: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        cleaned.append(stripped)
    return cleaned


def _normalize_path(raw_path: str, field_name: str) -> Path:
    """Normaliza um caminho vindo da interface sem vazar ou aceitar bytes nulos."""
    if "\x00" in raw_path:
        raise InputValidationError(f"Campo '{field_name}' contém caractere inválido.")
    normalized = os.path.normpath(raw_path.strip())
    return Path(normalized).expanduser()


def _parse_non_negative_float(value: Any, field_name: str, default: float) -> float:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise InputValidationError(f"Campo '{field_name}' deve ser um número >= 0.")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise InputValidationError(f"Campo '{field_name}' deve ser um número >= 0.") from exc
    if not math.isfinite(parsed) or parsed < 0:
        raise InputValidationError(f"Campo '{field_name}' não pode ser negativo.")
    return parsed


def _parse_non_negative_int(value: Any, field_name: str, default: int) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise InputValidationError(f"Campo '{field_name}' deve ser um inteiro >= 0.")
    if isinstance(value, float) and not value.is_integer():
        raise InputValidationError(f"Campo '{field_name}' deve ser um número inteiro.")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise InputValidationError(f"Campo '{field_name}' deve ser um inteiro >= 0.") from exc
    if parsed < 0:
        raise InputValidationError(f"Campo '{field_name}' não pode ser negativo.")
    return parsed


def validate_job_payload(payload: Any) -> JobRequest:
    """Valida e normaliza o JSON recebido em POST /api/start."""
    if not isinstance(payload, dict):
        raise InputValidationError("Corpo JSON deve ser um objeto.")

    raw_links = _parse_links(payload.get("links", ""))
    if not raw_links:
        raise InputValidationError("Informe ao menos um link do Instagram.")

    try:
        items = collect_and_validate_urls(raw_links, None)
    except ValueError as exc:
        raise InputValidationError(str(exc)) from exc

    if not items:
        raise InputValidationError("Nenhuma URL válida encontrada na entrada.")

    raw_output = payload.get("output_dir")
    if raw_output is None or (isinstance(raw_output, str) and not raw_output.strip()):
        output_dir = Path("downloads")
    elif isinstance(raw_output, str):
        output_dir = _normalize_path(raw_output, "output_dir")
    else:
        raise InputValidationError("Campo 'output_dir' deve ser texto.")

    raw_cookies = payload.get("cookies")
    cookies_path: Path | None = None
    if raw_cookies is not None and raw_cookies != "":
        if not isinstance(raw_cookies, str):
            raise InputValidationError("Campo 'cookies' deve ser texto.")
        if raw_cookies.strip():
            cookies_path = _normalize_path(raw_cookies, "cookies")
            if not cookies_path.is_file():
                raise InputValidationError("Arquivo de cookies não encontrado.")

    sleep_seconds = _parse_non_negative_float(payload.get("sleep"), "sleep", 3.0)
    retries = _parse_non_negative_int(payload.get("retries"), "retries", 2)

    return JobRequest(
        items=items,
        output_dir=output_dir,
        cookies=cookies_path,
        sleep_seconds=sleep_seconds,
        retries=retries,
    )


def _format_result_line(result: DownloadResult) -> str:
    extra = (
        f" ({result.reason})"
        if result.reason
        else (f" ({result.tool})" if result.tool else "")
    )
    return f"[{result.status.upper()}] {result.url}{extra}"


def run_job(
    request: JobRequest,
    on_log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Executa o download de um lote validado e retorna resumo e caminho do relatório."""
    log = on_log if on_log is not None else (lambda _msg: None)
    log(f"Validados {len(request.items)} link(s). Pasta de saída: {request.output_dir}")
    if request.cookies is None:
        log("Aviso: cookies.txt não informado; posts restritos ou privados podem falhar.")

    results = process_urls(
        request.items,
        output_dir=request.output_dir,
        cookies=request.cookies,
        sleep_seconds=request.sleep_seconds,
        retries=request.retries,
    )

    for res in results:
        log(_format_result_line(res))

    summary = format_report(results)
    report_path = write_report(results, request.output_dir)
    log(f"Relatório salvo em: {report_path}")

    ok_count = sum(1 for r in results if r.status == "ok")
    skipped_count = sum(1 for r in results if r.status == "pulado")
    failed_count = sum(1 for r in results if r.status == "falhou")
    failures = [
        {"url": r.url, "reason": r.reason}
        for r in results
        if r.status == "falhou"
    ]

    return {
        "results": results,
        "summary": summary,
        "report_path": str(report_path),
        "failures": failures,
        "progress": {
            "total": len(request.items),
            "completed": len(results),
            "ok": ok_count,
            "skipped": skipped_count,
            "failed": failed_count,
        },
    }


@dataclass
class JobState:
    """Estado compartilhado do job atual."""

    status: str = "idle"  # "idle" | "running" | "done" | "error"
    logs: list[str] = field(default_factory=list)
    progress: dict[str, int] = field(
        default_factory=lambda: {"total": 0, "completed": 0, "ok": 0, "skipped": 0, "failed": 0}
    )
    failures: list[dict[str, str]] = field(default_factory=list)
    summary: str = ""
    report_path: str = ""
    error: str | None = None


class JobManager:
    """Gerencia execução sequencial de um único job por vez em background."""

    def __init__(self, runner: Callable[[JobRequest, Callable[[str], None]], dict[str, Any]] = run_job) -> None:
        self._lock = threading.Lock()
        self._state = JobState()
        self._runner = runner
        self._thread: threading.Thread | None = None

    def snapshot(self) -> dict[str, Any]:
        """Retorna cópia serializável do estado atual."""
        with self._lock:
            return {
                "status": self._state.status,
                "logs": list(self._state.logs),
                "progress": dict(self._state.progress),
                "failures": [dict(item) for item in self._state.failures],
                "summary": self._state.summary,
                "report_path": self._state.report_path,
                "error": self._state.error,
            }

    def start(self, request: JobRequest) -> bool:
        """Inicia um novo job em thread. Retorna False se já houver job em execução."""
        with self._lock:
            if self._state.status == "running":
                return False
            self._state = JobState(
                status="running",
                logs=[],
                progress={
                    "total": len(request.items),
                    "completed": 0,
                    "ok": 0,
                    "skipped": 0,
                    "failed": 0,
                },
            )

        def _append_log(line: str) -> None:
            with self._lock:
                self._state.logs.append(line)

        def _worker() -> None:
            try:
                outcome = self._runner(request, _append_log)
            except Exception as exc:  # noqa: BLE001 - nunca expor stack trace ao cliente
                with self._lock:
                    self._state.status = "error"
                    self._state.error = f"Falha ao executar download: {type(exc).__name__}"
                    self._state.logs.append(f"Erro: {self._state.error}")
                return

            with self._lock:
                self._state.status = "done"
                self._state.summary = outcome["summary"]
                self._state.report_path = outcome["report_path"]
                self._state.progress = outcome["progress"]
                self._state.failures = list(outcome.get("failures", []))

        thread = threading.Thread(target=_worker, daemon=True, name="instasaver-web-job")
        self._thread = thread
        thread.start()
        return True

    def wait_current(self, timeout: float | None = 5.0) -> None:
        """Aguarda a thread atual terminar (útil para testes)."""
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)


def render_html(token: str) -> str:
    """Renderiza a página HTML estática com o token CSRF embutido."""
    token_json = json.dumps(token)
    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>instagram-saver</title>
  <style>
    :root {{
      color-scheme: light dark;
      --bg: #f8f7f4;
      --surface: #ffffff;
      --surface-subtle: #f2f0eb;
      --border: #dfdcd5;
      --border-strong: #beb8ad;
      --text: #1c1917;
      --muted: #57534e;
      --accent: #b8284b;
      --accent-hover: #991f3d;
      --accent-link: var(--accent);
      --accent-link-hover: var(--accent-hover);
      --accent-text: #ffffff;
      --ok: #166534;
      --ok-bg: #ecfdf3;
      --ok-border: #bbf7d0;
      --warn: #92400e;
      --warn-bg: #fffbeb;
      --warn-border: #fde68a;
      --err: #b91c1c;
      --err-bg: #fef2f2;
      --err-border: #fecaca;
      --font-sans: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
      --font-mono: ui-monospace, SFMono-Regular, Consolas, "Liberation Mono", monospace;
    }}
    @media (prefers-color-scheme: dark) {{
      :root {{
        --bg: #111214;
        --surface: #181a1e;
        --surface-subtle: #131519;
        --border: #2a2e36;
        --border-strong: #434957;
        --text: #f2f0ec;
        --muted: #a8a49c;
        --accent: #c82d53;
        --accent-hover: #ad2345;
        --accent-link: #f47292;
        --accent-link-hover: #f88ca7;
        --accent-text: #ffffff;
        --ok: #4ade80;
        --ok-bg: #0f2417;
        --ok-border: #1e462c;
        --warn: #fbbf24;
        --warn-bg: #241b0a;
        --warn-border: #4d3912;
        --err: #f87171;
        --err-bg: #2a1215;
        --err-border: #5c2329;
      }}
    }}
    *, *::before, *::after {{
      box-sizing: border-box;
    }}
    [hidden] {{
      display: none !important;
    }}
    ::selection {{
      background: var(--accent);
      color: var(--accent-text);
    }}
    html, body {{
      margin: 0;
      padding: 0;
      background: var(--bg);
      color: var(--text);
      font-family: var(--font-sans);
      line-height: 1.5;
      accent-color: var(--accent);
      caret-color: var(--accent);
    }}
    body {{
      padding: 20px 18px 36px;
    }}
    .page {{
      max-width: 640px;
      margin: 0 auto;
    }}
    .page-header {{
      margin-bottom: 16px;
    }}
    h1 {{
      margin: 0;
      font-size: 1.35rem;
      font-weight: 700;
      letter-spacing: -0.02em;
      line-height: 1.25;
    }}
    .subtitle {{
      margin: 3px 0 0;
      color: var(--muted);
      font-size: 0.9rem;
    }}
    .card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 20px 22px;
    }}
    .field {{
      margin-top: 16px;
    }}
    .field:first-child {{
      margin-top: 0;
    }}
    .field-top {{
      display: flex;
      align-items: baseline;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 6px;
    }}
    label {{
      display: block;
      font-weight: 600;
      font-size: 0.88rem;
      margin-bottom: 6px;
    }}
    .field-top label {{
      margin-bottom: 0;
    }}
    .label-optional {{
      font-weight: 400;
      color: var(--muted);
      font-size: 0.82rem;
    }}
    textarea, input[type="text"], input[type="number"] {{
      width: 100%;
      max-width: 100%;
      background: var(--surface-subtle);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 7px;
      padding: 9px 12px;
      font: inherit;
      font-size: 0.92rem;
      transition: border-color 0.15s ease;
    }}
    textarea:hover, input[type="text"]:hover, input[type="number"]:hover {{
      border-color: var(--border-strong);
    }}
    textarea[aria-invalid="true"],
    input[aria-invalid="true"] {{
      border-color: var(--err);
    }}
    textarea {{
      min-height: 112px;
      height: 116px;
      resize: vertical;
      font-family: var(--font-mono);
      font-size: 0.84rem;
      line-height: 1.5;
    }}
    input[type="number"] {{
      font-variant-numeric: tabular-nums;
    }}
    :focus-visible {{
      outline: 2px solid var(--accent);
      outline-offset: 2px;
    }}
    .field-meta {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      margin-top: 6px;
      min-height: 1.25rem;
    }}
    .link-counter {{
      font-size: 0.82rem;
      color: var(--muted);
      font-variant-numeric: tabular-nums;
    }}
    .link-counter.has-valid {{
      color: var(--ok);
    }}
    .link-counter.has-invalid {{
      color: var(--warn);
    }}
    .link-counter.only-invalid {{
      color: var(--err);
    }}
    .field-error {{
      margin: 6px 0 0;
      font-size: 0.83rem;
      color: var(--err);
      line-height: 1.4;
    }}
    .field-notice {{
      margin: 6px 0 0;
      font-size: 0.82rem;
      color: var(--muted);
      line-height: 1.4;
    }}
    .input-group {{
      display: flex;
      gap: 8px;
      align-items: stretch;
    }}
    .input-group input {{
      flex: 1 1 auto;
      min-width: 0;
    }}
    .input-group button {{
      flex: 0 0 auto;
      white-space: nowrap;
      padding: 8px 12px;
      font-size: 0.84rem;
    }}
    .row {{
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 12px;
    }}
    button {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 8px;
      border-radius: 7px;
      padding: 8px 13px;
      font: inherit;
      font-size: 0.86rem;
      font-weight: 600;
      cursor: pointer;
      border: 1px solid var(--border-strong);
      background: var(--surface);
      color: var(--text);
      transition: background-color 0.15s ease, border-color 0.15s ease, opacity 0.15s ease;
    }}
    button:hover:not(:disabled) {{
      background: var(--surface-subtle);
    }}
    button.text-btn {{
      border: 0;
      background: transparent;
      color: var(--accent-link);
      padding: 2px 4px;
      font-size: 0.83rem;
      font-weight: 600;
      text-decoration: underline;
      text-underline-offset: 3px;
    }}
    button.text-btn:hover:not(:disabled) {{
      color: var(--accent-link-hover);
      background: transparent;
    }}
    button.primary {{
      background: var(--accent);
      border-color: var(--accent);
      color: var(--accent-text);
      padding: 10px 24px;
      font-size: 0.95rem;
      min-height: 42px;
    }}
    button.primary:hover:not(:disabled) {{
      background: var(--accent-hover);
      border-color: var(--accent-hover);
    }}
    button:disabled {{
      opacity: 0.5;
      cursor: not-allowed;
    }}
    .hidden-file {{
      display: none;
    }}
    details.disclosure {{
      margin-top: 8px;
    }}
    details.disclosure.section-disclosure {{
      margin-top: 16px;
      padding-top: 12px;
      border-top: 1px solid var(--border);
    }}
    details.disclosure summary {{
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-size: 0.84rem;
      font-weight: 600;
      color: var(--muted);
      list-style: none;
      padding: 2px 0;
    }}
    details.disclosure summary::-webkit-details-marker {{
      display: none;
    }}
    details.disclosure summary:hover {{
      color: var(--text);
    }}
    details.disclosure summary::before {{
      content: "▸";
      display: inline-block;
      font-size: 0.78rem;
      transition: transform 0.15s ease;
    }}
    details.disclosure[open] summary::before {{
      transform: rotate(90deg);
    }}
    .disclosure-body {{
      margin-top: 10px;
      padding-left: 14px;
      border-left: 1px solid var(--border);
      font-size: 0.84rem;
      color: var(--muted);
    }}
    .disclosure-body ol {{
      margin: 0;
      padding-left: 18px;
    }}
    .disclosure-body li + li {{
      margin-top: 5px;
    }}
    .disclosure-body strong {{
      color: var(--text);
    }}
    .disclosure-body code {{
      font-family: var(--font-mono);
      font-size: 0.8rem;
      background: var(--surface-subtle);
      border: 1px solid var(--border);
      border-radius: 4px;
      padding: 1px 4px;
      color: var(--text);
    }}
    .cookie-warning {{
      margin-top: 10px;
      padding: 9px 11px;
      border-radius: 6px;
      background: var(--warn-bg);
      border: 1px solid var(--warn-border);
      color: var(--warn);
      font-size: 0.82rem;
      line-height: 1.45;
    }}
    .actions {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 10px 14px;
      margin-top: 18px;
      padding-top: 16px;
      border-top: 1px solid var(--border);
    }}
    .submit-hint {{
      font-size: 0.84rem;
      color: var(--muted);
      line-height: 1.35;
    }}
    .result-panel {{
      margin-top: 18px;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 18px 22px;
    }}
    .result-header {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 10px;
    }}
    h2 {{
      margin: 0;
      font-size: 1rem;
      font-weight: 600;
      letter-spacing: -0.01em;
    }}
    .state-badge {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-size: 0.78rem;
      font-weight: 600;
      padding: 3px 9px;
      border-radius: 999px;
      border: 1px solid var(--border);
      background: var(--surface-subtle);
      color: var(--muted);
    }}
    .state-badge.running {{
      border-color: var(--accent-link);
      color: var(--accent-link);
    }}
    .state-badge.done {{
      background: var(--ok-bg);
      border-color: var(--ok-border);
      color: var(--ok);
    }}
    .state-badge.warn {{
      background: var(--warn-bg);
      border-color: var(--warn-border);
      color: var(--warn);
    }}
    .state-badge.error {{
      background: var(--err-bg);
      border-color: var(--err-border);
      color: var(--err);
    }}
    .spinner {{
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: currentColor;
      display: none;
    }}
    .state-badge.running .spinner {{
      display: inline-block;
      animation: pulse 1.2s ease-in-out infinite;
    }}
    @keyframes pulse {{
      0%, 100% {{ opacity: 1; }}
      50% {{ opacity: 0.25; }}
    }}
    .status-bar {{
      font-size: 0.92rem;
      color: var(--text);
    }}
    .status-bar.error {{
      color: var(--err);
      font-weight: 500;
    }}
    .status-bar.done {{
      color: var(--ok);
      font-weight: 500;
    }}
    .result-counts {{
      display: flex;
      flex-wrap: wrap;
      gap: 8px 18px;
      margin-top: 12px;
      padding-top: 12px;
      border-top: 1px solid var(--border);
      font-size: 0.88rem;
      font-variant-numeric: tabular-nums;
    }}
    .count-item {{
      display: inline-flex;
      align-items: baseline;
      gap: 5px;
      color: var(--muted);
    }}
    .count-item strong {{
      font-size: 1rem;
      color: var(--text);
    }}
    .count-item.is-ok strong {{
      color: var(--ok);
    }}
    .count-item.is-err strong {{
      color: var(--err);
    }}
    .failures-box {{
      margin-top: 14px;
      padding: 12px 14px;
      border-radius: 7px;
      background: var(--err-bg);
      border: 1px solid var(--err-border);
    }}
    .failures-title {{
      margin: 0 0 8px;
      font-size: 0.85rem;
      font-weight: 600;
      color: var(--err);
    }}
    .failures-list {{
      margin: 0;
      padding-left: 18px;
      font-size: 0.84rem;
      color: var(--text);
    }}
    .failures-list li + li {{
      margin-top: 6px;
    }}
    .failure-url {{
      font-family: var(--font-mono);
      font-size: 0.8rem;
      overflow-wrap: anywhere;
    }}
    .failure-reason {{
      display: block;
      color: var(--err);
      margin-top: 2px;
    }}
    .report-row {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 8px 12px;
      margin-top: 14px;
      padding-top: 12px;
      border-top: 1px solid var(--border);
    }}
    .report-path {{
      font-family: var(--font-mono);
      font-size: 0.8rem;
      color: var(--muted);
      overflow-wrap: anywhere;
      flex: 1 1 220px;
    }}
    pre {{
      margin: 8px 0 0;
      padding: 10px 12px;
      background: var(--surface-subtle);
      border: 1px solid var(--border);
      border-radius: 6px;
      max-height: 220px;
      overflow: auto;
      font-family: var(--font-mono);
      font-size: 0.8rem;
      line-height: 1.5;
      white-space: pre-wrap;
      overflow-wrap: anywhere;
      scrollbar-width: thin;
      scrollbar-color: var(--border-strong) transparent;
    }}
    @media (max-width: 520px) {{
      body {{
        padding: 14px 12px 28px;
      }}
      .card, .result-panel {{
        padding: 16px 14px;
      }}
      .input-group {{
        flex-wrap: wrap;
      }}
      .input-group input {{
        flex: 1 1 180px;
      }}
      .row {{
        grid-template-columns: 1fr;
      }}
      button.primary {{
        width: 100%;
      }}
    }}
    @media (prefers-reduced-motion: reduce) {{
      *, *::before, *::after {{
        transition: none !important;
        animation: none !important;
      }}
    }}
  </style>
</head>
<body>
  <div class="page">
    <header class="page-header">
      <h1>instagram-saver</h1>
      <p class="subtitle">Cole os links dos seus posts ou reels para salvar no computador.</p>
    </header>

    <main>
      <section class="card" aria-label="Configurar download">
        <form id="download-form" novalidate>
          <div class="field">
            <div class="field-top">
              <label for="links">Links do Instagram</label>
              <button id="load-file-btn" class="text-btn" type="button">Carregar arquivo .txt</button>
              <input id="file-input" class="hidden-file" type="file" accept=".txt,text/plain">
            </div>
            <textarea
              id="links"
              placeholder="Um link por linha, ex.:&#10;https://www.instagram.com/p/CODIGO/&#10;https://www.instagram.com/reel/CODIGO/"
              aria-describedby="link-counter links-error"
            ></textarea>
            <div class="field-meta">
              <span id="link-counter" class="link-counter" aria-live="polite">Nenhum link informado</span>
            </div>
            <p id="links-error" class="field-error" role="alert" aria-live="polite" hidden></p>
          </div>

          <div class="field">
            <label for="output-dir">Onde salvar</label>
            <div class="input-group">
              <input id="output-dir" type="text" value="downloads" autocomplete="off" aria-describedby="output-error">
              <button id="pick-folder-btn" type="button">Escolher pasta…</button>
            </div>
            <p id="output-error" class="field-error" role="alert" aria-live="polite" hidden></p>
            <p id="output-notice" class="field-notice" aria-live="polite" hidden></p>
          </div>

          <div class="field">
            <label for="cookies">Cookies <span class="label-optional">(opcional, para posts restritos)</span></label>
            <div class="input-group">
              <input id="cookies" type="text" placeholder="Ex.: cookies.txt" autocomplete="off" aria-describedby="cookies-error">
              <button id="pick-file-btn" type="button">Escolher arquivo…</button>
            </div>
            <p id="cookies-error" class="field-error" role="alert" aria-live="polite" hidden></p>
            <p id="cookies-notice" class="field-notice" aria-live="polite" hidden></p>

            <details id="cookies-guide" class="disclosure">
              <summary>Como obter o cookies.txt</summary>
              <div class="disclosure-body">
                <ol>
                  <li>Use uma conta <strong>secundária</strong> do Instagram, nunca a principal.</li>
                  <li>Entre em <code>instagram.com</code> no Chrome ou Edge com essa conta.</li>
                  <li>Exporte os cookies no formato Netscape (ex.: extensão &ldquo;Get cookies.txt LOCALLY&rdquo;) e salve como <code>cookies.txt</code> fora da pasta do projeto.</li>
                  <li>Clique em <strong>Escolher arquivo…</strong> acima e selecione o arquivo salvo.</li>
                  <li>Se aparecer erro de login, exporte de novo porque a sessão expira.</li>
                </ol>
                <div class="cookie-warning" role="note">
                  <strong>Atenção:</strong> o <code>cookies.txt</code> dá acesso à conta logada. Não compartilhe nem salve no git; apague quando terminar.
                </div>
              </div>
            </details>
          </div>

          <details id="advanced-options" class="disclosure section-disclosure">
            <summary>Opções avançadas</summary>
            <div class="disclosure-body">
              <div class="row">
                <div>
                  <label for="sleep">Intervalo entre downloads (s)</label>
                  <input id="sleep" type="number" min="0" step="0.5" value="3.0" aria-describedby="advanced-error">
                </div>
                <div>
                  <label for="retries">Tentativas extras</label>
                  <input id="retries" type="number" min="0" step="1" value="2" aria-describedby="advanced-error">
                </div>
              </div>
              <p id="advanced-error" class="field-error" role="alert" aria-live="polite" hidden></p>
            </div>
          </details>

          <div class="actions">
            <button id="submit-btn" class="primary" type="submit" disabled>Baixar</button>
            <span id="submit-hint" class="submit-hint" aria-live="polite">Cole ao menos um link válido do Instagram para baixar.</span>
          </div>
        </form>
      </section>

      <section id="result-panel" class="result-panel" aria-labelledby="output-heading" hidden>
        <div class="result-header">
          <h2 id="output-heading">Andamento</h2>
          <span id="state-badge" class="state-badge"><span class="spinner" aria-hidden="true"></span><span id="state-badge-text">Ocioso</span></span>
        </div>

        <div id="status-bar" class="status-bar" role="status" aria-live="polite">Pronto para iniciar.</div>

        <div id="result-counts" class="result-counts" hidden>
          <span class="count-item is-ok"><strong id="stat-ok">0</strong> <span id="label-ok">baixados</span></span>
          <span class="count-item"><strong id="stat-skipped">0</strong> <span id="label-skipped">pulados</span></span>
          <span class="count-item is-err"><strong id="stat-failed">0</strong> <span id="label-failed">falharam</span></span>
        </div>

        <div id="failures-box" class="failures-box" hidden>
          <p class="failures-title">Links que não puderam ser baixados</p>
          <ul id="failures-list" class="failures-list"></ul>
        </div>

        <div id="report-row" class="report-row" hidden>
          <div id="report-path" class="report-path"></div>
          <button id="copy-report-btn" type="button" hidden>Copiar relatório</button>
        </div>

        <details id="tech-details" class="disclosure section-disclosure" hidden>
          <summary>Ver detalhes técnicos</summary>
          <pre id="summary" hidden></pre>
          <pre id="logs"></pre>
        </details>
      </section>
    </main>
  </div>

  <script>
    const TOKEN = {token_json};
    const form = document.getElementById("download-form");
    const linksEl = document.getElementById("links");
    const loadFileBtn = document.getElementById("load-file-btn");
    const fileInput = document.getElementById("file-input");
    const linkCounter = document.getElementById("link-counter");
    const linksError = document.getElementById("links-error");
    const outputEl = document.getElementById("output-dir");
    const outputError = document.getElementById("output-error");
    const outputNotice = document.getElementById("output-notice");
    const cookiesEl = document.getElementById("cookies");
    const cookiesError = document.getElementById("cookies-error");
    const cookiesNotice = document.getElementById("cookies-notice");
    const pickFolderBtn = document.getElementById("pick-folder-btn");
    const pickFileBtn = document.getElementById("pick-file-btn");
    const advancedOptions = document.getElementById("advanced-options");
    const sleepEl = document.getElementById("sleep");
    const retriesEl = document.getElementById("retries");
    const advancedError = document.getElementById("advanced-error");
    const submitBtn = document.getElementById("submit-btn");
    const submitHint = document.getElementById("submit-hint");
    const resultPanel = document.getElementById("result-panel");
    const outputHeading = document.getElementById("output-heading");
    const stateBadge = document.getElementById("state-badge");
    const stateBadgeText = document.getElementById("state-badge-text");
    const statusBar = document.getElementById("status-bar");
    const resultCounts = document.getElementById("result-counts");
    const statOk = document.getElementById("stat-ok");
    const statSkipped = document.getElementById("stat-skipped");
    const statFailed = document.getElementById("stat-failed");
    const labelOk = document.getElementById("label-ok");
    const labelSkipped = document.getElementById("label-skipped");
    const labelFailed = document.getElementById("label-failed");
    const failuresBox = document.getElementById("failures-box");
    const failuresList = document.getElementById("failures-list");
    const reportRow = document.getElementById("report-row");
    const reportPathEl = document.getElementById("report-path");
    const copyReportBtn = document.getElementById("copy-report-btn");
    const techDetails = document.getElementById("tech-details");
    const logsEl = document.getElementById("logs");
    const summaryEl = document.getElementById("summary");

    const SHORTCODE_RE = /^[A-Za-z0-9_-]{{2,64}}$/;
    const USERNAME_RE = /^[A-Za-z0-9._]{{1,30}}$/;
    const RESERVED_PATHS = new Set([
      "stories", "explore", "accounts", "direct", "developer",
      "about", "legal", "privacy", "terms", "api", "static",
      "p", "reel", "reels", "tv", "nametag", "challenge"
    ]);

    const MAX_POLL_FAILURES = 3;

    let pollTimer = null;
    let isRunning = false;
    let consecutivePollFailures = 0;

    function isValidInstagramUrl(raw) {{
      try {{
        const parsed = new URL(raw);
        if (parsed.protocol !== "https:") return false;
        if (parsed.username || parsed.password || parsed.port !== "") return false;
        const host = parsed.hostname.toLowerCase();
        if (host !== "instagram.com" && host !== "www.instagram.com") return false;
        const segments = parsed.pathname.split("/").filter(Boolean);
        if (segments.length === 0) return false;
        const head = segments[0].toLowerCase();
        if (head === "p" || head === "reel" || head === "reels" || head === "tv") {{
          if (segments.length < 2) return false;
          const code = segments[1];
          if (head === "reels" && code.toLowerCase() === "audio") return false;
          return SHORTCODE_RE.test(code);
        }}
        if (
          segments.length === 1 &&
          !RESERVED_PATHS.has(head) &&
          !segments[0].includes("..") &&
          segments[0] !== "." &&
          USERNAME_RE.test(segments[0])
        ) {{
          return true;
        }}
        return false;
      }} catch (_err) {{
        return false;
      }}
    }}

    function setFieldError(inputEl, errorEl, message) {{
      if (message) {{
        errorEl.textContent = message;
        errorEl.hidden = false;
        if (inputEl) inputEl.setAttribute("aria-invalid", "true");
      }} else {{
        errorEl.textContent = "";
        errorEl.hidden = true;
        if (inputEl) inputEl.removeAttribute("aria-invalid");
      }}
    }}

    function setFieldNotice(noticeEl, message) {{
      if (message) {{
        noticeEl.textContent = message;
        noticeEl.hidden = false;
      }} else {{
        noticeEl.textContent = "";
        noticeEl.hidden = true;
      }}
    }}

    function clearAdvancedError() {{
      setFieldError(sleepEl, advancedError, "");
      retriesEl.removeAttribute("aria-invalid");
    }}

    function clearAllFieldErrors() {{
      setFieldError(linksEl, linksError, "");
      setFieldError(outputEl, outputError, "");
      setFieldError(cookiesEl, cookiesError, "");
      clearAdvancedError();
    }}

    function analyzeLinks() {{
      const lines = linksEl.value.split(/\\r?\\n/);
      let valid = 0;
      const invalidLines = [];
      for (let i = 0; i < lines.length; i += 1) {{
        const trimmed = lines[i].trim();
        if (!trimmed || trimmed.startsWith("#")) continue;
        if (isValidInstagramUrl(trimmed)) {{
          valid += 1;
        }} else {{
          invalidLines.push(i + 1);
        }}
      }}
      return {{ valid, invalid: invalidLines.length, invalidLines }};
    }}

    function updateSubmitState(analysis) {{
      if (isRunning) {{
        submitBtn.disabled = true;
        submitBtn.textContent = "Baixando…";
        submitHint.textContent = "Aguarde o download atual terminar.";
        return;
      }}
      submitBtn.textContent = "Baixar";
      if (analysis.valid === 0 && analysis.invalid === 0) {{
        submitBtn.disabled = true;
        submitHint.textContent = "Cole ao menos um link válido do Instagram para baixar.";
      }} else if (analysis.invalid > 0) {{
        submitBtn.disabled = true;
        submitHint.textContent =
          analysis.invalid === 1
            ? "Corrija ou remova o link inválido para liberar o download."
            : "Corrija ou remova os links inválidos para liberar o download.";
      }} else {{
        submitBtn.disabled = false;
        submitHint.textContent = "";
      }}
    }}

    function updateLinkCounter() {{
      const analysis = analyzeLinks();
      if (analysis.valid === 0 && analysis.invalid === 0) {{
        linkCounter.textContent = "Nenhum link informado";
        linkCounter.className = "link-counter";
        setFieldError(linksEl, linksError, "");
        updateSubmitState(analysis);
        return;
      }}
      const parts = [];
      if (analysis.valid > 0) {{
        parts.push(analysis.valid + (analysis.valid === 1 ? " link válido" : " links válidos"));
      }}
      if (analysis.invalid > 0) {{
        parts.push(analysis.invalid + (analysis.invalid === 1 ? " inválido" : " inválidos"));
      }}
      linkCounter.textContent = parts.join(" · ");

      if (analysis.invalid > 0 && analysis.valid === 0) {{
        linkCounter.className = "link-counter only-invalid";
      }} else if (analysis.invalid > 0) {{
        linkCounter.className = "link-counter has-invalid";
      }} else {{
        linkCounter.className = "link-counter has-valid";
      }}

      if (analysis.invalid > 0) {{
        const sample = analysis.invalidLines.slice(0, 3).join(", ");
        const extra = analysis.invalidLines.length > 3 ? "…" : "";
        const lineLabel = analysis.invalidLines.length === 1 ? "a linha " : "as linhas ";
        setFieldError(
          linksEl,
          linksError,
          "Use links completos começando com https://www.instagram.com/ (verifique " + lineLabel + sample + extra + ")."
        );
      }} else {{
        setFieldError(linksEl, linksError, "");
      }}
      updateSubmitState(analysis);
    }}

    linksEl.addEventListener("input", updateLinkCounter);
    outputEl.addEventListener("input", () => {{
      setFieldError(outputEl, outputError, "");
      setFieldNotice(outputNotice, "");
    }});
    cookiesEl.addEventListener("input", () => {{
      setFieldError(cookiesEl, cookiesError, "");
      setFieldNotice(cookiesNotice, "");
    }});
    sleepEl.addEventListener("input", clearAdvancedError);
    retriesEl.addEventListener("input", clearAdvancedError);

    loadFileBtn.addEventListener("click", () => {{
      fileInput.click();
    }});

    fileInput.addEventListener("change", () => {{
      const file = fileInput.files && fileInput.files[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = () => {{
        linksEl.value = typeof reader.result === "string" ? reader.result : "";
        updateLinkCounter();
      }};
      reader.readAsText(file, "utf-8");
      fileInput.value = "";
    }});

    async function openNativePicker(endpoint, targetInput, errorEl, noticeEl, successText) {{
      pickFolderBtn.disabled = true;
      pickFileBtn.disabled = true;
      setFieldError(targetInput, errorEl, "");
      setFieldNotice(noticeEl, "Abrindo janela do sistema…");
      try {{
        const res = await fetch(endpoint, {{
          method: "POST",
          headers: {{
            "Content-Type": "application/json",
            "X-Token": TOKEN,
          }},
          body: "{{}}",
        }});
        const data = await res.json();
        if (!res.ok) {{
          setFieldNotice(noticeEl, "");
          setFieldError(targetInput, errorEl, data.error || "Não foi possível abrir o seletor.");
          return;
        }}
        if (data.path) {{
          targetInput.value = data.path;
          setFieldNotice(noticeEl, successText);
        }} else {{
          setFieldNotice(noticeEl, "");
        }}
      }} catch (_err) {{
        setFieldNotice(noticeEl, "");
        setFieldError(targetInput, errorEl, "Não foi possível falar com o servidor local.");
      }} finally {{
        pickFolderBtn.disabled = false;
        pickFileBtn.disabled = false;
      }}
    }}

    pickFolderBtn.addEventListener("click", () => {{
      openNativePicker("/api/pick-folder", outputEl, outputError, outputNotice, "Pasta selecionada.");
    }});

    pickFileBtn.addEventListener("click", () => {{
      openNativePicker("/api/pick-file", cookiesEl, cookiesError, cookiesNotice, "Arquivo selecionado.");
    }});

    function setBadge(state, label) {{
      stateBadge.className = state ? "state-badge " + state : "state-badge";
      stateBadgeText.textContent = label;
    }}

    function setStatus(text, kind) {{
      statusBar.textContent = text;
      statusBar.className = kind ? "status-bar " + kind : "status-bar";
    }}

    function scrollToResultPanel() {{
      const reduced =
        typeof window.matchMedia === "function" &&
        window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      resultPanel.scrollIntoView({{
        behavior: reduced ? "auto" : "smooth",
        block: "start",
      }});
    }}

    function humanizeReason(rawReason) {{
      const reason = (rawReason || "").trim();
      if (!reason) return "Não foi possível baixar este link.";
      const lower = reason.toLowerCase();
      if (
        lower.includes("404") ||
        lower.includes("notfounderror") ||
        lower.includes("not found") ||
        lower.includes("could not be found") ||
        lower.includes("removed") ||
        lower.includes("does not exist")
      ) {{
        return "Post não encontrado ou removido.";
      }}
      if (
        lower.includes("429") ||
        lower.includes("rate limit") ||
        lower.includes("rate-limit") ||
        lower.includes("too many") ||
        lower.includes("please wait")
      ) {{
        return "Limite temporário do Instagram — aumente o intervalo em Opções avançadas e tente de novo.";
      }}
      if (
        lower.includes("private") ||
        lower.includes("privad") ||
        lower.includes("follow this account")
      ) {{
        return "Perfil ou post privado — use um cookies.txt de uma conta com acesso.";
      }}
      if (
        lower.includes("login") ||
        lower.includes("log in") ||
        lower.includes("logged-in") ||
        lower.includes("auth") ||
        lower.includes("cookies") ||
        lower.includes("credentials")
      ) {{
        return "Precisa de login — informe o arquivo cookies.txt e tente novamente.";
      }}
      return reason;
    }}

    function extractFailures(data) {{
      if (Array.isArray(data.failures) && data.failures.length > 0) {{
        return data.failures;
      }}
      const parsed = [];
      if (Array.isArray(data.logs)) {{
        for (const line of data.logs) {{
          if (typeof line !== "string" || !line.startsWith("[FALHOU] ")) continue;
          const rest = line.slice("[FALHOU] ".length);
          const openIdx = rest.indexOf(" (");
          if (openIdx !== -1 && rest.endsWith(")")) {{
            parsed.push({{
              url: rest.slice(0, openIdx),
              reason: rest.slice(openIdx + 2, -1),
            }});
          }} else {{
            parsed.push({{ url: rest, reason: "" }});
          }}
        }}
      }}
      return parsed;
    }}

    function renderFailures(items) {{
      while (failuresList.firstChild) {{
        failuresList.removeChild(failuresList.firstChild);
      }}
      if (!items || items.length === 0) {{
        failuresBox.hidden = true;
        return;
      }}
      for (const item of items) {{
        const li = document.createElement("li");
        const urlSpan = document.createElement("span");
        urlSpan.className = "failure-url";
        urlSpan.textContent = item.url || "";
        const reasonSpan = document.createElement("span");
        reasonSpan.className = "failure-reason";
        reasonSpan.textContent = humanizeReason(item.reason);
        li.appendChild(urlSpan);
        li.appendChild(reasonSpan);
        failuresList.appendChild(li);
      }}
      failuresBox.hidden = false;
    }}

    function updateCounts(p) {{
      if (!p || typeof p.total !== "number") return;
      const ok = p.ok || 0;
      const skipped = p.skipped || 0;
      const failed = p.failed || 0;
      statOk.textContent = String(ok);
      statSkipped.textContent = String(skipped);
      statFailed.textContent = String(failed);
      labelOk.textContent = ok === 1 ? "baixado" : "baixados";
      labelSkipped.textContent = skipped === 1 ? "pulado" : "pulados";
      labelFailed.textContent = failed === 1 ? "falhou" : "falharam";
      resultCounts.hidden = false;
    }}

    function routeApiErrorToField(message) {{
      const lower = (message || "").toLowerCase();
      if (lower.includes("cookie")) {{
        setFieldError(cookiesEl, cookiesError, message);
        cookiesEl.focus();
        return true;
      }}
      if (lower.includes("output_dir") || lower.includes("pasta")) {{
        setFieldError(outputEl, outputError, message);
        outputEl.focus();
        return true;
      }}
      if (lower.includes("sleep") || lower.includes("retries") || lower.includes("pausa") || lower.includes("tentativa")) {{
        advancedOptions.open = true;
        const target = lower.includes("retries") ? retriesEl : sleepEl;
        setFieldError(target, advancedError, message);
        target.focus();
        return true;
      }}
      if (lower.includes("link") || lower.includes("url") || lower.includes("instagram")) {{
        setFieldError(linksEl, linksError, message);
        linksEl.focus();
        return true;
      }}
      return false;
    }}

    function stopPolling() {{
      if (pollTimer !== null) {{
        clearInterval(pollTimer);
        pollTimer = null;
      }}
    }}

    copyReportBtn.addEventListener("click", async () => {{
      const chunks = [];
      if (summaryEl.textContent) chunks.push(summaryEl.textContent);
      if (reportPathEl.textContent) chunks.push(reportPathEl.textContent);
      if (logsEl.textContent) chunks.push(logsEl.textContent);
      const text = chunks.join("\\n\\n");
      if (!text) return;
      try {{
        await navigator.clipboard.writeText(text);
        const prev = copyReportBtn.textContent;
        copyReportBtn.textContent = "Copiado";
        setTimeout(() => {{
          copyReportBtn.textContent = prev;
        }}, 1800);
      }} catch (_err) {{
        setStatus("Não foi possível copiar o relatório.", "error");
      }}
    }});

    async function pollStatus() {{
      try {{
        const res = await fetch("/api/status", {{
          headers: {{ "X-Token": TOKEN }},
          cache: "no-store",
        }});
        const data = await res.json();
        if (!res.ok) {{
          stopPolling();
          isRunning = false;
          consecutivePollFailures = 0;
          updateSubmitState(analyzeLinks());
          resultPanel.hidden = false;
          outputHeading.textContent = "Resultado";
          setBadge("error", "Erro");
          setStatus(data.error || "Não foi possível consultar o andamento.", "error");
          return;
        }}
        consecutivePollFailures = 0;

        if (Array.isArray(data.logs) && data.logs.length > 0) {{
          techDetails.hidden = false;
          logsEl.textContent = data.logs.join("\\n");
          logsEl.scrollTop = logsEl.scrollHeight;
        }}

        if (data.status === "running") {{
          const p = data.progress || {{}};
          const total = p.total || 0;
          outputHeading.textContent = "Andamento";
          setBadge("running", "Baixando");
          setStatus(
            total === 1
              ? "Baixando 1 link…"
              : "Baixando " + total + " links…",
            ""
          );
        }} else if (data.status === "done") {{
          stopPolling();
          isRunning = false;
          updateSubmitState(analyzeLinks());
          outputHeading.textContent = "Resultado";
          const p = data.progress || {{}};
          updateCounts(p);
          const failures = extractFailures(data);
          renderFailures(failures);

          const ok = p.ok || 0;
          const skipped = p.skipped || 0;
          const failed = p.failed || 0;
          if (failed > 0 && ok === 0 && skipped === 0) {{
            setBadge("error", "Com falhas");
            setStatus("Nenhum link pôde ser baixado. Veja os motivos abaixo.", "error");
          }} else if (failed > 0) {{
            setBadge("warn", "Concluído com avisos");
            setStatus("Download concluído, mas alguns links falharam.", "");
          }} else {{
            setBadge("done", "Concluído");
            setStatus("Tudo pronto! Confira o resumo abaixo.", "done");
          }}

          if (data.summary) {{
            techDetails.hidden = false;
            summaryEl.hidden = false;
            summaryEl.textContent = data.summary;
          }}
          if (data.report_path) {{
            reportRow.hidden = false;
            reportPathEl.textContent = "Relatório: " + data.report_path;
            copyReportBtn.hidden = false;
          }}
        }} else if (data.status === "error") {{
          stopPolling();
          isRunning = false;
          updateSubmitState(analyzeLinks());
          outputHeading.textContent = "Resultado";
          setBadge("error", "Erro");
          setStatus(data.error || "Ocorreu um erro durante o download.", "error");
          if (logsEl.textContent) {{
            reportRow.hidden = false;
            copyReportBtn.hidden = false;
          }}
        }}
      }} catch (_err) {{
        consecutivePollFailures += 1;
        resultPanel.hidden = false;
        if (consecutivePollFailures < MAX_POLL_FAILURES) {{
          setBadge("warn", "Reconectando");
          setStatus("Falha temporária ao consultar o servidor local. Tentando novamente…", "");
          return;
        }}
        stopPolling();
        isRunning = false;
        consecutivePollFailures = 0;
        updateSubmitState(analyzeLinks());
        outputHeading.textContent = "Resultado";
        setBadge("error", "Erro");
        setStatus("Conexão perdida com o servidor local.", "error");
      }}
    }}

    form.addEventListener("submit", async (event) => {{
      event.preventDefault();
      clearAllFieldErrors();
      const analysis = analyzeLinks();
      if (analysis.valid === 0 || analysis.invalid > 0) {{
        updateLinkCounter();
        linksEl.focus();
        return;
      }}

      const sleepVal = sleepEl.value === "" ? 3.0 : Number(sleepEl.value);
      const retriesVal = retriesEl.value === "" ? 2 : Number(retriesEl.value);
      if (!Number.isFinite(sleepVal) || sleepVal < 0) {{
        advancedOptions.open = true;
        setFieldError(sleepEl, advancedError, "O intervalo deve ser um número igual ou maior que zero.");
        sleepEl.focus();
        return;
      }}
      if (!Number.isInteger(retriesVal) || retriesVal < 0) {{
        advancedOptions.open = true;
        setFieldError(retriesEl, advancedError, "Tentativas extras deve ser um número inteiro igual ou maior que zero.");
        retriesEl.focus();
        return;
      }}

      stopPolling();
      consecutivePollFailures = 0;
      isRunning = true;
      updateSubmitState(analysis);

      logsEl.textContent = "";
      summaryEl.textContent = "";
      summaryEl.hidden = true;
      techDetails.hidden = true;
      techDetails.open = false;
      reportPathEl.textContent = "";
      reportRow.hidden = true;
      copyReportBtn.hidden = true;
      resultCounts.hidden = true;
      renderFailures([]);

      const payload = {{
        links: linksEl.value,
        output_dir: outputEl.value,
        cookies: cookiesEl.value,
        sleep: sleepVal,
        retries: retriesVal,
      }};

      try {{
        const res = await fetch("/api/start", {{
          method: "POST",
          headers: {{
            "Content-Type": "application/json",
            "X-Token": TOKEN,
          }},
          body: JSON.stringify(payload),
        }});
        const data = await res.json();
        if (!res.ok) {{
          isRunning = false;
          updateSubmitState(analyzeLinks());
          const msg = data.error || "Não foi possível iniciar o download.";
          if (!routeApiErrorToField(msg)) {{
            resultPanel.hidden = false;
            outputHeading.textContent = "Resultado";
            setBadge("error", "Erro");
            setStatus(msg, "error");
            scrollToResultPanel();
          }}
          return;
        }}
        resultPanel.hidden = false;
        outputHeading.textContent = "Andamento";
        setBadge("running", "Baixando");
        setStatus(
          analysis.valid === 1 ? "Baixando 1 link…" : "Baixando " + analysis.valid + " links…",
          ""
        );
        scrollToResultPanel();
        await pollStatus();
        pollTimer = setInterval(pollStatus, 1000);
      }} catch (_err) {{
        isRunning = false;
        updateSubmitState(analyzeLinks());
        resultPanel.hidden = false;
        outputHeading.textContent = "Resultado";
        setBadge("error", "Erro");
        setStatus("Não foi possível falar com o servidor local.", "error");
        scrollToResultPanel();
      }}
    }});

    updateLinkCounter();
  </script>
</body>
</html>
"""


def make_handler(
    manager: JobManager,
    token: str,
    allowed_port: int,
    picker: Any | None = None,
) -> type[BaseHTTPRequestHandler]:
    """Cria a classe handler vinculada ao gerenciador de jobs, token, porta e seletor."""
    allowed_hosts = frozenset(
        {
            f"127.0.0.1:{allowed_port}",
            f"localhost:{allowed_port}",
        }
    )
    actual_picker = picker if picker is not None else NativePicker()
    picker_lock = threading.Lock()

    class WebHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Silencia logs padrão de HTTP no stderr para evitar ruído em testes.
            return

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _send_html(self, status: int, html_text: str) -> None:
            raw = html_text.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _check_host(self) -> bool:
            host = (self.headers.get("Host") or "").strip().lower()
            if host not in allowed_hosts:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Host não permitido."})
                return False
            return True

        def _check_token(self) -> bool:
            provided = self.headers.get("X-Token") or ""
            if not provided or not secrets.compare_digest(provided, token):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Token inválido ou ausente."})
                return False
            return True

        def do_GET(self) -> None:  # noqa: N802
            if not self._check_host():
                return

            path = self.path.split("?", 1)[0]
            if path == "/":
                self._send_html(HTTPStatus.OK, render_html(token))
                return

            if path == "/api/status":
                if not self._check_token():
                    return
                self._send_json(HTTPStatus.OK, manager.snapshot())
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Rota não encontrada."})

        def _read_json_body(self) -> Any | None:
            content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                self._send_json(
                    HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                    {"error": "Content-Type deve ser application/json."},
                )
                return None

            raw_length = self.headers.get("Content-Length")
            if raw_length is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Content-Length ausente."})
                return None
            try:
                length = int(raw_length)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Content-Length inválido."})
                return None
            if length < 0:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Content-Length inválido."})
                return None
            if length > MAX_BODY_BYTES:
                self.close_connection = True
                self._send_json(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    {"error": "Corpo da requisição excede o limite de 1 MB."},
                )
                return None

            body_bytes = self.rfile.read(length)
            if len(body_bytes) > MAX_BODY_BYTES:
                self.close_connection = True
                self._send_json(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    {"error": "Corpo da requisição excede o limite de 1 MB."},
                )
                return None

            try:
                return json.loads(body_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "JSON inválido."})
                return None

        def _handle_pick(self, pick_fn: Callable[[], str]) -> None:
            if not picker_lock.acquire(blocking=False):
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {"error": "Já existe um seletor aberto."},
                )
                return
            try:
                selected = pick_fn()
            except PickerUnavailableError as exc:
                self._send_json(HTTPStatus.NOT_IMPLEMENTED, {"error": str(exc)})
                return
            finally:
                picker_lock.release()
            self._send_json(HTTPStatus.OK, {"path": selected or ""})

        def do_POST(self) -> None:  # noqa: N802
            if not self._check_host():
                return

            path = self.path.split("?", 1)[0]
            if path not in ("/api/start", "/api/pick-folder", "/api/pick-file"):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Rota não encontrada."})
                return

            if not self._check_token():
                return

            payload = self._read_json_body()
            if payload is None:
                return

            if path == "/api/pick-folder":
                if not isinstance(payload, dict):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Corpo JSON deve ser um objeto."})
                    return
                self._handle_pick(actual_picker.pick_folder)
                return

            if path == "/api/pick-file":
                if not isinstance(payload, dict):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Corpo JSON deve ser um objeto."})
                    return
                self._handle_pick(actual_picker.pick_file)
                return

            try:
                job_req = validate_job_payload(payload)
            except InputValidationError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if not manager.start(job_req):
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {"error": "Já existe um download em andamento."},
                )
                return

            self._send_json(
                HTTPStatus.ACCEPTED,
                {"status": "running", "total": len(job_req.items)},
            )

    return WebHandler


def create_server(
    port: int = 8000,
    manager: JobManager | None = None,
    token: str | None = None,
    picker: Any | None = None,
) -> tuple[ThreadingHTTPServer, str, JobManager]:
    """Cria o servidor HTTP ligado exclusivamente a 127.0.0.1."""
    actual_manager = manager if manager is not None else JobManager()
    actual_token = token if token is not None else secrets.token_urlsafe(32)
    actual_picker = picker if picker is not None else NativePicker()

    class _BoundServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    # Porta 0 permite ao SO escolher uma porta livre; usamos a porta efetiva para validar Host.
    server = _BoundServer(
        ("127.0.0.1", port),
        make_handler(actual_manager, actual_token, port, picker=actual_picker),
    )
    actual_port = server.server_address[1]
    if actual_port != port:
        server.RequestHandlerClass = make_handler(
            actual_manager, actual_token, actual_port, picker=actual_picker
        )
    return server, actual_token, actual_manager


def build_parser() -> argparse.ArgumentParser:
    """Constrói o parser de argumentos do servidor web local."""
    parser = argparse.ArgumentParser(
        prog="instasaver-web",
        description="Interface web local (127.0.0.1) para o instagram-saver.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Porta local para escutar em 127.0.0.1 (padrão: 8000).",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Não abrir o navegador automaticamente ao iniciar.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Ponto de entrada da interface web local."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if not (1 <= args.port <= 65535):
        print("Erro: --port deve estar entre 1 e 65535.", file=sys.stderr)
        return 2

    server, _token, _manager = create_server(port=args.port)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"Servidor instasaver-web ativo em {url} (Ctrl+C para encerrar)")

    if not args.no_browser:
        webbrowser.open(url)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nEncerrando servidor...")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
