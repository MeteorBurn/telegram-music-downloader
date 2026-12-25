import asyncio
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


from config import ConfigError
from web_logs import LogBuffer
from webapp import create_app


class WebAppGuardTests(unittest.IsolatedAsyncioTestCase):
    """The UI has no login: these guards are all that keeps other websites out."""

    def setUp(self):
        self.sessions = SimpleNamespace(
            is_running=lambda: False,
            status=lambda: {"state": "idle"},
            start=AsyncMock(),
            stop=AsyncMock(),
            cleanup=AsyncMock(return_value=3),
            cleanup_preview=AsyncMock(return_value={"missing": 3, "total": 9}),
        )
        self.configs = SimpleNamespace(read=Mock(return_value={}), update=Mock(return_value={}))
        self.auth = SimpleNamespace(log_out=AsyncMock(return_value={}))
        self.app = create_app(
            "unused.yaml",
            session_manager=self.sessions,
            config_service=self.configs,
            auth_service=self.auth,
            log_buffer=LogBuffer(),
        )

    async def request(self, method, path, host="127.0.0.1:8766", content_type=None):
        # Calls the ASGI app directly: fastapi.testclient needs httpx.
        headers = [(b"host", host.encode())]
        if content_type is not None:
            headers.append((b"content-type", content_type.encode()))
        sent = []
        incoming = [{"type": "http.request", "body": b"{}", "more_body": False}]

        async def receive():
            if not incoming:
                await asyncio.Event().wait()  # The client stays connected.
            return incoming.pop()

        async def send(message):
            sent.append(message)

        await self.app(
            {
                "type": "http",
                "http_version": "1.1",
                "method": method,
                "scheme": "http",
                "path": path,
                "raw_path": path.encode(),
                "query_string": b"",
                "headers": headers,
            },
            receive,
            send,
        )
        body = b"".join(message.get("body", b"") for message in sent[1:])
        return sent[0]["status"], dict(sent[0]["headers"]), body

    async def test_other_host_names_are_rejected(self):
        for method, path in (("GET", "/api/config"), ("POST", "/api/cleanup")):
            with self.subTest(method=method, path=path):
                status, _, _ = await self.request(
                    method, path, host="evil.example", content_type="application/json"
                )
                self.assertEqual(status, 400)
        self.configs.read.assert_not_called()
        self.sessions.cleanup.assert_not_awaited()

        for host in ("127.0.0.1:8766", "localhost:8766"):
            status, _, body = await self.request("GET", "/api/health", host=host)
            self.assertEqual((status, json.loads(body)), (200, {"ok": True}))

    async def test_changes_need_a_json_content_type(self):
        # A form on another website can send these types without asking the browser first.
        simple_types = (None, "text/plain", "application/x-www-form-urlencoded", "multipart/form-data")
        actions = {
            ("POST", "/api/session/start"): self.sessions.start,
            ("POST", "/api/session/stop"): self.sessions.stop,
            ("POST", "/api/cleanup"): self.sessions.cleanup,
            ("PUT", "/api/config"): self.configs.update,
            ("POST", "/api/auth/logout"): self.auth.log_out,
        }
        for (method, path), action in actions.items():
            for content_type in simple_types:
                with self.subTest(path=path, content_type=content_type):
                    status, _, _ = await self.request(method, path, content_type=content_type)
                    self.assertEqual(status, 415)
            action.assert_not_called()

        status, _, body = await self.request(
            "POST", "/api/cleanup", content_type="application/json; charset=utf-8"
        )
        self.assertEqual((status, json.loads(body)), (200, {"removed": 3}))

    async def test_cleanup_count_changes_nothing(self):
        status, _, body = await self.request("GET", "/api/cleanup")

        self.assertEqual((status, json.loads(body)), (200, {"missing": 3, "total": 9}))
        self.sessions.cleanup.assert_not_awaited()

    async def test_assets_are_revalidated_after_an_update(self):
        status, headers, _ = await self.request("GET", "/static/js/app.js")

        self.assertEqual((status, headers[b"cache-control"]), (200, b"no-cache"))

    async def test_broken_config_is_explained(self):
        self.configs.read.side_effect = ConfigError("Could not read local_config.yaml: line 2")

        status, _, body = await self.request("GET", "/api/config")

        self.assertEqual(status, 500)
        self.assertEqual(
            json.loads(body)["error"],
            {"code": "config", "message": "Could not read local_config.yaml: line 2"},
        )


if __name__ == "__main__":
    unittest.main()
