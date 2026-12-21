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
      --bg: #0f1115;
      --card: #171a21;
      --border: #2a2f3a;
      --text: #eef1f6;
      --muted: #9aa4b2;
      --accent: #e1306c;
      --accent-hover: #c9255c;
      --input-bg: #101318;
      --ok: #3fb950;
      --err: #f85149;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 24px 16px;
      font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
    }}
    main {{
      max-width: 780px;
      margin: 0 auto;
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 24px;
    }}
    h1 {{
      margin: 0 0 6px;
      font-size: 1.35rem;
    }}
    .subtitle {{
      margin: 0 0 20px;
      color: var(--muted);
      font-size: 0.92rem;
    }}
    label {{
      display: block;
      font-weight: 600;
      font-size: 0.9rem;
      margin-bottom: 6px;
    }}
    textarea, input[type="text"], input[type="number"] {{
      width: 100%;
      background: var(--input-bg);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 10px 12px;
      font: inherit;
    }}
    textarea {{
      min-height: 150px;
      resize: vertical;
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      font-size: 0.88rem;
    }}
    .row {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
      gap: 12px;
      margin-top: 14px;
    }}
    .field {{
      margin-top: 14px;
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
      padding: 10px 12px;
      font-size: 0.86rem;
    }}
    details.cookies-guide {{
      margin-top: 16px;
      padding: 10px 14px;
      background: var(--input-bg);
      border: 1px solid var(--border);
      border-radius: 8px;
      font-size: 0.88rem;
    }}
    details.cookies-guide summary {{
      cursor: pointer;
      font-weight: 600;
      color: var(--text);
    }}
    details.cookies-guide ol {{
      margin: 10px 0 4px;
      padding-left: 20px;
      color: var(--muted);
    }}
    details.cookies-guide li + li {{
      margin-top: 6px;
    }}
    .actions {{
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      align-items: center;
      margin-top: 12px;
    }}
    button, .file-btn {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      border-radius: 8px;
      padding: 10px 16px;
      font: inherit;
      font-weight: 600;
      cursor: pointer;
      border: 1px solid var(--border);
      background: #222733;
      color: var(--text);
    }}
    button.primary {{
      background: var(--accent);
      border-color: var(--accent);
      color: #fff;
    }}
    button.primary:hover:not(:disabled) {{
      background: var(--accent-hover);
    }}
    button:disabled {{
      opacity: 0.55;
      cursor: not-allowed;
    }}
    .hidden-file {{
      display: none;
    }}
    .status-bar {{
      margin-top: 18px;
      padding: 10px 12px;
      border-radius: 8px;
      background: var(--input-bg);
      border: 1px solid var(--border);
      font-size: 0.9rem;
    }}
    .status-bar.error {{ border-color: var(--err); color: var(--err); }}
    .status-bar.done {{ border-color: var(--ok); }}
    pre {{
      margin: 12px 0 0;
      padding: 12px;
      background: var(--input-bg);
      border: 1px solid var(--border);
      border-radius: 8px;
      max-height: 280px;
      overflow: auto;
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      font-size: 0.84rem;
      white-space: pre-wrap;
      word-break: break-word;
    }}
    .report-path {{
      margin-top: 10px;
      font-size: 0.88rem;
      color: var(--muted);
    }}
  </style>
