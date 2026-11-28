# clio/desktop/app.py
"""pywebview host entry: start localhost UI server, open native window, js_api pickers."""

from __future__ import annotations

import contextlib
import os
import secrets
import sys
from collections.abc import Callable
from pathlib import Path

from clio.desktop.server_host import fetch_active_tasks, request_run_cancel
from clio.desktop.single_instance import (
    focus_first_instance,
    is_web_running,
    read_lock,
    remove_lock,
    write_lock,
)
from clio.i18n import t
from clio.ui.server import set_desktop_focus_callback

PYTEST_GUI_OVERRIDE = "CLIO_ALLOW_DESKTOP_UNDER_PYTEST"


def _reject_real_webview_under_pytest() -> None:
    """Fail fast instead of opening a real GUI during pytest.

    Tests that exercise the desktop host install a fake ``webview`` module
    (no ``__file__``). A real installed package has ``__file__``; launching it
    inside pytest would create orphan windows and block the test run.
    """
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        return
    if os.environ.get(PYTEST_GUI_OVERRIDE) == "1":
        return
    module = sys.modules.get("webview")
    if module is not None and not getattr(module, "__file__", None):
        return
    raise RuntimeError(
        "Refusing to start the real pywebview UI while running under pytest. "
        "Inject a fake 'webview' module in the test, or set "
        f"{PYTEST_GUI_OVERRIDE}=1 for an intentional GUI test."
    )


def _ask_yes_no(title: str, message: str) -> bool:
    """Show a native confirmation dialog, failing closed when it cannot be shown.

    pywebview's dialog is preferred: tkinter must run on the main thread and
    crashes on macOS when invoked from the pywebview js_api worker (O-15).
    A dialog that cannot be displayed must never default to quitting/exiting.
    """
    try:
        import webview

        create_dialog = getattr(webview, "create_confirmation_dialog", None)
        if callable(create_dialog):
            return bool(create_dialog(title, message))
    except Exception:  # noqa: BLE001 - no pywebview window / unavailable dialog
        pass
    if sys.platform == "darwin":
        # Never touch Tk from a non-main thread on macOS.
        return False
    try:
        from tkinter import Tk, messagebox

        root = Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        try:
            return bool(messagebox.askyesno(title, message, parent=root))
        finally:
            root.destroy()
    except Exception:  # noqa: BLE001 - native dialog backends raise platform-specific failures
        return False


def _confirm_web_continue() -> bool:
    """Ask the user whether to launch the desktop app while the web UI is running."""
    return _ask_yes_no("Clio", t("desktop.web_running_confirm"))


def _confirm_quit() -> bool:
    """Native confirm dialog. Returns True (quit) only when the user confirms."""
    return _ask_yes_no(t("desktop.quit_title"), t("desktop.quit_confirm"))


def _show_window_start_error(error: Exception) -> None:
    """Show a clear dialog when the native window fails to open (B-3).

    The most common cause on Windows 10 is a missing WebView2 Runtime, so the
    message leads with that; the actual exception text is appended in case the
    failure is something else (port clash, pythonnet load error, ...).
    """
    detail = f"{type(error).__name__}: {error}" if str(error) else type(error).__name__
    message = t("desktop.window_start_error", {"detail": detail})
    try:
        from tkinter import Tk, messagebox

        root = Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        try:
            messagebox.showerror(t("desktop.window_start_error_title"), message)
        finally:
            root.destroy()
    except Exception:  # noqa: BLE001 — headless/CI fallback: never block startup
        print(t("desktop.window_start_error_title") + ":", message)


def _handle_closing(
    host: str,
    port: int,
    token: str = "",
    confirm_quit: Callable[[], bool] | None = None,
) -> bool:
    """Close policy: abort close while a run is active unless the user confirms.

    Returns True to allow the window to close, False to cancel the close request.
    """
    if confirm_quit is None:
        confirm_quit = _confirm_quit
    active_tasks = fetch_active_tasks(host, port, token)
    if active_tasks:
        if not confirm_quit():
            return False
        request_run_cancel(host, port, token)
    return True


