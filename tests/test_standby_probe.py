"""DB-free integration tests for the standalone probe."""

from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "standby-probe.py"
SPEC = importlib.util.spec_from_file_location("standby_probe", SCRIPT)
probe = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(probe)

TOKEN = "test-probe-credential"
MEMORY = {"key": "test/probe + key", "value": "private memory contents"}


class Stub(BaseHTTPRequestHandler):
    def handle_route(self):
        route = (self.command, self.path)
        length = int(self.headers.get("Content-Length", 0))
        payload = json.loads(self.rfile.read(length)) if length else None
        self.server.calls.append((route, payload, self.headers.get("Authorization")))
        status, body = self.server.replies[route]
        if route == self.server.slow_route:
            time.sleep(0.4)
        self.send_response(status)
        if status == 302:
            self.send_header("Location", "/memory/store")
        self.end_headers()
        try:
            self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())
        except (BrokenPipeError, ConnectionResetError):
            pass

    do_GET = do_POST = handle_route

    def log_message(self, *args):
        pass


class StandbyProbeTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.token_file = Path(self.directory.name) / "token"
        self.token_file.write_text(TOKEN + "\n")
        self.token_file.chmod(0o600)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
        self.server.calls = []
        self.server.slow_route = None
        self.server.replies = {
            ("GET", "/health"): (200, {
                "status": "ok", "sha": "abcdef0-archive",
                "data_as_of": datetime.now(timezone.utc).isoformat(),
            }),
            ("POST", "/memory/search"): (200, {"status": "ok", "results": [MEMORY]}),
            ("POST", "/memory/get"): (200, {"status": "ok", "memory": MEMORY}),
        }
        thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"

    def invoke(self, code, *options):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--token-file", str(self.token_file), *options],
            env={**os.environ, "ENGRAM_STANDBY_API_URL": self.origin},
            capture_output=True, text=True, timeout=5,
        )
        output = result.stdout + result.stderr
        self.assertNotIn(TOKEN, output)
        self.assertNotIn(MEMORY["value"], output)
        self.assertNotIn(MEMORY["key"], output)
        self.assertEqual(result.returncode, code, output)
        return result.stdout

    def test_ok(self):
        report = json.loads(self.invoke(0, "--url", self.origin, "--namespace", "example", "--json"))
        partition = {"namespace": "example", "scope": "shared", "user_id": "global"}
        self.assertEqual(self.server.calls, [
            (("GET", "/health"), None, None),
            (("POST", "/memory/search"),
             {**partition, "query": "standby health check", "limit": 1}, f"Bearer {TOKEN}"),
            (("POST", "/memory/get"), {**partition, "key": MEMORY["key"]}, f"Bearer {TOKEN}"),
        ])
        self.assertEqual(report["exit_code"], 0)
        self.assertEqual([row["status"] for row in report["checks"]], ["ok"] * 3)
        for row in report["checks"]:
            self.assertGreaterEqual(row["elapsed_ms"], 0)
        self.assertEqual(report["checks"][0]["sha"], "abcdef0-archive")
        self.assertIn("data_as_of", report["checks"][0])

    def test_search_500(self):
        self.server.replies["POST", "/memory/search"] = (500, {"error": TOKEN})
        lines = self.invoke(1).splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("HTTP 500", lines[-1])

    def test_get_404(self):
        self.server.replies["POST", "/memory/get"] = (404, {"error": TOKEN})
        lines = self.invoke(1).splitlines()
        self.assertEqual(len(lines), 3)
        self.assertIn("HTTP 404", lines[-1])

    def test_get_not_found_with_http_200(self):
        self.server.replies["POST", "/memory/get"] = (200, {"status": "not_found"})
        self.assertIn("get did not return", self.invoke(1))

    def test_invalid_json(self):
        self.server.replies["POST", "/memory/search"] = (200, TOKEN.encode())
        self.assertIn("invalid JSON response", self.invoke(1))

    def test_timeout(self):
        self.server.slow_route = ("POST", "/memory/search")
        self.assertIn("timeout", self.invoke(1, "--timeout", "0.1"))

    def test_stale(self):
        health = self.server.replies["GET", "/health"][1]
        health.update(
            status="degraded",
            data_as_of=(datetime.now(timezone.utc) - timedelta(hours=27)).isoformat(),
        )
        self.assertIn("restore lag exceeded", self.invoke(2))
        self.assertEqual(len(self.server.calls), 1)

    def test_overriding_max_lag(self):
        health = self.server.replies["GET", "/health"][1]
        health["data_as_of"] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        self.assertIn("restore lag exceeded", self.invoke(2, "--max-lag", "1"))

    def test_token_permissions(self):
        self.token_file.chmod(0o644)
        self.invoke(3)
        self.assertEqual(self.server.calls, [])

    def test_usage_error(self):
        self.invoke(3, "--unsupported", TOKEN)
        self.assertEqual(self.server.calls, [])

    def test_allowlist(self):
        self.assertEqual(probe.ALLOWED_ROUTES, frozenset(self.server.replies))
        for method, path in [("POST", "/memory/store"), ("DELETE", "/health"), ("GET", "/memory/get")]:
            with self.subTest(method=method, path=path):
                with self.assertRaisesRegex(probe.ProbeError, "allowlist"):
                    probe.request_json(None, self.origin, method, path, 1)

    def test_redirect_refused(self):
        self.server.replies["POST", "/memory/search"] = (302, {})
        self.assertIn("HTTP 302", self.invoke(1))
        self.assertEqual(len(self.server.calls), 2)


if __name__ == "__main__":
    unittest.main()
