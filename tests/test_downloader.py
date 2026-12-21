from pathlib import Path
from unittest.mock import MagicMock
import subprocess

from instasaver.downloader import (
    DownloadResult,
    build_gallery_dl_cmd,
    build_ytdlp_cmd,
    download_one,
    process_urls,
    write_report,
)
from instasaver.urls import ParsedUrl


class TestCommandBuilders:
    def test_gallery_dl_command_uses_list_and_double_dash_before_url(self, tmp_path: Path):
        cookies = tmp_path / "cookies.txt"
        cmd = build_gallery_dl_cmd(
            "https://www.instagram.com/p/ABC123/",
            tmp_path / "downloads",
            cookies,
        )

        assert isinstance(cmd, list)
        assert Path(cmd[0]).stem == "gallery-dl"
        assert "--cookies" in cmd
        assert str(cookies) in cmd
        assert cmd[-2] == "--"
        assert cmd[-1] == "https://www.instagram.com/p/ABC123/"

    def test_ytdlp_command_uses_list_and_double_dash_before_url(self, tmp_path: Path):
        cmd = build_ytdlp_cmd(
            "https://www.instagram.com/reel/XYZ999/",
            tmp_path / "downloads",
            None,
        )

        assert isinstance(cmd, list)
        assert Path(cmd[0]).stem == "yt-dlp"
        assert "--cookies" not in cmd
        assert cmd[-2] == "--"
        assert cmd[-1] == "https://www.instagram.com/reel/XYZ999/"


class TestDownloadAndFallback:
    def test_fallback_to_ytdlp_when_gallery_dl_fails(self, tmp_path: Path):
        output_dir = tmp_path / "downloads"
        parsed = ParsedUrl(
            url="https://www.instagram.com/reel/XYZ999/",
            kind="reel",
            identifier="XYZ999",
        )

        calls = []

        def fake_runner(cmd, **kwargs):
            calls.append(cmd)
            if "gallery-dl" in cmd[0]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="erro gallery-dl")
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        result = download_one(parsed, output_dir, cookies=None, retries=1, runner=fake_runner)

        assert result.status == "ok"
        assert result.tool == "yt-dlp"
        # gallery-dl tried 1 + 1 retries = 2 times, then yt-dlp succeeded on 1st try
        assert len(calls) == 3

    def test_skips_already_downloaded_url_on_second_run(self, tmp_path: Path):
        output_dir = tmp_path / "downloads"
        parsed = ParsedUrl(
            url="https://www.instagram.com/p/ABC123/",
            kind="post",
            identifier="ABC123",
        )

        runner = MagicMock(
            return_value=subprocess.CompletedProcess(["gallery-dl"], 0, stdout="", stderr="")
        )

        first = download_one(parsed, output_dir, cookies=None, retries=0, runner=runner)
        second = download_one(parsed, output_dir, cookies=None, retries=0, runner=runner)

        assert first.status == "ok"
        assert second.status == "pulado"
        assert runner.call_count == 1

    def test_skips_when_shortcode_directory_already_has_files(self, tmp_path: Path):
        output_dir = tmp_path / "downloads"
        existing_dir = output_dir / "gov_user" / "ABC123"
        existing_dir.mkdir(parents=True)
        (existing_dir / "01_media.mp4").write_bytes(b"video")

        parsed = ParsedUrl(
            url="https://www.instagram.com/p/ABC123/",
            kind="post",
            identifier="ABC123",
        )
        runner = MagicMock()

        result = download_one(parsed, output_dir, cookies=None, retries=0, runner=runner)
        assert result.status == "pulado"
        runner.assert_not_called()

    def test_does_not_skip_partial_part_files(self, tmp_path: Path):
        output_dir = tmp_path / "downloads"
        target_dir = output_dir / "gov_user" / "PART123"
        target_dir.mkdir(parents=True)
        (target_dir / "01_video.mp4.part").write_bytes(b"partial-data")

        parsed = ParsedUrl(
            url="https://www.instagram.com/p/PART123/",
            kind="post",
            identifier="PART123",
        )
        runner = MagicMock(
            return_value=subprocess.CompletedProcess(["gallery-dl"], 0, stdout="", stderr="")
        )

        result = download_one(parsed, output_dir, cookies=None, retries=0, runner=runner)
        assert result.status == "ok"
        assert runner.call_count == 1

    def test_profile_rerun_does_not_skip_to_allow_new_posts(self, tmp_path: Path):
        output_dir = tmp_path / "downloads"
        parsed = ParsedUrl(
            url="https://www.instagram.com/joao.silva/",
            kind="profile",
            identifier="joao.silva",
        )
        runner = MagicMock(
            return_value=subprocess.CompletedProcess(["gallery-dl"], 0, stdout="", stderr="")
        )

        first = download_one(parsed, output_dir, cookies=None, retries=0, runner=runner)
        second = download_one(parsed, output_dir, cookies=None, retries=0, runner=runner)

        assert first.status == "ok"
        assert second.status == "ok"
        assert runner.call_count == 2


class TestProcessUrlsAndReport:
    def test_continues_after_failure_and_writes_report(self, tmp_path: Path):
        output_dir = tmp_path / "downloads"
        items = [
            ParsedUrl("https://www.instagram.com/p/FAIL1/", "post", "FAIL1"),
            ParsedUrl("https://www.instagram.com/p/OK2/", "post", "OK2"),
        ]

        def fake_runner(cmd, **kwargs):
            url = cmd[-1]
            if "FAIL1" in url:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="404 Not Found")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        slept = []
        results = process_urls(
            items,
            output_dir=output_dir,
            cookies=None,
            sleep_seconds=3.0,
            retries=0,
            runner=fake_runner,
            sleeper=slept.append,
        )

        assert [r.status for r in results] == ["falhou", "ok"]
        assert slept == [3.0]

        report_path = write_report(results, output_dir)
        assert report_path == output_dir / "relatorio.txt"
        content = report_path.read_text(encoding="utf-8")
        assert "FAIL1" in content
        assert "OK2" in content
        assert "falhou" in content.lower()
        assert "ok" in content.lower()

    def test_error_reason_redacts_sensitive_cookie_bearer_and_token(self, tmp_path: Path):
        output_dir = tmp_path / "downloads"
        samples = [
            (
                "SEC_COOKIE",
                "HttpError Cookie: sessionid=supersecret123; csrftoken=abc999",
                ["supersecret123", "abc999"],
            ),
            (
                "SEC_BEARER",
                "401 Unauthorized Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.secret.sig",
                ["eyJhbGciOiJIUzI1NiJ9.secret.sig"],
            ),
            (
                "SEC_TOKEN",
                "Auth failed token=tok_secret_456 access_token: tok_acc_789",
                ["tok_secret_456", "tok_acc_789"],
            ),
        ]

        results = []
        for idx, (shortcode, stderr_msg, secrets) in enumerate(samples):
            parsed = ParsedUrl(f"https://www.instagram.com/p/{shortcode}/", "post", shortcode)

            def fake_runner(cmd, **kwargs):
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=stderr_msg)

            result = download_one(parsed, output_dir, cookies=None, retries=0, runner=fake_runner)
            assert result.status == "falhou"
            for secret in secrets:
                assert secret not in result.reason
            assert "[REDIGIDO]" in result.reason
            results.append(result)

        report_path = write_report(results, output_dir)
        report_text = report_path.read_text(encoding="utf-8")
        for _, _, secrets in samples:
            for secret in secrets:
                assert secret not in report_text
        assert "[REDIGIDO]" in report_text
