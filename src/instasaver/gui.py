"""Interface gráfica Tkinter para o instagram-saver."""

from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import queue
import threading
import time
from typing import Callable

from .downloader import (
    DownloadResult,
    RunnerFn,
    SleeperFn,
    format_report,
    process_urls,
    write_report,
)
from .urls import collect_and_validate_urls, load_links_from_file


@dataclass(frozen=True)
class DownloadSummary:
    """Resumo completo de uma execução de download na GUI."""

    results: list[DownloadResult]
    report_text: str
    report_path: Path
    has_failures: bool


def parse_links_text(text: str) -> list[str]:
    """Extrai links de um texto multilinha, ignorando vazias e comentários (#)."""
    links: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        links.append(stripped)
    return links


def parse_gui_options(
    output: Path | str,
    cookies: Path | str | None,
    sleep: float | int | str,
    retries: int | str,
) -> tuple[Path, Path | None, float, int]:
    """Valida e normaliza opções numéricas e caminhos da interface."""
    output_str = str(output).strip()
    if not output_str:
        raise ValueError("Informe a pasta de saída.")
    output_path = Path(output_str)

    cookies_path: Path | None = None
    if cookies is not None:
        cookies_str = str(cookies).strip()
        if cookies_str:
            cookies_path = Path(cookies_str)
            if not cookies_path.is_file():
                raise ValueError("Arquivo de cookies não encontrado.")

    try:
        if isinstance(sleep, bool):
            raise ValueError("sleep deve ser um número >= 0.")
        sleep_val = float(str(sleep).strip().replace(",", ".")) if isinstance(sleep, str) else float(sleep)
    except ValueError as exc:
        raise ValueError("Valor inválido para pausa (sleep): informe um número >= 0.") from exc
    if math.isnan(sleep_val) or math.isinf(sleep_val) or sleep_val < 0:
        raise ValueError("A pausa (sleep) não pode ser negativa.")

    try:
        if isinstance(retries, bool):
            raise ValueError("retries deve ser um inteiro >= 0.")
        if isinstance(retries, float) and not retries.is_integer():
            raise ValueError("retries deve ser um inteiro >= 0.")
        retries_str = str(retries).strip()
        if isinstance(retries, str) and not retries_str:
            raise ValueError("retries vazio.")
        retries_val = int(retries_str) if isinstance(retries, str) else int(retries)
    except ValueError as exc:
        raise ValueError("Valor inválido para tentativas (retries): informe um inteiro >= 0.") from exc
    if retries_val < 0:
        raise ValueError("O número de tentativas (retries) não pode ser negativo.")

    return output_path, cookies_path, sleep_val, retries_val


def run_download(
    text: str = "",
    file: Path | str | None = None,
    output: Path | str = "downloads",
    cookies: Path | str | None = None,
    sleep: float | int | str = 3.0,
    retries: int | str = 2,
    on_log: Callable[[str], None] | None = None,
    runner: RunnerFn | None = None,
    sleeper: SleeperFn | None = None,
) -> DownloadSummary:
    """Executa validação e download de links sem depender de interface gráfica."""
    log = on_log if on_log is not None else (lambda _msg: None)
    actual_sleeper = sleeper if sleeper is not None else time.sleep

    output_path, cookies_path, sleep_val, retries_val = parse_gui_options(
        output=output,
        cookies=cookies,
        sleep=sleep,
        retries=retries,
    )

    file_path: Path | None = None
    if file is not None:
        file_str = str(file).strip()
        if file_str:
            file_path = Path(file_str)
            if not file_path.is_file():
                raise ValueError(f"Arquivo de links não encontrado: {file_path}")

    text_urls = parse_links_text(text)
    if not text_urls and file_path is None:
        raise ValueError("Informe ao menos um link ou selecione um arquivo de links.")

    items = collect_and_validate_urls(text_urls, file_path)
    if not items:
        raise ValueError("Nenhuma URL válida encontrada na entrada.")

    if cookies_path is None:
        log("Aviso: arquivo de cookies não informado; posts restritos ou privados podem falhar.")

    total = len(items)
    results: list[DownloadResult] = []
    did_attempt = False

    for idx, item in enumerate(items, start=1):
        if did_attempt and sleep_val > 0:
            actual_sleeper(sleep_val)
        log(f"[{idx}/{total}] Processando ({item.kind}): {item.url}")
        item_results = process_urls(
            [item],
            output_dir=output_path,
            cookies=cookies_path,
            sleep_seconds=0.0,
            retries=retries_val,
            runner=runner,
            sleeper=actual_sleeper,
        )
        res = item_results[0]
        results.append(res)
        did_attempt = res.status != "pulado"
        extra = f" ({res.reason})" if res.reason else (f" ({res.tool})" if res.tool else "")
        log(f"[{idx}/{total}] [{res.status.upper()}] {res.url}{extra}")

    report_text = format_report(results)
    report_path = write_report(results, output_path)
    log("")
    log(report_text.rstrip())
    log(f"Relatório salvo em: {report_path}")

    has_failures = any(r.status == "falhou" for r in results)
    return DownloadSummary(
        results=results,
        report_text=report_text,
        report_path=report_path,
        has_failures=has_failures,
    )


