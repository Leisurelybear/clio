"""Authenticated filesystem browsing and reveal route handlers."""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from clio.ui.handler_protocol import HandlerProtocol

from clio._constants import VIDEO_EXTENSIONS
from clio.ui.services.file_service import _list_drives
from clio.ui.services.network_service import (
    list_network_servers,
    list_network_shares,
    normalize_network_server,
)

# ── security: restrict file-system browsing to known-safe roots ──


# Operator-controlled environment override, useful before a config field exists.
ALLOWED_ROOTS_ENV = "CLIO_ALLOWED_ROOTS"


def _configured_root_values(config: Any) -> list[Any]:
    """Collect extra roots from config objects and the environment."""
    values: list[Any] = []
    owners: list[Any] = [config]
    for attr in ("server", "ui", "paths"):
        owner = getattr(config, attr, None)
        if owner is not None and not isinstance(owner, (str, bytes, Path)):
            owners.append(owner)
    for owner in owners:
        for attr in ("allowed_roots", "extra_allowed_roots"):
            value = getattr(owner, attr, None)
            if isinstance(value, (str, Path)):
                value = [value]
            if isinstance(value, (list, tuple, set, frozenset)):
                values.extend(item for item in value if isinstance(item, (str, Path)))
    env_value = os.environ.get(ALLOWED_ROOTS_ENV, "")
    if env_value:
        values.extend(part for part in env_value.split(os.pathsep) if part.strip())
    return values


def allowed_roots(config: Any | None = None) -> list[Path]:
    """Return the filesystem roots reachable from the UI.

    Home is always writable, plus the platform mount points where removable
    media appears: /Volumes on macOS, /media and /mnt on Linux. Windows drive
    letters and UNC shares stay allowed (handled in ``is_path_allowed``).
    Operators may append roots via ``server.allowed_roots`` in config, a
    top-level ``allowed_roots`` key, or ``CLIO_ALLOWED_ROOTS`` (path separated).
    System directories such as /etc are never included by default.
    """
    roots: list[Path] = [Path.home()]
    if sys.platform == "darwin":
        roots.append(Path("/Volumes"))
    elif sys.platform == "linux":
        roots.extend((Path("/media"), Path("/mnt")))
    for raw in _configured_root_values(config):
        try:
            roots.append(Path(raw).expanduser().resolve())
        except (OSError, ValueError, TypeError):
            continue
    seen: set[str] = set()
    unique: list[Path] = []
    for root in roots:
        key = str(root)
        if key not in seen:
            seen.add(key)
            unique.append(root)
    return unique


def is_path_allowed(
    resolved: PurePath,
    *,
    config: Any | None = None,
    extra_roots: tuple[Path, ...] | list[Path] = (),
) -> bool:
    """Whether *resolved* lies under one of the allowed roots."""
    roots = list(allowed_roots(config)) + [Path(root) for root in extra_roots]
    for root in roots:
        try:
            if resolved == root or resolved.is_relative_to(root):
                return True
        except (ValueError, OSError, TypeError):
            continue
    if sys.platform == "win32":
        # Drive letters (C:\..., D:\GoPro\...) and UNC shares (\\nas\video)
        return bool(getattr(resolved, "drive", ""))
    return False


def _is_allowed_path(
    resolved: PurePath,
    *,
    config: Any | None = None,
    extra_roots: tuple[Path, ...] | list[Path] = (),
) -> bool:
    """Backwards-compatible name for :func:`is_path_allowed`."""
    return is_path_allowed(resolved, config=config, extra_roots=extra_roots)


def handler_roots(handler: Any) -> tuple[Any | None, list[Path]]:
    """Effective config and trusted extra roots for a request handler.

    The directory holding the global config file is operator-controlled (it
    comes from the CLI, never from an HTTP body), so projects stored beside it
    stay browsable even when they are outside the home directory.
    """
    config: Any | None = None
    getter = getattr(handler, "_get_config", None)
    if callable(getter):
        try:
            config = getter()
        except Exception:  # noqa: BLE001 - config lookup is best-effort here
            config = None
    extra: list[Path] = []
    config_path = getattr(handler, "config_path", None)
    if isinstance(config_path, (str, Path)) and str(config_path).strip():
        with contextlib.suppress(OSError, ValueError):
            extra.append(Path(config_path).expanduser().resolve().parent)
    return config, extra


def is_handler_path_allowed(handler: Any, raw: str | Path) -> bool:
    """Resolve a client-supplied path and check it against the shared roots."""
    config, extra = handler_roots(handler)
    try:
        resolved = Path(raw).expanduser().resolve()
    except (OSError, ValueError, TypeError):
        return False
    return is_path_allowed(resolved, config=config, extra_roots=extra)


def _browse_parent(resolved: PurePath) -> str | None:
    """Return the parent path, or the drive list marker for a Windows root."""
    parent = resolved.parent
    if parent != resolved:
        return str(parent)
    if sys.platform == "win32" and resolved.drive:
        return ""
    return None


