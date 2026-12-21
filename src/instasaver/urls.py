"""Validação e leitura de URLs do Instagram."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from urllib.parse import urlparse

_ALLOWED_HOSTS = frozenset({"instagram.com", "www.instagram.com"})
_SHORTCODE_RE = re.compile(r"^[A-Za-z0-9_-]{2,64}$")
_USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")
_RESERVED_PATHS = frozenset(
    {
        "stories",
        "explore",
        "accounts",
        "direct",
        "developer",
        "about",
        "legal",
        "privacy",
        "terms",
        "api",
        "static",
        "p",
        "reel",
        "reels",
        "tv",
        "nametag",
        "challenge",
    }
)


@dataclass(frozen=True)
class ParsedUrl:
    """Representa uma URL do Instagram validada."""

    url: str
    kind: str  # "post" | "reel" | "tv" | "profile"
    identifier: str  # shortcode ou username


def validate_url(raw_url: str) -> ParsedUrl:
    """Valida e classifica uma URL do Instagram.

    Aceita apenas HTTPS em instagram.com ou www.instagram.com para
    posts (/p/), reels (/reel/, /reels/), IGTV (/tv/) e perfis (/<usuario>/).
    Rejeita stories e quaisquer outros domínios ou esquemas.
    """
    cleaned = raw_url.strip()
    if not cleaned:
        raise ValueError("URL inválida: valor vazio.")

    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https":
        raise ValueError(f"URL inválida (apenas HTTPS é permitido): {cleaned}")

    if parsed.username or parsed.password or parsed.port is not None:
        raise ValueError(f"URL inválida (formato de host não permitido): {cleaned}")

    host = parsed.hostname.lower() if parsed.hostname else ""
    if host not in _ALLOWED_HOSTS:
        raise ValueError(f"URL inválida (domínio não permitido): {cleaned}")

    segments = [seg for seg in parsed.path.split("/") if seg]
    if not segments:
        raise ValueError(f"URL inválida (caminho ausente): {cleaned}")

    head = segments[0].lower()
    if head in {"p", "reel", "reels", "tv"}:
        if len(segments) < 2:
            raise ValueError(f"URL inválida (shortcode ausente): {cleaned}")
        shortcode = segments[1]
        if head == "reels" and shortcode.lower() == "audio":
            raise ValueError(f"URL inválida (tipo não suportado): {cleaned}")
        if not _SHORTCODE_RE.match(shortcode):
            raise ValueError(f"URL inválida (shortcode inválido): {cleaned}")
        kind = "post" if head == "p" else ("reel" if head in {"reel", "reels"} else head)
        return ParsedUrl(url=cleaned, kind=kind, identifier=shortcode)

    if (
        len(segments) == 1
        and head not in _RESERVED_PATHS
        and ".." not in segments[0]
        and segments[0] != "."
        and _USERNAME_RE.match(segments[0])
    ):
        return ParsedUrl(url=cleaned, kind="profile", identifier=segments[0])

    raise ValueError(f"URL rejeitada (tipo de link não suportado): {cleaned}")


def load_links_from_file(path: Path) -> list[str]:
    """Lê links de um arquivo texto, ignorando linhas vazias e comentários (#)."""
    content = path.read_text(encoding="utf-8")
    links: list[str] = []
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        links.append(stripped)
    return links


def collect_and_validate_urls(
    cli_urls: list[str],
    file_path: Path | None,
) -> list[ParsedUrl]:
    """Combina URLs da linha de comando e do arquivo, remove duplicados e valida todas."""
    raw_urls: list[str] = list(cli_urls)
    if file_path is not None:
        raw_urls.extend(load_links_from_file(file_path))

    seen: set[str] = set()
    unique_urls: list[str] = []
    for raw in raw_urls:
        normalized = raw.strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        unique_urls.append(normalized)

    return [validate_url(url) for url in unique_urls]
