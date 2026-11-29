from __future__ import annotations

import builtins
import json
import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from clio.i18n import t
from clio.task_center.models import (
    TERMINAL_TASK_STATUSES,
    UTC_TZ,
    Notification,
    NotificationSeverity,
    TaskEvent,
    TaskEventLevel,
    TaskEventType,
    TaskKind,
    TaskRecord,
    TaskStatus,
    TaskVisibility,
    notification_data,
    notification_id,
    utc_now_iso,
)
from clio.task_center.schema import initialize_schema


class TaskStoreError(RuntimeError):
    pass


class TaskAlreadyExistsError(TaskStoreError):
    pass


class TaskNotFoundError(TaskStoreError):
    pass


class TaskUpdateConflictError(TaskStoreError):
    pass


class TaskStoreDataError(TaskStoreError):
    pass


@dataclass(frozen=True, slots=True)
class TaskQuery:
    project_id: str | None = None
    statuses: tuple[TaskStatus, ...] = ()
    kinds: tuple[TaskKind, ...] = ()
    visibility: TaskVisibility | None = None
    limit: int = 50
    offset: int = 0

    def __post_init__(self) -> None:
        if not 1 <= self.limit <= 200:
            raise ValueError("task query limit must be between 1 and 200")
        if self.offset < 0:
            raise ValueError("task query offset must be non-negative")


@dataclass(frozen=True, slots=True)
class NotificationQuery:
    unread_only: bool = False
    severities: tuple[NotificationSeverity, ...] = ()
    project_id: str | None = None
    limit: int = 50
    offset: int = 0

    def __post_init__(self) -> None:
        if not 1 <= self.limit <= 200:
            raise ValueError("notification query limit must be between 1 and 200")
        if self.offset < 0:
            raise ValueError("notification query offset must be non-negative")