def _browse_base_dir(handler: HandlerProtocol, qs: dict[str, Any], scope: str) -> Path:
    if scope == "project":
        return handler._resolve_project_dir(qs).expanduser().resolve()
    config_path = handler.config_path
    return (config_path.parent if config_path is not None else handler.project_dir).expanduser().resolve()


def _entry_matches_kind(path: Path, kind: str) -> bool:
    if kind == "video":
        return path.suffix.lower() in VIDEO_EXTENSIONS
    if kind == "exe":
        if sys.platform == "win32":
            return path.suffix.lower() == ".exe"
        return os.access(path, os.X_OK)
    return True


def handle_get_fs_entries(handler: HandlerProtocol, qs: dict[str, Any]) -> None:
    """List selectable directories and files for the in-app picker."""
    config, extra_roots = handler_roots(handler)
    raw_path = (qs.get("path", [""])[0] or "").strip()
    kind = (qs.get("kind", ["any"])[0] or "any").strip().lower()
    scope = (qs.get("scope", ["project"])[0] or "project").strip().lower()
    if kind not in {"any", "video", "exe"}:
        return handler._send_json({"error": "invalid file kind"}, 400)
    if scope not in {"config", "project"}:
        return handler._send_json({"error": "invalid path scope"}, 400)

    if not raw_path and sys.platform == "win32":
        drives = _list_drives()
        return handler._send_json(
            {
                "path": "",
                "dirs": [{"name": drive, "path": drive} for drive in drives],
                "files": [],
                "parent": None,
                "is_drive_list": True,
            }
        )

    try:
        selected_path: str | None = None
        if raw_path:
            requested = Path(raw_path).expanduser()
            if not requested.is_absolute():
                requested = _browse_base_dir(handler, qs, scope) / requested
            resolved = requested.resolve()
        else:
            try:
                base = _browse_base_dir(handler, qs, scope)
            except (OSError, ValueError):
                base = Path.home()
            resolved = (
                base
                if base.is_dir() and _is_allowed_path(base, config=config, extra_roots=extra_roots)
                else Path.home()
            )
            resolved = resolved.resolve()
        if resolved.is_file():
            selected_path = str(resolved)
            resolved = resolved.parent
        if not _is_allowed_path(resolved, config=config, extra_roots=extra_roots):
            return handler._send_json({"error": "access denied"}, 403)
        if not resolved.is_dir():
            return handler._send_json({"error": "not a directory"}, 400)

        dirs: list[dict[str, Any]] = []
        files: list[dict[str, Any]] = []
        try:
            with os.scandir(resolved) as it:
                for entry in it:
                    if entry.name.startswith("."):
                        continue
                    try:
                        entry_path = Path(entry.path).resolve()
                        if not _is_allowed_path(entry_path, config=config, extra_roots=extra_roots):
                            continue
                        if entry.is_dir():
                            dirs.append({"name": entry.name, "path": str(entry_path)})
                        elif entry.is_file() and _entry_matches_kind(entry_path, kind):
                            files.append(
                                {
                                    "name": entry.name,
                                    "path": str(entry_path),
                                    "size": entry.stat().st_size,
                                }
                            )
                    except (OSError, PermissionError):
                        continue
        except PermissionError:
            pass

        dirs.sort(key=lambda item: item["name"].lower())
        files.sort(key=lambda item: item["name"].lower())
        parent_path = _browse_parent(resolved)
        if parent_path and not _is_allowed_path(Path(parent_path), config=config, extra_roots=extra_roots):
            parent_path = None
        return handler._send_json(
            {
                "path": str(resolved),
                "dirs": dirs,
                "files": files,
                "parent": parent_path,
                "is_drive_list": False,
                "selected_path": selected_path,
            }
        )
    except PermissionError:
        return handler._send_json({"error": "access denied"}, 403)
    except OSError as e:
        return handler._send_json({"error": str(e)}, 500)


def handle_post_fs_mkdir(handler: HandlerProtocol, obj: dict) -> None:
    """Handle POST /api/fs/mkdir — create a new directory."""
    parent_value = obj.get("parent")
    name_value = obj.get("name")
    if not isinstance(parent_value, str) or not isinstance(name_value, str):
        return handler._send_json({"ok": False, "error": "parent and name required"}, 400)
    parent_raw = parent_value.strip()
    name = name_value.strip()
    if not parent_raw or not name:
        return handler._send_json({"ok": False, "error": "parent and name required"}, 400)
    if "/" in name or "\\" in name or ".." in name:
        return handler._send_json({"ok": False, "error": "invalid name"}, 400)
    config, extra_roots = handler_roots(handler)
    try:
        resolved = Path(parent_raw).resolve()
        if not _is_allowed_path(resolved, config=config, extra_roots=extra_roots):
            return handler._send_json({"ok": False, "error": "access denied"}, 403)
        new_dir = resolved / name
        if not _is_allowed_path(new_dir.resolve(), config=config, extra_roots=extra_roots):
            return handler._send_json({"ok": False, "error": "access denied"}, 403)
        new_dir.mkdir(parents=True, exist_ok=True)
        return handler._send_json({"ok": True, "path": str(new_dir)})
    except OSError as e:
        return handler._send_json({"ok": False, "error": str(e)}, 500)


