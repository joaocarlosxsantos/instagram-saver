from pathlib import Path
import pytest

from instasaver.urls import (
    ParsedUrl,
    collect_and_validate_urls,
    load_links_from_file,
    validate_url,
)


class TestValidateUrl:
    @pytest.mark.parametrize(
        ("raw", "expected_kind", "expected_id"),
        [
            ("https://instagram.com/p/ABC123xyz/", "post", "ABC123xyz"),
            ("https://www.instagram.com/p/ABC123xyz", "post", "ABC123xyz"),
            ("https://www.instagram.com/reel/XYZ_987-a/?igsh=123", "reel", "XYZ_987-a"),
            ("https://instagram.com/reels/XYZ_987-a/", "reel", "XYZ_987-a"),
            ("https://www.instagram.com/tv/TV12345/", "tv", "TV12345"),
            ("https://instagram.com/prefeitura_sp/", "profile", "prefeitura_sp"),
            ("https://www.instagram.com/gov.oficial", "profile", "gov.oficial"),
            ("https://www.instagram.com/joao.silva/", "profile", "joao.silva"),
        ],
    )
    def test_accepts_valid_instagram_urls(self, raw: str, expected_kind: str, expected_id: str):
        parsed = validate_url(raw)
        assert isinstance(parsed, ParsedUrl)
        assert parsed.kind == expected_kind
        assert parsed.identifier == expected_id

    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "   ",
            "http://instagram.com/p/ABC123/",
            "https://facebook.com/p/ABC123/",
            "https://evil-instagram.com/p/ABC123/",
            "https://instagram.com.evil.com/p/ABC123/",
            "https://www.instagram.com/stories/usuario/123456/",
            "https://www.instagram.com/stories/usuario/",
            "https://www.instagram.com/explore/",
            "https://www.instagram.com/accounts/login/",
            "https://www.instagram.com/",
            "https://www.instagram.com/p/",
            "ftp://instagram.com/p/ABC123/",
            "not-a-url",
            "https://www.instagram.com/..",
            "https://www.instagram.com/.",
            "https://www.instagram.com/joao..silva/",
        ],
    )
    def test_rejects_invalid_or_disallowed_urls(self, raw: str):
        with pytest.raises(ValueError):
            validate_url(raw)


class TestLoadLinksFromFile:
    def test_ignores_empty_lines_comments_and_strips_whitespace(self, tmp_path: Path):
        links_file = tmp_path / "links.txt"
        links_file.write_text(
            "\n"
            "# comentário no início\n"
            "  # comentário com espaço\n"
            "  https://www.instagram.com/p/AAA111/  \n"
            "\n"
            "https://www.instagram.com/reel/BBB222/\n"
            "https://www.instagram.com/p/AAA111/\n",
            encoding="utf-8",
        )

        links = load_links_from_file(links_file)
        assert links == [
            "https://www.instagram.com/p/AAA111/",
            "https://www.instagram.com/reel/BBB222/",
            "https://www.instagram.com/p/AAA111/",
        ]


class TestCollectAndValidateUrls:
    def test_combines_cli_and_file_deduplicating_preserving_order(self, tmp_path: Path):
        links_file = tmp_path / "links.txt"
        links_file.write_text(
            "https://www.instagram.com/reel/BBB222/\n"
            "https://www.instagram.com/p/CCC333/\n",
            encoding="utf-8",
        )

        result = collect_and_validate_urls(
            [
                "https://www.instagram.com/p/AAA111/",
                "https://www.instagram.com/reel/BBB222/",
            ],
            links_file,
        )

        assert [item.identifier for item in result] == ["AAA111", "BBB222", "CCC333"]

    def test_rejects_file_with_invalid_url(self, tmp_path: Path):
        links_file = tmp_path / "links.txt"
        links_file.write_text(
            "https://www.instagram.com/p/AAA111/\n"
            "https://www.instagram.com/stories/user/123/\n",
            encoding="utf-8",
        )

        with pytest.raises(ValueError, match="stories"):
            collect_and_validate_urls([], links_file)
