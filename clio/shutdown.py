from __future__ import annotations

import atexit
import os
import signal
import subprocess
import sys
import threading
from contextlib import suppress

from clio.i18n import t

_STREAM_ERRORS = (OSError, ValueError, RuntimeError)
_PROCESS_ERRORS = (OSError, subprocess.SubprocessError)

_running_processes: list[subprocess.Popen] = []
_processes_lock = threading.Lock()

_hooks_installed = False
_called = False
_called_lock = threading.Lock()

# Signal handlers must never block: they only record the signal and wake a
# dedicated cleanup thread (O-16).
_shutdown_event = threading.Event()
_shutdown_signum: int | None = None
_shutdown_watcher_thread: threading.Thread | None = None


def _sprint(msg: str) -> None:
    """Print a shutdown message without ever raising.

    - UnicodeEncodeError (e.g. Windows cp1252 console) → fall back to a
      lossy re-encode.
    - OSError (stdout already closed during interpreter shutdown) → give up
      silently; raising here would surface as "Exception ignored" and flip the
      process exit code to 120.
    - Always flush right away so nothing stays buffered: at interpreter exit
      CPython flushes stdout *after* fd 1 is closed, and any leftover buffered
      bytes turn into `OSError: Bad file descriptor` + exit code 120.
    """
    try:
        print(msg)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, "encoding", None) or "utf-8"
        try:
            print(msg.encode(enc, errors="replace").decode(enc))
        except _STREAM_ERRORS:
            return
    except OSError:
        return
    try:
        flush = getattr(sys.stdout, "flush", None)
        if flush is not None:
            flush()
    except _STREAM_ERRORS:
        pass


def register_process(proc: subprocess.Popen) -> None:
    with _processes_lock:
        _running_processes.append(proc)


def unregister_process(proc: subprocess.Popen) -> None:
    with _processes_lock, suppress(ValueError):
        _running_processes.remove(proc)


def before_stop() -> None:
    global _called
    with _called_lock:
        if _called:
            return
        _called = True

    _sprint(t("shutdown.start"))
    had_error = False

    try:
        procs: list[subprocess.Popen] = []
        with _processes_lock:
            procs = list(_running_processes)
            _running_processes.clear()

        if procs:
            alive = [p for p in procs if p.poll() is None]
            if alive:
                _sprint(t("shutdown.terminating", {"count": len(alive)}))
            for proc in alive:
                pid = proc.pid
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                    _sprint(t("shutdown.terminated", {"pid": pid}))
                except _PROCESS_ERRORS:
                    try:
                        proc.kill()
                        proc.wait()
                        _sprint(t("shutdown.killed", {"pid": pid}))
                    except _PROCESS_ERRORS:
                        _sprint(t("shutdown.terminate_failed", {"pid": pid}))

        try:
            from clio.ai.factory import _clear_provider_cache

            _clear_provider_cache()
            _sprint(t("shutdown.pool_closed"))
        except Exception:  # noqa: BLE001 - shutdown cleanup must continue after provider failures
            had_error = True

        with suppress(OSError, ValueError, RuntimeError):
            sys.stdout.flush()
        with suppress(OSError, ValueError, RuntimeError):
            sys.stderr.flush()
    except Exception as e:  # noqa: BLE001 - atexit must not propagate cleanup failures
        had_error = True
        _sprint(t("shutdown.cleanup_error", {"detail": e}))

    _sprint(t("shutdown.done") if not had_error else t("shutdown.done_with_errors"))


def reset_stop_flag() -> None:
    """Reset the _called flag (for testing or after a failed shutdown)."""
    global _called
    with _called_lock:
        _called = False


def _signal_handler(signum, frame) -> None:
    """Record the signal only — all blocking cleanup happens off-handler."""
    global _shutdown_signum
    del frame
    if _shutdown_signum is None:
        _shutdown_signum = int(signum)
    _shutdown_event.set()


def _exit_after_cleanup(signum: int) -> None:
    """Terminate promptly once cleanup finished (bounded, no further waits)."""
    run_exitfuncs = getattr(atexit, "_run_exitfuncs", None)
    if callable(run_exitfuncs):
        with suppress(Exception):
            run_exitfuncs()
    os._exit(128 + int(signum))


def _shutdown_watcher_loop() -> None:
    """Perform cleanup once a signal wakes the handler's event."""
    _shutdown_event.wait()
    try:
        before_stop()
    finally:
        signum = _shutdown_signum if isinstance(_shutdown_signum, int) else 15
        _exit_after_cleanup(signum)


def install_hooks() -> None:
    global _hooks_installed, _shutdown_watcher_thread
    if _hooks_installed:
        return
    _hooks_installed = True
    atexit.register(before_stop)
    signals = [signal.SIGTERM, signal.SIGINT]
    if os.name == "nt":
        sigbreak = getattr(signal, "SIGBREAK", None)
        if sigbreak is not None:
            signals.append(sigbreak)
    for signum in signals:
        with suppress(ValueError, OSError):
            signal.signal(signum, _signal_handler)
    _shutdown_watcher_thread = threading.Thread(
        target=_shutdown_watcher_loop,
        name="clio-shutdown",
        daemon=True,
    )
    _shutdown_watcher_thread.start()
