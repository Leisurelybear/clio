from __future__ import annotations

import datetime as dt
import logging
import threading
import time
import uuid
import weakref
from dataclasses import dataclass, replace
from typing import Any

from clio.i18n import t
from clio.task_center.executor import (
    RetryPreparer,
    TaskContext,
    TaskExecutorRegistry,
    TaskHandler,
    TaskHandlerNotRegisteredError,
)
from clio.task_center.models import (
    UTC_TZ,
    TaskEvent,
    TaskEventLevel,
    TaskEventType,
    TaskKind,
    TaskRecord,
    TaskStatus,
    TaskVisibility,
    create_task,
    estimate_task_eta_sec,
    normalized_progress,
    sanitize_task_payload,
    utc_now_iso,
)
from clio.task_center.reporter import TaskCancelled, TaskReporter
from clio.task_center.state_machine import InvalidTaskTransition, transition_task
from clio.task_center.store import TaskStore, TaskStoreError, TaskUpdateConflictError

logger = logging.getLogger(__name__)


class TaskNotCancellableError(ValueError):
    pass


class TaskManagerClosedError(RuntimeError):
    pass


class TaskConcurrencyPolicyError(RuntimeError):
    pass


class TaskAlreadyRunningError(TaskConcurrencyPolicyError):
    """Raised when a caller requests a single active task per concurrency key."""


# A task owned by another manager is left alone while its heartbeat is fresh.
_HEARTBEAT_STALE_SEC = 120.0
_HEARTBEAT_INTERVAL_SEC = 30.0


@dataclass(slots=True)
class _RuntimeTask:
    thread: threading.Thread
    cancel_event: threading.Event
    private_input_data: dict[str, Any]
    # Strong holder so a queued/running task's weak lock stays alive (O-17).
    lock: threading.Lock


@dataclass(slots=True)
class _ProgressState:
    """Latest in-memory progress for a task whose DB write was throttled."""

    task: TaskRecord
    persisted_pct: float | None
    persisted_at: float