def _create_app():
    """Constrói e inicia a janela Tkinter (importa tkinter apenas sob demanda)."""
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext, ttk

    root = tk.Tk()
    root.title("instagram-saver — Downloader")
    root.geometry("760x620")
    root.minsize(640, 520)

    log_queue: queue.Queue[tuple[str, object]] = queue.Queue()
    is_running = False

    main_frame = ttk.Frame(root, padding=12)
    main_frame.pack(fill=tk.BOTH, expand=True)
    main_frame.columnconfigure(1, weight=1)
    main_frame.rowconfigure(1, weight=1)
    main_frame.rowconfigure(6, weight=1)

    # Links
    links_header = ttk.Frame(main_frame)
    links_header.grid(row=0, column=0, columnspan=3, sticky="ew", pady=(0, 4))
    links_header.columnconfigure(0, weight=1)

    ttk.Label(
        links_header,
        text="Links do Instagram (um por linha; linhas vazias e # comentários são ignorados):",
    ).grid(row=0, column=0, sticky="w")

    links_text = scrolledtext.ScrolledText(main_frame, height=8, wrap=tk.WORD)
    links_text.grid(row=1, column=0, columnspan=3, sticky="nsew", pady=(0, 8))

    def open_links_file() -> None:
        selected = filedialog.askopenfilename(
            title="Abrir arquivo de links",
            filetypes=[("Arquivos de texto", "*.txt"), ("Todos os arquivos", "*.*")],
        )
        if not selected:
            return
        try:
            loaded = load_links_from_file(Path(selected))
        except (OSError, UnicodeDecodeError) as exc:
            messagebox.showerror("Erro ao abrir arquivo", f"Não foi possível ler o arquivo: {exc}")
            return
        if not loaded:
            messagebox.showwarning("Arquivo vazio", "Nenhum link encontrado no arquivo selecionado.")
            return
        current = links_text.get("1.0", tk.END).strip()
        new_content = "\n".join(loaded)
        if current:
            links_text.insert(tk.END, f"\n{new_content}\n")
        else:
            links_text.delete("1.0", tk.END)
            links_text.insert("1.0", f"{new_content}\n")

    btn_open_links = ttk.Button(
        links_header,
        text="Abrir arquivo de links…",
        command=open_links_file,
    )
    btn_open_links.grid(row=0, column=1, sticky="e")

    # Pasta de saída
    ttk.Label(main_frame, text="Pasta de saída:").grid(row=2, column=0, sticky="w", pady=4)
    output_var = tk.StringVar(value="downloads")
    output_entry = ttk.Entry(main_frame, textvariable=output_var)
    output_entry.grid(row=2, column=1, sticky="ew", padx=6, pady=4)

    def select_output_dir() -> None:
        selected = filedialog.askdirectory(title="Selecionar pasta de saída")
        if selected:
            output_var.set(selected)

    btn_output = ttk.Button(main_frame, text="Selecionar…", command=select_output_dir)
    btn_output.grid(row=2, column=2, sticky="ew", pady=4)

    # Arquivo de cookies
    ttk.Label(main_frame, text="Cookies (opcional):").grid(row=3, column=0, sticky="w", pady=4)
    cookies_var = tk.StringVar(value="")
    cookies_entry = ttk.Entry(main_frame, textvariable=cookies_var)
    cookies_entry.grid(row=3, column=1, sticky="ew", padx=6, pady=4)

    cookies_btns = ttk.Frame(main_frame)
    cookies_btns.grid(row=3, column=2, sticky="ew", pady=4)

    def select_cookies_file() -> None:
        selected = filedialog.askopenfilename(
            title="Selecionar arquivo de cookies",
            filetypes=[("Arquivos de texto", "*.txt"), ("Todos os arquivos", "*.*")],
        )
        if selected:
            cookies_var.set(selected)

    def clear_cookies() -> None:
        cookies_var.set("")

    btn_cookies = ttk.Button(cookies_btns, text="Selecionar…", command=select_cookies_file)
    btn_cookies.pack(side=tk.LEFT, padx=(0, 4))
    btn_clear_cookies = ttk.Button(cookies_btns, text="Limpar", command=clear_cookies)
    btn_clear_cookies.pack(side=tk.LEFT)

    # Sleep e Retries
    opts_frame = ttk.Frame(main_frame)
    opts_frame.grid(row=4, column=0, columnspan=3, sticky="ew", pady=6)

    ttk.Label(opts_frame, text="Pausa entre downloads (sleep, s):").pack(side=tk.LEFT)
    sleep_var = tk.StringVar(value="3.0")
    sleep_entry = ttk.Entry(opts_frame, textvariable=sleep_var, width=8)
    sleep_entry.pack(side=tk.LEFT, padx=(6, 18))

    ttk.Label(opts_frame, text="Tentativas extras (retries):").pack(side=tk.LEFT)
    retries_var = tk.StringVar(value="2")
    retries_entry = ttk.Entry(opts_frame, textvariable=retries_var, width=8)
    retries_entry.pack(side=tk.LEFT, padx=(6, 0))

    # Botão Baixar
    btn_download = ttk.Button(opts_frame, text="Baixar")
    btn_download.pack(side=tk.RIGHT)

    # Log
    ttk.Label(main_frame, text="Log e resumo:").grid(row=5, column=0, columnspan=3, sticky="w", pady=(6, 2))
    log_text = scrolledtext.ScrolledText(main_frame, height=12, state=tk.DISABLED, wrap=tk.WORD)
    log_text.grid(row=6, column=0, columnspan=3, sticky="nsew")

    def append_log(message: str) -> None:
        log_text.configure(state=tk.NORMAL)
        log_text.insert(tk.END, f"{message}\n")
        log_text.see(tk.END)
        log_text.configure(state=tk.DISABLED)

    def set_controls_enabled(enabled: bool) -> None:
        state = tk.NORMAL if enabled else tk.DISABLED
        btn_download.configure(state=state)
        btn_open_links.configure(state=state)
        btn_output.configure(state=state)
        btn_cookies.configure(state=state)
        btn_clear_cookies.configure(state=state)

    def poll_queue() -> None:
        nonlocal is_running
        try:
            while True:
                kind, payload = log_queue.get_nowait()
                if kind == "log":
                    append_log(str(payload))
                elif kind == "done":
                    summary = payload
                    assert isinstance(summary, DownloadSummary)
                    is_running = False
                    set_controls_enabled(True)
                    if summary.has_failures:
                        messagebox.showwarning(
                            "Download concluído com falhas",
                            f"Alguns itens falharam.\nRelatório salvo em:\n{summary.report_path}",
                        )
                    else:
                        messagebox.showinfo(
                            "Download concluído",
                            f"Concluído com sucesso!\nRelatório salvo em:\n{summary.report_path}",
                        )
                elif kind == "error":
                    is_running = False
                    set_controls_enabled(True)
                    err_msg = str(payload)
                    append_log(f"Erro: {err_msg}")
                    messagebox.showerror("Erro", err_msg)
        except queue.Empty:
            pass
        if is_running:
            root.after(100, poll_queue)

    def start_download() -> None:
        nonlocal is_running
        if is_running:
            return

        raw_text = links_text.get("1.0", tk.END)
        out_val = output_var.get()
        cookies_val = cookies_var.get() or None
        sleep_val = sleep_var.get()
        retries_val = retries_var.get()

        # Validação síncrona rápida antes de disparar thread
        try:
            parse_gui_options(out_val, cookies_val, sleep_val, retries_val)
            text_urls = parse_links_text(raw_text)
            if not text_urls:
                raise ValueError("Informe ao menos um link na caixa de texto.")
            collect_and_validate_urls(text_urls, None)
        except ValueError as exc:
            append_log(f"Erro: {exc}")
            messagebox.showerror("Entrada inválida", str(exc))
            return

        is_running = True
        set_controls_enabled(False)
        append_log("--- Iniciando download ---")

        def worker() -> None:
            try:
                summary = run_download(
                    text=raw_text,
                    file=None,
                    output=out_val,
                    cookies=cookies_val,
                    sleep=sleep_val,
                    retries=retries_val,
                    on_log=lambda msg: log_queue.put(("log", msg)),
                )
                log_queue.put(("done", summary))
            except ValueError as exc:
                log_queue.put(("error", str(exc)))
            except Exception as exc:
                log_queue.put(("error", f"Falha inesperada durante o download: {type(exc).__name__}"))

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        root.after(100, poll_queue)

    btn_download.configure(command=start_download)
    return root


def main() -> int:
    """Ponto de entrada da interface gráfica."""
    app = _create_app()
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
