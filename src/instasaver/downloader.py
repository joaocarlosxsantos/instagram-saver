"""Execução de downloads via gallery-dl e yt-dlp, idempotência e relatório."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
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
_INTERMEDIATE_FILE_RE = re.compile(
    r"\.(?:f\d+\.[^.]+|temp\.[^.]+|part|ytdl|tmp)$",
    re.I,
)
_NO_FFMPEG_REASON = "ffmpeg não encontrado; instale para juntar áudio e vídeo"
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_-]+")
_CONTROL_DIR_NAME = "_controle"
_LEGACY_ARCHIVE_NAMES = (
    ".gallery-dl-archive.sqlite3",
    ".ytdlp-archive.txt",
    ".instasaver_archive.txt",
)
_GALLERY_DL_DIRECTORY_CFG = json.dumps(
    {
        "count > 1": ["{post_shortcode|shortcode}"],
        "": [],
    }
)
_GALLERY_DL_FILENAME_CFG = json.dumps(
    {
        "count > 1": "{post_shortcode|shortcode}_{num:>02}.{extension}",
        "": "{post_shortcode|shortcode}.{extension}",
    }
)


def _control_dir(output_dir: Path) -> Path:
    """Retorna o diretório de arquivos de controle dentro da pasta de saída."""
    return output_dir / _CONTROL_DIR_NAME


def _migrate_legacy_archives(output_dir: Path, control_dir: Path) -> None:
    """Move archives antigos da raiz de output_dir para _controle/ sem rebaixar itens."""
    if not output_dir.is_dir():
        return

    for filename in _LEGACY_ARCHIVE_NAMES:
        legacy = output_dir / filename
        if not legacy.is_file():
            continue
        control_dir.mkdir(parents=True, exist_ok=True)
        target = control_dir / filename
        if not target.exists():
            shutil.move(str(legacy), str(target))
        elif filename.endswith(".txt"):
            existing_lines = [
                line.strip()
                for line in target.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            legacy_lines = [
                line.strip()
                for line in legacy.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            merged = list(dict.fromkeys([*existing_lines, *legacy_lines]))
            target.write_text(("\n".join(merged) + "\n") if merged else "", encoding="utf-8")
            legacy.unlink()

FfmpegResolverFn = Callable[[], str | None]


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


def resolve_ffmpeg(
    which_fn: Callable[[str], str | None] = shutil.which,
    localappdata: str | None = None,
) -> str | None:
    """Localiza o binário do ffmpeg no PATH ou no link padrão do WinGet."""
    found = which_fn("ffmpeg")
    if found:
        return found

    base_dir = localappdata if localappdata is not None else os.environ.get("LOCALAPPDATA")
    if base_dir:
        winget_link = Path(base_dir) / "Microsoft" / "WinGet" / "Links" / "ffmpeg.exe"
        if winget_link.is_file():
            return str(winget_link)

    return None


def _sanitize_identifier(identifier: str) -> str:
    """Mantém apenas [A-Za-z0-9_-] no identificador usado em nomes de arquivo."""
    return _SAFE_ID_RE.sub("", identifier)


def build_gallery_dl_cmd(
    url: str,
    output_dir: Path,
    cookies: Path | None,
    ffmpeg_path: str | None = None,
) -> list[str]:
    """Monta a lista de argumentos para o gallery-dl sem uso de shell."""
    archive_path = _control_dir(output_dir) / ".gallery-dl-archive.sqlite3"
    cmd = [
        _resolve_executable("gallery-dl"),
        "-D",
        str(output_dir),
        "-o",
        f"directory={_GALLERY_DL_DIRECTORY_CFG}",
        "-o",
        f"filename={_GALLERY_DL_FILENAME_CFG}",
        "-o",
        "skip=true",
        "--windows-filenames",
        "--download-archive",
        str(archive_path),
    ]
    if ffmpeg_path:
        ytdl_raw_opts = json.dumps(
            {
                "ffmpeg_location": ffmpeg_path,
                "merge_output_format": "mp4",
                "keepvideo": False,
            }
        )
        cmd.extend(
            [
                "-o",
                "extractor.instagram.videos=true",
                "-o",
                "downloader.ytdl.format=bv*+ba/b",
                "-o",
                f"downloader.ytdl.raw-options={ytdl_raw_opts}",
            ]
        )
    else:
        cmd.extend(["-o", "extractor.instagram.videos=merged"])
    if cookies is not None:
        cmd.extend(["--cookies", str(cookies)])
    cmd.extend(["--", url])
    return cmd


def build_ytdlp_cmd(
    url: str,
    output_dir: Path,
    cookies: Path | None,
    ffmpeg_path: str | None = None,
) -> list[str]:
    """Monta a lista de argumentos para o yt-dlp sem uso de shell."""
    archive_path = _control_dir(output_dir) / ".ytdlp-archive.txt"
    template = str(
        output_dir
        / "%(playlist_id&{}|)s"
        / "%(playlist_id,id)s%(playlist_index&_{:02d}|)s.%(ext)s"
    )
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
    if ffmpeg_path:
        cmd.extend(
            [
                "-f",
                "bv*+ba/b",
                "--merge-output-format",
                "mp4",
                "--no-keep-video",
                "--ffmpeg-location",
                ffmpeg_path,
            ]
        )
    else:
        cmd.extend(["-f", "b[acodec!=none]/b"])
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

    if archive_file.parent == _control_dir(output_dir):
        _migrate_legacy_archives(output_dir, archive_file.parent)

    key = _archive_key(parsed)
    for candidate_archive in (archive_file, output_dir / ".instasaver_archive.txt"):
        if candidate_archive.is_file():
            recorded = {
                line.strip()
                for line in candidate_archive.read_text(encoding="utf-8").splitlines()
                if line.strip()
            }
            if key in recorded or parsed.url in recorded:
                return True

    safe_id = _sanitize_identifier(parsed.identifier)
    if not safe_id or safe_id == _CONTROL_DIR_NAME or not output_dir.is_dir():
        return False

    pattern = re.compile(rf"^{re.escape(safe_id)}(?:_\d+)?\..+$")
    search_dirs = [output_dir]
    shortcode_dir = output_dir / safe_id
    if shortcode_dir.is_dir():
        search_dirs.append(shortcode_dir)

    matching: list[Path] = []
    for directory in search_dirs:
        for p in directory.iterdir():
            if p.is_file() and not p.name.startswith(".") and pattern.match(p.name):
                matching.append(p)
    if not matching:
        return False

    has_partial = any(_INTERMEDIATE_FILE_RE.search(p.name) for p in matching)
    has_complete = any(
        not _INTERMEDIATE_FILE_RE.search(p.name) and p.stat().st_size > 0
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
    ffmpeg_resolver: FfmpegResolverFn | None = None,
) -> DownloadResult:
    """Baixa uma URL usando gallery-dl com fallback para yt-dlp quando aplicável."""
    actual_runner = runner if runner is not None else subprocess.run
    actual_ffmpeg_resolver = ffmpeg_resolver if ffmpeg_resolver is not None else resolve_ffmpeg
    output_dir.mkdir(parents=True, exist_ok=True)
    control_dir = _control_dir(output_dir)
    control_dir.mkdir(parents=True, exist_ok=True)
    _migrate_legacy_archives(output_dir, control_dir)
    archive_file = control_dir / ".instasaver_archive.txt"

    if is_already_downloaded(parsed, output_dir, archive_file):
        return DownloadResult(url=parsed.url, status="pulado", reason="já baixado")

    ffmpeg_path = actual_ffmpeg_resolver()

    gdl_cmd = build_gallery_dl_cmd(parsed.url, output_dir, cookies, ffmpeg_path=ffmpeg_path)
    proc = _run_with_retries(gdl_cmd, retries=retries, runner=actual_runner)
    if proc.returncode == 0:
        mark_downloaded(parsed, archive_file)
        reason = f"gallery-dl; {_NO_FFMPEG_REASON}" if ffmpeg_path is None else ""
        return DownloadResult(url=parsed.url, status="ok", reason=reason, tool="gallery-dl")

    gdl_reason = _sanitize_reason(proc.stderr, proc.stdout, proc.returncode)

    if parsed.kind != "profile":
        yt_cmd = build_ytdlp_cmd(parsed.url, output_dir, cookies, ffmpeg_path=ffmpeg_path)
        yt_proc = _run_with_retries(yt_cmd, retries=retries, runner=actual_runner)
        if yt_proc.returncode == 0:
            mark_downloaded(parsed, archive_file)
            reason = f"yt-dlp; {_NO_FFMPEG_REASON}" if ffmpeg_path is None else ""
            return DownloadResult(url=parsed.url, status="ok", reason=reason, tool="yt-dlp")
        yt_reason = _sanitize_reason(yt_proc.stderr, yt_proc.stdout, yt_proc.returncode)
        failure_reason = f"gallery-dl: {gdl_reason} | yt-dlp: {yt_reason}"
        if ffmpeg_path is None:
            failure_reason = f"{failure_reason} | {_NO_FFMPEG_REASON}"
        return DownloadResult(
            url=parsed.url,
            status="falhou",
            reason=failure_reason,
        )

    failure_reason = f"gallery-dl: {gdl_reason}"
    if ffmpeg_path is None:
        failure_reason = f"{failure_reason} | {_NO_FFMPEG_REASON}"
    return DownloadResult(url=parsed.url, status="falhou", reason=failure_reason)


def process_urls(
    items: list[ParsedUrl],
    output_dir: Path,
    cookies: Path | None,
    sleep_seconds: float = 3.0,
    retries: int = 2,
    runner: RunnerFn | None = None,
    sleeper: SleeperFn | None = None,
    ffmpeg_resolver: FfmpegResolverFn | None = None,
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
            ffmpeg_resolver=ffmpeg_resolver,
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
    """Grava o relatório final em <output_dir>/_controle/relatorio.txt."""
    control_dir = _control_dir(output_dir)
    control_dir.mkdir(parents=True, exist_ok=True)
    report_path = control_dir / "relatorio.txt"
    report_path.write_text(format_report(results), encoding="utf-8")
    return report_path