class TaskStore:
    def __init__(self, path: Path, *, busy_timeout_ms: int = 5000):
        if busy_timeout_ms <= 0:
            raise ValueError("busy_timeout_ms must be positive")
        self.path = path
        self._busy_timeout_ms = busy_timeout_ms
        self._schema_lock = threading.RLock()
        self._schema_identity: tuple[int, int, int] | None = None
        # One connection per thread: reconnecting and replaying PRAGMAs for
        # every task read/write was the dominant task-center overhead.
        self._local = threading.local()
        self._connections_lock = threading.Lock()
        self._connections: list[sqlite3.Connection] = []
        self._db_signature: tuple[int, int, int, int, tuple[int, int] | None] | None = None
        # The committed event cursor is mirrored in memory so SSE waiters can
        # compare a sequence under the condition without querying SQLite.
        self._seq_lock = threading.Lock()
        self._latest_event_seq = 0
        # Writers notify this condition after committing; SSE streams wait here
        # instead of polling SQLite while idle.
        self._change_condition = threading.Condition()
        self._waiters_stopped = False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_()

    def _init_(self) -> None:
        """Create the database and bootstrap the schema exactly once."""
        connection = self._new_connection()
        self._local.connection = connection
        self._ensure_schema(connection)
        self._db_signature = self._file_signature()
        self._latest_event_seq = self._query_latest_event_seq(connection)

    def _file_signature(self) -> tuple[int, int, int, int, tuple[int, int] | None]:
        stat = self.path.stat()
        # An external writer usually appends to the WAL instead of touching the
        # main file, so include it when detecting out-of-band schema changes.
        wal = Path(f"{self.path}-wal")
        try:
            wal_stat = wal.stat()
            wal_signature: tuple[int, int] | None = (wal_stat.st_mtime_ns, wal_stat.st_size)
        except FileNotFoundError:
            wal_signature = None
        return (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size, wal_signature)

    def _new_connection(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.path,
            timeout=self._busy_timeout_ms / 1000,
            isolation_level=None,
            # Connections stay thread-affine via ``_local``; allowing cross-thread
            # close lets ``close()`` release pooled connections during teardown.
            check_same_thread=False,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(f"PRAGMA busy_timeout = {self._busy_timeout_ms}")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = NORMAL")
        with self._connections_lock:
            self._connections.append(connection)
        return connection

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection: sqlite3.Connection | None = getattr(self._local, "connection", None)
        if connection is None:
            connection = self._new_connection()
            self._local.connection = connection
            self._refresh_schema_if_changed(connection)
        elif self._file_signature() != self._db_signature:
            # The database may have been replaced/migrated by another process.
            # A stat() is cheap; the schema check only runs when it actually
            # changed, keeping the steady-state path free of PRAGMA round trips.
            self._refresh_schema_if_changed(connection)
        try:
            yield connection
        finally:
            # A failed writer must not leave its thread-local connection inside
            # a transaction and poison every later operation on that thread.
            if connection.in_transaction:
                connection.rollback()

    def _refresh_schema_if_changed(self, connection: sqlite3.Connection) -> None:
        with self._schema_lock:
            signature = self._file_signature()
            if signature == self._db_signature:
                return
            self._ensure_schema(connection)
            self._db_signature = self._file_signature()
            self._latest_event_seq = self._query_latest_event_seq(connection)

    @staticmethod
    def _query_latest_event_seq(connection: sqlite3.Connection) -> int:
        return int(connection.execute("SELECT COALESCE(MAX(seq), 0) FROM task_events").fetchone()[0])

    def close(self) -> None:
        """Close all pooled connections; the store must not be reused afterwards."""
        with self._connections_lock:
            connections = self._connections
            self._connections = []
        self._local.connection = None
        for connection in connections:
            connection.close()

    def _ensure_schema(self, connection: sqlite3.Connection) -> None:
        with self._schema_lock:
            stat = self.path.stat()
            schema_version = int(connection.execute("PRAGMA schema_version").fetchone()[0])
            identity = (stat.st_dev, stat.st_ino, schema_version)
            if identity == self._schema_identity:
                return
            initialize_schema(connection)
            stat = self.path.stat()
            schema_version = int(connection.execute("PRAGMA schema_version").fetchone()[0])
            self._schema_identity = (stat.st_dev, stat.st_ino, schema_version)

    def create(self, task: TaskRecord) -> TaskRecord:
        event = TaskEvent(
            task_id=task.id,
            type=TaskEventType.CREATED,
            created_at=task.created_at,
            message=task.message or task.title,
            data={"kind": task.kind.value, "status": task.status.value},
        )
        try:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                self._insert_task(connection, task, updated_at=event.created_at)
                saved_event = self._insert_event(connection, event)
                connection.commit()
        except sqlite3.IntegrityError as e:
            raise TaskAlreadyExistsError(f"task already exists: {task.id}") from e
        self._notify_change(event_seq=saved_event.seq)
        return task

    def get(self, task_id: str) -> TaskRecord | None:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return self._row_to_task(row) if row is not None else None

    def get_many(self, task_ids: Iterable[str]) -> dict[str, TaskRecord]:
        """Load several tasks in one read so event streams avoid N+1 queries."""
        ids = list(dict.fromkeys(str(task_id) for task_id in task_ids))
        if not ids:
            return {}
        tasks: dict[str, TaskRecord] = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            placeholders = ", ".join("?" for _ in chunk)
            with self._connect() as connection:
                rows = connection.execute(
                    f"SELECT * FROM tasks WHERE id IN ({placeholders})",  # noqa: S608
                    chunk,
                ).fetchall()
            for row in rows:
                task = self._row_to_task(row)
                tasks[task.id] = task
        return tasks

    def require(self, task_id: str) -> TaskRecord:
        task = self.get(task_id)
        if task is None:
            raise TaskNotFoundError(f"task not found: {task_id}")
        return task

    def list(self, query: TaskQuery | None = None) -> builtins.list[TaskRecord]:
        query = query or TaskQuery()
        where: builtins.list[str] = []
        params: builtins.list[Any] = []
        if query.project_id is not None:
            where.append("project_id = ?")
            params.append(query.project_id)
        self._append_enum_filter(where, params, "status", query.statuses)
        self._append_enum_filter(where, params, "kind", query.kinds)
        if query.visibility is not None:
            where.append("visibility = ?")
            params.append(query.visibility.value)
        sql = "SELECT * FROM tasks"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?"
        params.extend((query.limit, query.offset))
        with self._connect() as connection:
            rows = connection.execute(sql, params).fetchall()
        return [self._row_to_task(row) for row in rows]

    def count(self, query: TaskQuery | None = None) -> int:
        query = query or TaskQuery()
        where: builtins.list[str] = []
        params: builtins.list[Any] = []
        if query.project_id is not None:
            where.append("project_id = ?")
            params.append(query.project_id)
        self._append_enum_filter(where, params, "status", query.statuses)
        self._append_enum_filter(where, params, "kind", query.kinds)
        if query.visibility is not None:
            where.append("visibility = ?")
            params.append(query.visibility.value)
        sql = "SELECT COUNT(*) FROM tasks"
        if where:
            sql += " WHERE " + " AND ".join(where)
        with self._connect() as connection:
            return int(connection.execute(sql, params).fetchone()[0])

    def active_tasks(self) -> builtins.list[TaskRecord]:
        statuses = (TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.CANCELLING)
        placeholders = ", ".join("?" for _ in statuses)
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM tasks WHERE status IN ({placeholders}) ORDER BY updated_at DESC, id DESC",  # noqa: S608
                [status.value for status in statuses],
            ).fetchall()
        return [self._row_to_task(row) for row in rows]

    def recoverable_active_tasks(self, *, owner: str, stale_before: str, limit: int = 200) -> builtins.list[TaskRecord]:
        """Active tasks that may be interrupted by a restarting manager.

        Tasks still reporting a fresh heartbeat from a *different* manager are
        skipped; unowned, self-owned, or stale-heartbeat tasks are recoverable.
        """
        statuses = (TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.CANCELLING)
        placeholders = ", ".join("?" for _ in statuses)
        with self._connect() as connection:
            rows = connection.execute(
                f"""SELECT * FROM tasks WHERE status IN ({placeholders})
                    AND (owner IS NULL OR owner = ? OR heartbeat IS NULL OR heartbeat < ?)
                    ORDER BY updated_at DESC, id DESC LIMIT ?""",  # noqa: S608
                (*[status.value for status in statuses], owner, stale_before, limit),
            ).fetchall()
        return [self._row_to_task(row) for row in rows]

    def heartbeat_owned_active_tasks(self, *, owner: str, heartbeat: str) -> int:
        """Refresh liveness for active tasks owned by one manager instance."""
        statuses = (TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.CANCELLING)
        placeholders = ", ".join("?" for _ in statuses)
        with self._connect() as connection:
            cursor = connection.execute(
                f"UPDATE tasks SET heartbeat = ? WHERE owner = ? AND status IN ({placeholders})",  # noqa: S608
                (heartbeat, owner, *[status.value for status in statuses]),
            )
            return cursor.rowcount

    def snapshot(self, query: TaskQuery | None = None) -> tuple[builtins.list[TaskRecord], int, int]:
        """Return list, count and event cursor from one SQLite read snapshot."""
        query = query or TaskQuery()
        where: builtins.list[str] = []
        params: builtins.list[Any] = []
        if query.project_id is not None:
            where.append("project_id = ?")
            params.append(query.project_id)
        self._append_enum_filter(where, params, "status", query.statuses)
        self._append_enum_filter(where, params, "kind", query.kinds)
        if query.visibility is not None:
            where.append("visibility = ?")
            params.append(query.visibility.value)
        clause = " WHERE " + " AND ".join(where) if where else ""
        list_sql = f"SELECT * FROM tasks{clause} ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?"  # noqa: S608
        count_sql = f"SELECT COUNT(*) FROM tasks{clause}"  # noqa: S608
        with self._connect() as connection:
            connection.execute("BEGIN")
            # Establish the read snapshot with the cursor first. A task created
            # afterwards is absent from the list and will therefore be replayed
            # by SSE after this cursor; a task created before it appears in both.
            latest_seq = int(connection.execute("SELECT COALESCE(MAX(seq), 0) FROM task_events").fetchone()[0])
            rows = connection.execute(list_sql, [*params, query.limit, query.offset]).fetchall()
            total = int(connection.execute(count_sql, params).fetchone()[0])
            connection.commit()
        return [self._row_to_task(row) for row in rows], total, latest_seq

    def save_with_event(
        self,
        task: TaskRecord,
        event: TaskEvent,
        *,
        expected_status: TaskStatus | None = None,
    ) -> tuple[TaskRecord, TaskEvent]:
        if event.task_id != task.id:
            raise ValueError("task event does not belong to task")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            params = self._task_update_params(task, event.created_at)
            sql = """
                UPDATE tasks SET
                    kind = ?, status = ?, title = ?, project_id = ?, project_name = ?, project_path = ?,
                    parent_id = ?, retry_of = ?, visibility = ?, created_at = ?, started_at = ?, finished_at = ?,
                    heartbeat_at = ?, owner = ?, heartbeat = ?, updated_at = ?, phase = ?, current = ?, total = ?,
                    progress_pct = ?, message = ?, cancellable = ?, cancel_requested = ?, error_code = ?,
                    error_message = ?, input_data_json = ?, input_summary_json = ?, result_summary_json = ?
                WHERE id = ?
            """
            if expected_status is not None:
                sql += " AND status = ?"
                params.append(expected_status.value)
            cursor = connection.execute(sql, params)
            if cursor.rowcount != 1:
                exists = connection.execute("SELECT status FROM tasks WHERE id = ?", (task.id,)).fetchone()
                connection.rollback()
                if exists is None:
                    raise TaskNotFoundError(f"task not found: {task.id}")
                expected = expected_status.value if expected_status else "existing"
                raise TaskUpdateConflictError(f"task {task.id} status changed: expected {expected}")
            saved_event = self._insert_event(connection, event)
            connection.commit()
        self._notify_change(event_seq=saved_event.seq)
        return task, saved_event

    def append_event(
        self,
        event: TaskEvent,
        *,
        owner: str | None = None,
        heartbeat: str | None = None,
    ) -> TaskEvent:
        try:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                saved = self._insert_event(connection, event)
                connection.execute(
                    "UPDATE tasks SET updated_at = ?, heartbeat_at = ?, "
                    "owner = COALESCE(?, owner), heartbeat = COALESCE(?, heartbeat) WHERE id = ?",
                    (event.created_at, event.created_at, owner, heartbeat, event.task_id),
                )
                connection.commit()
        except sqlite3.IntegrityError as e:
            raise TaskNotFoundError(f"task not found: {event.task_id}") from e
        self._notify_change(event_seq=saved.seq)
        return saved

    def events(
        self,
        *,
        after_seq: int = 0,
        task_id: str | None = None,
        limit: int = 200,
    ) -> builtins.list[TaskEvent]:
        if after_seq < 0:
            raise ValueError("after_seq must be non-negative")
        if not 1 <= limit <= 1000:
            raise ValueError("event limit must be between 1 and 1000")
        where = ["seq > ?"]
        params: builtins.list[Any] = [after_seq]
        if task_id is not None:
            where.append("task_id = ?")
            params.append(task_id)
        params.append(limit)
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM task_events WHERE {' AND '.join(where)} ORDER BY seq ASC LIMIT ?",  # noqa: S608
                params,
            ).fetchall()
        return [self._row_to_event(row) for row in rows]

    def latest_event_seq(self) -> int:
        with self._connect() as connection:
            row = connection.execute("SELECT COALESCE(MAX(seq), 0) FROM task_events").fetchone()
        return int(row[0])

    def recent_events(self, task_id: str, *, limit: int = 200) -> builtins.list[TaskEvent]:
        if not 1 <= limit <= 1000:
            raise ValueError("event limit must be between 1 and 1000")
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM task_events WHERE task_id = ? ORDER BY seq DESC LIMIT ?",
                (task_id, limit),
            ).fetchall()
        return [self._row_to_event(row) for row in reversed(rows)]

    def _notify_change(self, *, event_seq: int | None = None) -> None:
        if event_seq is not None:
            # Publish the seq only after the writer committed, so a woken SSE
            # waiter always finds the event in the database.
            with self._seq_lock:
                self._latest_event_seq = max(self._latest_event_seq, event_seq)
        with self._change_condition:
            self._change_condition.notify_all()

    def stop_waiters(self) -> None:
        """Permanently retire SSE waiters without blocking in-flight writes."""
        with self._change_condition:
            self._waiters_stopped = True
            self._change_condition.notify_all()

    @property
    def waiters_stopped(self) -> bool:
        with self._change_condition:
            return self._waiters_stopped

    def wait_for_events(self, *, after_seq: int, timeout: float, limit: int = 200) -> builtins.list[TaskEvent]:
        """Return events after ``after_seq``, sleeping until one is committed.

        Only the in-memory cursor is compared under the condition lock; the
        SQLite query runs after releasing it so writers and other SSE streams
        are never blocked by a waiter's read.
        """
        with self._change_condition:
            if self._waiters_stopped:
                return []
            deadline = time.monotonic() + max(0.0, timeout)
            while self._latest_event_seq <= after_seq and not self._waiters_stopped:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._change_condition.wait(remaining)
            if self._waiters_stopped:
                return []
        # A timeout still performs one query so events committed by another
        # process (which cannot bump this instance's in-memory cursor) are seen.
        return self.events(after_seq=after_seq, limit=limit)

    def wait_for_notification_revision(self, *, after_seq: int, timeout: float) -> int:
        """Return the notification revision, sleeping until it advances."""
        with self._change_condition:
            if self._waiters_stopped:
                return after_seq
            revision = self.latest_notification_seq()
            if revision > after_seq:
                return revision
            if not self._change_condition.wait(timeout) or self._waiters_stopped:
                return after_seq
            return max(after_seq, self.latest_notification_seq())

    def create_notification(self, notification: Notification) -> Notification:
        """Persist a UI-originated notification, returning the deduped row."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            saved = self._insert_notification(connection, notification)
            connection.commit()
        self._notify_change()
        return saved

    def list_notifications(self, query: NotificationQuery | None = None) -> builtins.list[Notification]:
        query = query or NotificationQuery()
        where: builtins.list[str] = []
        params: builtins.list[Any] = []
        if query.unread_only:
            where.append("read_at IS NULL")
        if query.project_id is not None:
            where.append("project_id = ?")
            params.append(query.project_id)
        if query.severities:
            placeholders = ",".join("?" for _ in query.severities)
            where.append(f"severity IN ({placeholders})")
            params.extend(item.value for item in query.severities)
        clause = " WHERE " + " AND ".join(where) if where else ""
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM notifications{clause} ORDER BY seq DESC LIMIT ? OFFSET ?",  # noqa: S608
                [*params, query.limit, query.offset],
            ).fetchall()
        return [self._row_to_notification(row) for row in rows]

    def notification_snapshot(
        self, query: NotificationQuery | None = None
    ) -> tuple[builtins.list[Notification], int, int, int]:
        """Return inbox rows, unread count, total count, and revision."""
        query = query or NotificationQuery()
        where: builtins.list[str] = []
        params: builtins.list[Any] = []
        if query.unread_only:
            where.append("read_at IS NULL")
        if query.project_id is not None:
            where.append("project_id = ?")
            params.append(query.project_id)
        if query.severities:
            placeholders = ",".join("?" for _ in query.severities)
            where.append(f"severity IN ({placeholders})")
            params.extend(item.value for item in query.severities)
        clause = " WHERE " + " AND ".join(where) if where else ""
        unread_clause = " AND project_id = ?" if query.project_id is not None else ""
        unread_params = [query.project_id] if query.project_id is not None else []
        with self._connect() as connection:
            connection.execute("BEGIN")
            latest_seq = self._notification_revision(connection)
            rows = connection.execute(
                f"SELECT * FROM notifications{clause} ORDER BY seq DESC LIMIT ? OFFSET ?",  # noqa: S608
                [*params, query.limit, query.offset],
            ).fetchall()
            total = int(
                connection.execute(
                    f"SELECT COUNT(*) FROM notifications{clause}",  # noqa: S608
                    params,
                ).fetchone()[0]
            )
            unread = int(
                connection.execute(
                    f"SELECT COUNT(*) FROM notifications WHERE read_at IS NULL{unread_clause}",  # noqa: S608
                    unread_params,
                ).fetchone()[0]
            )
            connection.commit()
        return [self._row_to_notification(row) for row in rows], unread, total, latest_seq

    def count_unread_notifications(self, *, project_id: str | None = None) -> int:
        where = ["read_at IS NULL"]
        params: builtins.list[Any] = []
        if project_id is not None:
            where.append("project_id = ?")
            params.append(project_id)
        with self._connect() as connection:
            row = connection.execute(
                f"SELECT COUNT(*) FROM notifications WHERE {' AND '.join(where)}",  # noqa: S608
                params,
            ).fetchone()
        return int(row[0])

    def latest_notification_seq(self) -> int:
        with self._connect() as connection:
            return self._notification_revision(connection)

    def mark_notification_read(
        self, notification_id_value: str, *, read: bool = True, project_id: str | None = None
    ) -> Notification | None:
        read_at = utc_now_iso() if read else None
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            where = ["id = ?"]
            params: builtins.list[Any] = [notification_id_value]
            if project_id is not None:
                where.append("project_id = ?")
                params.append(project_id)
            row = connection.execute(
                f"SELECT * FROM notifications WHERE {' AND '.join(where)}",  # noqa: S608
                params,
            ).fetchone()
            if row is not None and (row["read_at"] is not None) != read:
                connection.execute(
                    "UPDATE notifications SET read_at = ? WHERE id = ?",
                    (read_at, notification_id_value),
                )
                self._bump_notification_revision(connection)
                row = connection.execute(
                    "SELECT * FROM notifications WHERE id = ?", (notification_id_value,)
                ).fetchone()
            connection.commit()
        self._notify_change()
        if row is None:
            return None
        return self._row_to_notification(row)

    def mark_all_notifications_read(self, *, project_id: str | None = None) -> int:
        where = ["read_at IS NULL"]
        params: builtins.list[Any] = [utc_now_iso()]
        if project_id is not None:
            where.append("project_id = ?")
            params.append(project_id)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                f"UPDATE notifications SET read_at = ? WHERE {' AND '.join(where)}",  # noqa: S608
                params,
            )
            if cursor.rowcount:
                self._bump_notification_revision(connection)
            connection.commit()
        if cursor.rowcount:
            self._notify_change()
        return cursor.rowcount

    def delete(self, task_id: str) -> bool:
        with self._connect() as connection:
            cursor = connection.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        return cursor.rowcount == 1

    def cleanup(
        self,
        *,
        retention_days: int = 30,
        max_terminal_tasks: int = 1000,
        now: datetime | None = None,
    ) -> int:
        if retention_days < 0:
            raise ValueError("retention_days must be non-negative")
        if max_terminal_tasks < 0:
            raise ValueError("max_terminal_tasks must be non-negative")
        current_time = now or datetime.now(UTC_TZ)
        cutoff = (
            (current_time - timedelta(days=retention_days)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        )
        # Remove expired notification history first so retained notifications
        # can keep their task deep links valid during task cleanup.
        self._cleanup_notifications(
            retention_days=retention_days, max_notifications=max_terminal_tasks, now=current_time
        )
        terminal_values = tuple(status.value for status in TERMINAL_TASK_STATUSES)
        placeholders = ",".join("?" for _ in terminal_values)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            old = connection.execute(
                f"DELETE FROM tasks WHERE status IN ({placeholders}) AND finished_at < ?",  # noqa: S608
                (*terminal_values, cutoff),
            ).rowcount
            excess_rows = connection.execute(
                f"""
                SELECT id FROM tasks WHERE status IN ({placeholders})
                ORDER BY finished_at DESC, id DESC LIMIT -1 OFFSET ?
                """,  # noqa: S608
                (*terminal_values, max_terminal_tasks),
            ).fetchall()
            excess_ids = [row[0] for row in excess_rows]
            excess = 0
            if excess_ids:
                delete_placeholders = ",".join("?" for _ in excess_ids)
                excess = connection.execute(
                    f"DELETE FROM tasks WHERE id IN ({delete_placeholders})",  # noqa: S608
                    excess_ids,
                ).rowcount
            connection.commit()
        return old + excess

    def _cleanup_notifications(self, *, retention_days: int, max_notifications: int, now: datetime) -> int:
        cutoff = (now - timedelta(days=retention_days)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            # Unread notifications survive age-based retention so users do not
            # lose messages, but they still count towards the size cap: tasks
            # no longer wait for them to be read before being cleaned up.
            removed = connection.execute(
                "DELETE FROM notifications WHERE read_at IS NOT NULL AND created_at < ?",
                (cutoff,),
            ).rowcount
            excess_rows = connection.execute(
                "SELECT id FROM notifications ORDER BY seq DESC LIMIT -1 OFFSET ?",
                (max(0, max_notifications),),
            ).fetchall()
            if excess_rows:
                ids = [row[0] for row in excess_rows]
                placeholders = ",".join("?" for _ in ids)
                removed += connection.execute(
                    f"DELETE FROM notifications WHERE id IN ({placeholders})",  # noqa: S608
                    ids,
                ).rowcount
            if removed:
                self._bump_notification_revision(connection)
            connection.commit()
        return removed

    @staticmethod
    def _append_enum_filter(
        where: builtins.list[str],
        params: builtins.list[Any],
        column: str,
        values: Iterable[TaskStatus | TaskKind],
    ) -> None:
        selected = tuple(values)
        if not selected:
            return
        placeholders = ",".join("?" for _ in selected)
        where.append(f"{column} IN ({placeholders})")
        params.extend(value.value for value in selected)

    @staticmethod
    def _json(value: dict[str, Any]) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)

    @classmethod
    def _insert_task(cls, connection: sqlite3.Connection, task: TaskRecord, *, updated_at: str) -> None:
        connection.execute(
            """
            INSERT INTO tasks (
                id, kind, status, title, project_id, project_name, project_path, parent_id, retry_of,
                visibility, created_at, started_at, finished_at, heartbeat_at, owner, heartbeat, updated_at, phase,
                current, total, progress_pct, message, cancellable, cancel_requested, error_code,
                error_message, input_data_json, input_summary_json, result_summary_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task.id,
                task.kind.value,
                task.status.value,
                task.title,
                task.project_id,
                task.project_name,
                task.project_path,
                task.parent_id,
                task.retry_of,
                task.visibility.value,
                task.created_at,
                task.started_at,
                task.finished_at,
                task.heartbeat_at,
                task.owner,
                task.heartbeat,
                updated_at,
                task.phase,
                task.current,
                task.total,
                task.progress_pct,
                task.message,
                int(task.cancellable),
                int(task.cancel_requested),
                task.error_code,
                task.error_message,
                cls._json(task.input_data),
                cls._json(task.input_summary),
                cls._json(task.result_summary),
            ),
        )

    @classmethod
    def _task_update_params(cls, task: TaskRecord, updated_at: str) -> builtins.list[Any]:
        return [
            task.kind.value,
            task.status.value,
            task.title,
            task.project_id,
            task.project_name,
            task.project_path,
            task.parent_id,
            task.retry_of,
            task.visibility.value,
            task.created_at,
            task.started_at,
            task.finished_at,
            task.heartbeat_at,
            task.owner,
            task.heartbeat,
            updated_at,
            task.phase,
            task.current,
            task.total,
            task.progress_pct,
            task.message,
            int(task.cancellable),
            int(task.cancel_requested),
            task.error_code,
            task.error_message,
            cls._json(task.input_data),
            cls._json(task.input_summary),
            cls._json(task.result_summary),
            task.id,
        ]

    @classmethod
    def _insert_event(cls, connection: sqlite3.Connection, event: TaskEvent) -> TaskEvent:
        cursor = connection.execute(
            """
            INSERT INTO task_events(task_id, type, level, created_at, message, data_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                event.task_id,
                event.type.value,
                event.level.value,
                event.created_at,
                event.message,
                cls._json(event.data),
            ),
        )
        if cursor.lastrowid is None:
            raise TaskStoreError("failed to allocate task event sequence")
        saved = replace(event, seq=int(cursor.lastrowid))
        notification = cls._notification_from_event(connection, saved)
        if notification is not None:
            cls._insert_notification(connection, notification)
        return saved

    @classmethod
    def _notification_from_event(cls, connection: sqlite3.Connection, event: TaskEvent) -> Notification | None:
        target_status = str(event.data.get("to", ""))
        terminal = {
            TaskStatus.SUCCEEDED.value,
            TaskStatus.FAILED.value,
            TaskStatus.CANCELLED.value,
            TaskStatus.INTERRUPTED.value,
        }
        if event.type is TaskEventType.STATUS and target_status in terminal:
            severity = {
                TaskStatus.SUCCEEDED.value: NotificationSeverity.SUCCESS,
                TaskStatus.FAILED.value: NotificationSeverity.ERROR,
                TaskStatus.CANCELLED.value: NotificationSeverity.WARNING,
                TaskStatus.INTERRUPTED.value: NotificationSeverity.WARNING,
            }[target_status]
            label = {
                TaskStatus.SUCCEEDED.value: t("task.status.succeeded"),
                TaskStatus.FAILED.value: t("task.status.failed"),
                TaskStatus.CANCELLED.value: t("task.status.cancelled"),
                TaskStatus.INTERRUPTED.value: t("task.status.interrupted"),
            }[target_status]
        elif event.level is TaskEventLevel.WARNING:
            severity, label = NotificationSeverity.WARNING, t("taskcenter.notify.warning")
        elif event.level is TaskEventLevel.ERROR:
            severity, label = NotificationSeverity.ERROR, t("taskcenter.notify.error")
        else:
            return None
        row = connection.execute(
            "SELECT title, project_id, project_name, cancel_requested FROM tasks WHERE id = ?", (event.task_id,)
        ).fetchone()
        if row is None:
            return None
        cancellation_notice = target_status == TaskStatus.CANCELLED.value and event.type in {
            TaskEventType.STATUS,
            TaskEventType.CANCEL_REQUESTED,
        }
        if row[3] and not cancellation_notice:
            # A cancellation produces WARNING/ERROR lines while the worker
            # unwinds. They are all the same outcome, so emit only the single
            # terminal cancellation notice and drop the duplicates.
            return None
        if cancellation_notice:
            severity, label = NotificationSeverity.WARNING, t("task.status.cancelled")
        fallback_title = t("taskcenter.notify.fallback_title")
        label_text = t("taskcenter.notify.separator") + label
        title = f"{str(row[0] or fallback_title).strip()[: 200 - len(label_text)] or fallback_title}{label_text}"
        message = str(event.message or label).strip()[:4000] or label
        notice_key = f"task-cancel:{event.task_id}" if cancellation_notice else f"task-event:{event.seq}"
        link_params = ["entity=tasks", "task_id=" + quote(event.task_id, safe="")]
        if row[1]:
            link_params.append(f"project_dir={quote(str(row[1]), safe='')}")
        if row[2]:
            link_params.append(f"project={quote(str(row[2]), safe='')}")
        return Notification(
            id=notification_id(notice_key),
            severity=severity,
            title=title,
            message=message,
            created_at=event.created_at,
            source_type="task_event",
            source_id=str(event.seq),
            task_id=event.task_id,
            project_id=row[1],
            project_name=row[2],
            link="?" + "&".join(link_params),
            dedupe_key=notice_key,
            data={"event_seq": event.seq, "event_type": event.type.value},
        )

    @classmethod
    def _insert_notification(cls, connection: sqlite3.Connection, notification: Notification) -> Notification:
        dedupe_key = (notification.dedupe_key or "").strip() or None
        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO notifications
              (id, severity, title, message, created_at, read_at, source_type, source_id,
               task_id, project_id, project_name, link, dedupe_key, data_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                notification.id,
                notification.severity.value,
                notification.title,
                notification.message,
                notification.created_at,
                notification.read_at,
                notification.source_type,
                notification.source_id,
                notification.task_id,
                notification.project_id,
                notification.project_name,
                notification.link,
                dedupe_key,
                cls._json(notification_data(notification.data)),
            ),
        )
        if cursor.rowcount:
            cls._bump_notification_revision(connection)
        if dedupe_key:
            row = connection.execute("SELECT * FROM notifications WHERE dedupe_key = ?", (dedupe_key,)).fetchone()
        else:
            row = connection.execute("SELECT * FROM notifications WHERE id = ?", (notification.id,)).fetchone()
        if row is None:
            raise TaskStoreError("failed to persist notification")
        return cls._row_to_notification(row)

    @staticmethod
    def _notification_revision(connection: sqlite3.Connection) -> int:
        row = connection.execute("SELECT value FROM task_meta WHERE key = 'notification_revision'").fetchone()
        try:
            return int(row[0]) if row is not None else 0
        except (TypeError, ValueError) as e:
            raise TaskStoreDataError("invalid notification revision") from e

    @classmethod
    def _bump_notification_revision(cls, connection: sqlite3.Connection) -> int:
        connection.execute(
            "UPDATE task_meta SET value = CAST(value AS INTEGER) + 1 WHERE key = 'notification_revision'"
        )
        return cls._notification_revision(connection)

    @staticmethod
    def _load_json(raw: str, *, field: str, task_id: str) -> dict[str, Any]:
        try:
            data = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as e:
            raise TaskStoreDataError(f"task {task_id} has invalid {field}") from e
        if not isinstance(data, dict):
            raise TaskStoreDataError(f"task {task_id} has non-object {field}")
        return data

    @classmethod
    def _row_to_task(cls, row: sqlite3.Row) -> TaskRecord:
        task_id = str(row["id"])
        try:
            return TaskRecord(
                id=task_id,
                kind=TaskKind(row["kind"]),
                status=TaskStatus(row["status"]),
                title=row["title"],
                project_id=row["project_id"],
                project_name=row["project_name"],
                project_path=row["project_path"],
                parent_id=row["parent_id"],
                retry_of=row["retry_of"],
                visibility=TaskVisibility(row["visibility"]),
                created_at=row["created_at"],
                started_at=row["started_at"],
                finished_at=row["finished_at"],
                heartbeat_at=row["heartbeat_at"],
                updated_at=row["updated_at"],
                phase=row["phase"],
                current=int(row["current"]),
                total=int(row["total"]),
                progress_pct=float(row["progress_pct"]) if row["progress_pct"] is not None else None,
                message=row["message"],
                cancellable=bool(row["cancellable"]),
                cancel_requested=bool(row["cancel_requested"]),
                error_code=row["error_code"],
                error_message=row["error_message"],
                input_data=cls._load_json(row["input_data_json"], field="input_data_json", task_id=task_id),
                input_summary=cls._load_json(row["input_summary_json"], field="input_summary_json", task_id=task_id),
                result_summary=cls._load_json(row["result_summary_json"], field="result_summary_json", task_id=task_id),
                owner=row["owner"],
                heartbeat=row["heartbeat"],
            )
        except (TypeError, ValueError) as e:
            if isinstance(e, TaskStoreDataError):
                raise
            raise TaskStoreDataError(f"task {task_id} has invalid stored data: {e}") from e

    @classmethod
    def _row_to_event(cls, row: sqlite3.Row) -> TaskEvent:
        task_id = str(row["task_id"])
        try:
            return TaskEvent(
                seq=int(row["seq"]),
                task_id=task_id,
                type=TaskEventType(row["type"]),
                level=TaskEventLevel(row["level"]),
                created_at=row["created_at"],
                message=row["message"],
                data=cls._load_json(row["data_json"], field="event data_json", task_id=task_id),
            )
        except (TypeError, ValueError) as e:
            if isinstance(e, TaskStoreDataError):
                raise
            raise TaskStoreDataError(f"task event {row['seq']} has invalid stored data: {e}") from e

    @classmethod
    def _row_to_notification(cls, row: sqlite3.Row) -> Notification:
        try:
            data = cls._load_json(row["data_json"], field="notification data_json", task_id=str(row["id"]))
            return Notification(
                seq=int(row["seq"]),
                id=str(row["id"]),
                severity=NotificationSeverity(row["severity"]),
                title=row["title"],
                message=row["message"],
                created_at=row["created_at"],
                read_at=row["read_at"],
                source_type=row["source_type"],
                source_id=row["source_id"],
                task_id=row["task_id"],
                project_id=row["project_id"],
                project_name=row["project_name"],
                link=row["link"],
                dedupe_key=row["dedupe_key"],
                data=data,
            )
        except (TypeError, ValueError) as e:
            if isinstance(e, TaskStoreDataError):
                raise
            raise TaskStoreDataError(f"notification {row['id']} has invalid stored data: {e}") from e
