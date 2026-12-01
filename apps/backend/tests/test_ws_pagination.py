"""Phase 0 reliability fix: WebSocket event pagination for long-running tasks.

The pre-fix handler re-read only the first 200 events of a task on every
poll and indexed into that fixed window, so any task that emitted more
than one page of events silently lost everything past event #200 while
still being told the stream was complete. The handler now pages through
the durable event log with an ``after_event_id`` cursor.

These tests seed more than one page of events directly into the durable
store (deterministic, offline) and assert the stream delivers every event,
in order, exactly once, before signaling completion. The HTTP cursor
endpoint is exercised alongside it.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

from agent_core import Agent, TaskState
from agent_core.events import utc_now
from agent_core.task_manager import TaskStore
from agent_core.tasks import Task
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketTestSession

from apps.backend.src.api import create_app

PAGE_LIMIT = 200  # server-side page size; keep in sync with the handler
SEEDED_EVENTS = 450  # > 2 pages to prove nothing beyond page 1 is dropped


def _seed_long_task(
    store: TaskStore, task_id: str = "long-task", count: int = SEEDED_EVENTS
) -> None:
    now = utc_now()
    task = Task(
        id=task_id,
        request="long running",
        state=TaskState.COMPLETED,
        created_at=now,
        updated_at=now,
        result="done",
    )
    store.save(task)
    for seq in range(count):
        stamp = now + timedelta(microseconds=seq + 1)
        store.append_event(
            {
                "event_id": f"evt-{seq:05d}",
                "task_id": task_id,
                "type": "TOOL_COMPLETED",
                "timestamp": stamp.isoformat(),
                "data": {"seq": seq},
            }
        )


def _drain_websocket(ws: WebSocketTestSession, max_messages: int) -> list[dict[str, Any]]:
    received: list[dict[str, Any]] = []
    for _ in range(max_messages):
        message = ws.receive()
        if message["type"] != "websocket.send":
            break
        payload = json.loads(message["text"])
        received.append(payload)
        if payload.get("type") == "TASK_STREAM_COMPLETE":
            break
    return received


def test_websocket_streams_every_event_of_a_long_task(tmp_path: Path) -> None:
    app = create_app(
        lambda: Agent.create_demo(workspace_root=tmp_path / "workspace"),
        tmp_path / "tasks.sqlite3",
        auth_token="",
    )
    _seed_long_task(app.state.task_manager.store)
    with TestClient(app) as client, client.websocket_connect("/ws/tasks/long-task") as ws:
        received = _drain_websocket(ws, max_messages=SEEDED_EVENTS + 50)
    assert received, "no events received"
    assert received[-1]["type"] == "TASK_STREAM_COMPLETE", "stream never completed"
    events = [item for item in received if "event_id" in item]
    # Every event, in order, exactly once — the pre-fix handler stopped at 200.
    assert len(events) == SEEDED_EVENTS
    assert [item["event_id"] for item in events] == [f"evt-{i:05d}" for i in range(SEEDED_EVENTS)]
    assert events[0]["data"] == {"seq": 0}
    assert events[-1]["data"] == {"seq": SEEDED_EVENTS - 1}


def test_websocket_reconnect_replays_full_history(tmp_path: Path) -> None:
    app = create_app(
        lambda: Agent.create_demo(workspace_root=tmp_path / "workspace"),
        tmp_path / "tasks.sqlite3",
        auth_token="",
    )
    _seed_long_task(app.state.task_manager.store, count=250)
    with TestClient(app) as client:
        for _ in range(2):
            with client.websocket_connect("/ws/tasks/long-task") as ws:
                received = _drain_websocket(ws, max_messages=320)
            events = [item for item in received if "event_id" in item]
            assert len(events) == 250
            assert received[-1]["type"] == "TASK_STREAM_COMPLETE"


def test_http_events_endpoint_supports_cursor_pagination(tmp_path: Path) -> None:
    app = create_app(
        lambda: Agent.create_demo(workspace_root=tmp_path / "workspace"),
        tmp_path / "tasks.sqlite3",
        auth_token="",
    )
    _seed_long_task(app.state.task_manager.store)
    with TestClient(app) as client:
        first = client.get("/tasks/long-task/events?limit=100")
        assert first.status_code == 200
        batch_one = first.json()
        assert len(batch_one) == 100
        assert batch_one[0]["event_id"] == "evt-00000"

        cursor = batch_one[-1]["event_id"]
        second = client.get(f"/tasks/long-task/events?limit=100&after_event_id={cursor}")
        batch_two = second.json()
        assert len(batch_two) == 100
        assert batch_two[0]["event_id"] == "evt-00100"

        # The default limit still bounds a single response.
        bounded = client.get("/tasks/long-task/events")
        assert len(bounded.json()) == 200
