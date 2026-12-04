from __future__ import annotations

import sqlite3
import threading
import time
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from clio.task_center.executor import (
    TaskExecutorRegistry,
    TaskHandlerAlreadyRegisteredError,
    TaskHandlerNotRegisteredError,
)
from clio.task_center.manager import (
    TaskAlreadyRunningError,
    TaskConcurrencyPolicyError,
    TaskManager,
    TaskManagerClosedError,
    TaskNotCancellableError,
)
from clio.task_center.models import TaskEventLevel, TaskEventType, TaskKind, TaskStatus, create_task
from clio.task_center.reporter import TaskCancelled
from clio.task_center.state_machine import transition_task
from clio.task_center.store import TaskStore


def _manager(tmp_path, *, recover_on_start=True):
    return TaskManager(TaskStore(tmp_path / "tasks.sqlite3"), recover_on_start=recover_on_start)


def test_registry_requires_one_handler_per_kind():
    registry = TaskExecutorRegistry()

    def handler(context):
        return None

    registry.register(TaskKind.PIPELINE, handler)

    with pytest.raises(TaskHandlerAlreadyRegisteredError):
        registry.register(TaskKind.PIPELINE, handler)
    with pytest.raises(TaskHandlerNotRegisteredError):
        registry.require(TaskKind.RERUN)


def test_submit_runs_handler_and_persists_result_and_status_events(tmp_path):
    manager = _manager(tmp_path)

    def handler(context):
        assert context.input_data == {"steps": ["analyze"]}
        context.reporter.progress(phase="analyze", current=1, total=2, message="分析中")
        context.reporter.log("已上传")
        return {"output": "plan.json"}

    manager.register(TaskKind.PIPELINE, handler, cancellable=True)
    submitted = manager.submit(
        TaskKind.PIPELINE,
        "处理素材",
        task_id="task-1",
        input_data={"steps": ["analyze"]},
        input_summary={"step_count": 1},
    )

    finished = manager.wait(submitted.id)

    assert finished.status is TaskStatus.SUCCEEDED
    assert finished.phase == "analyze"
    assert finished.current == 2
    assert finished.progress_pct == 100.0
    assert finished.result_summary == {"output": "plan.json"}
    events = manager.store.events(task_id=submitted.id)
    assert [event.type for event in events] == [
        TaskEventType.CREATED,
        TaskEventType.STATUS,
        TaskEventType.PROGRESS,
        TaskEventType.LOG,
        TaskEventType.STATUS,
    ]


def test_reject_if_active_is_atomic_for_shared_concurrency_key(tmp_path):
    manager = _manager(tmp_path)
    entered = threading.Event()
    release = threading.Event()

    def handler(context):
        entered.set()
        release.wait(timeout=2)
        return None

    manager.register(
        TaskKind.PIPELINE,
        handler,
        concurrency_key=lambda task: f"run:{task.project_id}",
        max_concurrency=1,
    )
    first = manager.submit(
        TaskKind.PIPELINE,
        "一",
        project_id="project-1",
        reject_if_active=True,
    )
    assert entered.wait(timeout=2)

    with pytest.raises(TaskAlreadyRunningError):
        manager.submit(
            TaskKind.PIPELINE,
            "二",
            project_id="project-1",
            reject_if_active=True,
        )
    release.set()
    assert manager.wait(first.id).status is TaskStatus.SUCCEEDED


def test_reject_if_active_checks_beyond_api_page_limit(tmp_path):
    manager = _manager(tmp_path)
    manager.register(
        TaskKind.PIPELINE,
        lambda context: None,
        concurrency_key=lambda task: f"run:{task.project_id}",
    )
    manager.store.create(create_task(TaskKind.PIPELINE, "冲突任务", task_id="oldest", project_id="conflict"))
    for index in range(200):
        manager.store.create(
            create_task(
                TaskKind.PIPELINE,
                f"其它任务 {index}",
                task_id=f"newer-{index:03d}",
                project_id=f"other-{index}",
            )
        )

    with pytest.raises(TaskAlreadyRunningError):
        manager.submit(
            TaskKind.PIPELINE,
            "重复任务",
            project_id="conflict",
            reject_if_active=True,
        )