def build_reveal_command(
    path: Path,
    platform: str | None = None,
    *,
    select_file: bool = False,
) -> list[str]:
    """Build a platform file-manager command for a directory or selected file."""
    plat = platform if platform is not None else sys.platform
    target = str(path)
    if plat == "win32":
        return ["explorer.exe", f"/select,{target}"] if select_file else ["explorer.exe", target]
    if plat == "darwin":
        return ["open", "-R", target] if select_file else ["open", target]
    return ["xdg-open", str(path.parent) if select_file else target]


def reveal_path_in_file_manager(path: Path) -> Path:
    """Open a directory or select a file in the platform file manager."""
    resolved = path.expanduser().resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"path not found: {resolved}")
    select_file = resolved.is_file()
    if sys.platform == "win32":
        if select_file:
            subprocess.Popen(build_reveal_command(resolved, select_file=True))
        else:
            os.startfile(str(resolved))  # type: ignore[attr-defined]
        return resolved
    subprocess.Popen(build_reveal_command(resolved, select_file=select_file))
    return resolved


def handle_post_fs_reveal(handler: HandlerProtocol, obj: dict) -> None:
    """Handle POST /api/fs/reveal for either a directory or a file."""
    path_value = obj.get("path")
    if not isinstance(path_value, str):
        return handler._send_json({"ok": False, "error": "path is required"}, 400)
    raw = path_value.strip()
    if not raw:
        return handler._send_json({"ok": False, "error": "path is required"}, 400)
    try:
        resolved = Path(raw).expanduser().resolve()
    except OSError as e:
        return handler._send_json({"ok": False, "error": str(e)}, 400)
    config, extra_roots = handler_roots(handler)
    if not _is_allowed_path(resolved, config=config, extra_roots=extra_roots):
        return handler._send_json({"ok": False, "error": "access denied"}, 403)
    if not resolved.exists():
        return handler._send_json({"ok": False, "error": "path not found"}, 400)
    try:
        opened = reveal_path_in_file_manager(resolved)
    except OSError as e:
        return handler._send_json({"ok": False, "error": str(e)}, 500)
    return handler._send_json({"ok": True, "path": str(opened)})


def handle_get_fs_network(handler: HandlerProtocol, qs: dict[str, Any]) -> None:
    """Handle GET /api/fs/network — list network servers or one server's shares."""
    raw_server = (qs.get("server", [""])[0] or "").strip()
    if not raw_server:
        return handler._send_json({"servers": list_network_servers()})
    server = normalize_network_server(raw_server)
    if server is None:
        return handler._send_json({"error": "invalid network server"}, 400)
    return handler._send_json({"server": server, "shares": list_network_shares(server)})


def handle_get_fs_videos(handler: HandlerProtocol, qs: dict[str, Any]) -> None:
    """Handle GET /api/fs/videos — list video files in a directory."""
    dir_path = qs.get("path", [""])[0]
    if not dir_path:
        return handler._send_json({"error": "path is required"}, 400)
    config, extra_roots = handler_roots(handler)
    try:
        resolved = Path(dir_path).resolve()
        if not _is_allowed_path(resolved, config=config, extra_roots=extra_roots):
            return handler._send_json({"error": "access denied"}, 403)
        if not resolved.is_dir():
            return handler._send_json({"error": "not a directory"}, 400)
        files: list[dict[str, Any]] = []
        try:
            with os.scandir(resolved) as it:
                for entry in it:
                    if entry.name.startswith("."):
                        continue
                    try:
                        if entry.is_dir():
                            continue
                        ext = Path(entry.name).suffix.lower()
                        if ext not in VIDEO_EXTENSIONS:
                            continue
                        # A dangling symlink (e.g. a not-yet-transcoded source)
                        # must not fail the whole listing.
                        st = entry.stat()
                    except OSError:
                        continue
                    files.append(
                        {
                            "name": entry.name,
                            "path": entry.path,
                            "size": st.st_size,
                        }
                    )
        except PermissionError:
            pass
        files.sort(key=lambda f: f["name"].lower())
        parent = str(resolved.parent) if resolved.parent != resolved else None
        return handler._send_json(
            {
                "path": str(resolved),
                "files": files,
                "parent": parent,
            }
        )
    except PermissionError:
        return handler._send_json({"error": "access denied"}, 403)
    except OSError as e:
        return handler._send_json({"error": str(e)}, 500)
