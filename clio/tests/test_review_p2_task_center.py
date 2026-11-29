"""Focused regressions for review rows B-06, B-07 and O-01..O-03."""

from __future__ import annotations

import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from clio import pipeline as pipeline_module
from clio.task_center.manager import TaskManager
from clio.task_center.models import (
    NotificationSeverity,
    TaskEvent,
    TaskEventLevel,
    TaskEventType,
    TaskKind,
    TaskStatus,
    create_task,
)
from clio.task_center.reporter import TaskProgressReporter, TaskReporter
from clio.task_center.store import TaskStore
from clio.ui.routes import run as run_routes


def _store(path: Path) -> TaskStore:
    return TaskStore(path)


def _task(task_id: str = "task-1") -> Any:
    return create_task(TaskKind.PIPELINE, "任务", task_id=task_id)


def _log_event(task_id: str, message: str, *, created_at: str = "2026-08-16T00:00:01.000Z") -> TaskEvent:
    return TaskEvent(
        task_id=task_id,
        type=TaskEventType.LOG,
        created_at=created_at,
        message=message,
    )


# ---------------------------------------------------------------------------
# B-06 — one cancellation must produce one cancellation notice, no errors
# ---------------------------------------------------------------------------


def test_cancellation_emits_single_cancelled_notification(tmp_path: Path) -> None:
    store = _store(tmp_path / "tasks.sqlite3")
    manager = TaskManager(store, recover_on_start=False)
    entered = threading.Event()

    def handler(context):
        entered.set()
        while True:
            context.reporter.raise_if_cancelled()
            time.sleep(0.002)

    manager.register(TaskKind.PIPELINE, handler, cancellable=True)
    task = manager.submit(TaskKind.PIPELINE, "cancel me")
    assert entered.wait(2)

    cancelling = manager.request_cancel(task.id)
    final = manager.wait(task.id, timeout=5)
    notices = store.list_notifications()

    assert cancelling.status is TaskStatus.CANCELLING
    assert final.status is TaskStatus.CANCELLED
    assert len(notices) == 1
    assert notices[0].severity is not NotificationSeverity.ERROR
    assert "cancel" in notices[0].message.lower() or "取消" in notices[0].message
    manager.shutdown(timeout=1)


def test_pipeline_cancellation_does_not_log_error(monkeypatch, tmp_path: Path) -> None:
    cancel_event = threading.Event()
    tracker = MagicMock()
    config = MagicMock()
    config.paths.output_dir = tmp_path
    monkeypatch.setattr(pipeline_module, "auto_reindex_if_needed", lambda config: None)

    def failing_step(*args, **kwargs):
        cancel_event.set()
        raise RuntimeError("interrupted")

    monkeypatch.setattr(pipeline_module, "_run_step", failing_step)

    with pytest.raises(RuntimeError, match="interrupted"):
        pipeline_module.run_pipeline_steps(config, steps=["compress"], tracker=tracker, cancel_event=cancel_event)

    tracker.error.assert_not_called()
    assert tracker.cancelled.call_count >= 1


def test_run_pipeline_task_skips_error_log_after_cancel(monkeypatch, tmp_path: Path) -> None:
    context = SimpleNamespace(
        input_data={},
        task=SimpleNamespace(project_path=str(tmp_path)),
        cancel_event=threading.Event(),
        reporter=MagicMock(),
    )
    config = MagicMock()
    config.paths.output_dir = tmp_path
    monkeypatch.setattr(run_routes, "_task_config", lambda context: config)

    def failing_pipeline(*args, **kwargs):
        context.cancel_event.set()
        raise RuntimeError("killed by ffmpeg")

    monkeypatch.setattr(run_routes, "run_pipeline_steps", failing_pipeline)

    with pytest.raises(RuntimeError, match="killed by ffmpeg"):
        run_routes._run_pipeline_task(context)

    logged_levels = [call.kwargs.get("level") for call in context.reporter.log.call_args_list]
    assert TaskEventLevel.ERROR not in logged_levels


# ---------------------------------------------------------------------------
# B-07 — TaskProgressReporter.next() is atomic under the per-task lock
# ---------------------------------------------------------------------------


def test_reporter_next_counts_all_concurrent_calls(tmp_path: Path) -> None:
    manager = TaskManager(_store(tmp_path / "tasks.sqlite3"), recover_on_start=False)
    entered = threading.Event()
    release = threading.Event()

    def handler(context):
        entered.set()
        release.wait(5)

    manager.register(TaskKind.PIPELINE, handler)
    task = manager.submit(TaskKind.PIPELINE, "concurrent next")
    assert entered.wait(2)
    reporter = TaskProgressReporter(TaskReporter(manager, task.id), None)

    def advance() -> None:
        for _ in range(10):
            reporter.next()

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(advance) for _ in range(4)]
        for future in futures:
            future.result()

    release.set()
    final = manager.wait(task.id, timeout=5)
    assert final.status is TaskStatus.SUCCEEDED
    assert final.current == 40
    assert any(
        event.type is TaskEventType.PROGRESS and event.data.get("current") == 40
        for event in manager.store.events(task_id=task.id)
    )
    manager.shutdown(timeout=1)


