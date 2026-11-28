"""B-12: desktop loopback calls must not leak tokens to an HTTP proxy."""

from __future__ import annotations

import http.server
import json
import os
import threading
import urllib.request
from typing import Any

import pytest

from clio._constants import DESKTOP_FOCUS_HEADER, DESKTOP_FOCUS_MARKER
from clio.desktop.server_host import fetch_active_tasks, request_run_cancel
from clio.desktop.single_instance import focus_first_instance
from clio.utils import bypass_http_proxy


class _RecordingProxy(http.server.BaseHTTPRequestHandler):
    """Stand-in proxy that records every request it is asked to forward."""

    def do_GET(self) -> None:
        self._record()

    def do_POST(self) -> None:
        self._record()

    def _record(self) -> None:
        self.server.seen.append(self.path)  # type: ignore[attr-defined]
        self.send_response(502)
        self.end_headers()

    def log_message(self, *_args: object) -> None:
        return


class _LocalUI(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.server.seen.append(self.path)  # type: ignore[attr-defined]
        body = json.dumps({"tasks": [{"id": "task-1", "status": "running"}]}).encode("utf-8")
        self._send(body)

    def do_POST(self) -> None:
        self.server.seen.append(self.path)  # type: ignore[attr-defined]
        if self.path == "/api/desktop/focus":
            self._send(b"{}", focus=True)
        else:
            self._send(b"{}")

    def _send(self, body: bytes, *, focus: bool = False) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if focus:
            self.send_header(DESKTOP_FOCUS_HEADER, DESKTOP_FOCUS_MARKER)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: object) -> None:
        return


def _serve(handler: type[http.server.BaseHTTPRequestHandler]) -> tuple[Any, threading.Thread]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.seen = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _stop(server: Any, thread: threading.Thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


def _point_proxy_at(monkeypatch: pytest.MonkeyPatch, proxy: Any) -> None:
    url = f"http://127.0.0.1:{proxy.server_address[1]}"
    monkeypatch.setenv("HTTP_PROXY", url)
    monkeypatch.setenv("http_proxy", url)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)


def test_desktop_loopback_calls_never_reach_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    proxy, proxy_thread = _serve(_RecordingProxy)
    ui, ui_thread = _serve(_LocalUI)
    try:
        _point_proxy_at(monkeypatch, proxy)
        host, port = "127.0.0.1", ui.server_address[1]
        # Without the helper this loopback URL would go through the proxy.
        assert urllib.request.getproxies()["http"].startswith("http://127.0.0.1:")
        assert urllib.request.proxy_bypass(host) is False

        assert focus_first_instance(host, port) is True
        assert [task["id"] for task in fetch_active_tasks(host, port, "secret-token")] == ["task-1"]
        request_run_cancel(host, port, "secret-token")

        assert proxy.seen == []
        assert any("/api/desktop/focus" in path for path in ui.seen)
        assert any("token=secret-token" in path for path in ui.seen)
        assert any("/api/tasks/task-1/cancel" in path for path in ui.seen)
    finally:
        _stop(proxy, proxy_thread)
        _stop(ui, ui_thread)


def test_bypass_http_proxy_restores_no_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("no_proxy", "example.test")
    monkeypatch.setenv("NO_PROXY", "example.test")
    with bypass_http_proxy():
        assert "*" in os.environ["no_proxy"]
        assert "*" in os.environ["NO_PROXY"]
    assert os.environ["no_proxy"] == "example.test"
    assert os.environ["NO_PROXY"] == "example.test"

    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    with bypass_http_proxy():
        assert "*" in os.environ["no_proxy"]
    assert "no_proxy" not in os.environ
    assert "NO_PROXY" not in os.environ