class TaskManager:
    def __init__(
        self,
        store: TaskStore,
        *,
        registry: TaskExecutorRegistry | None = None,
        recover_on_start: bool = True,
        cleanup_interval_sec: float = 3600.0,
        retention_days: int = 30,
        max_terminal_tasks: int = 1000,
    ):
        self.store = store
        self.registry = registry or TaskExecutorRegistry()
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._runtime: dict[str, _RuntimeTask] = {}
        # Weak values: locks vanish once no caller holds them, and cancelling
        # an unknown task must not create a permanent entry (O-17).
        self._task_locks: weakref.WeakValueDictionary[str, threading.Lock] = weakref.WeakValueDictionary()
        self._progress_states: dict[str, _ProgressState] = {}
        self._semaphores: dict[str, threading.BoundedSemaphore] = {}
        self._semaphore_limits: dict[str, int] = {}
        # Cached cancellation outcomes (O-20). First check is restored from the
        # store once at startup; later checks never hit the DB unless a task id
        # is unknown. request_cancel() flips the in-memory flag immediately.
        self._cancel_cache: dict[str, bool] = {}
        self._restore_cancel_cache()
        self._closed = False
        # Per-instance identity: the owner marks which manager last wrote a
        # task, and the heartbeat stamp says when it was still alive.
        self._owner = uuid.uuid4().hex
        self._heartbeat = utc_now_iso()
        self._heartbeat_stop = threading.Event()
        self._heartbeat_thread: threading.Thread | None = None
        self._cleanup_interval_sec = max(0.0, cleanup_interval_sec)
        self._retention_days = retention_days
        self._max_terminal_tasks = max_terminal_tasks
        self._last_cleanup_monotonic = time.monotonic()
        if recover_on_start:
            self.recover_interrupted()
        self.cleanup_deleted_total = self.store.cleanup(
            retention_days=retention_days,
            max_terminal_tasks=max_terminal_tasks,
        )

    def _stamp(self, task: TaskRecord) -> TaskRecord:
        """Claim a task for this instance and refresh its heartbeat stamp."""
        heartbeat = utc_now_iso()
        self._heartbeat = heartbeat
        return replace(task, owner=self._owner, heartbeat=heartbeat)

    def _restore_cancel_cache(self) -> None:
        """Warm cancellation flags with one DB read at startup (O-20)."""
        for task in self.store.active_tasks():
            self._cancel_cache[task.id] = bool(task.cancel_requested)

    def register(
        self,
        kind: TaskKind,
        handler: TaskHandler,
        *,
        concurrency_key=None,
        max_concurrency: int = 1,
        cancellable: bool = False,
        prepare_retry: RetryPreparer | None = None,
    ):
        with self._lock:
            return self.registry.register(
                kind,
                handler,
                concurrency_key=concurrency_key,
                max_concurrency=max_concurrency,
                cancellable=cancellable,
                prepare_retry=prepare_retry,
            )

    def ensure_registered(
        self,
        kind: TaskKind,
        handler: TaskHandler,
        *,
        concurrency_key=None,
        max_concurrency: int = 1,
        cancellable: bool = False,
        prepare_retry: RetryPreparer | None = None,
    ):
        """Register a lazy route handler once, atomically across request threads."""
        with self._lock:
            if kind in self.registry.kinds():
                return self.registry.require(kind)
            return self.registry.register(
                kind,
                handler,
                concurrency_key=concurrency_key,
                max_concurrency=max_concurrency,
                cancellable=cancellable,
                prepare_retry=prepare_retry,
            )

    def submit(
        self,
        kind: TaskKind,
        title: str,
        *,
        task_id: str | None = None,
        project_id: str | None = None,
        project_name: str | None = None,
        project_path: str | None = None,
        parent_id: str | None = None,
        retry_of: str | None = None,
        visibility: TaskVisibility = TaskVisibility.FOREGROUND,
        input_data: dict[str, Any] | None = None,
        private_input_data: dict[str, Any] | None = None,
        input_summary: dict[str, Any] | None = None,
        reject_if_active: bool = False,
    ) -> TaskRecord:
        registration = self.registry.require(kind)
        task = create_task(
            kind,
            title,
            task_id=task_id,
            project_id=project_id,
            project_name=project_name,
            project_path=project_path,
            parent_id=parent_id,
            retry_of=retry_of,
            visibility=visibility,
            cancellable=registration.cancellable,
            input_data=sanitize_task_payload(dict(input_data or {})),
            input_summary=input_summary,
        )
        task = self._stamp(task)
        cancel_event = threading.Event()
        thread = threading.Thread(
            target=self._run,
            args=(task.id, cancel_event),
            name=f"clio-task-{task.id[:8]}",
            daemon=True,
        )
        with self._condition:
            if self._closed:
                raise TaskManagerClosedError("task manager is closed")
            if reject_if_active:
                key = registration.key_for(task)
                if key is not None:
                    active = self.store.active_tasks()
                    for existing in active:
                        if existing.id == task.id:
                            continue
                        try:
                            existing_registration = self.registry.require(existing.kind)
                        except TaskHandlerNotRegisteredError:
                            continue
                        if existing_registration.key_for(existing) == key:
                            raise TaskAlreadyRunningError(
                                f"an active task already uses concurrency key {key!r}: {existing.id}"
                            )
            self.store.create(task)
            self._cancel_cache[task.id] = False
            self._runtime[task.id] = _RuntimeTask(
                thread=thread,
                cancel_event=cancel_event,
                private_input_data=dict(private_input_data or {}),
                lock=self._task_lock(task.id),
            )
            self._ensure_heartbeat_thread_locked()
            thread.start()
            self._condition.notify_all()
        return task

    def retry(self, task_id: str, *, new_task_id: str | None = None) -> TaskRecord:
        original = self.store.require(task_id)
        if not original.is_terminal:
            raise ValueError("only terminal tasks can be retried")
        if original.input_summary.get("retryable") is False:
            reason = original.input_summary.get("retry_blocked_reason")
            raise ValueError(str(reason) if reason else "task cannot be retried without its ephemeral runtime inputs")
        registration = self.registry.require(original.kind)
        retry_input = registration.prepare_retry(original) if registration.prepare_retry else original.input_data
        return self.submit(
            original.kind,
            original.title,
            task_id=new_task_id,
            project_id=original.project_id,
            project_name=original.project_name,
            project_path=original.project_path,
            parent_id=original.parent_id,
            retry_of=original.id,
            visibility=original.visibility,
            input_data=retry_input,
            input_summary=original.input_summary,
            reject_if_active=True,
        )

    def request_cancel(self, task_id: str) -> TaskRecord:
        # Verify existence before taking/creating a lock: cancelling a random
        # ID must not leave a lock behind (O-17).
        self.store.require(task_id)
        lock = self._task_lock(task_id)
        with lock:
            self._flush_pending_progress_locked(task_id)
            task = self.store.require(task_id)
            if task.is_terminal:
                return task
            if not task.cancellable:
                raise TaskNotCancellableError(f"task is not cancellable: {task_id}")
            with self._condition:
                runtime = self._runtime.get(task_id)
                if runtime is not None:
                    runtime.cancel_event.set()
                self._cancel_cache[task_id] = True
            target = TaskStatus.CANCELLED if task.status is TaskStatus.QUEUED else TaskStatus.CANCELLING
            if task.status is TaskStatus.CANCELLING:
                return task
            changed_at = utc_now_iso()
            cancel_message = t("task.cancelled") if target is TaskStatus.CANCELLED else t("task.cancelling")
            updated = self._stamp(transition_task(task, target, at=changed_at, message=cancel_message))
            event = TaskEvent(
                task_id=task.id,
                type=TaskEventType.CANCEL_REQUESTED,
                created_at=changed_at,
                message=updated.message,
                level=TaskEventLevel.WARNING,
                data={"from": task.status.value, "to": target.value},
            )
            self.store.save_with_event(updated, event, expected_status=task.status)
        self._notify()
        return updated

    def is_cancel_requested(self, task_id: str) -> bool:
        """Check cancellation without a DB round-trip on every poll (O-20)."""
        with self._lock:
            cached = self._cancel_cache.get(task_id)
            if cached is True:
                return True
            runtime = self._runtime.get(task_id)
            if runtime is not None and runtime.cancel_event.is_set():
                self._cancel_cache[task_id] = True
                return True
            if cached is False:
                return False
        # Unknown id: load the persisted state once, then cache it.
        requested = bool(self.store.require(task_id).cancel_requested)
        with self._lock:
            self._cancel_cache[task_id] = requested
        return requested

    def increment_progress(self, task_id: str, *, message: str | None = None) -> int:
        """Atomically advance ``current`` under the task lock and return it."""
        lock = self._task_lock(task_id)
        with lock:
            task = self._visible_task(task_id)
            updated = self._update_progress_locked(task_id, current=task.current + 1, message=message)
            return updated.current

    def update_progress(
        self,
        task_id: str,
        *,
        phase: str | None = None,
        current: int | None = None,
        total: int | None = None,
        message: str | None = None,
    ) -> TaskRecord:
        lock = self._task_lock(task_id)
        with lock:
            return self._update_progress_locked(task_id, phase=phase, current=current, total=total, message=message)

    def _visible_task(self, task_id: str) -> TaskRecord:
        """Latest task state including progress not yet persisted."""
        task = self.store.require(task_id)
        pending = self._progress_states.get(task_id)
        if pending is None:
            return task
        return replace(
            task,
            phase=pending.task.phase,
            current=pending.task.current,
            total=pending.task.total,
            progress_pct=pending.task.progress_pct,
            eta_sec=pending.task.eta_sec,
            message=pending.task.message,
        )

    def _update_progress_locked(
        self,
        task_id: str,
        *,
        phase: str | None = None,
        current: int | None = None,
        total: int | None = None,
        message: str | None = None,
    ) -> TaskRecord:
        task = self._visible_task(task_id)
        if task.status not in {TaskStatus.RUNNING, TaskStatus.CANCELLING}:
            raise InvalidTaskTransition(f"cannot update progress for {task.status.value} task")
        next_current = task.current if current is None else current
        next_total = task.total if total is None else total
        changed_at = utc_now_iso()
        updated = replace(
            task,
            phase=task.phase if phase is None else phase,
            current=next_current,
            total=next_total,
            progress_pct=normalized_progress(next_current, next_total),
            # Keep a fresh estimate on the in-memory record; API/SSE readers
            # that reload from the store derive the same value from timestamps.
            eta_sec=estimate_task_eta_sec(next_current, next_total, started_at=task.started_at),
            message=task.message if message is None else message,
            heartbeat_at=changed_at,
            updated_at=changed_at,
        )
        updated = self._stamp(updated)
        pending = self._progress_states.get(task_id)
        last_pct = pending.persisted_pct if pending is not None else task.progress_pct
        last_at = pending.persisted_at if pending is not None else 0.0
        now = time.monotonic()
        pct = updated.progress_pct
        pct_delta = abs(pct - last_pct) if pct is not None and last_pct is not None else float("inf")
        if pct_delta < 1.0 and now - last_at < 1.0:
            # ffmpeg can emit dozens of lines per second; keep the newest
            # state in memory and persist on the next meaningful step.
            self._progress_states[task_id] = _ProgressState(updated, last_pct, last_at)
            return updated
        event = TaskEvent(
            task_id=task.id,
            type=TaskEventType.PROGRESS,
            created_at=changed_at,
            message=updated.message,
            data={
                "phase": updated.phase,
                "current": updated.current,
                "total": updated.total,
                "progress_pct": updated.progress_pct,
                "eta_sec": updated.eta_sec,
            },
        )
        self.store.save_with_event(updated, event, expected_status=task.status)
        self._progress_states[task_id] = _ProgressState(updated, pct, now)
        self._notify()
        return updated

    def _flush_pending_progress_locked(self, task_id: str) -> None:
        """Persist the newest throttled progress before a terminal write."""
        pending = self._progress_states.pop(task_id, None)
        if pending is None:
            return
        task = self.store.require(task_id)
        if task.is_terminal:
            return
        current_values = (task.phase, task.current, task.total, task.progress_pct, task.message)
        pending_values = (
            pending.task.phase,
            pending.task.current,
            pending.task.total,
            pending.task.progress_pct,
            pending.task.message,
        )
        if current_values == pending_values:
            return
        changed_at = utc_now_iso()
        updated = self._stamp(
            replace(
                task,
                phase=pending.task.phase,
                current=pending.task.current,
                total=pending.task.total,
                progress_pct=pending.task.progress_pct,
                eta_sec=pending.task.eta_sec,
                message=pending.task.message,
                heartbeat_at=changed_at,
                updated_at=changed_at,
            )
        )
        event = TaskEvent(
            task_id=task.id,
            type=TaskEventType.PROGRESS,
            created_at=changed_at,
            message=updated.message,
            data={
                "phase": updated.phase,
                "current": updated.current,
                "total": updated.total,
                "progress_pct": updated.progress_pct,
                "eta_sec": updated.eta_sec,
            },
        )
        self.store.save_with_event(updated, event, expected_status=task.status)
        self._notify()

    def append_log(
        self,
        task_id: str,
        message: str,
        *,
        level: TaskEventLevel = TaskEventLevel.INFO,
    ) -> TaskEvent:
        lock = self._task_lock(task_id)
        with lock:
            task = self.store.require(task_id)
            if task.is_terminal:
                raise InvalidTaskTransition(f"cannot append log to {task.status.value} task")
            self._heartbeat = utc_now_iso()
            event = self.store.append_event(
                TaskEvent(
                    task_id=task_id,
                    type=TaskEventType.LOG,
                    created_at=utc_now_iso(),
                    message=message,
                    level=level,
                ),
                owner=self._owner,
                heartbeat=self._heartbeat,
            )
        self._notify()
        return event

    def wait(self, task_id: str, *, timeout: float = 30.0) -> TaskRecord:
        if timeout < 0:
            raise ValueError("timeout must be non-negative")
        deadline = time.monotonic() + timeout
        with self._condition:
            while True:
                task = self.store.require(task_id)
                if task.is_terminal:
                    return task
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"task did not finish within {timeout}s: {task_id}")
                self._condition.wait(timeout=remaining)

    def recover_interrupted(self) -> int:
        recovered = 0
        active_statuses = (TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.CANCELLING)
        stale_before = (
            (dt.datetime.now(UTC_TZ) - dt.timedelta(seconds=_HEARTBEAT_STALE_SEC))
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )
        while True:
            tasks = self.store.recoverable_active_tasks(owner=self._owner, stale_before=stale_before, limit=200)
            if not tasks:
                return recovered
            for task in tasks:
                lock = self._task_lock(task.id)
                with lock:
                    current = self.store.require(task.id)
                    if current.status not in active_statuses:
                        continue
                    changed_at = utc_now_iso()
                    updated = self._stamp(
                        transition_task(
                            current,
                            TaskStatus.INTERRUPTED,
                            at=changed_at,
                            message=t("task.restart_interrupted"),
                        )
                    )
                    event = TaskEvent(
                        task_id=current.id,
                        type=TaskEventType.STATUS,
                        created_at=changed_at,
                        message=updated.message,
                        level=TaskEventLevel.WARNING,
                        data={"from": current.status.value, "to": TaskStatus.INTERRUPTED.value},
                    )
                    try:
                        self.store.save_with_event(updated, event, expected_status=current.status)
                    except TaskUpdateConflictError:
                        continue
                    recovered += 1

    def shutdown(self, *, timeout: float = 5.0) -> None:
        with self._condition:
            self._closed = True
            task_ids = list(self._runtime)
        self.store.stop_waiters()
        for task_id in task_ids:
            try:
                self.request_cancel(task_id)
            except TaskNotCancellableError:
                continue
        deadline = time.monotonic() + max(0.0, timeout)
        for task_id in task_ids:
            with self._lock:
                runtime = self._runtime.get(task_id)
            if runtime is None:
                continue
            runtime.thread.join(timeout=max(0.0, deadline - time.monotonic()))
            if runtime.thread.is_alive():
                self._interrupt_active_task(task_id, t("task.shutdown_interrupted"))
        self._heartbeat_stop.set()
        heartbeat_thread = self._heartbeat_thread
        if heartbeat_thread is not None and heartbeat_thread is not threading.current_thread():
            heartbeat_thread.join(timeout=min(max(0.0, timeout), 1.0))

    def _ensure_heartbeat_thread_locked(self) -> None:
        if self._heartbeat_thread is not None and self._heartbeat_thread.is_alive():
            self._heartbeat_stop.clear()
            return
        self._heartbeat_stop.clear()
        self._heartbeat_thread = threading.Thread(
            target=self._heartbeat_loop,
            name="clio-task-heartbeat",
            daemon=True,
        )
        self._heartbeat_thread.start()

    def _heartbeat_loop(self) -> None:
        while not self._heartbeat_stop.wait(_HEARTBEAT_INTERVAL_SEC):
            with self._lock:
                if not self._runtime:
                    self._heartbeat_thread = None
                    return
            heartbeat = utc_now_iso()
            try:
                self.store.heartbeat_owned_active_tasks(owner=self._owner, heartbeat=heartbeat)
            except Exception:  # Heartbeat failure must not terminate task execution.
                logger.exception("task heartbeat update failed")
        with self._lock:
            if self._heartbeat_thread is threading.current_thread():
                self._heartbeat_thread = None

    def runtime_task_ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._runtime)

    def _run(self, task_id: str, cancel_event: threading.Event) -> None:
        semaphore: threading.BoundedSemaphore | None = None
        try:
            registration = self.registry.require(self.store.require(task_id).kind)
            task = self.store.require(task_id)
            key = registration.key_for(task)
            if key is not None:
                semaphore = self._semaphore_for(key, registration.max_concurrency)
                semaphore.acquire()
            task = self.store.require(task_id)
            if task.is_terminal:
                return
            if cancel_event.is_set():
                self.request_cancel(task_id)
                return
            running = self._transition_status(task_id, TaskStatus.RUNNING)
            with self._lock:
                runtime = self._runtime.get(task_id)
                private_input = dict(runtime.private_input_data) if runtime is not None else {}
            context = TaskContext(
                task=running,
                input_data={**running.input_data, **private_input},
                reporter=TaskReporter(self, task_id),
                cancel_event=cancel_event,
            )
            result = registration.handler(context)
            if cancel_event.is_set():
                self._finish_cancelled(task_id)
            else:
                self._finish_succeeded(task_id, result or {})
        except TaskCancelled as e:
            self._finish_cancelled(task_id, message=str(e))
        except Exception as e:  # noqa: BLE001 - task executors must persist every failure as a failed task
            self._finish_failed(task_id, e)
        finally:
            if semaphore is not None:
                semaphore.release()
            self._maybe_cleanup()
            with self._condition:
                self._runtime.pop(task_id, None)
                if not self._runtime:
                    self._heartbeat_stop.set()
                self._condition.notify_all()
            self._release_task_lock_if_terminal(task_id)

    def _transition_status(
        self,
        task_id: str,
        target: TaskStatus,
        *,
        message: str | None = None,
        level: TaskEventLevel = TaskEventLevel.INFO,
        error_code: str | None = None,
        error_message: str | None = None,
        result_summary: dict[str, Any] | None = None,
    ) -> TaskRecord:
        lock = self._task_lock(task_id)
        with lock:
            self._flush_pending_progress_locked(task_id)
            task = self.store.require(task_id)
            changed_at = utc_now_iso()
            updated = transition_task(
                task,
                target,
                at=changed_at,
                message=message,
                error_code=error_code,
                error_message=error_message,
            )
            if result_summary is not None:
                updated = replace(updated, result_summary=sanitize_task_payload(dict(result_summary)))
            updated = self._stamp(updated)
            event = TaskEvent(
                task_id=task.id,
                type=TaskEventType.STATUS,
                created_at=changed_at,
                message=updated.message,
                level=level,
                data={"from": task.status.value, "to": target.value},
            )
            self.store.save_with_event(updated, event, expected_status=task.status)
        self._notify()
        return updated

    def _finish_succeeded(self, task_id: str, result: dict[str, Any]) -> TaskRecord:
        lock = self._task_lock(task_id)
        with lock:
            self._flush_pending_progress_locked(task_id)
            task = self.store.require(task_id)
            if task.is_terminal:
                return task
            changed_at = utc_now_iso()
            completed = transition_task(task, TaskStatus.SUCCEEDED, at=changed_at, message=t("task.completed"))
            updated = replace(
                completed,
                current=completed.total if completed.total > 0 else completed.current,
                progress_pct=100.0 if completed.total > 0 else completed.progress_pct,
                result_summary=sanitize_task_payload(dict(result)),
            )
            updated = self._stamp(updated)
            event = TaskEvent(
                task_id=task.id,
                type=TaskEventType.STATUS,
                created_at=changed_at,
                message=updated.message,
                data={"from": task.status.value, "to": TaskStatus.SUCCEEDED.value},
            )
            self.store.save_with_event(updated, event, expected_status=task.status)
        self._notify()
        return updated

    def _finish_cancelled(self, task_id: str, *, message: str | None = None) -> TaskRecord:
        task = self.store.require(task_id)
        if task.is_terminal:
            return task
        return self._transition_status(
            task_id,
            TaskStatus.CANCELLED,
            message=message or t("task.cancelled"),
            level=TaskEventLevel.WARNING,
        )

    def _finish_failed(self, task_id: str, error: Exception) -> TaskRecord:
        task = self.store.require(task_id)
        if task.is_terminal:
            return task
        with self._lock:
            runtime = self._runtime.get(task_id)
            cancelled = runtime is not None and runtime.cancel_event.is_set()
        if cancelled:
            return self._finish_cancelled(task_id, message=str(error) or t("task.cancelled"))
        return self._transition_status(
            task_id,
            TaskStatus.FAILED,
            message=str(error) or error.__class__.__name__,
            level=TaskEventLevel.ERROR,
            error_code="worker_error",
            error_message=str(error) or error.__class__.__name__,
            result_summary=getattr(error, "result_summary", None),
        )

    def _semaphore_for(self, key: str, limit: int) -> threading.BoundedSemaphore:
        with self._lock:
            existing_limit = self._semaphore_limits.get(key)
            if existing_limit is not None and existing_limit != limit:
                raise TaskConcurrencyPolicyError(
                    f"concurrency key {key!r} uses conflicting limits: {existing_limit} and {limit}"
                )
            self._semaphore_limits[key] = limit
            return self._semaphores.setdefault(key, threading.BoundedSemaphore(limit))

    def _interrupt_active_task(self, task_id: str, message: str) -> TaskRecord:
        lock = self._task_lock(task_id)
        with lock:
            self._flush_pending_progress_locked(task_id)
            task = self.store.require(task_id)
            if task.is_terminal:
                return task
            changed_at = utc_now_iso()
            updated = self._stamp(transition_task(task, TaskStatus.INTERRUPTED, at=changed_at, message=message))
            event = TaskEvent(
                task_id=task.id,
                type=TaskEventType.STATUS,
                created_at=changed_at,
                message=message,
                level=TaskEventLevel.WARNING,
                data={"from": task.status.value, "to": TaskStatus.INTERRUPTED.value},
            )
            self.store.save_with_event(updated, event, expected_status=task.status)
        self._notify()
        return updated

    def _task_lock(self, task_id: str) -> threading.Lock:
        with self._lock:
            return self._task_locks.setdefault(task_id, threading.Lock())

    def _release_task_lock_if_terminal(self, task_id: str) -> None:
        try:
            task = self.store.require(task_id)
        except TaskStoreError:
            return
        if not task.is_terminal:
            return
        with self._lock:
            if task_id not in self._runtime:
                self._task_locks.pop(task_id, None)
                self._progress_states.pop(task_id, None)

    def _notify(self) -> None:
        with self._condition:
            self._condition.notify_all()

    def _maybe_cleanup(self) -> None:
        now = time.monotonic()
        with self._lock:
            if now - self._last_cleanup_monotonic < self._cleanup_interval_sec:
                return
            self._last_cleanup_monotonic = now
        deleted = self.store.cleanup(
            retention_days=self._retention_days,
            max_terminal_tasks=self._max_terminal_tasks,
        )
        with self._lock:
            self.cleanup_deleted_total += deleted