def resolve_desktop_config_path(argv: list[str] | None, config_path: str | Path | None) -> Path:
    """Resolve the config file for a desktop launch.

    Precedence:
    1. explicit ``config_path`` (CLI ``desktop`` subcommand already parsed ``-c``)
    2. ``-c/--config`` in raw argv (details: double-click / Finder / shortcut launches
       pass undocumented args; README-desktop documents ``clio.exe -c path``)
    3. ``config.yaml`` in the process CWD when it already exists (dev-tree behavior)
    4. platform-standard config dir (Windows ``%APPDATA%\\Clio``, macOS
       ``~/Library/Application Support/Clio``, Linux ``~/.config/clio``) — so a
       launch from Finder / install dir never scatters config into an arbitrary
       or read-only working directory.
    """
    if config_path is not None and str(config_path).strip():
        return Path(config_path)

    args = list(argv or [])
    for i, arg in enumerate(args):
        if arg in ("-c", "--config") and i + 1 < len(args):
            return Path(args[i + 1])
        if arg.startswith("--config="):
            return Path(arg.split("=", 1)[1])

    cwd_cfg = Path("config.yaml")
    if cwd_cfg.is_file():
        return cwd_cfg

    return platform_config_dir() / "config.yaml"


def platform_config_dir() -> Path:
    """Platform-standard user config dir where Clio keeps config.yaml by default."""
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
        return base / "Clio"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Clio"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    return Path(xdg) / "clio" if xdg else (Path.home() / ".config" / "clio")


def main(
    argv: list[str] | None = None,
    config_path: str | Path | None = None,
) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    config_path = resolve_desktop_config_path(argv, config_path)

    from clio.config import load_config
    from clio.desktop.api import DesktopApi
    from clio.desktop.server_host import start_server, stop_server
    from clio.i18n import set_active_locale
    from clio.log import setup_logging

    cfg_file = config_path if config_path.is_file() else None
    cfg = load_config(str(config_path))
    set_active_locale(cfg.ui.language)
    # load_config auto-creates config.yaml from the bundled example when missing
    # (R-040 B-1). Re-resolve cfg_file so start_server receives the real path;
    # passing None made every /api/config/* GET return HTTP 500.
    if cfg_file is None and config_path.is_file():
        cfg_file = config_path
    config_dir = config_path.parent.resolve()

    setup_logging(cfg.paths.logs_dir, retention_days=cfg.server.log_retention_days)

    # Single instance: if another instance is already running, focus it and exit.
    # The lock payload carries a per-launch random token so only the owning
    # instance can remove it after its server and worker threads have stopped
    # (a stale takeover must not delete a lock that now belongs to a live app).
    instance_token = secrets.token_hex(16)
    lock = read_lock(config_dir)
    lock_port = lock.get("port") if lock else None
    if isinstance(lock_port, int) and not isinstance(lock_port, bool) and focus_first_instance("127.0.0.1", lock_port):
        print(t("desktop.already_running"))
        return 0

    # Web UI (serve) on the default port: let the user choose before launching.
    if is_web_running() and not _confirm_web_continue():
        return 0

    _reject_real_webview_under_pytest()
    handle = start_server(
        cfg,
        config_path=cfg_file,
        host="127.0.0.1",
        port=0,
        api_token=None,
    )
    # Inject the per-launch token so the webview page auto-captures it
    # (clio/ui/static/src/main.js reads ?token= into sessionStorage).
    url = f"http://{handle.host}:{handle.port}/?token={handle.token}"
    try:
        import webview

        api = DesktopApi(config_dir)
        try:
            window = webview.create_window(
                "Clio",
                url,
                js_api=api,
                width=1280,
                height=800,
                text_select=True,
            )
            if window is None:
                raise RuntimeError("pywebview did not create a window")
            api.bind_window(window)
        except Exception as e:  # noqa: BLE001 — WebView2 runtime missing is the common cause
            _show_window_start_error(e)
            return 1

        # Register focus callback for later desktop launches (single instance).
        def _focus_window() -> None:
            window.restore()
            window.show()

        set_desktop_focus_callback(_focus_window)
        write_lock(config_dir, handle.port, os.getpid(), token=instance_token)

        # Close policy (Task 12): cancel active run before closing the window.
        def _on_closing() -> bool:
            return _handle_closing(handle.host, handle.port, handle.token)

        def _on_closed() -> None:
            """Closed event: stop the server.
            Stop is also performed in finally (after webview.start() returns) to ensure
            cleanup even if create_window/start() raised before registering the event.
            """
            pass  # stop handled by finally

        with contextlib.suppress(Exception):  # event API may differ by version
            window.events.closing += _on_closing
        with contextlib.suppress(Exception):  # event API may differ by version
            window.events.closed += _on_closed
        try:
            webview.start()
        except Exception as e:  # noqa: BLE001 — WebView2 runtime missing is the common cause
            _show_window_start_error(e)
            return 1
    finally:
        stop_server(handle)
        remove_lock(config_dir, token=instance_token)
    return 0
