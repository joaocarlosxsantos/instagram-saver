import http.client
import json
from pathlib import Path
import threading
from unittest.mock import patch

from instasaver.downloader import DownloadResult
from instasaver.urls import ParsedUrl
from instasaver.web import (
    MAX_BODY_BYTES,
    JobManager,
    JobRequest,
    create_server,
    main,
    run_job,
    validate_job_payload,
)


def _request(
    port: int,
    method: str,
    path: str,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, data
    finally:
        conn.close()


class TestValidationAndLogic:
    def test_validate_job_payload_rejects_invalid_inputs(self, tmp_path: Path):
        cases = [
            {"links": ""},
            {"links": "https://evil.com/p/123/"},
            {"links": "https://www.instagram.com/p/ABC123/", "sleep": -1},
            {"links": "https://www.instagram.com/p/ABC123/", "retries": -1},
            {"links": "https://www.instagram.com/p/ABC123/", "sleep": True},
            {"links": "https://www.instagram.com/p/ABC123/", "retries": 1.5},
            {
                "links": "https://www.instagram.com/p/ABC123/",
                "cookies": str(tmp_path / "nao_existe.txt"),
            },
        ]
        for payload in cases:
            try:
                validate_job_payload(payload)
                raise AssertionError(f"Era esperado erro para payload: {payload}")
            except ValueError:
                pass

    def test_run_job_without_http_server(self, tmp_path: Path):
        output_dir = tmp_path / "out"
        items = [ParsedUrl(url="https://www.instagram.com/p/ABC123/", kind="post", identifier="ABC123")]
        req = JobRequest(items=items, output_dir=output_dir, cookies=None, sleep_seconds=0.0, retries=1)
        logs: list[str] = []

        with patch("instasaver.web.process_urls") as mock_process:
            mock_process.return_value = [
                DownloadResult(url=items[0].url, status="ok", tool="gallery-dl")
            ]
            outcome = run_job(req, on_log=logs.append)

        mock_process.assert_called_once()
        assert outcome["progress"]["ok"] == 1
        assert Path(outcome["report_path"]).is_file()
        assert any("[OK]" in line for line in logs)


class TestWebServerSecurityAndApi:
    def test_host_validation_rejects_unknown_host_and_allows_localhost(self):
        server, token, _manager = create_server(port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            status, headers, _ = _request(
                port,
                "GET",
                "/",
                headers={"Host": f"evil.com:{port}"},
            )
            assert status == 403
            assert "access-control-allow-origin" not in headers

            status_no_port, _, _ = _request(
                port,
                "GET",
                "/",
                headers={"Host": "127.0.0.1"},
            )
            assert status_no_port == 403

            status_ok, headers_ok, body_ok = _request(
                port,
                "GET",
                "/",
                headers={"Host": f"localhost:{port}"},
            )
            assert status_ok == 200
            assert "access-control-allow-origin" not in headers_ok
            html_text = body_ok.decode("utf-8")
            assert token in html_text
            assert "textContent" in html_text
            assert "innerHTML" not in html_text
        finally:
            server.shutdown()
            server.server_close()

    def test_token_required_for_api_endpoints(self):
        server, token, _manager = create_server(port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            host = f"127.0.0.1:{port}"
            for bad_headers in (
                {"Host": host},
                {"Host": host, "X-Token": "errado"},
            ):
                s_get, _, _ = _request(port, "GET", "/api/status", headers=bad_headers)
                assert s_get == 403
                s_post, _, _ = _request(
                    port,
                    "POST",
                    "/api/start",
                    body=b"{}",
                    headers={**bad_headers, "Content-Type": "application/json"},
                )
                assert s_post == 403

            s_ok, _, _ = _request(
                port,
                "GET",
                "/api/status",
                headers={"Host": host, "X-Token": token},
            )
            assert s_ok == 200
        finally:
            server.shutdown()
            server.server_close()

    def test_input_errors_return_400_without_stack_trace(self):
        server, token, _manager = create_server(port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            host = f"127.0.0.1:{port}"
            base_headers = {
                "Host": host,
                "X-Token": token,
                "Content-Type": "application/json",
            }
            for raw_body in (
                b"{invalid-json",
                json.dumps({"links": "https://evil.com/p/123/"}).encode("utf-8"),
                json.dumps({"links": "https://www.instagram.com/p/ABC123/", "sleep": -2}).encode("utf-8"),
            ):
                status, _, data = _request(
                    port,
                    "POST",
                    "/api/start",
                    body=raw_body,
                    headers=base_headers,
                )
                assert status == 400
                parsed = json.loads(data.decode("utf-8"))
                assert "error" in parsed
                assert "Traceback" not in parsed["error"]

            # Content-Type incorreto
            status_ct, _, _ = _request(
                port,
                "POST",
                "/api/start",
                body=b"{}",
                headers={"Host": host, "X-Token": token, "Content-Type": "text/plain"},
            )
            assert status_ct == 415

            # Corpo maior que 1 MB
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.putrequest("POST", "/api/start")
                conn.putheader("Host", host)
                conn.putheader("X-Token", token)
                conn.putheader("Content-Type", "application/json")
                conn.putheader("Content-Length", str(MAX_BODY_BYTES + 10))
                conn.endheaders()
                resp_big = conn.getresponse()
                resp_big.read()
                assert resp_big.status == 413
            finally:
                conn.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_concurrent_start_returns_409(self):
        started = threading.Event()
        release = threading.Event()

        def blocking_runner(_req: JobRequest, _log):
            started.set()
            release.wait(timeout=5)
            return {
                "results": [],
                "summary": "Resumo",
                "report_path": "downloads/relatorio.txt",
                "progress": {"total": 1, "completed": 1, "ok": 1, "skipped": 0, "failed": 0},
            }

        manager = JobManager(runner=blocking_runner)
        server, token, _ = create_server(port=0, manager=manager)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            headers = {
                "Host": f"127.0.0.1:{port}",
                "X-Token": token,
                "Content-Type": "application/json",
            }
            payload = json.dumps({"links": "https://www.instagram.com/p/ABC123/"}).encode("utf-8")

            s1, _, _ = _request(port, "POST", "/api/start", body=payload, headers=headers)
            assert s1 == 202
            assert started.wait(timeout=3)

            s2, _, data2 = _request(port, "POST", "/api/start", body=payload, headers=headers)
            assert s2 == 409
            assert "andamento" in json.loads(data2.decode("utf-8"))["error"].lower()
        finally:
            release.set()
            manager.wait_current(timeout=5)
            server.shutdown()
            server.server_close()

    def test_valid_start_with_mocked_process_urls(self, tmp_path: Path):
        server, token, manager = create_server(port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            out_dir = tmp_path / "web_out"
            headers = {
                "Host": f"127.0.0.1:{port}",
                "X-Token": token,
                "Content-Type": "application/json",
            }
            payload = json.dumps(
                {
                    "links": "# comentario\nhttps://www.instagram.com/p/ABC123/\n",
                    "output_dir": str(out_dir),
                    "sleep": 0,
                    "retries": 0,
                }
            ).encode("utf-8")

            with patch("instasaver.web.process_urls") as mock_process:
                mock_process.return_value = [
                    DownloadResult(
                        url="https://www.instagram.com/p/ABC123/",
                        status="ok",
                        tool="gallery-dl",
                    )
                ]
                status, _, body = _request(
                    port, "POST", "/api/start", body=payload, headers=headers
                )
                assert status == 202
                assert json.loads(body.decode("utf-8"))["total"] == 1
                manager.wait_current(timeout=5)

            mock_process.assert_called_once()
            s_status, _, status_body = _request(
                port,
                "GET",
                "/api/status",
                headers={"Host": f"127.0.0.1:{port}", "X-Token": token},
            )
            assert s_status == 200
            data = json.loads(status_body.decode("utf-8"))
            assert data["status"] == "done"
            assert data["progress"]["ok"] == 1
            assert Path(data["report_path"]).is_file()
        finally:
            server.shutdown()
            server.server_close()

    def test_web_cli_help(self, capsys):
        try:
            main(["--help"])
        except SystemExit as exc:
            assert exc.code == 0
        captured = capsys.readouterr()
        assert "--port" in captured.out
        assert "--no-browser" in captured.out
