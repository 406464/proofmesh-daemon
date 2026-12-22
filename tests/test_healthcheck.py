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
                env = {"PROOFMESH_STATE_DIR": state, "http_proxy": "http://127.0.0.1:1",
                       "no_proxy": ""}
                connection = http.client.HTTPConnection
                for status in (200, 204, 302, 401, 503):
                    requests.clear()
                    with self.subTest(status=status), patch.dict(os.environ, env), patch(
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
            os.environ, {"PROOFMESH_STATE_DIR": state}
        ), patch("http.client.HTTPConnection") as connect:
            for content in (None, b" \n", b"\xff"):
                if content is not None:
                    (Path(state) / "host.token").write_bytes(content)
                self.assertEqual(runpy.run_path(str(PROBE))["main"](), 1)
            connect.return_value.request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