def test_handler_failure_is_persisted(tmp_path):
    manager = _manager(tmp_path)

    def handler(context):
        raise RuntimeError("AI 请求失败")

    manager.register(TaskKind.PIPELINE, handler)
    task = manager.submit(TaskKind.PIPELINE, "处理素材")

    failed = manager.wait(task.id)

    assert failed.status is TaskStatus.FAILED
    assert failed.error_code == "worker_error"
    assert failed.error_message == "AI 请求失败"


def test_worker_error_after_cancel_request_finishes_cancelled(tmp_path):
    manager = _manager(tmp_path)
    entered = threading.Event()

    def handler(context):
        entered.set()
        context.cancel_event.wait(timeout=2)
        raise RuntimeError("请求已中断")

    manager.register(TaskKind.PIPELINE, handler, cancellable=True)
    task = manager.submit(TaskKind.PIPELINE, "处理素材")
    assert entered.wait(timeout=2)

    cancelling = manager.request_cancel(task.id)
    final = manager.wait(task.id)

    assert cancelling.status is TaskStatus.CANCELLING
    assert final.status is TaskStatus.CANCELLED


def test_running_task_can_be_cancelled_cooperatively(tmp_path):
    manager = _manager(tmp_path)
    entered = threading.Event()

    def handler(context):
        entered.set()
        while True:
            context.reporter.raise_if_cancelled()
            time.sleep(0.005)

    manager.register(TaskKind.PIPELINE, handler, cancellable=True)
    task = manager.submit(TaskKind.PIPELINE, "处理素材")
    assert entered.wait(timeout=2)

    cancelling = manager.request_cancel(task.id)
    cancelled = manager.wait(task.id)

    assert cancelling.status is TaskStatus.CANCELLING
    assert cancelled.status is TaskStatus.CANCELLED
    assert cancelled.cancel_requested is True


def test_lifecycle_messages_use_english_locale(tmp_path, monkeypatch):
    monkeypatch.setenv("CLIO_LANG", "en")
    manager = _manager(tmp_path)

    manager.register(TaskKind.PIPELINE, lambda context: {})
    completed = manager.wait(manager.submit(TaskKind.PIPELINE, "work").id)
    assert completed.message == "Task completed"

    entered = threading.Event()

    def cancellable(context):
        entered.set()
        while True:
            context.reporter.raise_if_cancelled()
            time.sleep(0.005)

    manager.register(TaskKind.RERUN, cancellable, cancellable=True)
    running = manager.submit(TaskKind.RERUN, "cancel me")
    assert entered.wait(timeout=2)
    manager.request_cancel(running.id)
    cancelled = manager.wait(running.id)
    assert cancelled.message == "Task cancelled"


def test_non_cancellable_task_rejects_cancel(tmp_path):
    manager = _manager(tmp_path)
    release = threading.Event()

    def handler(context):
        release.wait(timeout=2)

    manager.register(TaskKind.PIPELINE, handler)
    task = manager.submit(TaskKind.PIPELINE, "处理素材")

    with pytest.raises(TaskNotCancellableError):
        manager.request_cancel(task.id)

    release.set()
    assert manager.wait(task.id).status is TaskStatus.SUCCEEDED


def test_queued_task_can_be_cancelled_while_waiting_for_concurrency_slot(tmp_path):
    manager = _manager(tmp_path)
    first_entered = threading.Event()
    release_first = threading.Event()
    calls: list[str] = []

    def handler(context):
        calls.append(context.task.id)
        if context.task.id == "first":
            first_entered.set()
            release_first.wait(timeout=2)

    manager.register(
        TaskKind.PIPELINE,
        handler,
        concurrency_key="project-run",
        max_concurrency=1,
        cancellable=True,
    )
    first = manager.submit(TaskKind.PIPELINE, "一", task_id="first")
    assert first_entered.wait(timeout=2)
    second = manager.submit(TaskKind.PIPELINE, "二", task_id="second")

    cancelled = manager.request_cancel(second.id)
    release_first.set()

    assert cancelled.status is TaskStatus.CANCELLED
    assert manager.wait(first.id).status is TaskStatus.SUCCEEDED
    assert manager.wait(second.id).status is TaskStatus.CANCELLED
    assert calls == ["first"]


