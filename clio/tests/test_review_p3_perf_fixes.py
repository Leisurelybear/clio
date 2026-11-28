"""Focused regressions for review items O-10/O-11/O-12/O-14/O-15/O-16/O-17."""

from __future__ import annotations

import gc
import io
import json
import os
import signal
import sys
import threading
import types
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from clio.ui.http_server import HTTP_PROTOCOL_VERSION, BoundedThreadingHTTPServer


def _write_registry(path: Path, projects: list[str], mtime_ns: int) -> None:
    path.write_text(json.dumps({"projects": projects}), encoding="utf-8")
    os.utime(path, ns=(mtime_ns, mtime_ns))


class TestO10RegistryCache:
    def test_unchanged_registry_is_parsed_once_and_edits_are_visible(self, tmp_path: Path, monkeypatch):
        from clio.ui.services import project_service

        registry = tmp_path / "projects.json"
        _write_registry(registry, ["first"], 1_000_000_000)

        real_loads = json.loads
        calls: list[Any] = []

        def counting_loads(raw, *args, **kwargs):
            calls.append(raw)
            return real_loads(raw, *args, **kwargs)

        monkeypatch.setattr(project_service.json, "loads", counting_loads)
        monkeypatch.setattr(project_service, "_REGISTRY_CACHE", {})

        assert project_service._read_registry(registry)["projects"] == ["first"]
        assert project_service._read_registry(registry)["projects"] == ["first"]
        assert len(calls) == 1

        _write_registry(registry, ["second"], 2_000_000_000)
        assert project_service._read_registry(registry)["projects"] == ["second"]
        assert len(calls) == 2

    def test_registry_write_invalidates_cache(self, tmp_path: Path, monkeypatch):
        from clio.ui.services import project_service

        registry = tmp_path / "projects.json"
        _write_registry(registry, [], 1_000_000_000)
        monkeypatch.setattr(project_service, "_REGISTRY_CACHE", {})
        monkeypatch.setattr(project_service, "_registry_path", lambda _cfg: registry)

        project_service._add_to_registry(str(tmp_path / "alpha"), None)
        assert project_service._read_registry(registry)["projects"] == [str(tmp_path / "alpha")]


class TestO10VideosPreloadCache:
    def test_selection_preload_cached_by_videos_json_stat(self, tmp_path: Path, monkeypatch):
        from clio.ui.routes import videos

        videos_json = tmp_path / "videos.json"
        videos_json.write_text(json.dumps(["/media/a.mp4"]), encoding="utf-8")
        os.utime(videos_json, ns=(3_000_000_000, 3_000_000_000))
        monkeypatch.setattr(videos, "_SELECTION_PRELOAD", {})
        calls: list[Any] = []
        real_load = videos.load_selected_videos

        def counting_load(proj_dir):
            calls.append(proj_dir)
            return real_load(proj_dir)

        monkeypatch.setattr(videos, "load_selected_videos", counting_load)

        assert videos._load_videos_json_selection(tmp_path) == [Path("/media/a.mp4")]
        assert videos._load_videos_json_selection(tmp_path) == [Path("/media/a.mp4")]
        assert len(calls) == 1

        videos_json.write_text(json.dumps(["/media/b.mp4"]), encoding="utf-8")
        os.utime(videos_json, ns=(4_000_000_000, 4_000_000_000))
        assert videos._load_videos_json_selection(tmp_path) == [Path("/media/b.mp4")]
        assert len(calls) == 2

        videos._invalidate_videos_cache(tmp_path)
        videos._load_videos_json_selection(tmp_path)
        assert len(calls) == 3


class TestO11AtomicSave:
    def test_twenty_saves_only_scan_a_few_times(self, tmp_path: Path, monkeypatch):
        from clio.ui.services import file_service

        scans: list[Any] = []
        monkeypatch.setattr("clio.utils._cleanup_stale_atomic_tmps", lambda path: scans.append(path))
        monkeypatch.setattr("clio.utils._last_atomic_tmp_cleanup", {})

        target = tmp_path / "out.json"
        for index in range(20):
            file_service._save_atomic(target, f"value-{index}".encode())

        assert target.read_bytes() == b"value-19"
        assert len(scans) <= 2, f"expected a few scans, got {len(scans)}"

    def test_primary_is_never_removed_while_backup_is_built(self, tmp_path: Path, monkeypatch):
        from clio.ui.services import file_service

        target = tmp_path / "out.json"
        target.write_bytes(b"old")
        missing_while_copying: list[bool] = []
        real_copy2 = file_service.shutil.copy2

        def guarded_copy(src, dst):
            missing_while_copying.append(not Path(src).exists())
            return real_copy2(src, dst)

        monkeypatch.setattr(file_service.shutil, "copy2", guarded_copy)
        file_service._save_atomic(target, b"new")

        assert target.read_bytes() == b"new"
        assert target.with_suffix(".json.bak").read_bytes() == b"old"
        assert not any(missing_while_copying)


