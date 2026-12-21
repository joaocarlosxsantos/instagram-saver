from pathlib import Path
from unittest.mock import MagicMock

import pytest

from instasaver.gui import parse_gui_options, parse_links_text, run_download


class TestGuiHelpers:
    def test_parse_links_text_ignores_blank_and_comments(self):
        raw = "\n  # comentário\nhttps://www.instagram.com/p/ABC123/\n\n  https://www.instagram.com/reel/XYZ789/  \n# outro\n"
        assert parse_links_text(raw) == [
            "https://www.instagram.com/p/ABC123/",
            "https://www.instagram.com/reel/XYZ789/",
        ]

    @pytest.mark.parametrize("bad_sleep", ["-1", "-0.5", "abc", "nan", "inf", True])
    def test_parse_gui_options_rejects_invalid_sleep(self, tmp_path: Path, bad_sleep):
        with pytest.raises(ValueError):
            parse_gui_options(tmp_path, None, bad_sleep, 2)

    @pytest.mark.parametrize("bad_retries", ["-1", "1.5", "abc", "", True, 1.5])
    def test_parse_gui_options_rejects_invalid_retries(self, tmp_path: Path, bad_retries):
        with pytest.raises(ValueError):
            parse_gui_options(tmp_path, None, 3.0, bad_retries)

    def test_parse_gui_options_rejects_missing_cookies_file(self, tmp_path: Path):
        missing = tmp_path / "nao_existe.txt"
        with pytest.raises(ValueError, match="cookies"):
            parse_gui_options(tmp_path, missing, 0.0, 0)


class TestRunDownload:
    def test_run_download_from_text_logs_progress_and_writes_report(self, tmp_path: Path):
        out_dir = tmp_path / "downloads"
        logs: list[str] = []
        sleeps: list[float] = []

        runner = MagicMock()
        runner.return_value.returncode = 0
        runner.return_value.stdout = ""
        runner.return_value.stderr = ""

        summary = run_download(
            text="https://www.instagram.com/p/ABC123/\nhttps://www.instagram.com/reel/XYZ789/\n",
            file=None,
            output=out_dir,
            cookies=None,
            sleep="1.5",
            retries="1",
            on_log=logs.append,
            runner=runner,
            sleeper=sleeps.append,
        )

        assert not summary.has_failures
        assert len(summary.results) == 2
        assert all(r.status == "ok" for r in summary.results)
        assert summary.report_path == out_dir / "relatorio.txt"
        assert summary.report_path.is_file()
        assert sleeps == [1.5]
        assert any("cookies não informado" in line.lower() for line in logs)
        assert any("[1/2]" in line for line in logs)
        assert any("[2/2]" in line for line in logs)
        assert any("relatório salvo em" in line.lower() for line in logs)

    def test_run_download_from_file_with_cookies(self, tmp_path: Path):
        links_file = tmp_path / "links.txt"
        links_file.write_text(
            "# lista\nhttps://www.instagram.com/p/POST1/\n\n",
            encoding="utf-8",
        )
        cookies_file = tmp_path / "cookies.txt"
        cookies_file.write_text("sessionid=SEGREDO_NAO_LOGAR\n", encoding="utf-8")

        logs: list[str] = []
        runner = MagicMock()
        runner.return_value.returncode = 0
        runner.return_value.stdout = ""
        runner.return_value.stderr = ""

        summary = run_download(
            text="",
            file=links_file,
            output=tmp_path / "out",
            cookies=cookies_file,
            sleep=0.0,
            retries=0,
            on_log=logs.append,
            runner=runner,
            sleeper=lambda _s: None,
        )

        assert not summary.has_failures
        assert len(summary.results) == 1
        assert "SEGREDO_NAO_LOGAR" not in "\n".join(logs)
        assert "SEGREDO_NAO_LOGAR" not in summary.report_text

    def test_run_download_rejects_invalid_url_without_calling_runner(self, tmp_path: Path):
        runner = MagicMock()
        with pytest.raises(ValueError, match="domínio não permitido"):
            run_download(
                text="https://evil.com/p/123/",
                file=None,
                output=tmp_path,
                cookies=None,
                sleep=0.0,
                retries=0,
                on_log=None,
                runner=runner,
            )
        runner.assert_not_called()

    def test_run_download_rejects_empty_input(self, tmp_path: Path):
        with pytest.raises(ValueError, match="ao menos um link"):
            run_download(
                text="\n# só comentário\n",
                file=None,
                output=tmp_path,
                cookies=None,
                sleep=0.0,
                retries=0,
            )

    def test_run_download_sanitizes_cookie_leak_in_failure_logs(self, tmp_path: Path):
        logs: list[str] = []
        runner = MagicMock()
        runner.return_value.returncode = 1
        runner.return_value.stdout = ""
        runner.return_value.stderr = "ERROR: sessionid=SUPER_SECRET_123 failed"

        summary = run_download(
            text="https://www.instagram.com/p/FAIL1/",
            file=None,
            output=tmp_path / "out",
            cookies=None,
            sleep=0.0,
            retries=0,
            on_log=logs.append,
            runner=runner,
            sleeper=lambda _s: None,
        )

        assert summary.has_failures
        joined = "\n".join(logs) + "\n" + summary.report_text
        assert "SUPER_SECRET_123" not in joined
        assert "[REDIGIDO]" in joined