def test_dynamic_concurrency_key_serializes_same_project_only(tmp_path):
    manager = _manager(tmp_path)
    active = 0
    max_active = 0
    lock = threading.Lock()
    release = threading.Event()
    two_entered = threading.Event()

    def handler(context):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
            if active == 2:
                two_entered.set()
        release.wait(timeout=2)
        with lock:
            active -= 1

    manager.register(
        TaskKind.WAVEFORM,
        handler,
        concurrency_key=lambda task: "waveform",
        max_concurrency=2,
    )
    tasks = [manager.submit(TaskKind.WAVEFORM, str(index)) for index in range(3)]
    assert two_entered.wait(timeout=2)
    release.set()

    assert all(manager.wait(task.id).status is TaskStatus.SUCCEEDED for task in tasks)
    assert max_active == 2


def test_conflicting_limits_for_same_concurrency_key_fail_task(tmp_path):
    manager = _manager(tmp_path)
    manager.register(TaskKind.PIPELINE, lambda context: None, concurrency_key="shared", max_concurrency=1)
    manager.register(TaskKind.RERUN, lambda context: None, concurrency_key="shared", max_concurrency=2)
    first = manager.submit(TaskKind.PIPELINE, "一")
    assert manager.wait(first.id).status is TaskStatus.SUCCEEDED

    second = manager.submit(TaskKind.RERUN, "二")
    failed = manager.wait(second.id)

    assert failed.status is TaskStatus.FAILED
    assert "conflicting limits" in (failed.error_message or "")


def test_recovery_marks_leftover_active_tasks_interrupted(tmp_path):
    store = TaskStore(tmp_path / "tasks.sqlite3")
    queued = create_task(TaskKind.PIPELINE, "排队", task_id="queued", cancellable=True)
    store.create(queued)
    running = transition_task(
        create_task(TaskKind.RERUN, "运行", task_id="running", cancellable=True),
        TaskStatus.RUNNING,
    )
    store.create(replace_for_store_as_queued(running))
    store.save_with_event(
        running,
        status_event(running.id, "queued", "running"),
        expected_status=TaskStatus.QUEUED,
    )

    manager = TaskManager(store)

    assert manager.store.require(queued.id).status is TaskStatus.INTERRUPTED
    assert manager.store.require(running.id).status is TaskStatus.INTERRUPTED


def test_recovery_skips_live_foreign_heartbeat_but_recovers_stale_task(tmp_path):
    path = tmp_path / "tasks.sqlite3"
    manager_a = TaskManager(TaskStore(path), recover_on_start=False)
    entered = threading.Event()
    release = threading.Event()

    def handler(context):
        entered.set()
        release.wait(timeout=5)

    manager_a.register(TaskKind.PIPELINE, handler)
    task = manager_a.submit(TaskKind.PIPELINE, "长任务")
    assert entered.wait(timeout=5)
    assert manager_a.store.require(task.id).status is TaskStatus.RUNNING
    stored = manager_a.store.require(task.id)
    assert stored.owner and stored.heartbeat

    # Another instance must not interrupt a task whose owner is still alive.
    manager_b = TaskManager(TaskStore(path))
    assert manager_b.store.require(task.id).status is TaskStatus.RUNNING

    # Simulate instance A stopping its heartbeat.
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE tasks SET heartbeat = ? WHERE id = ?", ("2020-01-01T00:00:00.000Z", task.id))

    assert manager_b.recover_interrupted() == 1
    assert manager_b.store.require(task.id).status is TaskStatus.INTERRUPTED
    warnings = [
        event
        for event in manager_b.store.events(task_id=task.id)
        if event.type is TaskEventType.STATUS
        and event.level is TaskEventLevel.WARNING
        and event.data.get("to") == TaskStatus.INTERRUPTED.value
    ]
    assert warnings

    release.set()
    manager_a.shutdown(timeout=5)


