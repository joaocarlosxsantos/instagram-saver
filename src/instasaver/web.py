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

    return {
        "results": results,
        "summary": summary,
        "report_path": str(report_path),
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
  <title>instagram-saver — Interface Local</title>
  <style>
    :root {{
      color-scheme: light dark;
      --bg: #f6f5f2;
      --surface: #ffffff;
      --surface-2: #efece6;
      --border: #d8d4cc;
      --border-strong: #b5afa4;
      --text: #1a1917;
      --muted: #57534e;
      --accent: #b8284b;
      --accent-hover: #991f3d;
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
        --bg: #121316;
        --surface: #191b20;
        --surface-2: #101215;
        --border: #2c303a;
        --border-strong: #434957;
        --text: #f0efea;
        --muted: #a8a49b;
        --accent: #c82d53;
        --accent-hover: #ad2345;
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
    body {{
      margin: 0;
      padding: 20px 20px 28px;
      font-family: var(--font-sans);
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
      accent-color: var(--accent);
    }}
    .page {{
      max-width: 1120px;
      margin: 0 auto;
    }}
    .page-header {{
      display: flex;
      flex-wrap: wrap;
      align-items: baseline;
      justify-content: space-between;
      gap: 8px 16px;
      padding-bottom: 14px;
      margin-bottom: 20px;
      border-bottom: 1px solid var(--border);
    }}
    .brand {{
      display: flex;
      align-items: baseline;
      gap: 10px;
    }}
    h1 {{
      margin: 0;
      font-size: 1.375rem;
      font-weight: 700;
      letter-spacing: -0.02em;
    }}
    .host-tag {{
      font-family: var(--font-mono);
      font-size: 0.78rem;
      color: var(--muted);
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: 4px;
      padding: 2px 6px;
    }}
    .subtitle {{
      margin: 4px 0 0;
      color: var(--muted);
      font-size: 0.92rem;
    }}
    .workbench {{
      display: grid;
      grid-template-columns: minmax(0, 1.25fr) minmax(0, 1fr);
      gap: 24px;
      align-items: start;
    }}
    @media (max-width: 899px) {{
      .workbench {{
        grid-template-columns: 1fr;
      }}
    }}
    @media (max-width: 520px) {{
      body {{
        padding: 16px 12px 28px;
      }}
      .panel {{
        padding: 16px;
      }}
    }}
    .panel {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 20px;
    }}
    .panel-header {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 14px;
    }}
    h2 {{
      margin: 0;
      font-size: 1rem;
      font-weight: 600;
      letter-spacing: -0.01em;
    }}
    label {{
      display: block;
      font-weight: 600;
      font-size: 0.875rem;
      margin-bottom: 6px;
    }}
    .field-hint {{
      margin: 0 0 8px;
      font-size: 0.82rem;
      color: var(--muted);
    }}
    textarea, input[type="text"], input[type="number"] {{
      width: 100%;
      background: var(--surface-2);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 10px 12px;
      font: inherit;
      font-size: 0.92rem;
      transition: border-color 0.15s ease;
    }}
    textarea:hover, input[type="text"]:hover, input[type="number"]:hover {{
      border-color: var(--border-strong);
    }}
    textarea {{
      min-height: 156px;
      resize: vertical;
      font-family: var(--font-mono);
      font-size: 0.85rem;
      line-height: 1.55;
    }}
    input[type="number"] {{
      font-variant-numeric: tabular-nums;
    }}
    :focus-visible {{
      outline: 2px solid var(--accent);
      outline-offset: 2px;
    }}
    .links-toolbar {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      margin-top: 10px;
    }}
    .link-counter {{
      font-size: 0.84rem;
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
    .row {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
      gap: 12px;
      margin-top: 12px;
    }}
    .field {{
      margin-top: 12px;
    }}
    .field:first-child {{
      margin-top: 0;
    }}
    .input-group {{
      display: flex;
      gap: 8px;
      align-items: stretch;
    }}
    .input-group input {{
      flex: 1;
      min-width: 0;
    }}
    .input-group button {{
      white-space: nowrap;
      padding: 8px 12px;
      font-size: 0.84rem;
    }}
    details.panel-section {{
      margin-top: 16px;
      border: 1px solid var(--border);
      border-radius: 6px;
      background: var(--surface-2);
    }}
    details.panel-section summary {{
      cursor: pointer;
      padding: 10px 14px;
      font-weight: 600;
      font-size: 0.88rem;
      color: var(--text);
      list-style: none;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }}
    details.panel-section summary::-webkit-details-marker {{
      display: none;
    }}
    details.panel-section summary::after {{
      content: "+";
      font-family: var(--font-mono);
      font-size: 1rem;
      color: var(--muted);
    }}
    details.panel-section[open] summary::after {{
      content: "−";
    }}
    details.panel-section[open] summary {{
      border-bottom: 1px solid var(--border);
    }}
    .details-body {{
      padding: 14px;
    }}
    details.cookies-guide {{
      margin-top: 12px;
      font-size: 0.86rem;
    }}
    details.cookies-guide ol {{
      margin: 0;
      padding-left: 20px;
      color: var(--muted);
    }}
    details.cookies-guide li + li {{
      margin-top: 6px;
    }}
    details.cookies-guide strong {{
      color: var(--text);
    }}
    details.cookies-guide code {{
      font-family: var(--font-mono);
      font-size: 0.82rem;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 3px;
      padding: 1px 4px;
      color: var(--text);
    }}
    .cookie-warning {{
      margin-top: 12px;
      padding: 10px 12px;
      border-radius: 6px;
      background: var(--warn-bg);
      border: 1px solid var(--warn-border);
      color: var(--warn);
      font-size: 0.83rem;
      line-height: 1.45;
    }}
    .actions {{
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      align-items: center;
      margin-top: 16px;
    }}
    button {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 8px;
      border-radius: 6px;
      padding: 9px 14px;
      font: inherit;
      font-size: 0.88rem;
      font-weight: 600;
      cursor: pointer;
      border: 1px solid var(--border-strong);
      background: var(--surface);
      color: var(--text);
      transition: background-color 0.15s ease, border-color 0.15s ease;
    }}
    button:hover:not(:disabled) {{
      background: var(--surface-2);
    }}
    button.primary {{
      background: var(--accent);
      border-color: var(--accent);
      color: var(--accent-text);
      padding: 10px 20px;
      font-size: 0.94rem;
    }}
    button.primary:hover:not(:disabled) {{
      background: var(--accent-hover);
      border-color: var(--accent-hover);
    }}
    button:disabled {{
      opacity: 0.55;
      cursor: not-allowed;
    }}
    .hidden-file {{
      display: none;
    }}
    .state-badge {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-size: 0.78rem;
      font-weight: 600;
      padding: 3px 8px;
      border-radius: 4px;
      border: 1px solid var(--border);
      background: var(--surface-2);
      color: var(--muted);
    }}
    .state-badge.running {{
      border-color: var(--accent);
      color: var(--accent);
    }}
    .state-badge.done {{
      background: var(--ok-bg);
      border-color: var(--ok-border);
      color: var(--ok);
    }}
    .state-badge.error {{
      background: var(--err-bg);
      border-color: var(--err-border);
      color: var(--err);
    }}
    .spinner {{
      width: 8px;
      height: 8px;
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
      padding: 10px 12px;
      border-radius: 6px;
      background: var(--surface-2);
      border: 1px solid var(--border);
      font-size: 0.88rem;
    }}
    .status-bar.error {{
      background: var(--err-bg);
      border-color: var(--err-border);
      color: var(--err);
    }}
    .status-bar.done {{
      background: var(--ok-bg);
      border-color: var(--ok-border);
      color: var(--ok);
    }}
    .progress-grid {{
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 8px;
      margin-top: 12px;
    }}
    @media (max-width: 440px) {{
      .progress-grid {{
        grid-template-columns: repeat(2, minmax(0, 1fr));
      }}
    }}
    .stat-box {{
      padding: 8px 10px;
      border: 1px solid var(--border);
      border-radius: 6px;
      background: var(--surface-2);
    }}
    .stat-label {{
      display: block;
      font-size: 0.75rem;
      color: var(--muted);
    }}
    .stat-value {{
      display: block;
      font-size: 1.05rem;
      font-weight: 700;
      font-variant-numeric: tabular-nums;
      margin-top: 2px;
    }}
    .log-section {{
      margin-top: 14px;
    }}
    .log-header {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      margin-bottom: 6px;
    }}
    .log-title {{
      font-size: 0.82rem;
      font-weight: 600;
      color: var(--muted);
    }}
    pre {{
      margin: 0;
      padding: 12px;
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: 6px;
      max-height: 280px;
      overflow: auto;
      font-family: var(--font-mono);
      font-size: 0.82rem;
      line-height: 1.5;
      white-space: pre-wrap;
      word-break: break-word;
      scrollbar-width: thin;
      scrollbar-color: var(--border-strong) transparent;
    }}
    pre.summary-box {{
      margin-top: 12px;
      max-height: 180px;
    }}
    .empty-logs {{
      margin-top: 14px;
      padding: 18px 14px;
      border: 1px dashed var(--border);
      border-radius: 6px;
      color: var(--muted);
      font-size: 0.86rem;
    }}
    .report-path {{
      margin-top: 10px;
      font-family: var(--font-mono);
      font-size: 0.8rem;
      color: var(--muted);
      word-break: break-all;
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
      <div>
        <div class="brand">
          <h1>instagram-saver</h1>
          <span class="host-tag">127.0.0.1</span>
        </div>
        <p class="subtitle">Cole os links do Instagram ou carregue um arquivo .txt para salvar mídias localmente.</p>
      </div>
    </header>

    <main class="workbench">
      <section class="panel" aria-labelledby="input-heading">
        <div class="panel-header">
          <h2 id="input-heading">Entrada</h2>
        </div>

        <form id="download-form">
          <label for="links">Links do Instagram</label>
          <p class="field-hint">Um link por linha (posts, reels, IGTV ou perfis). Linhas com # são ignoradas.</p>
          <textarea id="links" placeholder="https://www.instagram.com/p/CODIGO/&#10;https://www.instagram.com/reel/CODIGO/"></textarea>

          <div class="links-toolbar">
            <button id="load-file-btn" type="button">Carregar arquivo .txt</button>
            <input id="file-input" class="hidden-file" type="file" accept=".txt,text/plain">
            <span id="link-counter" class="link-counter" aria-live="polite">Nenhum link informado</span>
          </div>

          <details id="advanced-options" class="panel-section">
            <summary>Opções avançadas</summary>
            <div class="details-body">
              <div class="field">
                <label for="output-dir">Pasta de saída</label>
                <div class="input-group">
                  <input id="output-dir" type="text" value="downloads">
                  <button id="pick-folder-btn" type="button">Escolher pasta…</button>
                </div>
              </div>

              <div class="field">
                <label for="cookies">Caminho do cookies.txt (opcional)</label>
                <div class="input-group">
                  <input id="cookies" type="text" placeholder="Ex.: cookies.txt">
                  <button id="pick-file-btn" type="button">Escolher arquivo…</button>
                </div>
              </div>

              <div class="row">
                <div class="field">
                  <label for="sleep">Pausa entre downloads (s)</label>
                  <input id="sleep" type="number" min="0" step="0.5" value="3.0">
                </div>
                <div class="field">
                  <label for="retries">Tentativas extras</label>
                  <input id="retries" type="number" min="0" step="1" value="2">
                </div>
              </div>
            </div>
          </details>

          <details id="cookies-guide" class="panel-section cookies-guide">
            <summary>Como obter o cookies.txt</summary>
            <div class="details-body">
              <ol>
                <li>Use uma conta <strong>SECUNDÁRIA</strong> do Instagram, nunca a principal (risco de bloqueio da conta).</li>
                <li>No Chrome ou Edge, entre em <code>instagram.com</code> com essa conta.</li>
                <li>Instale uma extensão open-source de exportação de cookies (ex.: &ldquo;Get cookies.txt LOCALLY&rdquo;); confira publicador e permissões antes de instalar.</li>
                <li>Com a aba do <code>instagram.com</code> aberta, exporte em formato Netscape e salve como <code>cookies.txt</code> fora da pasta do projeto (ex.: Documentos).</li>
                <li>Em <strong>Opções avançadas</strong>, clique em <strong>Escolher arquivo…</strong> e selecione o <code>cookies.txt</code>.</li>
                <li>Se o download falhar com &ldquo;login required&rdquo;, exporte novamente (a sessão expira).</li>
              </ol>
              <div class="cookie-warning" role="note">
                <strong>Aviso de segurança:</strong> o arquivo <code>cookies.txt</code> dá acesso à sessão logada. Não compartilhe, não envie por chat e não versione no git; apague ao terminar e revogue a sessão se vazar.
              </div>
            </div>
          </details>

          <div class="actions">
            <button id="submit-btn" class="primary" type="submit">Baixar</button>
          </div>
        </form>
      </section>

      <section class="panel" aria-labelledby="output-heading">
        <div class="panel-header">
          <h2 id="output-heading">Andamento e relatório</h2>
          <span id="state-badge" class="state-badge"><span class="spinner" aria-hidden="true"></span><span id="state-badge-text">Ocioso</span></span>
        </div>

        <div id="status-bar" class="status-bar" role="status" aria-live="polite">Pronto para iniciar.</div>

        <div id="progress-summary" class="progress-grid" hidden>
          <div class="stat-box">
            <span class="stat-label">Total</span>
            <span id="stat-total" class="stat-value">0</span>
          </div>
          <div class="stat-box">
            <span class="stat-label">OK</span>
            <span id="stat-ok" class="stat-value">0</span>
          </div>
          <div class="stat-box">
            <span class="stat-label">Pulados</span>
            <span id="stat-skipped" class="stat-value">0</span>
          </div>
          <div class="stat-box">
            <span class="stat-label">Falhas</span>
            <span id="stat-failed" class="stat-value">0</span>
          </div>
        </div>

        <div id="empty-logs" class="empty-logs">
          Nenhum download executado nesta sessão. Cole os links ao lado e clique em Baixar.
        </div>

        <div id="log-section" class="log-section" hidden>
          <div class="log-header">
            <span class="log-title">Registro de execução</span>
            <button id="copy-report-btn" type="button" hidden>Copiar relatório</button>
          </div>
          <pre id="logs"></pre>
        </div>

        <pre id="summary" class="summary-box" hidden></pre>
        <div id="report-path" class="report-path" hidden></div>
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
    const outputEl = document.getElementById("output-dir");
    const cookiesEl = document.getElementById("cookies");
    const pickFolderBtn = document.getElementById("pick-folder-btn");
    const pickFileBtn = document.getElementById("pick-file-btn");
    const sleepEl = document.getElementById("sleep");
    const retriesEl = document.getElementById("retries");
    const submitBtn = document.getElementById("submit-btn");
    const stateBadge = document.getElementById("state-badge");
    const stateBadgeText = document.getElementById("state-badge-text");
    const statusBar = document.getElementById("status-bar");
    const progressSummary = document.getElementById("progress-summary");
    const statTotal = document.getElementById("stat-total");
    const statOk = document.getElementById("stat-ok");
    const statSkipped = document.getElementById("stat-skipped");
    const statFailed = document.getElementById("stat-failed");
    const emptyLogs = document.getElementById("empty-logs");
    const logSection = document.getElementById("log-section");
    const logsEl = document.getElementById("logs");
    const summaryEl = document.getElementById("summary");
    const reportPathEl = document.getElementById("report-path");
    const copyReportBtn = document.getElementById("copy-report-btn");

    const SHORTCODE_RE = /^[A-Za-z0-9_-]{{2,64}}$/;
    const USERNAME_RE = /^[A-Za-z0-9._]{{1,30}}$/;
    const RESERVED_PATHS = new Set([
      "stories", "explore", "accounts", "direct", "developer",
      "about", "legal", "privacy", "terms", "api", "static",
      "p", "reel", "reels", "tv", "nametag", "challenge"
    ]);

    let pollTimer = null;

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

    function updateLinkCounter() {{
      const lines = linksEl.value.split(/\\r?\\n/);
      let valid = 0;
      let invalid = 0;
      for (const line of lines) {{
        const trimmed = line.trim();
        if (!trimmed || trimmed.startsWith("#")) continue;
        if (isValidInstagramUrl(trimmed)) {{
          valid += 1;
        }} else {{
          invalid += 1;
        }}
      }}
      if (valid === 0 && invalid === 0) {{
        linkCounter.textContent = "Nenhum link informado";
        linkCounter.className = "link-counter";
        return;
      }}
      const parts = [];
      if (valid > 0) parts.push(valid + (valid === 1 ? " link válido" : " links válidos"));
      if (invalid > 0) parts.push(invalid + (invalid === 1 ? " inválido" : " inválidos"));
      linkCounter.textContent = parts.join(", ");
      if (invalid > 0 && valid === 0) {{
        linkCounter.className = "link-counter only-invalid";
      }} else if (invalid > 0) {{
        linkCounter.className = "link-counter has-invalid";
      }} else {{
        linkCounter.className = "link-counter has-valid";
      }}
    }}

    linksEl.addEventListener("input", updateLinkCounter);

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

    async function openNativePicker(endpoint, targetInput, successText) {{
      pickFolderBtn.disabled = true;
      pickFileBtn.disabled = true;
      setStatus("Abrindo seletor...", "");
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
          setStatus(data.error || "Não foi possível abrir o seletor.", "error");
          return;
        }}
        if (data.path) {{
          targetInput.value = data.path;
          setStatus(successText, "");
        }} else {{
          setStatus("Seleção cancelada.", "");
        }}
      }} catch (_err) {{
        setStatus("Falha de conexão com o servidor local.", "error");
      }} finally {{
        pickFolderBtn.disabled = false;
        pickFileBtn.disabled = false;
      }}
    }}

    pickFolderBtn.addEventListener("click", () => {{
      openNativePicker("/api/pick-folder", outputEl, "Pasta de saída selecionada.");
    }});

    pickFileBtn.addEventListener("click", () => {{
      openNativePicker("/api/pick-file", cookiesEl, "Arquivo selecionado.");
    }});

    function setBadge(state, label) {{
      stateBadge.className = state ? "state-badge " + state : "state-badge";
      stateBadgeText.textContent = label;
    }}

    function setStatus(text, kind) {{
      statusBar.textContent = text;
      statusBar.className = kind ? "status-bar " + kind : "status-bar";
    }}

    function updateProgress(p) {{
      if (!p || typeof p.total !== "number") return;
      progressSummary.hidden = false;
      statTotal.textContent = String(p.total || 0);
      statOk.textContent = String(p.ok || 0);
      statSkipped.textContent = String(p.skipped || 0);
      statFailed.textContent = String(p.failed || 0);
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
        setStatus("Não foi possível copiar para a área de transferência.", "error");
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
          setStatus(data.error || "Erro ao consultar status.", "error");
          setBadge("error", "Erro");
          stopPolling();
          submitBtn.disabled = false;
          return;
        }}

        if (data.progress) {{
          updateProgress(data.progress);
        }}

        if (Array.isArray(data.logs) && data.logs.length > 0) {{
          emptyLogs.hidden = true;
          logSection.hidden = false;
          logsEl.textContent = data.logs.join("\\n");
          logsEl.scrollTop = logsEl.scrollHeight;
        }}

        if (data.status === "running") {{
          const p = data.progress || {{}};
          setBadge("running", "Em andamento");
          setStatus("Baixando " + (p.total || 0) + " link(s)...", "");
        }} else if (data.status === "done") {{
          stopPolling();
          submitBtn.disabled = false;
          setBadge("done", "Concluído");
          const p = data.progress || {{}};
          setStatus(
            "Concluído: " + (p.ok || 0) + " ok, " + (p.skipped || 0) + " pulados, " + (p.failed || 0) + " falhas.",
            "done"
          );
          if (data.summary) {{
            summaryEl.hidden = false;
            summaryEl.textContent = data.summary;
          }}
          if (data.report_path) {{
            reportPathEl.hidden = false;
            reportPathEl.textContent = "Relatório salvo em: " + data.report_path;
          }}
          copyReportBtn.hidden = false;
        }} else if (data.status === "error") {{
          stopPolling();
          submitBtn.disabled = false;
          setBadge("error", "Erro");
          setStatus(data.error || "Erro durante o download.", "error");
          copyReportBtn.hidden = logsEl.textContent === "";
        }}
      }} catch (_err) {{
        stopPolling();
        submitBtn.disabled = false;
        setBadge("error", "Erro");
        setStatus("Falha de conexão com o servidor local.", "error");
      }}
    }}

    form.addEventListener("submit", async (event) => {{
      event.preventDefault();
      stopPolling();
      emptyLogs.hidden = false;
      logSection.hidden = true;
      logsEl.textContent = "";
      summaryEl.hidden = true;
      summaryEl.textContent = "";
      reportPathEl.hidden = true;
      reportPathEl.textContent = "";
      copyReportBtn.hidden = true;
      progressSummary.hidden = true;
      submitBtn.disabled = true;
      setBadge("running", "Iniciando");
      setStatus("Enviando requisição...", "");

      const payload = {{
        links: linksEl.value,
        output_dir: outputEl.value,
        cookies: cookiesEl.value,
        sleep: sleepEl.value === "" ? 3.0 : Number(sleepEl.value),
        retries: retriesEl.value === "" ? 2 : Number(retriesEl.value),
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
          submitBtn.disabled = false;
          setBadge("error", "Erro");
          setStatus(data.error || "Erro na requisição.", "error");
          return;
        }}
        setBadge("running", "Em andamento");
        setStatus("Download iniciado...", "");
        await pollStatus();
        pollTimer = setInterval(pollStatus, 1000);
      }} catch (_err) {{
        submitBtn.disabled = false;
        setBadge("error", "Erro");
        setStatus("Não foi possível enviar a requisição.", "error");
      }}
    }});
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
