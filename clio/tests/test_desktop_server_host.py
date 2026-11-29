# clio/tests/test_desktop_server_host.py
from __future__ import annotations

import time
import urllib.error
import urllib.request
from typing import Any

from clio.config import AppConfig
from clio.desktop.server_host import start_server, stop_server

# urllib reads system proxy settings on macOS (_scproxy); a cached global
# opener can therefore send loopback traffic to a proxy that refuses the
# connection. An opener with an empty proxy map cannot proxy at all.
_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_READY_TIMEOUT_SEC = 3.0


def _open_when_ready(url: str, *, timeout: float) -> Any:
    """Retry only transport-level refusals while the server thread warms up."""
    deadline = time.monotonic() + _READY_TIMEOUT_SEC
    while True:
        try:
            return _LOOPBACK_OPENER.open(url, timeout=timeout)
        except urllib.error.HTTPError:
            raise  # A real HTTP status is an assertion, never a readiness signal.
        except urllib.error.URLError as error:
            if not isinstance(error.reason, ConnectionRefusedError) or time.monotonic() >= deadline:
                raise
            time.sleep(0.1)


def test_start_server_binds_loopback_and_serves(loaded_config: AppConfig, monkeypatch):
    # Keep startup light: skip index scan that can touch disk heavily.
    monkeypatch.setattr(
        "clio.desktop.server_host.auto_reindex_if_needed",
        lambda cfg: False,
    )
    handle = start_server(
        loaded_config,
        config_path=None,
        host="127.0.0.1",
        port=0,
        api_token=None,
    )
    try:
        assert handle.host == "127.0.0.1"
        assert handle.port > 0
        assert handle.token and len(handle.token) >= 16
        url = f"http://{handle.host}:{handle.port}/"
        with _open_when_ready(url, timeout=3) as resp:
            assert resp.status == 200
            body = resp.read()
            assert b"html" in body.lower() or b"<!doctype" in body.lower() or len(body) > 0
        with _open_when_ready(f"{url}api/tasks?token={handle.token}", timeout=3) as resp:
            assert resp.status == 200
    finally:
        stop_server(handle)