def test_periodic_heartbeat_keeps_quiet_foreign_task_alive(tmp_path, monkeypatch):
    import clio.task_center.manager as manager_module

    monkeypatch.setattr(manager_module, "_HEARTBEAT_INTERVAL_SEC", 0.02)
    path = tmp_path / "tasks.sqlite3"
    manager_a = TaskManager(TaskStore(path), recover_on_start=False)
    entered = threading.Event()
    release = threading.Event()

    def handler(context):
        entered.set()
        release.wait(timeout=3)

    manager_a.register(TaskKind.PIPELINE, handler)
    task = manager_a.submit(TaskKind.PIPELINE, "quiet task")
    assert entered.wait(timeout=2)
    initial_heartbeat = manager_a.store.require(task.id).heartbeat

    deadline = time.monotonic() + 1.0
    refreshed = initial_heartbeat
    while refreshed == initial_heartbeat and time.monotonic() < deadline:
        time.sleep(0.01)
        refreshed = manager_a.store.require(task.id).heartbeat

    assert refreshed != initial_heartbeat

    manager_b = TaskManager(TaskStore(path))
    assert manager_b.store.require(task.id).status is TaskStatus.RUNNING

    release.set()
    assert manager_a.wait(task.id).status is TaskStatus.SUCCEEDED
    manager_a.shutdown(timeout=2)


def replace_for_store_as_queued(task):
    return create_task(
        task.kind,
        task.title,
        task_id=task.id,
        created_at=task.created_at,
        cancellable=task.cancellable,
    )


def status_event(task_id, old, new):
    from clio.task_center.models import TaskEvent

    return TaskEvent(
        task_id=task_id,
        type=TaskEventType.STATUS,
        created_at="2026-08-16T00:00:01.000Z",
        data={"from": old, "to": new},
    )


def test_retry_creates_new_linked_task_with_same_safe_input(tmp_path):
    manager = _manager(tmp_path)
    calls = 0

    def handler(context):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("first failed")
        return {"ok": True}

    manager.register(TaskKind.RERUN, handler)
    original = manager.submit(TaskKind.RERUN, "重新分析", input_data={"video": "001.mp4"})
    assert manager.wait(original.id).status is TaskStatus.FAILED

    retry = manager.retry(original.id, new_task_id="retry")
    finished = manager.wait(retry.id)

    assert finished.status is TaskStatus.SUCCEEDED
    assert finished.retry_of == original.id
    assert finished.input_data == {"video": "001.mp4"}


def test_retry_rejects_task_that_needs_ephemeral_runtime_inputs(tmp_path):
    manager = _manager(tmp_path)
    manager.register(TaskKind.PIPELINE, lambda context: {"ok": True})
    original = manager.submit(
        TaskKind.PIPELINE,
        "处理素材",
        input_data={"steps": ["analyze"]},
        input_summary={
            "retryable": False,
            "retry_blocked_reason": "此任务使用了临时上下文或自定义提示词，无法安全重试；请重新提交运行。",
        },
    )
    assert manager.wait(original.id).status is TaskStatus.SUCCEEDED

    with pytest.raises(ValueError, match="无法安全重试"):
        manager.retry(original.id)


def test_reporter_log_level_is_preserved(tmp_path):
    manager = _manager(tmp_path)

    def handler(context):
        context.reporter.log("注意", level=TaskEventLevel.WARNING)

    manager.register(TaskKind.PIPELINE, handler)
    task = manager.submit(TaskKind.PIPELINE, "处理素材")
    manager.wait(task.id)

    log_event = next(event for event in manager.store.events(task_id=task.id) if event.type is TaskEventType.LOG)
    assert log_event.level is TaskEventLevel.WARNING


def test_shutdown_rejects_new_tasks_and_cancels_cooperative_workers(tmp_path):
    manager = _manager(tmp_path)
    entered = threading.Event()

    def handler(context):
        entered.set()
        while not context.cancel_event.wait(timeout=0.01):
            pass
        raise TaskCancelled("关闭时取消")

    manager.register(TaskKind.PIPELINE, handler, cancellable=True)
    task = manager.submit(TaskKind.PIPELINE, "处理素材")
    assert entered.wait(timeout=2)

    manager.shutdown(timeout=2)

    assert manager.store.require(task.id).status is TaskStatus.CANCELLED
    with pytest.raises(TaskManagerClosedError):
        manager.submit(TaskKind.PIPELINE, "新任务")


def test_shutdown_marks_uncooperative_worker_interrupted(tmp_path):
    manager = _manager(tmp_path)
    entered = threading.Event()
    release = threading.Event()

    def handler(context):
        entered.set()
        release.wait(timeout=2)

    manager.register(TaskKind.PIPELINE, handler)
    task = manager.submit(TaskKind.PIPELINE, "处理素材")
    assert entered.wait(timeout=2)

    manager.shutdown(timeout=0)

    assert manager.store.require(task.id).status is TaskStatus.INTERRUPTED
    release.set()