class TestO12Http11:
    def test_handler_advertises_http11(self):
        from clio.ui.handler_factory import _RequestHandler

        assert _RequestHandler.protocol_version == HTTP_PROTOCOL_VERSION == "HTTP/1.1"

    def test_two_requests_on_one_connection(self):
        from clio.ui.handler_factory import _RequestHandler

        class _EchoHandler(_RequestHandler):
            _security_headers = ()

            def do_GET(self):
                self._send_bytes(b"pong", "text/plain")

        server = BoundedThreadingHTTPServer(("127.0.0.1", 0), _EchoHandler, max_workers=2)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]
        try:
            connection = HTTPConnection("127.0.0.1", port, timeout=5)
            for _ in range(2):
                connection.request("GET", "/api/ping")
                response = connection.getresponse()
                assert response.status == 200
                assert response.version == 11
                assert response.read() == b"pong"
            connection.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_static_assets_use_strong_etag_and_public_cache(self, tmp_path: Path):
        from clio.ui.handler_factory import _RequestHandler

        static_dir = tmp_path / "static"
        static_dir.mkdir()
        (static_dir / "app.js").write_text("console.log(1)", encoding="utf-8")

        class _StaticHandler(_RequestHandler):
            _static_dir = static_dir
            _security_headers = ()

        def build(headers):
            with patch.object(_StaticHandler, "__init__", lambda self: None):
                handler = _StaticHandler()  # type: ignore[call-arg]
            handler.wfile = io.BytesIO()
            handler.command = "GET"
            handler.path = "/static/app.js"
            handler.request_version = "HTTP/1.1"
            handler.headers = headers
            return handler

        handler = build({"If-None-Match": None})
        handler._send_static("app.js")
        head = handler.wfile.getvalue().split(b"\r\n\r\n", 1)[0].decode("latin-1")
        assert "HTTP/1.1 200" in head
        assert "Cache-Control: public, max-age=" in head
        assert 'ETag: "' in head
        assert "Content-Length: " in head

        etag = next(line.split(": ", 1)[1] for line in head.splitlines() if line.startswith("ETag: "))
        cached = build({"If-None-Match": etag})
        cached._send_static("app.js")
        cached_head = cached.wfile.getvalue().split(b"\r\n\r\n", 1)[0].decode("latin-1")
        assert "HTTP/1.1 304" in cached_head
        assert cached.wfile.getvalue().endswith(b"\r\n\r\n")


class TestO14FilterFallback:
    def test_has_filter_parses_ffmpeg_filters_output(self, monkeypatch):
        import clio.compress as compress

        monkeypatch.setattr(compress, "_FILTER_CACHE", {})
        output = SimpleNamespace(stdout="Filters:\n T.C. zscale         Z->? ...\n T.C. scale          A->A ...\n")
        monkeypatch.setattr(compress, "run_subprocess", lambda *_a, **_k: output)

        assert compress.has_filter("ffmpeg", "zscale") is True
        assert compress.has_filter("ffmpeg", "scale") is True
        assert compress.has_filter("ffmpeg", "libvmaf") is False

    def test_missing_zscale_falls_back_with_one_warning(self, monkeypatch, tmp_path: Path, capsys):
        import clio.compress as compress

        src = tmp_path / "input.mp4"
        src.write_bytes(b"\x00" * 1000)
        out = tmp_path / "out.mp4"
        monkeypatch.setattr(compress, "resolve_binary", lambda *_a: "ffmpeg")
        monkeypatch.setattr(compress, "get_duration_sec", lambda *_a: 60.0)
        monkeypatch.setattr(compress, "_is_hdr_source", lambda *_a: True)
        monkeypatch.setattr(compress, "has_filter", lambda *_a: False)

        def fake_run(args, *_a, **_k):
            Path(args[-1]).write_bytes(b"\x00" * 2000)

        monkeypatch.setattr(compress, "run_ffmpeg", fake_run)
        assert compress.compress_video(src, out, _compress_config()) == out

        stdout = capsys.readouterr().out
        assert stdout.count("zscale/tonemap") == 1
        assert "zscale=t=linear" not in stdout
        assert "format=yuv420p" in stdout


