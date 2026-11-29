"""Regression: task-center SQLite artifacts must never land in the checkout."""

from __future__ import annotations

from pathlib import Path

from clio.task_center.store import TaskStore

_REPO_TASK_DB = Path(__file__).resolve().parents[2] / "task-center.sqlite3"


def test_repo_root_task_db_is_redirected_to_tmp(tmp_path: Path) -> None:
    store = TaskStore(_REPO_TASK_DB)

    assert store.path == tmp_path / "task-center.sqlite3"
    assert store.path.is_file()
    assert not _REPO_TASK_DB.exists()
    assert not Path(f"{_REPO_TASK_DB}-wal").exists()
    assert not Path(f"{_REPO_TASK_DB}-shm").exists()


def test_other_task_db_paths_are_untouched(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "tasks.sqlite3"
    store = TaskStore(target)

    assert store.path == target
    assert target.is_file()
