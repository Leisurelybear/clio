from __future__ import annotations

import io
import logging
from typing import cast
from unittest.mock import MagicMock

from clio.task_center.manager import TaskManager
from clio.task_center.models import (
    TaskEvent,
    TaskEventType,
    TaskKind,
    TaskStatus,
    TaskVisibility,
    create_task,
)
from clio.task_center.state_machine import transition_task
from clio.task_center.store import TaskStore
from clio.ui.handler_protocol import HandlerProtocol
from clio.ui.routes.tasks import (
    handle_get_task,
    handle_get_tasks,
    handle_get_tasks_stream,
    handle_post_task_cancel,
    handle_post_task_retry,
)


class _Handler:
    def __init__(self, manager: TaskManager):
        self.manager = manager
        self.responses: list[tuple[dict, int]] = []
        self.wfile = io.BytesIO()
        self.headers: dict[str, str] = {}
        self.send_response = MagicMock()
        self.send_header = MagicMock()
        self.end_headers = MagicMock()

    def _get_task_manager(self):
        return self.manager

    def _send_json(self, data, status=200):
        self.responses.append((data, status))


def _as_handler(handler: _Handler) -> HandlerProtocol:
    return cast(HandlerProtocol, handler)


def _manager(tmp_path):
    return TaskManager(TaskStore(tmp_path / "tasks.sqlite3"), recover_on_start=False)


def test_list_defaults_to_foreground_and_hides_private_fields(tmp_path):
    manager = _manager(tmp_path)
    manager.store.create(
        create_task(
            TaskKind.PIPELINE,
            "处理素材",
            task_id="foreground",
            project_id="project-1",
            project_path="G:/private/project",
            input_data={"api_key": "secret"},
        )
    )
    manager.store.create(
        create_task(
            TaskKind.WAVEFORM,
            "生成波形",
            task_id="background",
            visibility=TaskVisibility.BACKGROUND,
        )
    )
    handler = _Handler(manager)

    handle_get_tasks(_as_handler(handler), {})

    body, status = handler.responses[-1]
    assert status == 200
    assert [task["id"] for task in body["tasks"]] == ["foreground"]
    assert "project_path" not in body["tasks"][0]
    assert "input_data" not in body["tasks"][0]


def test_list_filters_status_kind_project_and_visibility(tmp_path):
    manager = _manager(tmp_path)
    first = create_task(TaskKind.PIPELINE, "一", task_id="first", project_id="p1")
    manager.store.create(first)
    running = transition_task(first, TaskStatus.RUNNING)
    manager.store.save_with_event(
        running,
        TaskEvent(
            task_id=first.id,
            type=TaskEventType.STATUS,
            created_at=running.started_at or running.created_at,
        ),
        expected_status=TaskStatus.QUEUED,
    )
    manager.store.create(create_task(TaskKind.RERUN, "二", task_id="second", project_id="p2"))
    handler = _Handler(manager)

    handle_get_tasks(
        _as_handler(handler),
        {
            "project_id": ["p1"],
            "status": ["running,failed"],
            "kind": ["pipeline"],
            "visibility": ["all"],
        },
    )

    body, status = handler.responses[-1]
    assert status == 200
    assert [task["id"] for task in body["tasks"]] == ["first"]
    assert body["total"] == 1


def test_list_rejects_invalid_filters(tmp_path):
    handler = _Handler(_manager(tmp_path))

    handle_get_tasks(_as_handler(handler), {"status": ["unknown"]})

    body, status = handler.responses[-1]
    assert status == 400
    assert "invalid status" in body["error"]


def test_detail_returns_recent_events_in_ascending_order(tmp_path):
    manager = _manager(tmp_path)
    task = create_task(TaskKind.PIPELINE, "处理素材", task_id="task-1")
    manager.store.create(task)
    for index in range(3):
        manager.store.append_event(
            TaskEvent(
                task_id=task.id,
                type=TaskEventType.LOG,
                created_at=f"2026-08-16T00:00:0{index + 1}.000Z",
                message=f"log-{index}",
            )
        )
    handler = _Handler(manager)

    handle_get_task(_as_handler(handler), {"event_limit": ["2"]}, task.id)

    body, status = handler.responses[-1]
    assert status == 200
    assert [event["message"] for event in body["events"]] == ["log-1", "log-2"]


