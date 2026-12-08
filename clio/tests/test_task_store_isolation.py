"""Regression: task-center SQLite artifacts must never land in the checkout."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from clio.ui.handler_factory import _default_task_store_path
from clio.ui.server import make_handler


def test_default_task_store_uses_platform_user_data(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr("clio.ui.handler_factory.sys.platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))

    assert _default_task_store_path() == tmp_path / "local" / "Clio" / "task-center.sqlite3"


def test_handler_default_task_store_never_uses_checkout_or_project(tmp_path: Path, monkeypatch) -> None:
    checkout = Path(__file__).resolve().parents[2]
    project = tmp_path / "project"
    output = project / "output"
    project.mkdir()
    output.mkdir()
    config = MagicMock()
    config.paths.output_dir = output
    config.project_dir = project
    monkeypatch.setattr("clio.ui.handler_factory.sys.platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "user-data"))

    with patch("clio.ui.server.ConfigCache"):
        handler = make_handler(config, checkout / "config.yaml")

    assert handler._task_store_path == tmp_path / "user-data" / "Clio" / "task-center.sqlite3"
    assert checkout not in handler._task_store_path.parents
    assert project not in handler._task_store_path.parents
