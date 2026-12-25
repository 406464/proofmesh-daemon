"""Exercise the real health probe against a loopback HTTP fixture."""
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import os
from pathlib import Path
import runpy
import tempfile
import threading
import unittest
from unittest.mock import patch


PROBE = Path(__file__).resolve().parents[1] / "host/healthcheck.py"


def _clean_env(extra: dict[str, str]) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "PROOFMESH_RUST_BIND"}
    env.update(extra)
    return env


class HealthcheckTests(unittest.TestCase):
    def test_authenticated_direct_request_only_accepts_200(self):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append((self.path, self.headers.get("Authorization")))
                self.send_response(status if self.path == "/api/health" else 200)
                if status == 302:
                    self.send_header("Location", "/redirected")
                self.end_headers()

            def log_message(self, *args):
                pass

        with HTTPServer(("127.0.0.1", 0), Handler) as server, tempfile.TemporaryDirectory() as state:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                token = Path(state) / "host.token"
                token.write_text("fixture\n")
                env = _clean_env({
                    "PROOFMESH_STATE_DIR": state,
                    "http_proxy": "http://127.0.0.1:1",
                    "no_proxy": "",
                })
                connection = http.client.HTTPConnection
                for status in (200, 204, 302, 401, 503):
                    requests.clear()
                    with self.subTest(status=status), patch.dict(
                        os.environ, env, clear=True
                    ), patch(
                        "http.client.HTTPConnection",
                        return_value=connection(*server.server_address, timeout=4),
                    ) as connect:
                        result = runpy.run_path(str(PROBE))["main"]()
                        connect.assert_called_once_with("127.0.0.1", 8788, timeout=4)
                        self.assertEqual(result, int(status != 200))
                        self.assertEqual(requests, [("/api/health", "Bearer fixture")])
            finally:
                server.shutdown()
                thread.join()

    def test_missing_empty_or_invalid_token_fails_silently(self):
        with tempfile.TemporaryDirectory() as state, patch.dict(
            os.environ, _clean_env({"PROOFMESH_STATE_DIR": state}), clear=True
        ), patch("http.client.HTTPConnection") as connect:
            for content in (None, b" \n", b"\xff"):
                if content is not None:
                    (Path(state) / "host.token").write_bytes(content)
                self.assertEqual(runpy.run_path(str(PROBE))["main"](), 1)
            connect.return_value.request.assert_not_called()

    def test_dynamic_rust_bind_resolution(self):
        cases = (
            (None, ("127.0.0.1", 8788)),
            ("", ("127.0.0.1", 8788)),
            ("   ", ("127.0.0.1", 8788)),
            ("0.0.0.0:9799", ("127.0.0.1", 9799)),
            ("127.0.0.1:8787", ("127.0.0.1", 8787)),
            ("127.0.0.1:9799", ("127.0.0.1", 9799)),
            ("[::]:9799", ("::1", 9799)),
            ("[0:0:0:0:0:0:0:0]:9799", ("::1", 9799)),
            ("[::1]:9799", ("::1", 9799)),
            ("[::1]:8788", ("::1", 8788)),
        )
        with tempfile.TemporaryDirectory() as state:
            (Path(state) / "host.token").write_text("fixture\n", encoding="utf-8")
            for bind_value, expected in cases:
                with self.subTest(bind=bind_value):
                    extra = {"PROOFMESH_STATE_DIR": state}
                    if bind_value is not None:
                        extra["PROOFMESH_RUST_BIND"] = bind_value
                    with patch.dict(
                        os.environ, _clean_env(extra), clear=True
                    ), patch("http.client.HTTPConnection") as connect:
                        response = connect.return_value.getresponse.return_value
                        response.__enter__.return_value.status = 200
                        result = runpy.run_path(str(PROBE))["main"]()
                        self.assertEqual(result, 0)
                        connect.assert_called_once_with(expected[0], expected[1], timeout=4)

    def test_dynamic_rust_bind_end_to_end_real_port(self):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append((self.path, self.headers.get("Authorization")))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        with HTTPServer(("127.0.0.1", 0), Handler) as server, tempfile.TemporaryDirectory() as state:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                (Path(state) / "host.token").write_text("dynamic-token\n", encoding="utf-8")
                port = server.server_address[1]
                for bind_value in (f"0.0.0.0:{port}", f"127.0.0.1:{port}"):
                    requests.clear()
                    with self.subTest(bind=bind_value), patch.dict(
                        os.environ,
                        _clean_env({
                            "PROOFMESH_STATE_DIR": state,
                            "PROOFMESH_RUST_BIND": bind_value,
                        }),
                        clear=True,
                    ):
                        self.assertEqual(runpy.run_path(str(PROBE))["main"](), 0)
                        self.assertEqual(requests, [("/api/health", "Bearer dynamic-token")])
            finally:
                server.shutdown()
                thread.join()

    def test_malformed_rust_bind_returns_exit_1_without_connecting(self):
        bad_values = (
            "not-a-bind",
            "127.0.0.1",
            ":8788",
            "127.0.0.1:",
            "127.0.0.1:0",
            "127.0.0.1:65536",
            "127.0.0.1:-1",
            "127.0.0.1:abc",
            "127.0.0.1:8788:extra",
            "[::1]",
            "[::1",
            "[::1]:",
            "[::1]:0",
            "[::1]:70000",
            "[]:8788",
            "[127.0.0.1]:8788",
            "::1:8788",
            "http://127.0.0.1:8788",
            "0.0.0.0:9799\n127.0.0.1:8788",
            "0.0.0.0:9799 ",
            "localhost:8788",
        )
        with tempfile.TemporaryDirectory() as state:
            (Path(state) / "host.token").write_text("fixture\n", encoding="utf-8")
            for bad in bad_values:
                with self.subTest(bind=bad), patch.dict(
                    os.environ,
                    _clean_env({
                        "PROOFMESH_STATE_DIR": state,
                        "PROOFMESH_RUST_BIND": bad,
                    }),
                    clear=True,
                ), patch("http.client.HTTPConnection") as connect:
                    self.assertEqual(runpy.run_path(str(PROBE))["main"](), 1)
                    connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