def test_detail_returns_404_for_unknown_task(tmp_path):
    handler = _Handler(_manager(tmp_path))

    handle_get_task(_as_handler(handler), {}, "missing")

    assert handler.responses[-1][1] == 404


def test_cancel_endpoint_updates_queued_task(tmp_path):
    manager = _manager(tmp_path)
    task = create_task(TaskKind.PIPELINE, "处理素材", task_id="task-1", cancellable=True)
    manager.store.create(task)
    handler = _Handler(manager)

    handle_post_task_cancel(_as_handler(handler), {}, {}, task.id)

    body, status = handler.responses[-1]
    assert status == 200
    assert body["task"]["status"] == "cancelled"


def test_retry_endpoint_creates_linked_task(tmp_path):
    manager = _manager(tmp_path)
    manager.register(TaskKind.RERUN, lambda context: {"ok": True})
    original = manager.submit(TaskKind.RERUN, "重新分析", task_id="original")
    assert manager.wait(original.id).status is TaskStatus.SUCCEEDED
    handler = _Handler(manager)

    handle_post_task_retry(_as_handler(handler), {}, {}, original.id)

    body, status = handler.responses[-1]
    assert status == 201
    assert body["task"]["retry_of"] == original.id
    assert body["task"]["id"] != original.id


class _DisconnectOnFlush(io.BytesIO):
    def flush(self):
        raise BrokenPipeError


class _TimeoutOnFlush(io.BytesIO):
    def flush(self):
        raise TimeoutError("client stalled")


def test_stream_client_timeout_logs_debug_and_returns(tmp_path, caplog):
    """B-08: a stalled SSE client must not surface a TimeoutError traceback."""
    manager = _manager(tmp_path)
    manager.store.create(create_task(TaskKind.PIPELINE, "任务", task_id="task-1"))
    handler = _Handler(manager)
    handler.wfile = _TimeoutOnFlush()

    with caplog.at_level(logging.DEBUG, logger="clio.ui.routes.tasks"):
        handle_get_tasks_stream(_as_handler(handler), {"after": ["0"]})

    assert cast(HandlerProtocol, handler).close_connection is True
    assert "task event stream aborted by client" in caplog.text
    assert "Traceback" not in caplog.text


def test_stream_sends_cursor_event_and_public_task_snapshot(tmp_path):
    manager = _manager(tmp_path)
    task = create_task(
        TaskKind.PIPELINE,
        "处理素材",
        task_id="task-1",
        project_path="G:/private/project",
        input_data={"api_key": "secret"},
    )
    manager.store.create(task)
    handler = _Handler(manager)
    handler.wfile = _DisconnectOnFlush()

    handle_get_tasks_stream(_as_handler(handler), {"after": ["0"]})

    output = handler.wfile.getvalue().decode("utf-8")
    assert "id: 1" in output
    assert '"task_id":"task-1"' in output
    assert "private/project" not in output
    assert "secret" not in output


def test_stream_honors_eventsource_last_event_id_on_reconnect(tmp_path):
    manager = _manager(tmp_path)
    manager.store.create(create_task(TaskKind.PIPELINE, "一", task_id="task-1"))
    manager.store.create(create_task(TaskKind.PIPELINE, "二", task_id="task-2"))
    handler = _Handler(manager)
    handler.headers = {"Last-Event-ID": "1"}
    handler.wfile = _DisconnectOnFlush()

    handle_get_tasks_stream(_as_handler(handler), {"after": ["0"]})

    output = handler.wfile.getvalue().decode("utf-8")
    assert "id: 1" not in output
    assert "id: 2" in output


