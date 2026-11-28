"""Security regressions: mount-root browsing and path-writing endpoints."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from clio.ui.routes import fs
from clio.ui.routes.projects import handle_post_project_add, handle_post_project_create, handle_put_project
from clio.ui.routes.videos import handle_put_videos_selected


@pytest.fixture
def isolated_roots(monkeypatch, tmp_path):
    """Use tmp_path as the only writable root with POSIX mount semantics."""
    monkeypatch.setattr(fs.sys, "platform", "linux")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(fs, "allowed_roots", lambda config=None: [tmp_path.resolve()])
    return tmp_path


def _outside_root(tmp_path: Path) -> Path:
    outside = tmp_path.parent / f"outside-{tmp_path.name}"
    outside.mkdir(exist_ok=True)
    return outside


@pytest.mark.parametrize(
    ("platform", "mount"),
    [("darwin", "/Volumes"), ("linux", "/media")],
)
def test_allowed_roots_include_platform_mounts_and_configured_roots(monkeypatch, tmp_path, platform, mount):
    monkeypatch.setattr(fs.sys, "platform", platform)
    extra = tmp_path / "configured"
    monkeypatch.setenv(fs.ALLOWED_ROOTS_ENV, str(extra))

    roots = fs.allowed_roots(SimpleNamespace(server=SimpleNamespace(allowed_roots=[str(tmp_path / "from_config")])))

    assert Path.home() in roots
    assert Path(mount) in roots
    assert extra in roots
    assert (tmp_path / "from_config") in roots
    assert Path("/etc") not in roots


def test_posix_mount_paths_allowed_and_system_dirs_denied(monkeypatch):
    monkeypatch.setattr(fs.sys, "platform", "linux")
    assert fs._is_allowed_path(Path("/media/USB/trip.mp4")) is True
    assert fs._is_allowed_path(Path("/mnt/nas/clip.mov")) is True
    assert fs._is_allowed_path(Path("/etc/passwd")) is False


def test_browse_mount_root_succeeds_and_system_dir_is_denied(isolated_roots):
    mount_root = isolated_roots / "media_mount"
    mount_root.mkdir()
    (mount_root / "clip.mp4").write_bytes(b"video")
    handler = MagicMock()
    handler.config_path = None
    handler.project_dir = isolated_roots

    handle_get = fs.handle_get_fs_entries
    handle_get(handler, {"path": [str(mount_root)], "kind": ["video"], "scope": ["config"]})
    payload = handler._send_json.call_args.args[0]
    assert [entry["name"] for entry in payload["files"]] == ["clip.mp4"]
    assert handler._send_json.call_args.args[1:] == ()

    handler._send_json.reset_mock()
    handle_get(handler, {"path": ["/etc"], "kind": ["any"], "scope": ["config"]})
    handler._send_json.assert_called_once_with({"error": "access denied"}, 403)


def test_project_create_rejects_outside_path(isolated_roots):
    outside = _outside_root(isolated_roots)
    handler = MagicMock()
    handler.config_path = isolated_roots / "config.yaml"
    handler.__class__._config_cache = MagicMock()

    handle_post_project_create(handler, {"name": "Outside", "project_dir": str(outside)})

    handler._send_json.assert_called_once_with({"ok": False, "error": "access denied"}, 403)
    assert not (outside / "project.json").exists()


def test_project_add_rejects_outside_path(isolated_roots):
    outside = _outside_root(isolated_roots)
    handler = MagicMock()
    handler.config_path = isolated_roots / "config.yaml"

    handle_post_project_add(handler, {"project_dir": str(outside)})

    handler._send_json.assert_called_once_with({"ok": False, "error": "access denied"}, 403)
    assert not (outside / "project.json").exists()


def test_put_project_rejects_outside_path(isolated_roots):
    outside = _outside_root(isolated_roots)
    handler = MagicMock()
    handler._resolve_project_dir.return_value = outside
    handler.config_path = isolated_roots / "config.yaml"

    handle_put_project(handler, {}, {"name": "Outside"})

    handler._send_json.assert_called_once_with({"ok": False, "error": "access denied"}, 403)
    assert not (outside / "project.json").exists()


def test_put_videos_selected_rejects_outside_path(isolated_roots):
    proj_dir = isolated_roots / "project"
    proj_dir.mkdir()
    outside = _outside_root(isolated_roots)
    outside_video = outside / "clip.mp4"
    outside_video.write_bytes(b"video")
    inside_video = isolated_roots / "inside.mp4"
    inside_video.write_bytes(b"video")
    handler = MagicMock()
    handler.config_path = isolated_roots / "config.yaml"
    handler._resolve_project_dir.return_value = proj_dir

    handle_put_videos_selected(handler, {}, {"videos": [str(outside_video)]})

    handler._send_json.assert_called_once_with({"ok": False, "error": "access denied"}, 403)
    assert not (proj_dir / "videos.json").exists()

    handler._send_json.reset_mock()
    handle_put_videos_selected(
        handler,
        {},
        {"videos": [str(inside_video)], "candidates": [str(outside_video)]},
    )
    handler._send_json.assert_called_once_with({"ok": False, "error": "access denied"}, 403)
    assert not (proj_dir / "videos.json").exists()
