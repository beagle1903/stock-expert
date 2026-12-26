from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from http import HTTPStatus
from pathlib import Path
from unittest.mock import patch

from stock_expert import web_api
from stock_expert.config import Settings
from stock_expert.web_api import DEFAULT_UI_PORT, RoutineApiServer

JSON = "application/json"
UI_PORT = 5199


class RequestGuardTests(unittest.TestCase):
    """Host, Origin and content-type checks in front of every API route (#47)."""

    def setUp(self) -> None:
        workspace_tmp = Path(".test_tmp")
        workspace_tmp.mkdir(exist_ok=True)
        temp_dir = tempfile.TemporaryDirectory(dir=workspace_tmp)
        self.addCleanup(temp_dir.cleanup)
        data_dir = Path(temp_dir.name)
        settings = Settings(base_dir=data_dir, data_dir=data_dir, db_path=data_dir / "test.db")

        # No test here may reach the real routine, whatever the guard decides.
        routine = patch.object(web_api, "execute_routine", return_value={"ok": True})
        self.routine = routine.start()
        self.addCleanup(routine.stop)

        self.server = RoutineApiServer(("127.0.0.1", 0), settings, data_dir, ui_port=UI_PORT)
        self.port = int(self.server.server_port)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def send(
        self,
        method: str,
        path: str,
        headers: list[tuple[str, str]],
        body: bytes = b"",
    ) -> tuple[int, dict[str, object]]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            for name, value in headers:
                connection.putheader(name, value)
            if body:
                connection.putheader("Content-Length", str(len(body)))
            connection.endheaders(body or None)
            response = connection.getresponse()
            raw = response.read()
            self.assertEqual(response.getheader("Content-Type"), "application/json; charset=utf-8")
            return response.status, json.loads(raw) if raw else {}
        finally:
            connection.close()

    def post(self, *headers: tuple[str, str], host: str | None = None) -> tuple[int, dict[str, object]]:
        body = json.dumps({"confirmed": True}).encode()
        return self.send("POST", "/api/routine", [("Host", host or f"127.0.0.1:{self.port}"), *headers], body)

    def test_accepts_loopback_names_on_the_api_and_ui_ports(self) -> None:
        for port in (self.port, UI_PORT):
            for name in ("127.0.0.1", "localhost", "LOCALHOST", "[::1]"):
                with self.subTest(host=f"{name}:{port}"):
                    status, payload = self.send("GET", "/api/health", [("Host", f"{name}:{port}")])
                    self.assertEqual((status, payload["ok"]), (HTTPStatus.OK, True))

    def test_rejects_foreign_missing_and_wrong_port_hosts_on_every_method(self) -> None:
        hosts = [
            [("Host", f"evil.example:{self.port}")],
            [("Host", f"192.168.1.20:{UI_PORT}")],
            [("Host", f"127.0.0.1.evil.example:{self.port}")],
            [("Host", f"evil@127.0.0.1:{self.port}")],
            [("Host", "127.0.0.1:1")],
            [("Host", f"127.0.0.1:{DEFAULT_UI_PORT}")],
            [("Host", "127.0.0.1")],
            [("Host", "")],
            [],
            [("Host", f"127.0.0.1:{self.port}"), ("Host", "evil.example")],
        ]
        for headers in hosts:
            for method in ("GET", "POST", "OPTIONS", "PUT", "DELETE"):
                with self.subTest(headers=headers, method=method):
                    status, payload = self.send(
                        method, "/api/routine", [*headers, ("Content-Type", JSON)], b"{}"
                    )
                    self.assertEqual(status, HTTPStatus.FORBIDDEN)
                    self.assertIn("Host", payload["error"])
        self.routine.assert_not_called()

    def test_rejected_host_never_reaches_a_loader(self) -> None:
        with patch.object(web_api, "load_latest_picks") as loader:
            status, _ = self.send("GET", "/api/picks/latest", [("Host", "evil.example")])
        self.assertEqual(status, HTTPStatus.FORBIDDEN)
        loader.assert_not_called()

    def test_post_rejects_foreign_and_null_origins(self) -> None:
        origins = [
            "null",
            "",
            "https://evil.example",
            f"http://evil.example:{UI_PORT}",
            "http://127.0.0.1:3000",
            "http://localhost",
            f"https://127.0.0.1:{UI_PORT}",
            f"http://127.0.0.1:{UI_PORT}.evil.example",
        ]
        for origin in origins:
            with self.subTest(origin=origin):
                status, payload = self.post(("Origin", origin), ("Content-Type", JSON))
                self.assertEqual(status, HTTPStatus.FORBIDDEN)
                self.assertIn("Origin", payload["error"])
        status, _ = self.post(
            ("Origin", f"http://127.0.0.1:{UI_PORT}"), ("Origin", "https://evil.example"), ("Content-Type", JSON)
        )
        self.assertEqual(status, HTTPStatus.FORBIDDEN)
        self.routine.assert_not_called()

    def test_post_requires_a_json_content_type(self) -> None:
        for headers in (
            [],
            [("Content-Type", "text/plain")],
            [("Content-Type", "text/plain; application/json")],
            [("Content-Type", "application/x-www-form-urlencoded")],
            [("Content-Type", "application/jsonp")],
        ):
            with self.subTest(headers=headers):
                status, payload = self.post(*headers)
                self.assertEqual(status, HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
                self.assertIn("application/json", payload["error"])
        self.routine.assert_not_called()

    def test_valid_direct_and_proxied_posts_reach_the_routine(self) -> None:
        requests = [
            # Vite keeps the browser's Host, so a proxied request names the UI port twice.
            (f"127.0.0.1:{UI_PORT}", [("Origin", f"http://127.0.0.1:{UI_PORT}"), ("Content-Type", JSON)]),
            (f"localhost:{UI_PORT}", [("Origin", f"http://localhost:{UI_PORT}"), ("Content-Type", JSON)]),
            # Local non-browser clients send no Origin.
            (f"127.0.0.1:{self.port}", [("Content-Type", "Application/JSON; charset=utf-8")]),
        ]
        for count, (host, headers) in enumerate(requests, start=1):
            with self.subTest(host=host):
                status, payload = self.post(*headers, host=host)
                self.assertEqual((status, payload), (HTTPStatus.OK, {"ok": True}))
                self.assertEqual(self.routine.call_count, count)


class UiPortOptionTests(unittest.TestCase):
    def run_main(self, environment: dict[str, str], *argv: str) -> int:
        with (
            patch.dict("os.environ", environment),
            patch("sys.argv", ["web_api", *argv]),
            patch.object(web_api, "get_settings"),
            patch.object(web_api, "RoutineApiServer") as server,
            patch("builtins.print"),
        ):
            web_api.main()
        return server.call_args.kwargs["ui_port"]

    def test_ui_port_comes_from_the_environment_or_the_flag(self) -> None:
        self.assertEqual(DEFAULT_UI_PORT, 5173)
        self.assertEqual(self.run_main({"STOCK_EXPERT_UI_PORT": ""}), DEFAULT_UI_PORT)
        self.assertEqual(self.run_main({"STOCK_EXPERT_UI_PORT": " 5180 "}), 5180)
        self.assertEqual(self.run_main({"STOCK_EXPERT_UI_PORT": "5180"}, "--ui-port", "5181"), 5181)


if __name__ == "__main__":
    unittest.main()