def test_stream_loads_task_snapshots_once_per_event_page(tmp_path, monkeypatch):
    manager = _manager(tmp_path)
    task = create_task(TaskKind.PIPELINE, "处理素材", task_id="task-1")
    manager.store.create(task)
    for index in range(3):
        manager.store.append_event(
            TaskEvent(
                task_id=task.id,
                type=TaskEventType.LOG,
                created_at=f"2026-08-16T00:00:0{index + 1}.000Z",
                message=f"log-{index}",
            )
        )
    calls: list[list[str]] = []
    original = manager.store.get_many

    def tracked_get_many(task_ids):
        ids = list(task_ids)
        calls.append(ids)
        return original(ids)

    monkeypatch.setattr(manager.store, "get_many", tracked_get_many)
    handler = _Handler(manager)
    handler.wfile = _DisconnectOnFlush()

    handle_get_tasks_stream(_as_handler(handler), {"after": ["0"]})

    assert calls == [["task-1", "task-1", "task-1", "task-1"]]
    output = handler.wfile.getvalue().decode("utf-8")
    assert output.count('"task_id":"task-1"') == 4


def test_cancel_unknown_task_returns_404(tmp_path):
    handler = _Handler(_manager(tmp_path))

    handle_post_task_cancel(_as_handler(handler), {}, {}, "missing")

    assert handler.responses[-1][1] == 404


def test_list_rejects_non_integer_and_out_of_range_filters(tmp_path):
    handler = _Handler(_manager(tmp_path))

    handle_get_tasks(_as_handler(handler), {"limit": ["not-a-number"]})
    assert handler.responses[-1][1] == 400
    assert "limit must be an integer" in handler.responses[-1][0]["error"]

    handle_get_tasks(_as_handler(handler), {"offset": ["-1"]})
    assert handler.responses[-1][1] == 400
    assert "offset must be between" in handler.responses[-1][0]["error"]


def test_list_accepts_scalar_status_and_ignores_blank_entries(tmp_path):
    manager = _manager(tmp_path)
    manager.store.create(create_task(TaskKind.PIPELINE, "一", task_id="first"))
    handler = _Handler(manager)

    handle_get_tasks(_as_handler(handler), {"status": "queued", "kind": ["pipeline,"]})

    body, status = handler.responses[-1]
    assert status == 200
    assert [task["id"] for task in body["tasks"]] == ["first"]


def test_list_rejects_unknown_visibility(tmp_path):
    handler = _Handler(_manager(tmp_path))

    handle_get_tasks(_as_handler(handler), {"visibility": ["hidden"]})

    body, status = handler.responses[-1]
    assert status == 400
    assert "visibility must be" in body["error"]


def test_detail_rejects_invalid_event_limit(tmp_path):
    manager = _manager(tmp_path)
    task = create_task(TaskKind.PIPELINE, "处理素材", task_id="task-1")
    manager.store.create(task)
    handler = _Handler(manager)

    handle_get_task(_as_handler(handler), {"event_limit": ["0"]}, task.id)

    body, status = handler.responses[-1]
    assert status == 400
    assert "event_limit must be between" in body["error"]


def test_stream_rejects_invalid_cursor(tmp_path):
    handler = _Handler(_manager(tmp_path))

    handle_get_tasks_stream(_as_handler(handler), {"after": ["-5"]})

    body, status = handler.responses[-1]
    assert status == 400
    assert "after must be between" in body["error"]


def test_stream_ignores_non_integer_last_event_id(tmp_path):
    manager = _manager(tmp_path)
    manager.store.create(create_task(TaskKind.PIPELINE, "一", task_id="task-1"))
    handler = _Handler(manager)
    handler.headers = {"Last-Event-ID": "not-a-number"}
    handler.wfile = _DisconnectOnFlush()

    handle_get_tasks_stream(_as_handler(handler), {"after": ["0"]})

    assert "id: 1" in handler.wfile.getvalue().decode("utf-8")


def test_cancel_non_cancellable_task_returns_409(tmp_path):
    manager = _manager(tmp_path)
    task = create_task(TaskKind.PIPELINE, "处理素材", task_id="task-1", cancellable=False)
    manager.store.create(task)
    handler = _Handler(manager)

    handle_post_task_cancel(_as_handler(handler), {}, {}, task.id)

    assert handler.responses[-1][1] == 409


def test_retry_unknown_task_returns_404(tmp_path):
    handler = _Handler(_manager(tmp_path))

    handle_post_task_retry(_as_handler(handler), {}, {}, "missing")

    assert handler.responses[-1][1] == 404