def _compress_config():
    from types import SimpleNamespace

    return SimpleNamespace(
        paths=SimpleNamespace(ffmpeg="ffmpeg", ffprobe="ffprobe"),
        compress=SimpleNamespace(
            target_size_mb=5,
            max_width=640,
            fps=15,
            codec="libx264",
            remove_audio=True,
            crf=23,
            min_video_kbps=800,
            max_video_kbps=8000,
        ),
    )


class TestO15NativeConfirm:
    def test_prefers_pywebview_dialog(self, monkeypatch):
        import clio.desktop.app as app

        calls: list[Any] = []
        fake = types.ModuleType("webview")

        def confirm(title, message):
            calls.append((title, message))
            return True

        setattr(fake, "create_confirmation_dialog", confirm)  # noqa: B010 - ModuleType attrs
        monkeypatch.setitem(sys.modules, "webview", fake)
        monkeypatch.delitem(sys.modules, "tkinter", raising=False)

        assert app._ask_yes_no("Clio", "Continue?") is True
        assert calls == [("Clio", "Continue?")]

    def test_dialog_error_defaults_to_no_exit(self, monkeypatch):
        import clio.desktop.app as app

        fake = types.ModuleType("webview")

        def fail(*_a):
            raise RuntimeError("no window")

        setattr(fake, "create_confirmation_dialog", fail)  # noqa: B010 - ModuleType attrs
        monkeypatch.setitem(sys.modules, "webview", fake)
        fake_tk = types.ModuleType("tkinter")
        setattr(fake_tk, "Tk", MagicMock(side_effect=RuntimeError("headless")))  # noqa: B010
        monkeypatch.setitem(sys.modules, "tkinter", fake_tk)

        assert app._ask_yes_no("Clio", "Quit?") is False


class TestO16SignalHandling:
    def test_handler_only_sets_event(self, monkeypatch):
        import clio.shutdown as shutdown

        monkeypatch.setattr(shutdown, "_shutdown_event", threading.Event())
        monkeypatch.setattr(shutdown, "_shutdown_signum", None)
        with (
            patch.object(shutdown, "before_stop") as cleanup,
            patch.object(shutdown.os, "kill") as kill,
            patch.object(shutdown.os, "_exit") as hard_exit,
        ):
            shutdown._signal_handler(int(signal.SIGTERM), None)
            assert shutdown._shutdown_event.is_set()
            cleanup.assert_not_called()
            kill.assert_not_called()
            hard_exit.assert_not_called()

    def test_signal_runs_bounded_cleanup_then_exits(self, monkeypatch):
        import clio.shutdown as shutdown

        event = threading.Event()
        exited = threading.Event()
        codes: list[int] = []
        monkeypatch.setattr(shutdown, "_hooks_installed", False)
        monkeypatch.setattr(shutdown, "_shutdown_event", event)
        monkeypatch.setattr(shutdown, "_shutdown_signum", None)

        def fake_exit_after_cleanup(signum: int) -> None:
            codes.append(signum)
            exited.set()

        with (
            patch.object(shutdown.atexit, "register"),
            patch.object(shutdown.signal, "signal"),
            patch.object(shutdown, "_exit_after_cleanup", fake_exit_after_cleanup),
            patch.object(shutdown, "before_stop") as cleanup,
        ):
            shutdown.install_hooks()
            shutdown._signal_handler(int(signal.SIGTERM), None)
            assert exited.wait(timeout=3.0), "signal cleanup did not finish in time"
            cleanup.assert_called_once()
        assert codes == [int(signal.SIGTERM)]


class TestO17WeakLocks:
    def test_missing_cancel_does_not_grow_task_locks(self, tmp_path: Path):
        from clio.task_center.manager import TaskManager
        from clio.task_center.store import TaskNotFoundError

        store = MagicMock()
        store.require.side_effect = TaskNotFoundError("missing")
        manager = TaskManager(store, recover_on_start=False)
        initial = len(manager._task_locks)

        for _ in range(10_000):
            with pytest.raises(TaskNotFoundError):
                manager.request_cancel("does-not-exist")

        assert len(manager._task_locks) == initial

    def test_path_locks_are_weak(self, tmp_path: Path, monkeypatch):
        import clio.utils as utils

        monkeypatch.setattr(utils, "_PATH_WRITE_LOCKS", utils.weakref.WeakValueDictionary())
        target = tmp_path / "weak.json"

        def make_lock() -> None:
            utils.path_write_lock(target)

        make_lock()
        gc.collect()
        assert str(target.resolve()) not in utils._PATH_WRITE_LOCKS
