from pathlib import Path
from unittest.mock import patch

from instasaver.cli import main


class TestCli:
    def test_help_shows_all_options(self, capsys):
        try:
            main(["--help"])
        except SystemExit as exc:
            assert exc.code == 0

        captured = capsys.readouterr()
        for option in ("-f", "--file", "-o", "--output", "--cookies", "--sleep", "--retries"):
            assert option in captured.out

    def test_invalid_url_in_file_rejects_without_running_subprocess(self, tmp_path: Path, capsys):
        links_file = tmp_path / "links.txt"
        links_file.write_text("https://evil.com/p/123/\n", encoding="utf-8")

        with patch("instasaver.downloader.subprocess.run") as mock_run:
            exit_code = main(["-f", str(links_file)])

        assert exit_code != 0
        mock_run.assert_not_called()
        captured = capsys.readouterr()
        assert "inválida" in captured.err.lower() or "rejeitada" in captured.err.lower()

    def test_warns_when_cookies_not_provided(self, tmp_path: Path, capsys):
        with patch("instasaver.downloader.subprocess.run") as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = ""
            mock_run.return_value.stderr = ""
            exit_code = main(
                ["https://www.instagram.com/p/ABC123/", "-o", str(tmp_path / "out"), "--sleep", "0"]
            )

        assert exit_code == 0
        captured = capsys.readouterr()
        assert "restrito" in captured.err.lower() or "cookies" in captured.err.lower()
