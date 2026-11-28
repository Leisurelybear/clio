from __future__ import annotations

import datetime as dt
import threading
from dataclasses import replace

import pytest

from clio.task_center.manager import TaskManager
from clio.task_center.models import (
    UTC_TZ,
    TaskKind,
    TaskStatus,
    create_task,
    estimate_task_eta_sec,
)
from clio.task_center.store import TaskStore


def test_estimate_task_eta_sec_from_progress_rate() -> None:
    now = dt.datetime(2026, 11, 29, 12, 1, tzinfo=UTC_TZ)
    started = dt.datetime(2026, 11, 29, 12, 0, tzinfo=UTC_TZ).isoformat().replace("+00:00", "Z")

    # 2 of 4 items in 60s -> 60s remaining.
    assert estimate_task_eta_sec(2, 4, started_at=started, now=now) == pytest.approx(60.0)
    assert estimate_task_eta_sec(0, 4, started_at=started, now=now) is None
    assert estimate_task_eta_sec(2, 0, started_at=started, now=now) is None
    assert estimate_task_eta_sec(2, 4, started_at=None, now=now) is None


def test_public_task_dict_reads_back_eta() -> None:
    started_at = dt.datetime.now(UTC_TZ) - dt.timedelta(seconds=60)
    started = started_at.isoformat().replace("+00:00", "Z")
    task = create_task(
        TaskKind.PIPELINE,
        "eta",
        task_id="eta-1",
        created_at=started,
    )
    running = replace(
        task,
        status=TaskStatus.RUNNING,
        started_at=started,
        current=2,
        total=4,
        progress_pct=50.0,
    )
    assert running.to_dict()["eta_sec"] == pytest.approx(60.0, abs=5.0)


def test_progress_update_exposes_eta_to_api_readers(tmp_path) -> None:
    manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"), recover_on_start=False)
    entered = threading.Event()
    release = threading.Event()

    def handler(context):
        entered.set()
        release.wait(timeout=2)
        return {}

    manager.register(TaskKind.PIPELINE, handler)
    submitted = manager.submit(TaskKind.PIPELINE, "eta", task_id="eta-manager")
    try:
        assert entered.wait(timeout=2)
        updated = manager.update_progress(submitted.id, phase="analyze", current=1, total=4)
        assert updated.eta_sec is not None
        # The API/SSE paths reload from the store; the public dict must still
        # carry the estimate rather than a dead None field.
        public = manager.store.require(submitted.id).to_dict()
        assert public["eta_sec"] is not None
        assert public["progress_pct"] == 25.0
    finally:
        release.set()
        manager.wait(submitted.id)
