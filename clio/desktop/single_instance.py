# clio/desktop/single_instance.py
"""Single-instance coordination for the desktop shell.

A JSON lock file (``clio.lock``) in the config dir records the first
instance's server port. A second instance decides liveness by POSTing the
focus endpoint and checking for a fixed Clio marker in the response headers;
an unrelated service on the same port (or a connection error) means the lock
is stale and can be taken over. PID checks are deliberately avoided because
os.kill(pid, 0) is unreliable on Windows.
"""

from __future__ import annotations

import json
import os
import secrets
import urllib.error
import urllib.request
from pathlib import Path

from clio._constants import DESKTOP_FOCUS_HEADER, DESKTOP_FOCUS_MARKER
from clio.ai.client import open_loopback
from clio.instance_probe import probe_web_ui

LOCK_FILENAME = "clio.lock"
WEB_PORT = 8765


def lock_path(config_dir: Path) -> Path:
    return Path(config_dir) / LOCK_FILENAME


def read_lock(config_dir: Path) -> dict | None:
    p = lock_path(config_dir)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    port = data.get("port")
    if not isinstance(port, int) or isinstance(port, bool):
        return None
    return data


def write_lock(config_dir: Path, port: int, pid: int, token: str | None = None) -> str:
    """Atomically write the single-instance lock owned by this launch.

    ``token`` is a per-launch random secret. When omitted one is generated and
    returned so the caller can later remove *only its own* lock (see
    ``remove_lock``). Direct ``os.replace`` makes the write atomic: a second
    instance either reads the old payload or the new one, never a truncation
    mid-write.
    """
    config_dir = Path(config_dir)
    config_dir.mkdir(parents=True, exist_ok=True)
    token = token or secrets.token_hex(16)
    payload = (
        json.dumps(
            {"port": int(port), "pid": int(pid), "token": token},
            ensure_ascii=False,
        )
        + "\n"
    )

    tmp = lock_path(config_dir).with_name(f".{LOCK_FILENAME}.{os.getpid()}.tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, lock_path(config_dir))
    return token


def owns_lock(config_dir: Path, token: str) -> bool:
    """True when the on-disk lock was created by the launch that owns ``token``."""
    data = read_lock(config_dir)
    if data is None:
        return False
    return data.get("token") == token


def remove_lock(config_dir: Path, token: str | None = None) -> bool:
    """Remove the lock file, but only when the caller owns it.

    ``token`` must be the instance id returned by ``write_lock``. Without a
    matching token the current lock (possibly belonging to a *newer* launch
    after a stale takeover) is left untouched. Returns True when the file was
    actually removed.
    """
    p = lock_path(config_dir)
    if not p.exists():
        return False
    if token is not None and not owns_lock(config_dir, token):
        return False
    try:
        p.unlink()
        return True
    except OSError:
        return False


def _has_focus_marker(response: object) -> bool:
    """Only a Clio focus endpoint sends the agreed handshake header."""
    headers = getattr(response, "headers", None)
    if headers is None:
        return False
    get = getattr(headers, "get", None)
    if not callable(get):
        return False
    return str(get(DESKTOP_FOCUS_HEADER, "")).strip() == DESKTOP_FOCUS_MARKER


def focus_first_instance(host: str, port: int, timeout: float = 3.0) -> bool:
    """Ask the first instance to focus its window.

    Returns True only for a 200 response carrying Clio's focus marker (a 5xx
    from the real endpoint also counts while its window is starting up). An
    unrelated 200 service on the lock port, a connection error or a stale lock
    all return False.
    """
    try:
        req = urllib.request.Request(
            f"http://{host}:{port}/api/desktop/focus",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with open_loopback(req, timeout=timeout) as resp:
            return resp.status == 200 and _has_focus_marker(resp)
    except urllib.error.HTTPError as exc:
        return _has_focus_marker(exc)
    except OSError:
        return False


def is_web_running(host: str = "127.0.0.1", port: int = WEB_PORT, timeout: float = 2.0) -> bool:
    """Return True when the web UI (``serve``) is already up on the default port."""
    return probe_web_ui(host, port, timeout) == "clio"
