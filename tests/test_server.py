"""End-to-end HTTP API & authentication integration tests (in-memory HTTP wire harness)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from app.config import AppConfig
from app.i18n import I18nStore
from app.log_bus import LogBus
from app.manager import PluginManager
from app.server import PluginManagerHandler
from tests.test_manager import MockGitHub


class _FakeSocket:
    """In-memory socket feeding raw HTTP requests into BaseHTTPRequestHandler."""

    def __init__(self, request_bytes: bytes) -> None:
        self._rfile = io.BytesIO(request_bytes)
        self._wfile = io.BytesIO()

    def makefile(self, mode: str, *_args: Any, **_kwargs: Any) -> io.BytesIO:
        if "r" in mode:
            return self._rfile
        return self._wfile

    def sendall(self, data: bytes) -> None:
        self._wfile.write(data)

    def close(self) -> None:
        pass

    @property
    def response_bytes(self) -> bytes:
        return self._wfile.getvalue()


class _FakeServer:
    def __init__(
        self,
        config: AppConfig,
        manager: PluginManager,
        logs: LogBus,
        i18n: I18nStore,
    ) -> None:
        self.config = config
        self.manager = manager
        self.logs = logs
        self.i18n = i18n
        self.on_settings_updated = None


class TestHTTPServer(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.config = AppConfig(
            data_dir=Path(self.tmp.name) / "data",
            plugins_dir=Path(self.tmp.name) / "plugins",
        )
        self.config.auth_token = "secret-token-123"
        self.logs = LogBus()
        self.i18n = I18nStore()
        self.gh = MockGitHub()
        self.manager = PluginManager(self.config, self.logs, github=self.gh)
        self.server = _FakeServer(self.config, self.manager, self.logs, self.i18n)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _req(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        token: Optional[str] = "secret-token-123",
    ) -> Tuple[int, Any]:
        payload = b""
        headers = [f"{method} {path} HTTP/1.1", "Host: localhost"]
        if token is not None:
            headers.append(f"Authorization: Bearer {token}")
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers.append("Content-Type: application/json")
            headers.append(f"Content-Length: {len(payload)}")
        else:
            headers.append("Content-Length: 0")
        headers.append("Connection: close")
        raw_req = ("\r\n".join(headers) + "\r\n\r\n").encode("utf-8") + payload

        sock = _FakeSocket(raw_req)
        PluginManagerHandler(sock, ("127.0.0.1", 0), self.server)  # type: ignore[arg-type]

        raw_resp = sock.response_bytes
        head_bytes, _, body_bytes = raw_resp.partition(b"\r\n\r\n")
        head_lines = head_bytes.decode("iso-8859-1").split("\r\n")
        status_code = int(head_lines[0].split(" ")[1])
        resp_headers = {}
        for line in head_lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                resp_headers[k.strip().lower()] = v.strip()

        text = body_bytes.decode("utf-8", errors="replace")
        if "application/json" in resp_headers.get("content-type", ""):
            return status_code, json.loads(text)
        return status_code, text

    def test_public_endpoints_and_auth_enforcement(self) -> None:
        status, html = self._req("GET", "/", token=None)
        self.assertEqual(status, 200)
        self.assertIn("NoteDiscovery Plugin Manager", html)
        self.assertIn("/favicon.png", html)

        status, icon_data = self._req("GET", "/icon.png", token=None)
        self.assertEqual(status, 200)
        self.assertTrue(len(icon_data) > 100)

        status, manifest = self._req("GET", "/manifest.webmanifest", token=None)
        self.assertEqual(status, 200)
        self.assertIn("NoteDiscovery Plugin Manager", manifest)

        status, health = self._req("GET", "/api/health", token=None)
        self.assertEqual(status, 200)
        self.assertTrue(health["ok"])

        status, i18n = self._req("GET", "/api/i18n/nl", token=None)
        self.assertEqual(status, 200)
        self.assertEqual(i18n["messages"]["app"]["name"], "NoteDiscovery Plugin Manager")

        # Protected endpoint without token must return 401
        status, _ = self._req("GET", "/api/overview", token=None)
        self.assertEqual(status, 401)

        # With valid token succeeds
        status, ov = self._req("GET", "/api/overview")
        self.assertEqual(status, 200)
        self.assertEqual(ov["summary"]["installedCount"], 0)

    def test_full_scan_install_disable_diff_settings_flow(self) -> None:
        status, scan = self._req("POST", "/api/scan", {"repo": "owner/monorepo"})
        self.assertEqual(status, 200)
        self.assertEqual(len(scan["plugins"]), 2)

        # Install only alpha
        alpha = scan["plugins"][0]
        status, res = self._req("POST", "/api/plugins/custom", {**alpha, "installNow": True})
        self.assertEqual(status, 200)
        self.assertTrue(res["install"]["ok"])

        # Check diff endpoint
        status, diff = self._req("GET", "/api/plugins/alpha/diff")
        self.assertEqual(status, 200)
        self.assertTrue(diff["identical"])

        # Disable & re-enable
        status, dis = self._req("POST", "/api/plugins/alpha/disable")
        self.assertEqual(status, 200)
        self.assertFalse(dis["enabled"])

        status, en = self._req("POST", "/api/plugins/alpha/enable")
        self.assertEqual(status, 200)
        self.assertTrue(en["enabled"])

        # Update settings
        status, settings = self._req(
            "PUT",
            "/api/settings",
            {"checkIntervalMinutes": 30, "githubToken": "ghp_secretvalue123456"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(settings["checkIntervalMinutes"], 30)
        self.assertTrue(settings["hasGithubToken"])
        self.assertNotIn("secretvalue", json.dumps(settings))

        # JSON logs endpoint works
        status, logs_resp = self._req("GET", "/api/logs?since=0")
        self.assertEqual(status, 200)
        self.assertGreater(len(logs_resp["logs"]), 0)


if __name__ == "__main__":
    unittest.main()
