import json
from pathlib import Path
from unittest.mock import MagicMock
import subprocess

from instasaver.downloader import (
    DownloadResult,
    build_gallery_dl_cmd,
    build_ytdlp_cmd,
    download_one,
    is_already_downloaded,
    process_urls,
    resolve_ffmpeg,
    write_report,
)
from instasaver.urls import ParsedUrl


class TestFfmpegResolution:
    def test_resolve_ffmpeg_prefers_which(self, tmp_path: Path):
        winget_dir = tmp_path / "Microsoft" / "WinGet" / "Links"
        winget_dir.mkdir(parents=True)
        (winget_dir / "ffmpeg.exe").write_bytes(b"exe")

        found = resolve_ffmpeg(
            which_fn=lambda name: r"C:\custom\ffmpeg.exe" if name == "ffmpeg" else None,
            localappdata=str(tmp_path),
        )
        assert found == r"C:\custom\ffmpeg.exe"

    def test_resolve_ffmpeg_falls_back_to_winget_links(self, tmp_path: Path):
        winget_dir = tmp_path / "Microsoft" / "WinGet" / "Links"
        winget_dir.mkdir(parents=True)
        winget_ffmpeg = winget_dir / "ffmpeg.exe"
        winget_ffmpeg.write_bytes(b"exe")

        found = resolve_ffmpeg(which_fn=lambda _name: None, localappdata=str(tmp_path))
        assert found == str(winget_ffmpeg)

    def test_resolve_ffmpeg_returns_none_when_missing(self, tmp_path: Path):
        found = resolve_ffmpeg(which_fn=lambda _name: None, localappdata=str(tmp_path))
        assert found is None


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
        assert "--no-overwrites" in cmd
        assert "--windows-filenames" in cmd
        assert "--cookies" not in cmd
        assert cmd[-2] == "--"
        assert cmd[-1] == "https://www.instagram.com/reel/XYZ999/"

    def test_gallery_dl_command_parses_without_directory_format_error_and_formats_flat_names(
        self, tmp_path: Path
    ):
        from gallery_dl import config, extractor, option, path as gdl_path

        output_dir = tmp_path / "downloads"
        url = "https://www.instagram.com/p/Dg05EApnySs/"
        cmd = build_gallery_dl_cmd(url, output_dir, None)

        assert "-D" in cmd
        assert str(output_dir) in cmd
        assert str(output_dir / "_controle" / ".gallery-dl-archive.sqlite3") in cmd
        dir_arg = next(arg for arg in cmd if arg.startswith("directory="))
        dir_cfg = json.loads(dir_arg.split("=", 1)[1])
        assert dir_cfg == {"count > 1": ["{post_shortcode|shortcode}"], "": []}
        assert "skip=true" in cmd
        assert "--windows-filenames" in cmd

        parser = option.build_parser()
        args = parser.parse_args(cmd[1:])
        config.clear()
        try:
            for opt in args.options:
                config.set(*opt)
            extr = extractor.find(url)
            assert extr is not None
            pf = gdl_path.PathFormat(extr)

            single = {
                "post_shortcode": "Dg05EApnySs",
                "shortcode": "Dg05EApnySs",
                "num": 1,
                "count": 1,
                "extension": "mp4",
            }
            carousel_1 = {
                "post_shortcode": "Dg05EApnySs",
                "shortcode": "Item1",
                "num": 1,
                "count": 2,
                "extension": "jpg",
            }
            carousel_2 = {
                "post_shortcode": "Dg05EApnySs",
                "shortcode": "Item2",
                "num": 2,
                "count": 2,
                "extension": "mp4",
            }

            assert pf.build_directory(single) == []
            assert pf.build_directory(carousel_1) == ["Dg05EApnySs"]
            assert pf.build_directory(carousel_2) == ["Dg05EApnySs"]
            assert pf.build_filename(single) == "Dg05EApnySs.mp4"
            assert pf.build_filename(carousel_1) == "Dg05EApnySs_01.jpg"
            assert pf.build_filename(carousel_2) == "Dg05EApnySs_02.mp4"
        finally:
            config.clear()

    def test_ytdlp_template_formats_single_and_carousel_folder(self, tmp_path: Path):
        import yt_dlp

        output_dir = tmp_path / "downloads"
        cmd = build_ytdlp_cmd("https://www.instagram.com/p/Dg05EApnySs/", output_dir, None)
        assert str(output_dir / "_controle" / ".ytdlp-archive.txt") in cmd
        outtmpl = cmd[cmd.index("-o") + 1]

        ydl = yt_dlp.YoutubeDL({"quiet": True, "outtmpl": outtmpl})
        single_path = Path(ydl.prepare_filename({"id": "Dg05EApnySs", "ext": "mp4"}))
        item1_path = Path(
            ydl.prepare_filename(
                {
                    "id": "Item1",
                    "playlist_id": "Dg05EApnySs",
                    "playlist_index": 1,
                    "playlist_count": 2,
                    "ext": "mp4",
                }
            )
        )
        item2_path = Path(
            ydl.prepare_filename(
                {
                    "id": "Item2",
                    "playlist_id": "Dg05EApnySs",
                    "playlist_index": 2,
                    "playlist_count": 2,
                    "ext": "mp4",
                }
            )
        )

        assert single_path == output_dir / "Dg05EApnySs.mp4"
        assert item1_path == output_dir / "Dg05EApnySs" / "Dg05EApnySs_01.mp4"
        assert item2_path == output_dir / "Dg05EApnySs" / "Dg05EApnySs_02.mp4"

    def test_gallery_dl_with_ffmpeg_configures_dash_merge_options(self, tmp_path: Path):
        from gallery_dl import config, option

        ffmpeg_exe = r"C:\WinGet\Links\ffmpeg.exe"
        cmd = build_gallery_dl_cmd(
            "https://www.instagram.com/reel/XYZ999/",
            tmp_path / "downloads",
            None,
            ffmpeg_path=ffmpeg_exe,
        )

        assert "extractor.instagram.videos=true" in cmd
        assert "downloader.ytdl.format=bv*+ba/b" in cmd
        raw_arg = next(arg for arg in cmd if arg.startswith("downloader.ytdl.raw-options="))
        raw_opts = json.loads(raw_arg.split("=", 1)[1])
        assert raw_opts == {
            "ffmpeg_location": ffmpeg_exe,
            "merge_output_format": "mp4",
            "keepvideo": False,
        }

        parser = option.build_parser()
        args = parser.parse_args(cmd[1:])
        config.clear()
        try:
            for opt in args.options:
                config.set(*opt)
            assert config.get(("extractor", "instagram"), "videos") is True
            assert config.get(("downloader", "ytdl"), "format") == "bv*+ba/b"
            assert config.get(("downloader", "ytdl"), "raw-options") == raw_opts
        finally:
            config.clear()

    def test_gallery_dl_without_ffmpeg_uses_merged_videos(self, tmp_path: Path):
        cmd = build_gallery_dl_cmd(
            "https://www.instagram.com/reel/XYZ999/",
            tmp_path / "downloads",
            None,
            ffmpeg_path=None,
        )
        assert "extractor.instagram.videos=merged" in cmd
        assert not any(arg.startswith("downloader.ytdl.raw-options=") for arg in cmd)

    def test_ytdlp_with_ffmpeg_configures_mp4_merge_and_no_keep_video(self, tmp_path: Path):
        import yt_dlp

        ffmpeg_exe = r"C:\WinGet\Links\ffmpeg.exe"
        cmd = build_ytdlp_cmd(
            "https://www.instagram.com/reel/XYZ999/",
            tmp_path / "downloads",
            None,
            ffmpeg_path=ffmpeg_exe,
        )

        assert cmd[cmd.index("-f") + 1] == "bv*+ba/b"
        assert cmd[cmd.index("--merge-output-format") + 1] == "mp4"
        assert "--no-keep-video" in cmd
        assert cmd[cmd.index("--ffmpeg-location") + 1] == ffmpeg_exe

        _, opts, _ = yt_dlp.parseOpts(cmd[1:])
        assert opts.format == "bv*+ba/b"
        assert opts.merge_output_format == "mp4"
        assert opts.keepvideo is False
        assert opts.ffmpeg_location == ffmpeg_exe

    def test_ytdlp_without_ffmpeg_uses_combined_audio_video_format(self, tmp_path: Path):
        cmd = build_ytdlp_cmd(
            "https://www.instagram.com/reel/XYZ999/",
            tmp_path / "downloads",
            None,
            ffmpeg_path=None,
        )

        assert cmd[cmd.index("-f") + 1] == "b[acodec!=none]/b"
        assert "--ffmpeg-location" not in cmd
        assert "--merge-output-format" not in cmd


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

    def test_download_one_passes_resolved_ffmpeg_to_gallery_dl_and_ytdlp(self, tmp_path: Path):
        output_dir = tmp_path / "downloads"
        parsed = ParsedUrl(
            url="https://www.instagram.com/reel/FFM123/",
            kind="reel",
            identifier="FFM123",
        )
        ffmpeg_exe = r"C:\WinGet\Links\ffmpeg.exe"
        calls: list[list[str]] = []

        def fake_runner(cmd, **kwargs):
            calls.append(cmd)
            if "gallery-dl" in cmd[0]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="fallback")
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        result = download_one(
            parsed,
            output_dir,
            cookies=None,
            retries=0,
            runner=fake_runner,
            ffmpeg_resolver=lambda: ffmpeg_exe,
        )

        assert result.status == "ok"
        assert result.tool == "yt-dlp"
        assert result.reason == ""
        assert len(calls) == 2
        assert any(
            arg.startswith("downloader.ytdl.raw-options=")
            and json.loads(arg.split("=", 1)[1]).get("ffmpeg_location") == ffmpeg_exe
            for arg in calls[0]
        )
        assert calls[1][calls[1].index("--ffmpeg-location") + 1] == ffmpeg_exe
        assert calls[1][calls[1].index("--merge-output-format") + 1] == "mp4"

    def test_download_one_without_ffmpeg_reports_message_and_uses_merged_fallback(
        self, tmp_path: Path
    ):
        output_dir = tmp_path / "downloads"
        parsed = ParsedUrl(
            url="https://www.instagram.com/reel/NOFF123/",
            kind="reel",
            identifier="NOFF123",
        )
        calls: list[list[str]] = []

        def fake_runner(cmd, **kwargs):
            calls.append(cmd)
            if "gallery-dl" in cmd[0]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="fallback")
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        result = download_one(
            parsed,
            output_dir,
            cookies=None,
            retries=0,
            runner=fake_runner,
            ffmpeg_resolver=lambda: None,
        )

        assert result.status == "ok"
        assert result.tool == "yt-dlp"
        assert "ffmpeg não encontrado; instale para juntar áudio e vídeo" in result.reason
        assert "extractor.instagram.videos=merged" in calls[0]
        assert calls[1][calls[1].index("-f") + 1] == "b[acodec!=none]/b"

        report_path = write_report([result], output_dir)
        assert "ffmpeg não encontrado; instale para juntar áudio e vídeo" in report_path.read_text(
            encoding="utf-8"
        )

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
        assert (output_dir / "_controle" / ".instasaver_archive.txt").is_file()
        assert not (output_dir / ".instasaver_archive.txt").exists()

    def test_skips_when_carousel_subfolder_files_already_exist(self, tmp_path: Path):
        output_dir = tmp_path / "downloads"
        carousel_dir = output_dir / "SUB123"
        carousel_dir.mkdir(parents=True)
        (carousel_dir / "SUB123_01.jpg").write_bytes(b"img1")
        (carousel_dir / "SUB123_02.mp4").write_bytes(b"vid2")

        parsed = ParsedUrl(
            url="https://www.instagram.com/p/SUB123/",
            kind="post",
            identifier="SUB123",
        )
        archive_file = output_dir / "_controle" / ".instasaver_archive.txt"
        assert is_already_downloaded(parsed, output_dir, archive_file) is True

        runner = MagicMock()
        result = download_one(parsed, output_dir, cookies=None, retries=0, runner=runner)
        assert result.status == "pulado"
        runner.assert_not_called()

    def test_is_already_downloaded_ignores_controle_dir(self, tmp_path: Path):
        output_dir = tmp_path / "downloads"
        control_dir = output_dir / "_controle"
        control_dir.mkdir(parents=True)
        (control_dir / "ABC123.mp4").write_bytes(b"control-artifact")
        (control_dir / "_controle.txt").write_bytes(b"control-meta")

        parsed_post = ParsedUrl(
            url="https://www.instagram.com/p/ABC123/",
            kind="post",
            identifier="ABC123",
        )
        parsed_ctrl = ParsedUrl(
            url="https://www.instagram.com/p/_controle/",
            kind="post",
            identifier="_controle",
        )
        archive_file = control_dir / ".instasaver_archive.txt"
        assert is_already_downloaded(parsed_post, output_dir, archive_file) is False
        assert is_already_downloaded(parsed_ctrl, output_dir, archive_file) is False

    def test_migrates_legacy_archives_from_root_to_controle_and_skips(self, tmp_path: Path):
        output_dir = tmp_path / "downloads"
        output_dir.mkdir(parents=True)
        (output_dir / ".instasaver_archive.txt").write_text("post:LEG123\n", encoding="utf-8")
        (output_dir / ".ytdlp-archive.txt").write_text("instagram LEG123\n", encoding="utf-8")
        (output_dir / ".gallery-dl-archive.sqlite3").write_bytes(b"sqlite-legacy")

        parsed = ParsedUrl(
            url="https://www.instagram.com/p/LEG123/",
            kind="post",
            identifier="LEG123",
        )
        control_dir = output_dir / "_controle"
        archive_file = control_dir / ".instasaver_archive.txt"

        assert is_already_downloaded(parsed, output_dir, archive_file) is True
        assert not (output_dir / ".instasaver_archive.txt").exists()
        assert not (output_dir / ".ytdlp-archive.txt").exists()
        assert not (output_dir / ".gallery-dl-archive.sqlite3").exists()
        assert "post:LEG123" in (control_dir / ".instasaver_archive.txt").read_text(encoding="utf-8")
        assert "instagram LEG123" in (control_dir / ".ytdlp-archive.txt").read_text(encoding="utf-8")
        assert (control_dir / ".gallery-dl-archive.sqlite3").read_bytes() == b"sqlite-legacy"

        runner = MagicMock()
        result = download_one(parsed, output_dir, cookies=None, retries=0, runner=runner)
        assert result.status == "pulado"
        runner.assert_not_called()

    def test_skips_when_flat_shortcode_file_already_exists(self, tmp_path: Path):
        output_dir = tmp_path / "downloads"
        output_dir.mkdir(parents=True)
        (output_dir / "ABC123.mp4").write_bytes(b"video")

        parsed = ParsedUrl(
            url="https://www.instagram.com/p/ABC123/",
            kind="post",
            identifier="ABC123",
        )
        runner = MagicMock()

        result = download_one(parsed, output_dir, cookies=None, retries=0, runner=runner)
        assert result.status == "pulado"
        runner.assert_not_called()

    def test_skips_when_flat_carousel_files_already_exist(self, tmp_path: Path):
        output_dir = tmp_path / "downloads"
        output_dir.mkdir(parents=True)
        (output_dir / "CAR123_01.jpg").write_bytes(b"img1")
        (output_dir / "CAR123_02.mp4").write_bytes(b"vid2")

        parsed = ParsedUrl(
            url="https://www.instagram.com/p/CAR123/",
            kind="post",
            identifier="CAR123",
        )
        runner = MagicMock()

        result = download_one(parsed, output_dir, cookies=None, retries=0, runner=runner)
        assert result.status == "pulado"
        runner.assert_not_called()

    def test_does_not_skip_partial_empty_hidden_or_prefix_collision_files(self, tmp_path: Path):
        output_dir = tmp_path / "downloads"
        output_dir.mkdir(parents=True)
        (output_dir / "PART123.mp4.part").write_bytes(b"partial-data")
        (output_dir / "FRAG123.f137.mp4").write_bytes(b"video-only")
        (output_dir / "AUD123.f140.m4a").write_bytes(b"audio-only")
        (output_dir / "TEMP123.temp.mp4").write_bytes(b"temp-data")
        (output_dir / "EMPTY123.mp4").write_bytes(b"")
        (output_dir / ".HIDDEN123.mp4").write_bytes(b"hidden")
        (output_dir / "PREFIX1234.mp4").write_bytes(b"other-post")

        for shortcode in (
            "PART123",
            "FRAG123",
            "AUD123",
            "TEMP123",
            "EMPTY123",
            "HIDDEN123",
            "PREFIX123",
        ):
            parsed = ParsedUrl(
                url=f"https://www.instagram.com/p/{shortcode}/",
                kind="post",
                identifier=shortcode,
            )
            runner = MagicMock(
                return_value=subprocess.CompletedProcess(["gallery-dl"], 0, stdout="", stderr="")
            )
            result = download_one(parsed, output_dir, cookies=None, retries=0, runner=runner)
            assert result.status == "ok"
            assert runner.call_count == 1

    def test_sanitizes_identifier_against_path_traversal(self, tmp_path: Path):
        output_dir = tmp_path / "downloads"
        output_dir.mkdir(parents=True)
        (tmp_path / "secret.mp4").write_bytes(b"outside")

        parsed = ParsedUrl(
            url="https://www.instagram.com/p/secret/",
            kind="post",
            identifier="../secret",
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
        assert report_path == output_dir / "_controle" / "relatorio.txt"
        assert not (output_dir / "relatorio.txt").exists()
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