# ---------------------------------------------------------------------------
# O-01 — pooled connections; PRAGMAs only on creation; 1000 writes reported
# ---------------------------------------------------------------------------


def test_store_reuses_connections_for_concurrent_reads_and_1000_writes(monkeypatch, tmp_path: Path, capsys) -> None:
    module = sqlite3  # the store uses the shared sqlite3 module
    real_connect = module.connect
    opened: list[sqlite3.Connection] = []

    def counting_connect(*args, **kwargs):
        connection = real_connect(*args, **kwargs)
        opened.append(connection)
        return connection

    monkeypatch.setattr(module, "connect", counting_connect)
    store = _store(tmp_path / "tasks.sqlite3")
    store.create(_task())
    assert len(opened) == 1  # one connection for the owner thread

    started = time.monotonic()
    for index in range(1000):
        store.append_event(_log_event("task-1", f"line-{index}"))
    write_elapsed = time.monotonic() - started
    print(f"1000 appends: {write_elapsed:.3f}s", flush=True)

    def writer(index: int) -> None:
        store.append_event(_log_event("task-1", f"thread-{index}", created_at="2026-08-16T00:00:02.000Z"))

    def reader() -> None:
        for _ in range(20):
            assert store.get("task-1") is not None
            store.events(task_id="task-1", limit=10)

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(writer, index) for index in range(4)]
        futures.extend(pool.submit(reader) for _ in range(4))
        for future in futures:
            future.result()

    assert len(store.events(task_id="task-1", limit=1000)) == 1000
    assert len(opened) <= 5  # owner thread + at most four worker threads
    assert "1000 appends:" in capsys.readouterr().out
    assert write_elapsed < 10.0
    store.close()


# ---------------------------------------------------------------------------
# O-02 — progress writes are throttled and the final value always persists
# ---------------------------------------------------------------------------


def test_progress_lines_are_throttled_and_final_value_persisted(monkeypatch, tmp_path: Path) -> None:
    store = _store(tmp_path / "tasks.sqlite3")
    manager = TaskManager(store, recover_on_start=False)
    entered = threading.Event()
    release = threading.Event()

    def handler(context):
        entered.set()
        release.wait(5)

    manager.register(TaskKind.PIPELINE, handler)
    task = manager.submit(TaskKind.PIPELINE, "ffmpeg progress")
    assert entered.wait(2)
    manager.update_progress(task.id, current=0, total=1000)

    original = store.save_with_event
    writes: list[Any] = []

    def counting_save(task_record, event, **kwargs):
        writes.append(event)
        return original(task_record, event, **kwargs)

    monkeypatch.setattr(store, "save_with_event", counting_save)
    for current in range(1, 1001):
        manager.update_progress(task.id, current=current)

    release.set()
    final = manager.wait(task.id, timeout=5)

    assert len(writes) <= 130  # ~1 write per percent, not one per line
    assert final.status is TaskStatus.SUCCEEDED
    assert final.current == 1000
    assert final.progress_pct == 100.0
    manager.shutdown(timeout=1)


def test_terminal_transition_flushes_last_throttled_progress(tmp_path: Path) -> None:
    store = _store(tmp_path / "tasks.sqlite3")
    manager = TaskManager(store, recover_on_start=False)
    entered = threading.Event()
    release = threading.Event()

    def handler(context):
        entered.set()
        release.wait(5)

    manager.register(TaskKind.PIPELINE, handler)
    task = manager.submit(TaskKind.PIPELINE, "final progress")
    assert entered.wait(2)

    manager.update_progress(task.id, current=0, total=200)
    manager.update_progress(task.id, current=199)  # 99.5% persisted
    manager.update_progress(task.id, current=200)  # 100% only in memory
    release.set()
    manager.wait(task.id, timeout=5)

    progress = [
        event
        for event in store.events(task_id=task.id)
        if event.type is TaskEventType.PROGRESS and event.data.get("progress_pct") == 100.0
    ]
    assert progress
    manager.shutdown(timeout=1)


# ---------------------------------------------------------------------------
# O-03 — SSE-style waiters never lose or duplicate events
# ---------------------------------------------------------------------------


def test_concurrent_event_waiters_receive_each_event_once(tmp_path: Path) -> None:
    store = _store(tmp_path / "tasks.sqlite3")
    store.create(_task())
    ready = [threading.Event() for _ in range(4)]
    seen: list[list[int]] = [[] for _ in ready]

    def waiter(index: int) -> None:
        after_seq = 1
        ready[index].set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and len(seen[index]) < 20:
            for event in store.wait_for_events(after_seq=after_seq, timeout=0.2):
                assert event.seq is not None
                seen[index].append(event.seq)
                after_seq = max(after_seq, event.seq)

    threads = [threading.Thread(target=waiter, args=(index,)) for index in range(4)]
    for thread in threads:
        thread.start()
    assert all(event.wait(2) for event in ready)

    for index in range(20):
        store.append_event(
            TaskEvent(
                task_id="task-1",
                type=TaskEventType.LOG,
                created_at="2026-08-16T00:00:01.000Z",
                message=f"event-{index}",
            )
        )

    for thread in threads:
        thread.join(6)
    assert not any(thread.is_alive() for thread in threads)
    expected = list(range(2, 22))
    assert all(sorted(rows) == expected for rows in seen)
    store.close()