</head>
<body>
  <main>
    <h1>instagram-saver</h1>
    <p class="subtitle">Interface local (127.0.0.1) — cole os links do Instagram ou carregue um arquivo .txt.</p>

    <form id="download-form">
      <label for="links">Links (um por linha; comentários # são ignorados)</label>
      <textarea id="links" placeholder="https://www.instagram.com/p/CODIGO/&#10;https://www.instagram.com/reel/CODIGO/"></textarea>

      <div class="actions">
        <label class="file-btn" for="file-input">Carregar arquivo .txt</label>
        <input id="file-input" class="hidden-file" type="file" accept=".txt,text/plain">
      </div>

      <div class="row">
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
      </div>

      <details class="cookies-guide">
        <summary>Como obter o cookies.txt</summary>
        <ol>
          <li>Use uma conta <strong>SECUNDÁRIA</strong> do Instagram, nunca a principal (risco de bloqueio da conta).</li>
          <li>No Chrome/Edge, entre em <code>instagram.com</code> com essa conta.</li>
          <li>Instale uma extensão open-source de exportação de cookies (ex.: &ldquo;Get cookies.txt LOCALLY&rdquo;); confira publicador e permissões antes de instalar. Esta é decisão do usuário.</li>
          <li>Com a aba do <code>instagram.com</code> aberta, clique na extensão e exporte em formato Netscape; salve como <code>cookies.txt</code> fora da pasta do projeto (ex.: Documentos).</li>
          <li>Na página, clique em <strong>Escolher arquivo…</strong> e selecione o <code>cookies.txt</code>.</li>
          <li><strong>Aviso:</strong> o arquivo dá acesso à sessão logada. Não compartilhe, não envie por chat, não versione no git; apague ao terminar e saia da conta ou revogue a sessão se vazar.</li>
          <li>Se o download falhar com &ldquo;login required&rdquo;, exporte de novo (a sessão expira).</li>
        </ol>
      </details>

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

      <div class="actions">
        <button id="submit-btn" class="primary" type="submit">Baixar</button>
      </div>
    </form>

    <div id="status-bar" class="status-bar">Pronto.</div>
    <pre id="logs" hidden></pre>
    <pre id="summary" hidden></pre>
    <div id="report-path" class="report-path" hidden></div>
  </main>

  <script>
    const TOKEN = {token_json};
    const form = document.getElementById("download-form");
    const linksEl = document.getElementById("links");
    const fileInput = document.getElementById("file-input");
    const outputEl = document.getElementById("output-dir");
    const cookiesEl = document.getElementById("cookies");
    const pickFolderBtn = document.getElementById("pick-folder-btn");
    const pickFileBtn = document.getElementById("pick-file-btn");
    const sleepEl = document.getElementById("sleep");
    const retriesEl = document.getElementById("retries");
    const submitBtn = document.getElementById("submit-btn");
    const statusBar = document.getElementById("status-bar");
    const logsEl = document.getElementById("logs");
    const summaryEl = document.getElementById("summary");
    const reportPathEl = document.getElementById("report-path");

    let pollTimer = null;

    fileInput.addEventListener("change", () => {{
      const file = fileInput.files && fileInput.files[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = () => {{
        linksEl.value = typeof reader.result === "string" ? reader.result : "";
      }};
      reader.readAsText(file, "utf-8");
      fileInput.value = "";
    }});

    async function openNativePicker(endpoint, targetInput, successText) {{
      pickFolderBtn.disabled = true;
      pickFileBtn.disabled = true;
      setStatus("Abrindo seletor...");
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
          setStatus(successText);
        }} else {{
          setStatus("Seleção cancelada.");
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

    function setStatus(text, kind) {{
      statusBar.textContent = text;
      statusBar.className = kind ? "status-bar " + kind : "status-bar";
    }}

    function stopPolling() {{
      if (pollTimer !== null) {{
        clearInterval(pollTimer);
        pollTimer = null;
      }}
    }}

    async function pollStatus() {{
      try {{
        const res = await fetch("/api/status", {{
          headers: {{ "X-Token": TOKEN }},
          cache: "no-store",
        }});
        const data = await res.json();
        if (!res.ok) {{
          setStatus(data.error || "Erro ao consultar status.", "error");
          stopPolling();
          submitBtn.disabled = false;
          return;
        }}

        if (Array.isArray(data.logs) && data.logs.length > 0) {{
          logsEl.hidden = false;
          logsEl.textContent = data.logs.join("\\n");
        }}

        if (data.status === "running") {{
          const p = data.progress || {{}};
          setStatus("Baixando... (" + (p.total || 0) + " link(s))");
        }} else if (data.status === "done") {{
          stopPolling();
          submitBtn.disabled = false;
          setStatus("Concluído.", "done");
          if (data.summary) {{
            summaryEl.hidden = false;
            summaryEl.textContent = data.summary;
          }}
          if (data.report_path) {{
            reportPathEl.hidden = false;
            reportPathEl.textContent = "Relatório salvo em: " + data.report_path;
          }}
        }} else if (data.status === "error") {{
          stopPolling();
          submitBtn.disabled = false;
          setStatus(data.error || "Erro durante o download.", "error");
        }}
      }} catch (_err) {{
        stopPolling();
        submitBtn.disabled = false;
        setStatus("Falha de conexão com o servidor local.", "error");
      }}
    }}

    form.addEventListener("submit", async (event) => {{
      event.preventDefault();
      stopPolling();
      logsEl.hidden = true;
      logsEl.textContent = "";
      summaryEl.hidden = true;
      summaryEl.textContent = "";
      reportPathEl.hidden = true;
      reportPathEl.textContent = "";
      submitBtn.disabled = true;
      setStatus("Iniciando...");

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
          setStatus(data.error || "Erro na requisição.", "error");
          return;
        }}
        setStatus("Download iniciado...");
        await pollStatus();
        pollTimer = setInterval(pollStatus, 1000);
      }} catch (_err) {{
        submitBtn.disabled = false;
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
