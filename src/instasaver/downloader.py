"""Execução de downloads via gallery-dl e yt-dlp, idempotência e relatório."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Callable

from .urls import ParsedUrl

RunnerFn = Callable[..., subprocess.CompletedProcess[str]]
SleeperFn = Callable[[float], None]

_SENSITIVE_RE = re.compile(
    r"(?:"
    r"(?:cookie|set-cookie|authorization)\s*:\s*[^\r\n]+"
    r"|Bearer\s+\S+"
    r"|(?:cookie|sessionid|csrftoken|ds_user_id|authorization|access_token|refresh_token|id_token|token)\s*[:=]\s*\S+"
    r")",
    re.I,
)
_PARTIAL_SUFFIXES = (".part", ".ytdl", ".tmp")
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_-]+")
_GALLERY_DL_FILENAME_CFG = json.dumps(
    {
        "count > 1": "{post_shortcode|shortcode}_{num:>02}.{extension}",
        "": "{post_shortcode|shortcode}.{extension}",
    }
)


@dataclass(frozen=True)
class DownloadResult:
    """Resultado do processamento de uma URL."""

    url: str
    status: str  # "ok" | "pulado" | "falhou"
    reason: str = ""
    tool: str | None = None


def _resolve_executable(name: str) -> str:
    """Encontra o executável no mesmo ambiente Python ou no PATH."""
    sibling = Path(sys.executable).parent / (f"{name}.exe" if sys.platform == "win32" else name)
    if sibling.is_file():
        return str(sibling)
    found = shutil.which(name)
    return found if found else name


def _sanitize_identifier(identifier: str) -> str:
    """Mantém apenas [A-Za-z0-9_-] no identificador usado em nomes de arquivo."""
    return _SAFE_ID_RE.sub("", identifier)


def build_gallery_dl_cmd(url: str, output_dir: Path, cookies: Path | None) -> list[str]:
    """Monta a lista de argumentos para o gallery-dl sem uso de shell."""
    archive_path = output_dir / ".gallery-dl-archive.sqlite3"
    cmd = [
        _resolve_executable("gallery-dl"),
        "-D",
        str(output_dir),
        "-o",
        "directory=[]",
        "-o",
        f"filename={_GALLERY_DL_FILENAME_CFG}",
        "-o",
        "skip=true",
        "--windows-filenames",
        "--download-archive",
        str(archive_path),
    ]
    if cookies is not None:
        cmd.extend(["--cookies", str(cookies)])
    cmd.extend(["--", url])
    return cmd


def build_ytdlp_cmd(url: str, output_dir: Path, cookies: Path | None) -> list[str]:
    """Monta a lista de argumentos para o yt-dlp sem uso de shell."""
    archive_path = output_dir / ".ytdlp-archive.txt"
    template = str(output_dir / "%(playlist_id,id)s%(playlist_index&_{:02d}|)s.%(ext)s")
    cmd = [
        _resolve_executable("yt-dlp"),
        "--no-progress",
        "--no-overwrites",
        "--windows-filenames",
        "--download-archive",
        str(archive_path),
        "-o",
        template,
    ]
    if cookies is not None:
        cmd.extend(["--cookies", str(cookies)])
    cmd.extend(["--", url])
    return cmd


def _archive_key(parsed: ParsedUrl) -> str:
    return f"{parsed.kind}:{parsed.identifier}"


def is_already_downloaded(parsed: ParsedUrl, output_dir: Path, archive_file: Path) -> bool:
    """Verifica se um post/reel/tv já foi baixado (perfis nunca são pulados inteiros)."""
    if parsed.kind == "profile":
        return False

    key = _archive_key(parsed)
    if archive_file.is_file():
        recorded = {line.strip() for line in archive_file.read_text(encoding="utf-8").splitlines() if line.strip()}
        if key in recorded or parsed.url in recorded:
            return True

    safe_id = _sanitize_identifier(parsed.identifier)
    if not safe_id or not output_dir.is_dir():
        return False

    pattern = re.compile(rf"^{re.escape(safe_id)}(?:_\d+)?\..+$")
    matching = [
        p
        for p in output_dir.iterdir()
        if p.is_file() and not p.name.startswith(".") and pattern.match(p.name)
    ]
    if not matching:
        return False

    has_partial = any(p.name.lower().endswith(_PARTIAL_SUFFIXES) for p in matching)
    has_complete = any(
        not p.name.lower().endswith(_PARTIAL_SUFFIXES) and p.stat().st_size > 0
        for p in matching
    )
    return has_complete and not has_partial


def mark_downloaded(parsed: ParsedUrl, archive_file: Path) -> None:
    """Registra post/reel/tv concluído (perfis dependem do archive por post do gallery-dl)."""
    if parsed.kind == "profile":
        return
    archive_file.parent.mkdir(parents=True, exist_ok=True)
    key = _archive_key(parsed)
    existing = set()
    if archive_file.is_file():
        existing = {line.strip() for line in archive_file.read_text(encoding="utf-8").splitlines() if line.strip()}
    if key not in existing:
        with archive_file.open("a", encoding="utf-8") as fh:
            fh.write(f"{key}\n")


def _sanitize_reason(stderr: str, stdout: str, returncode: int) -> str:
    """Extrai motivo curto e seguro de erro sem vazar cookies ou tokens."""
    text = (stderr or stdout or "").strip()
    if not text:
        return f"código de saída {returncode}"
    last_line = text.splitlines()[-1].strip()
    sanitized = _SENSITIVE_RE.sub("[REDIGIDO]", last_line)
    return sanitized[:160]


def _run_with_retries(
    cmd: list[str],
    retries: int,
    runner: RunnerFn,
) -> subprocess.CompletedProcess[str]:
    attempts = max(1, retries + 1)
    last_proc: subprocess.CompletedProcess[str] | None = None
    for _ in range(attempts):
        last_proc = runner(cmd, capture_output=True, text=True, check=False)
        if last_proc.returncode == 0:
            return last_proc
    assert last_proc is not None
    return last_proc


def download_one(
    parsed: ParsedUrl,
    output_dir: Path,
    cookies: Path | None,
    retries: int = 2,
    runner: RunnerFn | None = None,
) -> DownloadResult:
    """Baixa uma URL usando gallery-dl com fallback para yt-dlp quando aplicável."""
    actual_runner = runner if runner is not None else subprocess.run
    output_dir.mkdir(parents=True, exist_ok=True)
    archive_file = output_dir / ".instasaver_archive.txt"

    if is_already_downloaded(parsed, output_dir, archive_file):
        return DownloadResult(url=parsed.url, status="pulado", reason="já baixado")

    gdl_cmd = build_gallery_dl_cmd(parsed.url, output_dir, cookies)
    proc = _run_with_retries(gdl_cmd, retries=retries, runner=actual_runner)
    if proc.returncode == 0:
        mark_downloaded(parsed, archive_file)
        return DownloadResult(url=parsed.url, status="ok", tool="gallery-dl")

    gdl_reason = _sanitize_reason(proc.stderr, proc.stdout, proc.returncode)

    if parsed.kind != "profile":
        yt_cmd = build_ytdlp_cmd(parsed.url, output_dir, cookies)
        yt_proc = _run_with_retries(yt_cmd, retries=retries, runner=actual_runner)
        if yt_proc.returncode == 0:
            mark_downloaded(parsed, archive_file)
            return DownloadResult(url=parsed.url, status="ok", tool="yt-dlp")
        yt_reason = _sanitize_reason(yt_proc.stderr, yt_proc.stdout, yt_proc.returncode)
        return DownloadResult(
            url=parsed.url,
            status="falhou",
            reason=f"gallery-dl: {gdl_reason} | yt-dlp: {yt_reason}",
        )

    return DownloadResult(url=parsed.url, status="falhou", reason=f"gallery-dl: {gdl_reason}")


def process_urls(
    items: list[ParsedUrl],
    output_dir: Path,
    cookies: Path | None,
    sleep_seconds: float = 3.0,
    retries: int = 2,
    runner: RunnerFn | None = None,
    sleeper: SleeperFn | None = None,
) -> list[DownloadResult]:
    """Processa todas as URLs sequencialmente com pausa entre downloads."""
    actual_sleeper = sleeper if sleeper is not None else time.sleep
    results: list[DownloadResult] = []
    did_attempt = False

    for item in items:
        if did_attempt and sleep_seconds > 0:
            actual_sleeper(sleep_seconds)
        result = download_one(
            item,
            output_dir=output_dir,
            cookies=cookies,
            retries=retries,
            runner=runner,
        )
        results.append(result)
        did_attempt = result.status != "pulado"

    return results


def format_report(results: list[DownloadResult]) -> str:
    """Formata o resumo final para exibição no terminal e gravação em arquivo."""
    ok_count = sum(1 for r in results if r.status == "ok")
    skipped_count = sum(1 for r in results if r.status == "pulado")
    failed_count = sum(1 for r in results if r.status == "falhou")

    lines = [
        "Resumo do download:",
        f"- OK: {ok_count}",
        f"- Pulados: {skipped_count}",
        f"- Falharam: {failed_count}",
        "",
        "Detalhes:",
    ]
    for r in results:
        extra = f" ({r.reason})" if r.reason else (f" ({r.tool})" if r.tool else "")
        lines.append(f"[{r.status.upper()}] {r.url}{extra}")

    return "\n".join(lines) + "\n"


def write_report(results: list[DownloadResult], output_dir: Path) -> Path:
    """Grava o relatório final em <output_dir>/relatorio.txt."""
    output_dir.mkdir(parents=True, exist_ok=True)
    report_path = output_dir / "relatorio.txt"
    report_path.write_text(format_report(results), encoding="utf-8")
    return report_path