def test_progress_rejects_negative_values(tmp_path):
    manager = _manager(tmp_path)
    entered = threading.Event()
    release = threading.Event()

    def handler(context):
        entered.set()
        release.wait(timeout=2)

    manager.register(TaskKind.PIPELINE, handler)
    task = manager.submit(TaskKind.PIPELINE, "处理素材")
    assert entered.wait(timeout=2)

    with pytest.raises(ValueError):
        manager.update_progress(task.id, current=-1, total=1)

    release.set()
    manager.wait(task.id)


def test_private_runtime_input_is_available_but_not_persisted(tmp_path):
    seen = {}
    manager = _manager(tmp_path)

    def handler(context):
        seen.update(context.input_data)
        return {"ok": True}

    manager.register(TaskKind.PIPELINE, handler)
    task = manager.submit(
        TaskKind.PIPELINE,
        "处理素材",
        input_data={"files": ["001.mp4"]},
        private_input_data={"context_override": "private context", "task_prompts": {"analyze": "secret"}},
    )

    manager.wait(task.id)
    stored = manager.store.require(task.id)
    assert seen["context_override"] == "private context"
    assert "context_override" not in stored.input_data
    assert "task_prompts" not in stored.input_data


def test_cleanup_runs_after_task_completion_when_interval_elapsed(tmp_path):
    manager = TaskManager(
        TaskStore(tmp_path / "tasks.sqlite3"),
        recover_on_start=False,
        cleanup_interval_sec=0,
    )
    cleanup = MagicMock(wraps=manager.store.cleanup)
    cast(Any, manager.store).cleanup = cleanup
    manager.register(TaskKind.PIPELINE, lambda context: {})

    task = manager.submit(TaskKind.PIPELINE, "处理素材")
    manager.wait(task.id)

    deadline = time.monotonic() + 2
    while task.id in manager.runtime_task_ids() and time.monotonic() < deadline:
        time.sleep(0.01)

    cleanup.assert_called()


def test_completed_task_releases_its_lock_after_worker_exits(tmp_path):
    manager = _manager(tmp_path)
    entered = threading.Event()
    release = threading.Event()

    def handler(context):
        entered.set()
        release.wait(timeout=2)
        return {"ok": True}

    manager.register(TaskKind.PIPELINE, handler)

    task = manager.submit(TaskKind.PIPELINE, "处理素材", task_id="completed")
    assert entered.wait(timeout=2)
    assert task.id in manager._task_locks
    release.set()
    assert manager.wait(task.id).status is TaskStatus.SUCCEEDED

    deadline = time.monotonic() + 2
    while (task.id in manager.runtime_task_ids() or task.id in manager._task_locks) and time.monotonic() < deadline:
        time.sleep(0.01)

    assert task.id not in manager.runtime_task_ids()
    assert task.id not in manager._task_locks


def test_active_and_queued_tasks_keep_their_locks(tmp_path):
    manager = _manager(tmp_path)
    entered = threading.Event()
    release = threading.Event()

    def handler(context):
        if context.task.id == "active":
            entered.set()
            release.wait(timeout=2)

    manager.register(
        TaskKind.PIPELINE,
        handler,
        concurrency_key="serial",
        max_concurrency=1,
    )
    active = manager.submit(TaskKind.PIPELINE, "运行中", task_id="active")
    assert entered.wait(timeout=2)
    queued = manager.submit(TaskKind.PIPELINE, "排队中", task_id="queued")

    assert manager.store.require(active.id).status is TaskStatus.RUNNING
    assert manager.store.require(queued.id).status is TaskStatus.QUEUED
    assert active.id in manager._task_locks
    assert queued.id in manager._task_locks

    release.set()
    assert manager.wait(active.id).status is TaskStatus.SUCCEEDED
    assert manager.wait(queued.id).status is TaskStatus.SUCCEEDED

    deadline = time.monotonic() + 2
    task_ids = {active.id, queued.id}
    while (
        set(manager.runtime_task_ids()) & task_ids or set(manager._task_locks) & task_ids
    ) and time.monotonic() < deadline:
        time.sleep(0.01)

    assert active.id not in manager._task_locks
    assert queued.id not in manager._task_locks


def test_semaphore_policy_error_type_is_public():
    assert issubclass(TaskConcurrencyPolicyError, RuntimeError)
