"""Interface de linha de comando do instagram-saver."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

from .downloader import format_report, process_urls, write_report
from .urls import collect_and_validate_urls


def build_parser() -> argparse.ArgumentParser:
    """Constrói o parser de argumentos da CLI."""
    parser = argparse.ArgumentParser(
        prog="instasaver",
        description="Baixa posts, reels, vídeos, carrosséis e perfis do Instagram.",
    )
    parser.add_argument(
        "urls",
        nargs="*",
        help="Uma ou mais URLs do Instagram (post, reel, tv ou perfil).",
    )
    parser.add_argument(
        "-f",
        "--file",
        type=Path,
        default=None,
        help="Arquivo texto com um link por linha (ignora vazias e # comentários).",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path("downloads"),
        help="Diretório de saída (padrão: downloads).",
    )
    parser.add_argument(
        "--cookies",
        type=Path,
        default=None,
        help="Arquivo de cookies no formato Netscape (opcional).",
    )
    parser.add_argument(
        "--sleep",
        type=float,
        default=3.0,
        help="Pausa em segundos entre downloads (padrão: 3.0).",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=2,
        help="Número máximo de tentativas extras por link (padrão: 2).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Ponto de entrada principal da CLI."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.sleep < 0:
        print("Erro: --sleep não pode ser negativo.", file=sys.stderr)
        return 2
    if args.retries < 0:
        print("Erro: --retries não pode ser negativo.", file=sys.stderr)
        return 2

    if args.file is not None and not args.file.is_file():
        print(f"Erro: arquivo de links não encontrado: {args.file}", file=sys.stderr)
        return 2

    if args.cookies is not None and not args.cookies.is_file():
        print("Erro: arquivo de cookies não encontrado.", file=sys.stderr)
        return 2

    if not args.urls and args.file is None:
        parser.print_help(sys.stderr)
        return 2

    try:
        items = collect_and_validate_urls(args.urls, args.file)
    except ValueError as exc:
        print(f"Erro: {exc}", file=sys.stderr)
        return 2

    if not items:
        print("Erro: nenhuma URL válida encontrada na entrada.", file=sys.stderr)
        return 2

    if args.cookies is None:
        print(
            "Aviso: --cookies não informado; posts restritos ou privados podem falhar.",
            file=sys.stderr,
        )

    results = process_urls(
        items,
        output_dir=args.output,
        cookies=args.cookies,
        sleep_seconds=args.sleep,
        retries=args.retries,
    )
    report_text = format_report(results)
    print(report_text, end="")
    report_path = write_report(results, args.output)
    print(f"Relatório salvo em: {report_path}")

    has_failures = any(r.status == "falhou" for r in results)
    return 1 if has_failures else 0
