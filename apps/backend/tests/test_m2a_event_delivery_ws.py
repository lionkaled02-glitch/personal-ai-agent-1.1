"""M2a review #3: WebSocket / REST delivery of durable events.

- A mission's terminal ``TASK_CANCELLED`` (written atomically with the
  CANCELLED mission row; M2a has no mission ``EventBus``) reaches WebSocket
  and REST consumers through the durable store they poll.
- Events with **identical timestamps** and random ids stream in insertion
  order, exactly once, including the terminal ``TOOL_DENIED`` →
  ``TASK_CANCELLED`` pair, across page boundaries and the terminal re-drain.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agent_core import Agent, TaskState
from agent_core.events import utc_now
from agent_core.tasks import Task
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketTestSession

from apps.backend.src.api import create_app

FIXED = datetime(2026, 1, 1, tzinfo=UTC).isoformat()


def _app(tmp_path: Path) -> FastAPI:
    return create_app(
        lambda: Agent.create_demo(workspace_root=tmp_path / "workspace"),
        tmp_path / "tasks.sqlite3",
        auth_token="",
    )


def _drain(ws: WebSocketTestSession, max_messages: int) -> list[dict[str, Any]]:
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


def test_mission_cancelled_event_reaches_websocket_and_rest(tmp_path: Path) -> None:
    app = _app(tmp_path)
    manager = app.state.task_manager
    mission_id = manager.register_mission("mission")
    assert manager.cancel(mission_id) is True
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/tasks/{mission_id}") as ws:
            received = _drain(ws, max_messages=10)
        rest = client.get(f"/tasks/{mission_id}/events").json()
    assert [item["type"] for item in received] == ["TASK_CANCELLED", "TASK_STREAM_COMPLETE"]
    assert received[0]["data"]["reason"] == "cancel_requested"
    assert [item["event_id"] for item in rest] == [received[0]["event_id"]]


def test_websocket_streams_identical_timestamps_in_insertion_order(tmp_path: Path) -> None:
    app = _app(tmp_path)
    store = app.state.task_manager.store
    now = utc_now()
    store.save(
        Task(
            id="fixed",
            request="r",
            state=TaskState.CANCELLED,
            created_at=now,
            updated_at=now,
        )
    )
    types = ["TOOL_COMPLETED"] * 449 + ["TOOL_DENIED", "TASK_CANCELLED"]
    expected = []
    for seq, event_type in enumerate(types):
        event_id = str(uuid.uuid4())
        store.append_event(
            {
                "event_id": event_id,
                "task_id": "fixed",
                "type": event_type,
                "timestamp": FIXED,
                "data": {"seq": seq},
            }
        )
        expected.append(event_id)
    with TestClient(app) as client, client.websocket_connect("/ws/tasks/fixed") as ws:
        received = _drain(ws, max_messages=len(types) + 10)
    assert received[-1]["type"] == "TASK_STREAM_COMPLETE"
    events = [item for item in received if "event_id" in item]
    assert [item["event_id"] for item in events] == expected  # in order, exactly once
    assert [item["type"] for item in events][-2:] == ["TOOL_DENIED", "TASK_CANCELLED"]
