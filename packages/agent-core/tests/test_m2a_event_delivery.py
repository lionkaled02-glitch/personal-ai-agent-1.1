"""M2a review #3 (final audit of ``feaef16``): terminal-event delivery.

1. **Fail-closed worker-failure paths.** ``TaskManager._save_with_event``
   publishes a terminal event only after the task + event transaction
   committed. A failing save publishes nothing, is logged, and surfaces as
   ``TerminalPersistenceError`` from the worker (never a false success). A
   genuinely absent row is an explicit, event-only case; an already terminal
   row never receives a second terminal event.
2. **Mission terminal event.** A mission has no in-process ``EventBus`` in
   M2a; its ``TASK_CANCELLED`` is delivered through the durable read path
   (``TaskManager.events`` → REST ``/events`` and the WebSocket, see
   ``apps/backend/tests/test_m2a_event_delivery_ws.py``).
3. **Ordering contract.** ``TaskStore.events`` returns durable insertion
   (rowid) order, so equal timestamps keep creation order and
   ``after_event_id`` pagination never duplicates or skips an event.

All tests are deterministic: failures are injected through ``TaskStore``
subclasses and gated stub agents, and ordering uses a fixed clock.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from agent_core import Agent, EventBus, PermissionManager, ToolRegistry
from agent_core.events import AgentEvent, EventType, utc_now
from agent_core.permissions import ApprovalRequest, PermissionLevel
from agent_core.task_manager import TaskManager, TaskStore, TerminalPersistenceError
from agent_core.tasks import Task, TaskState, TaskStep
from m2a_support import WAIT_S, FixedPlanner, RecordingTool, event_types, wait_terminal, wait_until

FIXED = datetime(2026, 1, 1, tzinfo=UTC)
TERMINAL = {"TASK_CANCELLED", "TASK_FAILED", "TASK_COMPLETED"}
_MANAGER_LOG = "agent_core.task_manager"


# ---------------------------------------------------------------------------
# Fixtures and doubles
# ---------------------------------------------------------------------------


class _FailingAtomicStore(TaskStore):
    """``save`` raises (simulated I/O error) when asked to commit one of
    ``fail_types`` together with the task (restricted to ``fail_ids`` when
    that is non-empty). Nothing is written."""

    def __init__(self, path: Path, fail_types: frozenset[str] = frozenset({"TASK_FAILED"})) -> None:
        super().__init__(path)
        self.fail_types = fail_types
        self.fail_ids: set[str] = set()
        self.failed_saves = 0
        self.broken_reads: set[str] = set()

    def save(self, task: Task, *, events: Sequence[Mapping[str, Any]] = ()) -> None:
        if (not self.fail_ids or task.id in self.fail_ids) and any(
            event["type"] in self.fail_types for event in events
        ):
            self.failed_saves += 1
            raise sqlite3.OperationalError("disk I/O error (simulated)")
        super().save(task, events=events)

    def get(self, task_id: str) -> Task | None:
        if task_id in self.broken_reads:
            raise sqlite3.OperationalError("database disk image is malformed (simulated)")
        return super().get(task_id)


class _ResumeFails:
    """Real ``EventBus``; ``resume`` fails after RUNNING (optionally after
    the in-memory task already became terminal)."""

    def __init__(self, *, terminal_first: bool = False) -> None:
        self.events = EventBus()
        self.clock = utc_now
        self.published: list[AgentEvent] = []
        self.events.subscribe(self.published.append)
        self._terminal_first = terminal_first

    def resume(self, task: Task) -> Task:
        task.transition(TaskState.RUNNING, now=task.updated_at)
        if self._terminal_first:
            task.transition(TaskState.CANCELLED, now=task.updated_at)
        raise RuntimeError("simulated resume failure")


class _RunFails:
    """Subtask agent: waits on ``gate``, runs ``before_raise``, then fails."""

    def __init__(
        self,
        gate: threading.Event | None = None,
        before_raise: Callable[[str], None] | None = None,
    ) -> None:
        self.events = EventBus()
        self.clock = utc_now
        self.published: list[AgentEvent] = []
        self.events.subscribe(self.published.append)
        self._gate = gate
        self._before_raise = before_raise

    def run(self, request: str, *, task_id: str | None = None) -> Task:
        if self._gate is not None:
            assert self._gate.wait(WAIT_S)
        if self._before_raise is not None and task_id is not None:
            self._before_raise(task_id)
        raise RuntimeError("simulated subtask failure")


def _paused(store: TaskStore, task_id: str) -> None:
    now = utc_now()
    store.save(
        Task(
            id=task_id,
            request="r",
            state=TaskState.PAUSED,
            created_at=now,
            updated_at=now,
            steps=[TaskStep(id="a", tool_name="alpha", description="d")],
        )
    )


def _submit_failing_child(manager: TaskManager, agent: _RunFails) -> tuple[str, str]:
    mission_id = manager.register_mission("m")
    child_id = manager.submit_subtask(
        mission_id,
        subtask_id="s1",
        capability="research",
        objective="objective",
        agent_factory=lambda: agent,
    )
    return mission_id, child_id


def _types(events: Sequence[AgentEvent]) -> list[str]:
    return [event.type.value for event in events]


# ---------------------------------------------------------------------------
# 1. Fail-closed terminal persistence on worker-failure paths
# ---------------------------------------------------------------------------


def test_resume_failure_with_failing_atomic_save_publishes_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = _FailingAtomicStore(tmp_path / "tasks.sqlite3")
    _paused(store, "paused")
    agent = _ResumeFails()
    manager = TaskManager(lambda: agent, store, max_workers=1)
    with caplog.at_level(logging.ERROR, logger=_MANAGER_LOG):
        assert manager.resume("paused") is True
        manager.shutdown(wait=True)
    assert store.failed_saves == 1
    assert _types(agent.published) == []  # no live TASK_FAILED
    assert event_types(store, "paused") == []  # and nothing durable
    row = store.get("paused")
    # No false success: the durable row does not claim FAILED / "resume failed".
    assert row is not None and row.state is TaskState.PAUSED and row.error is None
    assert "TASK_FAILED not published" in caplog.text

    # The worker reports the failure instead of returning a task.
    task = store.get("paused")
    assert task is not None
    direct = _ResumeFails()
    with pytest.raises(TerminalPersistenceError) as info:
        manager._resume(direct, task)  # type: ignore[arg-type]
    assert isinstance(info.value.__cause__, sqlite3.OperationalError)
    assert _types(direct.published) == []


def test_subtask_failure_with_failing_atomic_save_publishes_nothing_and_stays_cancellable(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # The CREATED child's terminal event is TASK_CANCELLED{worker_failure};
    # fail any terminal save of the child only (the mission must still finalize).
    store = _FailingAtomicStore(tmp_path / "tasks.sqlite3", frozenset(TERMINAL))
    manager = TaskManager(lambda: None, store, max_workers=1)
    gate = threading.Event()
    agent = _RunFails(gate=gate)
    try:
        with caplog.at_level(logging.ERROR, logger=_MANAGER_LOG):
            mission_id, child_id = _submit_failing_child(manager, agent)
            store.fail_ids.add(child_id)
            gate.set()
            wait_until(lambda: not manager.active(child_id))
        assert store.failed_saves == 1
        assert _types(agent.published) == []
        assert event_types(store, child_id) == []
        child = store.get(child_id)
        assert child is not None and not child.is_terminal() and child.error is None
        assert "TASK_CANCELLED not published" in caplog.text
        store.fail_types = frozenset()  # storage healthy again
        # Cleanup stays available: the mission cancel cascade ends the child.
        assert manager.cancel(mission_id) is True
        assert wait_terminal(store, child_id).state is TaskState.CANCELLED
        assert wait_terminal(store, mission_id).state is TaskState.CANCELLED
    finally:
        manager.shutdown(wait=True)


def test_subtask_failure_with_unreadable_store_publishes_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = _FailingAtomicStore(tmp_path / "tasks.sqlite3")
    manager = TaskManager(lambda: None, store, max_workers=1)
    gate = threading.Event()
    agent = _RunFails(gate=gate)
    try:
        with caplog.at_level(logging.ERROR, logger=_MANAGER_LOG):
            _, child_id = _submit_failing_child(manager, agent)
            store.broken_reads.add(child_id)
            gate.set()
            wait_until(lambda: not manager.active(child_id))
        store.broken_reads.clear()
        assert _types(agent.published) == []
        assert event_types(store, child_id) == []
        child = store.get(child_id)
        assert child is not None and not child.is_terminal()
        assert "cannot read subtask" in caplog.text
    finally:
        manager.shutdown(wait=True)


def test_subtask_failure_for_absent_row_is_event_only(tmp_path: Path) -> None:
    """Defined behaviour: no task row → nothing is saved; ``TASK_FAILED`` is
    published (and persisted by the subscriber) exactly once."""
    path = tmp_path / "tasks.sqlite3"
    store = TaskStore(path)

    def delete_row(task_id: str) -> None:
        with sqlite3.connect(path) as db:
            db.execute("DELETE FROM tasks WHERE id=?", (task_id,))

    agent = _RunFails(before_raise=delete_row)
    manager = TaskManager(lambda: None, store, max_workers=1)
    try:
        _, child_id = _submit_failing_child(manager, agent)
        wait_until(lambda: not manager.active(child_id))
    finally:
        manager.shutdown(wait=True)
    assert store.get(child_id) is None  # no row was (re)created
    assert _types(agent.published) == ["TASK_FAILED"]
    stored = store.events(child_id, limit=10)
    assert [e["type"] for e in stored] == ["TASK_FAILED"]
    assert stored[0]["event_id"] == agent.published[0].event_id


def test_save_with_event_outcomes(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks.sqlite3")
    manager = TaskManager(lambda: None, store, max_workers=1)
    try:
        stub = _RunFails()
        agent: Any = stub  # duck-typed Agent with a real EventBus
        stub.events.subscribe(lambda event: store.append_event(event.to_dict()))
        absent = manager._save_with_event(
            agent, None, EventType.TASK_FAILED, {"error": "x"}, task_id="ghost"
        )
        assert absent == "event_only" and store.get("ghost") is None
        task = Task.create("r", now=utc_now())
        task.transition(TaskState.CANCELLED, now=utc_now())
        persisted = manager._save_with_event(agent, task, EventType.TASK_FAILED, {"error": "x"})
        assert persisted == "persisted"
        assert event_types(store, task.id) == ["TASK_FAILED"]  # one row, not two
    finally:
        manager.shutdown(wait=True)


def test_subtask_failure_after_terminal_checkpoint_adds_no_terminal_event(
    tmp_path: Path,
) -> None:
    store = TaskStore(tmp_path / "tasks.sqlite3")

    def commit_terminal_then_fail(task_id: str) -> None:
        # The child's own terminal checkpoint committed (task + event), then
        # something after it failed (e.g. a live subscriber).
        task = store.get(task_id)
        assert task is not None
        task.transition(TaskState.CANCELLED, now=utc_now())
        event = EventBus().build(EventType.TASK_CANCELLED, task_id=task_id, data={})
        store.save(task, events=[event.to_dict()])

    agent = _RunFails(before_raise=commit_terminal_then_fail)
    manager = TaskManager(lambda: None, store, max_workers=1)
    try:
        _, child_id = _submit_failing_child(manager, agent)
        wait_until(lambda: not manager.active(child_id))
    finally:
        manager.shutdown(wait=True)
    assert _types(agent.published) == []  # no contradictory TASK_FAILED
    assert event_types(store, child_id) == ["TASK_CANCELLED"]
    child = store.get(child_id)
    assert child is not None and child.state is TaskState.CANCELLED


def test_resume_failure_after_terminal_in_memory_adds_no_terminal_event(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = TaskStore(tmp_path / "tasks.sqlite3")
    _paused(store, "paused")
    agent = _ResumeFails(terminal_first=True)
    manager = TaskManager(lambda: agent, store, max_workers=1)
    with caplog.at_level(logging.ERROR, logger=_MANAGER_LOG):
        assert manager.resume("paused") is True
        manager.shutdown(wait=True)
    assert _types(agent.published) == []
    assert event_types(store, "paused") == []
    row = store.get("paused")
    assert row is not None and row.state is TaskState.PAUSED  # nothing claimed
    assert "after it became terminal" in caplog.text
    task = store.get("paused")
    assert task is not None
    with pytest.raises(RuntimeError, match="simulated resume failure"):
        manager._resume(_ResumeFails(terminal_first=True), task)  # type: ignore[arg-type]


def test_executor_terminal_checkpoint_failure_publishes_no_terminal_event(
    tmp_path: Path,
) -> None:
    store = _FailingAtomicStore(tmp_path / "tasks.sqlite3", frozenset({"TASK_CANCELLED"}))
    agent, bus = _agent(store, plan=("alpha", "medium_tool"))
    bus.subscribe(lambda event: store.append_event(event.to_dict()))
    task_id = str(uuid.uuid4())
    with pytest.raises(sqlite3.OperationalError):
        agent.run("r", task_id=task_id)
    assert store.failed_saves == 1
    live = _types(bus.history)
    assert "TOOL_DENIED" not in live and not set(live) & TERMINAL
    durable = event_types(store, task_id)
    assert "TOOL_DENIED" not in durable and not set(durable) & TERMINAL
    row = store.get(task_id)
    assert row is not None and not row.is_terminal()  # the previous checkpoint


# ---------------------------------------------------------------------------
# 2. Mission terminal event: durable read path (no mission EventBus in M2a)
# ---------------------------------------------------------------------------


def test_mission_cancelled_event_is_available_through_the_read_path(tmp_path: Path) -> None:
    path = tmp_path / "tasks.sqlite3"
    manager = TaskManager(lambda: None, TaskStore(path), max_workers=1)
    try:
        mission_id = manager.register_mission("m")
        assert manager.cancel(mission_id) is True
        events = manager.events(mission_id)
        assert [e["type"] for e in events] == ["TASK_CANCELLED"]
        assert events[0]["data"] == {
            "error_code": "task_cancelled",
            "reason": "cancel_requested",
            "cancel_reason": "mission_cancelled",
        }
        assert manager.events(mission_id, after_event_id=events[0]["event_id"]) == []
    finally:
        manager.shutdown(wait=True)
    assert TaskStore(path).events(mission_id) == events  # durable across restart


# ---------------------------------------------------------------------------
# 3. Ordering contract: insertion order, independent of timestamps
# ---------------------------------------------------------------------------


def _agent(store: TaskStore, *, plan: tuple[str, ...]) -> tuple[Agent, EventBus]:
    registry = ToolRegistry()
    registry.register(RecordingTool("alpha"))
    registry.register(RecordingTool("medium_tool", PermissionLevel.MEDIUM))

    def deny(request: ApprovalRequest) -> bool:
        return False

    bus = EventBus(clock=lambda: FIXED)
    agent = Agent(
        planner=FixedPlanner([(name, {}) for name in plan]),
        registry=registry,
        permissions=PermissionManager(approval=deny),
        events=bus,
        clock=lambda: FIXED,
        checkpoint=store.save,
    )
    return agent, bus


@pytest.mark.parametrize("attempt", range(5))
def test_fixed_clock_events_keep_creation_order(tmp_path: Path, attempt: int) -> None:
    store = TaskStore(tmp_path / "tasks.sqlite3")
    agent, bus = _agent(store, plan=("alpha", "alpha", "medium_tool", "alpha"))
    bus.subscribe(lambda event: store.append_event(event.to_dict()))
    task_id = str(uuid.uuid4())
    final = agent.run("ordering", task_id=task_id)
    assert final.state is TaskState.CANCELLED
    stored = store.events(task_id, limit=1000)
    assert len(stored) >= 10
    assert {e["timestamp"] for e in stored} == {FIXED.isoformat()}  # all identical
    # Durable order == creation order (EventBus.history), ids random.
    assert [e["event_id"] for e in stored] == [e.event_id for e in bus.history]
    assert [e["type"] for e in stored][-2:] == ["TOOL_DENIED", "TASK_CANCELLED"]


def _seed(store: TaskStore, task_id: str, count: int) -> list[str]:
    ids = []
    for seq in range(count):
        event_id = str(uuid.uuid4())  # random: no lexical order to lean on
        store.append_event(
            {
                "event_id": event_id,
                "task_id": task_id,
                "type": "TOOL_COMPLETED",
                "timestamp": FIXED.isoformat(),
                "data": {"seq": seq},
            }
        )
        ids.append(event_id)
    return ids


def test_pagination_with_identical_timestamps_never_skips_or_duplicates(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks.sqlite3")
    expected = _seed(store, "t", 250)
    collected: list[str] = []
    cursor: str | None = None
    while True:
        page = store.events("t", limit=7, after_event_id=cursor)
        if not page:
            break
        collected.extend(e["event_id"] for e in page)
        cursor = page[-1]["event_id"]
        if len(collected) < 300:
            # A live writer appends while the reader paginates.
            expected.extend(_seed(store, "t", 1))
    assert collected == expected
    assert len(set(collected)) == len(collected)
    # Unchanged semantics: an unknown cursor restarts from the first event.
    assert store.events("t", limit=1, after_event_id="unknown")[0]["event_id"] == expected[0]
    # Other tasks never leak into the page or the cursor.
    _seed(store, "other", 3)
    assert [e["event_id"] for e in store.events("t", limit=1000)] == expected


# ---------------------------------------------------------------------------
# 4. M2a final correction: a crashed child's terminal event matches its state
# ---------------------------------------------------------------------------

_PATHS: dict[str, tuple[TaskState, ...]] = {
    # FAILED is not a legal transition from these → CANCELLED{worker_failure}
    "CREATED": (),
    "PAUSED": (TaskState.PLANNING, TaskState.RUNNING, TaskState.PAUSED),
    "WAITING_FOR_USER": (TaskState.PLANNING, TaskState.RUNNING, TaskState.WAITING_FOR_USER),
    # FAILED is legal from these → FAILED (unchanged payload)
    "PLANNING": (TaskState.PLANNING,),
    "RUNNING": (TaskState.PLANNING, TaskState.RUNNING),
    "VERIFYING": (TaskState.PLANNING, TaskState.RUNNING, TaskState.VERIFYING),
}
_ERROR = "subtask failed: RuntimeError"
_WORKER_FAILURE_DATA = {"error": _ERROR, "error_code": "worker_failure", "reason": "worker_failure"}


def _task_in(name: str) -> Task:
    task = Task.create("r", now=utc_now())
    for state in _PATHS[name]:
        task.transition(state, now=utc_now())
    return task


def _advance_to(store: TaskStore, path: tuple[TaskState, ...]) -> Callable[[str], None]:
    """``before_raise`` hook: move the durable child row along legal transitions."""

    def advance(task_id: str) -> None:
        task = store.get(task_id)
        assert task is not None and task.state is TaskState.CREATED
        for state in path:
            task.transition(state, now=utc_now())
        store.save(task)

    return advance


#: Legal targets per starting state, read from the real transition map.
_ALLOWED = {name: {to for to in TaskState if _task_in(name).can_transition(to)} for name in _PATHS}


@pytest.mark.parametrize("state", sorted(_PATHS))
def test_subtask_failure_terminal_event_agrees_with_persisted_state(
    tmp_path: Path, state: str
) -> None:
    path = tmp_path / "tasks.sqlite3"
    store = TaskStore(path)
    agent = _RunFails(before_raise=_advance_to(store, _PATHS[state]))
    manager = TaskManager(lambda: None, store, max_workers=1)
    try:
        _, child_id = _submit_failing_child(manager, agent)
        wait_until(lambda: not manager.active(child_id))
    finally:
        manager.shutdown(wait=True)

    restarted = TaskStore(path)
    child = restarted.get(child_id)
    assert child is not None and child.is_terminal()
    assert child.error == _ERROR  # original failure kept on the task
    stored = restarted.events(child_id, limit=100)
    terminal = [e for e in stored if e["type"] in TERMINAL]
    assert len(terminal) == 1  # exactly one terminal event
    assert len({e["event_id"] for e in stored}) == len(stored)
    if TaskState.FAILED in _ALLOWED[state]:
        assert child.state is TaskState.FAILED
        assert terminal[0]["type"] == "TASK_FAILED"
        assert terminal[0]["data"] == {"error": _ERROR}  # payload unchanged
    else:
        assert child.state is TaskState.CANCELLED
        assert terminal[0]["type"] == "TASK_CANCELLED"
        # Failure details + a stable reason, distinct from a requested cancel.
        assert terminal[0]["data"] == _WORKER_FAILURE_DATA
        assert terminal[0]["data"]["reason"] != "cancel_requested"
    # Published once, after the commit, with the persisted id.
    assert [(e.type.value, e.event_id) for e in agent.published] == [
        (terminal[0]["type"], terminal[0]["event_id"])
    ]


@pytest.mark.parametrize("state", ["CREATED", "RUNNING"])
def test_subtask_failure_persistence_failure_publishes_nothing_in_either_branch(
    tmp_path: Path, state: str, caplog: pytest.LogCaptureFixture
) -> None:
    store = _FailingAtomicStore(tmp_path / "tasks.sqlite3", frozenset(TERMINAL))
    gate = threading.Event()
    advance = _advance_to(store, _PATHS[state])

    def advance_then_break(task_id: str) -> None:
        advance(task_id)
        store.fail_ids.add(task_id)  # only the child's terminal save fails

    agent = _RunFails(gate=gate, before_raise=advance_then_break)
    manager = TaskManager(lambda: None, store, max_workers=1)
    try:
        with caplog.at_level(logging.ERROR, logger=_MANAGER_LOG):
            _, child_id = _submit_failing_child(manager, agent)
            gate.set()
            wait_until(lambda: not manager.active(child_id))
    finally:
        manager.shutdown(wait=True)
    expected_event = "TASK_FAILED" if state == "RUNNING" else "TASK_CANCELLED"
    assert store.failed_saves == 1
    assert _types(agent.published) == []
    assert event_types(store, child_id) == []
    child = store.get(child_id)
    assert child is not None and child.state.value == state and child.error is None
    assert f"{expected_event} not published" in caplog.text
