"""M2a: D17(a) restart recovery classified from durable events (§4.7).

Tests: RA1 and RA2 (real ``multiprocessing`` spawn child + ``Process.kill()``,
plain tasks), RA3, RA4, RA5, RA8, plus an in-process approval-interrupted
resume check.
"""

from __future__ import annotations

import multiprocessing
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
import test_resume_recovery
from agent_core import Agent
from agent_core.approval import ApprovalBroker
from agent_core.events import AgentEvent, EventType, utc_now
from agent_core.permissions import PermissionLevel
from agent_core.task_manager import TaskManager, TaskStore
from agent_core.task_manager.recovery import (
    APPROVAL_INTERRUPTED_ERROR,
    DEFAULT_RECOVERY_ERROR,
    INCONSISTENT_ERROR,
    RecoveryClass,
    classify_step_for_recovery,
)
from agent_core.tasks import StepStatus, Task, TaskState, TaskStep
from m2a_support import (
    CRASH_TOOL,
    RecordingTool,
    crash_agent_factory,
    event_types,
    make_agent,
    marker_lines,
    run_crash_child,
    wait_terminal,
    wait_until,
)

T = EventType

# ---------------------------------------------------------------------------
# RA3: the pure classifier matrix (5 rows of §4.7, plus edge cases)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "events", "expected"),
    [
        (StepStatus.PENDING, [], RecoveryClass.NOT_STARTED),
        (StepStatus.PENDING, [T.TOOL_REQUESTED], RecoveryClass.APPROVAL_INTERRUPTED),
        (
            StepStatus.PENDING,
            [T.TOOL_REQUESTED, T.APPROVAL_REQUIRED],
            RecoveryClass.APPROVAL_INTERRUPTED,
        ),
        (StepStatus.PENDING, [T.APPROVAL_REQUIRED], RecoveryClass.APPROVAL_INTERRUPTED),
        (
            StepStatus.PENDING,
            [T.TOOL_REQUESTED, T.APPROVAL_REQUIRED, T.TOOL_STARTED],
            RecoveryClass.TOOL_INTERRUPTED,
        ),
        (
            StepStatus.PENDING,
            [T.TOOL_REQUESTED, T.TOOL_STARTED, T.TOOL_COMPLETED],
            RecoveryClass.TOOL_INTERRUPTED,
        ),
        (
            StepStatus.PENDING,
            [T.TOOL_STARTED, T.TOOL_INPUT_INVALID, T.TOOL_FAILED],
            RecoveryClass.TOOL_INTERRUPTED,
        ),
        (
            StepStatus.PENDING,
            [T.TOOL_STARTED, T.TOOL_OUTPUT_INVALID],
            RecoveryClass.TOOL_INTERRUPTED,
        ),
        (StepStatus.PENDING, [T.TOOL_REQUESTED, T.TOOL_DENIED], RecoveryClass.INCONSISTENT),
        (StepStatus.RUNNING, [], RecoveryClass.TOOL_INTERRUPTED),
        (StepStatus.RUNNING, [T.TOOL_REQUESTED], RecoveryClass.TOOL_INTERRUPTED),
    ],
)
def test_recovery_classifier_matrix(
    status: StepStatus, events: list[EventType], expected: RecoveryClass
) -> None:
    assert classify_step_for_recovery(status, [e.value for e in events]) is expected


@pytest.mark.parametrize("status", [StepStatus.COMPLETED, StepStatus.FAILED, StepStatus.CANCELLED])
def test_classifier_rejects_terminal_steps(status: StepStatus) -> None:
    with pytest.raises(ValueError):
        classify_step_for_recovery(status, [])


# ---------------------------------------------------------------------------
# Store-level recovery (hand-written rows + durable events)
# ---------------------------------------------------------------------------


def _stored_task(
    store: TaskStore,
    task_id: str = "t-1",
    state: TaskState = TaskState.RUNNING,
    steps: list[TaskStep] | None = None,
) -> Task:
    now = utc_now()
    task = Task(
        id=task_id,
        request="recover me",
        state=state,
        created_at=now,
        updated_at=now,
        steps=steps
        if steps is not None
        else [TaskStep(id="step-1", tool_name="alpha", description="d", input={})],
    )
    store.save(task)
    return task


def _event(store: TaskStore, task_id: str, step_id: str | None, event_type: EventType) -> None:
    store.append_event(
        AgentEvent(
            type=event_type,
            task_id=task_id,
            event_id=str(uuid.uuid4()),
            timestamp=utc_now(),
            step_id=step_id,
            data={"tool_name": "alpha"},
        ).to_dict()
    )


def test_recover_reconciles_pending_step_with_tool_started(tmp_path: Path) -> None:
    """RA4."""
    store = TaskStore(tmp_path / "tasks.sqlite3")
    _stored_task(store)
    for event_type in (T.TOOL_REQUESTED, T.TOOL_STARTED):
        _event(store, "t-1", "step-1", event_type)
    assert store.recover_incomplete() == 1
    recovered = store.get("t-1")
    assert recovered is not None
    assert recovered.state is TaskState.PAUSED
    assert recovered.steps[0].status is StepStatus.RUNNING
    assert recovered.error == "interrupted after tool alpha started; inspect or cancel"
    manager = TaskManager(lambda: None, store, max_workers=1)
    try:
        assert manager.resume("t-1") is False
        assert manager.cancel("t-1") is True  # inspect, then cancel stays available
    finally:
        manager.shutdown()


def test_recovery_classifies_every_step_and_filters_by_task_and_step(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks.sqlite3")
    steps = [
        TaskStep(id="done", tool_name="alpha", description="d", status=StepStatus.COMPLETED),
        TaskStep(id="waiting", tool_name="alpha", description="d"),
        TaskStep(id="later", tool_name="alpha", description="d"),
    ]
    _stored_task(store, steps=steps)
    _stored_task(store, task_id="other", state=TaskState.COMPLETED)
    _event(store, "t-1", "done", T.TOOL_STARTED)
    _event(store, "t-1", "waiting", T.APPROVAL_REQUIRED)
    _event(store, "other", "later", T.TOOL_STARTED)  # another task: must not count
    _event(store, "t-1", None, T.TOOL_STARTED)  # no step id: must not count
    assert store.recover_incomplete() == 1
    recovered = store.get("t-1")
    assert recovered is not None
    assert [s.status for s in recovered.steps] == [
        StepStatus.COMPLETED,
        StepStatus.PENDING,
        StepStatus.PENDING,
    ]
    assert recovered.error == APPROVAL_INTERRUPTED_ERROR


def test_recovery_inconsistent_denied_step_fails_closed(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks.sqlite3")
    _stored_task(store, state=TaskState.WAITING_FOR_USER)
    _event(store, "t-1", "step-1", T.TOOL_DENIED)
    store.recover_incomplete()
    recovered = store.get("t-1")
    assert recovered is not None
    assert recovered.steps[0].status is StepStatus.RUNNING
    assert recovered.error == INCONSISTENT_ERROR


def test_recovery_without_events_is_phase0_behaviour(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks.sqlite3")
    _stored_task(store, state=TaskState.PLANNING, steps=[])
    _stored_task(store, task_id="created", state=TaskState.CREATED)
    assert store.recover_incomplete() == 1
    recovered = store.get("t-1")
    assert recovered is not None and recovered.error == DEFAULT_RECOVERY_ERROR
    created = store.get("created")
    assert created is not None and created.state is TaskState.CREATED  # untouched (K10)


def test_existing_recovery_tests_unchanged(tmp_path: Path) -> None:
    """RA5: both Phase 0 recovery tests pass unmodified (they also run in G1)."""
    first = tmp_path / "a"
    second = tmp_path / "b"
    first.mkdir()
    second.mkdir()
    test_resume_recovery.test_recover_pauses_nonterminal_tasks(first)
    test_resume_recovery.test_recovery_does_not_make_interrupted_step_resumable(second)


def test_restart_during_approval_in_process_requires_new_approval(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks.sqlite3")
    _stored_task(store)
    _event(store, "t-1", "step-1", T.TOOL_REQUESTED)
    _event(store, "t-1", "step-1", T.APPROVAL_REQUIRED)
    store.recover_incomplete()
    recovered = store.get("t-1")
    assert recovered is not None and recovered.steps[0].status is StepStatus.PENDING
    assert recovered.error == APPROVAL_INTERRUPTED_ERROR
    broker = ApprovalBroker(timeout_s=10)
    tool = RecordingTool("alpha", PermissionLevel.MEDIUM)
    manager = TaskManager(
        lambda: make_agent([tool], [], approval=broker.request, checkpoint=store.save),
        store,
        max_workers=1,
        approval_broker=broker,
    )
    try:
        assert manager.resume("t-1") is True
        wait_until(lambda: bool(broker.list_pending()))
        assert tool.count == 0
        assert broker.decide("t-1", "step-1", True) is True
        final = wait_terminal(store, "t-1")
    finally:
        manager.shutdown()
    assert final.state is TaskState.COMPLETED and tool.count == 1
    assert event_types(store, "t-1").count("APPROVAL_REQUIRED") == 2


# ---------------------------------------------------------------------------
# RA8: TOOL_STARTED is durable before the tool body runs
# ---------------------------------------------------------------------------


def test_tool_started_durable_before_tool_body(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks.sqlite3")
    seen: list[dict[str, Any]] = []

    def read_own_started() -> None:
        for task in store.list():
            seen.extend(e for e in store.events(task.id) if e["type"] == "TOOL_STARTED")

    tool = RecordingTool("alpha", on_run=read_own_started)
    manager = TaskManager(
        lambda: make_agent([tool], [("alpha", {})], checkpoint=store.save), store, max_workers=1
    )
    try:
        task_id = manager.submit("x")
        final = wait_terminal(store, task_id)
    finally:
        manager.shutdown()
    assert final.state is TaskState.COMPLETED
    assert len(seen) == 1 and seen[0]["step_id"] == final.steps[0].id


class _StartedPersistFails(TaskStore):
    def append_event(self, event: dict[str, Any]) -> None:
        if event["type"] == "TOOL_STARTED":
            raise OSError("disk full")
        super().append_event(event)


def test_tool_body_never_runs_when_tool_started_cannot_be_persisted(tmp_path: Path) -> None:
    store = _StartedPersistFails(tmp_path / "tasks.sqlite3")
    tool = RecordingTool("alpha")
    manager = TaskManager(
        lambda: make_agent([tool], [("alpha", {})], checkpoint=store.save), store, max_workers=1
    )
    try:
        task_id = manager.submit("x")
        wait_until(lambda: not manager.active(task_id))
    finally:
        manager.shutdown()
    assert tool.count == 0
    assert "TOOL_STARTED" not in event_types(store, task_id)


# ---------------------------------------------------------------------------
# RA1 / RA2: real crash (spawn child process, Process.kill())
# ---------------------------------------------------------------------------

CRASH_TIMEOUT_S = 90.0


def _crash(db: Path, marker: Path, mode: str, level: PermissionLevel) -> str:
    """Run the child until the crash point, kill it, and return the task id."""
    context = multiprocessing.get_context("spawn")
    process = context.Process(
        target=run_crash_child, args=(str(db), str(marker), mode, int(level)), daemon=True
    )
    process.start()
    try:
        deadline = time.monotonic() + CRASH_TIMEOUT_S
        observer = TaskStore(db)
        while time.monotonic() < deadline:
            assert process.is_alive(), "crash child exited early"
            tasks = observer.list()
            if tasks:
                types = event_types(observer, tasks[0].id)
                if mode == "approval" and "APPROVAL_REQUIRED" in types:
                    break
                if mode == "started" and marker_lines(marker):
                    break
            time.sleep(0.02)
        else:
            raise AssertionError("crash child never reached the crash point")
    finally:
        process.kill()
        process.join(30)
    assert not process.is_alive()
    tasks = TaskStore(db).list()
    assert len(tasks) == 1
    return tasks[0].id


def _recovered(db: Path, task_id: str) -> tuple[TaskStore, Task]:
    store = TaskStore(db)  # a fresh store, as after a restart
    assert store.recover_incomplete() == 1
    task = store.get(task_id)
    assert task is not None and task.state is TaskState.PAUSED
    return store, task


@pytest.mark.parametrize("decision", [True, False], ids=["approve", "deny"])
def test_restart_during_approval_requires_new_approval(tmp_path: Path, decision: bool) -> None:
    """RA1 (plain task, D17(a))."""
    db = tmp_path / "tasks.sqlite3"
    marker = tmp_path / "marker.txt"
    task_id = _crash(db, marker, "approval", PermissionLevel.HIGH)
    assert marker_lines(marker) == []
    store, task = _recovered(db, task_id)
    step = task.steps[0]
    assert step.status is StepStatus.PENDING
    types = {e["type"] for e in store.events(task_id, limit=1000) if e["step_id"] == step.id}
    assert classify_step_for_recovery(step.status, types) is RecoveryClass.APPROVAL_INTERRUPTED
    assert task.error == APPROVAL_INTERRUPTED_ERROR

    broker = ApprovalBroker(timeout_s=30)
    factory = crash_agent_factory(store, marker, PermissionLevel.HIGH, broker.request)
    manager = TaskManager(factory, store, max_workers=1, approval_broker=broker)
    try:
        assert manager.resume(task_id) is True
        wait_until(lambda: bool(broker.list_pending()), CRASH_TIMEOUT_S)
        pending = broker.list_pending()
        assert [(p.request.task_id, p.request.step_id) for p in pending] == [(task_id, step.id)]
        assert marker_lines(marker) == []  # nothing ran before the new decision
        assert broker.decide(task_id, step.id, decision) is True
        final = wait_terminal(store, task_id, CRASH_TIMEOUT_S)
    finally:
        manager.shutdown()
    assert event_types(store, task_id).count("APPROVAL_REQUIRED") == 2
    if decision:
        assert final.state is TaskState.COMPLETED
        assert marker_lines(marker) == [CRASH_TOOL]
    else:
        assert final.state is TaskState.CANCELLED
        assert marker_lines(marker) == []


@pytest.mark.parametrize("level", [PermissionLevel.LOW, PermissionLevel.HIGH], ids=["low", "high"])
def test_restart_after_tool_started_never_auto_reruns(
    tmp_path: Path, level: PermissionLevel
) -> None:
    """RA2 (plain task, D17(a)). LOW is the old worst case: it re-ran at once."""
    db = tmp_path / "tasks.sqlite3"
    marker = tmp_path / "marker.txt"
    task_id = _crash(db, marker, "started", level)
    assert marker_lines(marker) == [CRASH_TOOL]
    store, task = _recovered(db, task_id)
    assert task.steps[0].status is StepStatus.RUNNING  # from TOOL_STARTED evidence
    assert task.error == f"interrupted after tool {CRASH_TOOL} started; inspect or cancel"
    approvals_before = event_types(store, task_id).count("APPROVAL_REQUIRED")

    def factory() -> Agent:
        return crash_agent_factory(store, marker, level, lambda request: True)()

    manager = TaskManager(factory, store, max_workers=1)
    try:
        assert manager.resume(task_id) is False
        assert manager.active(task_id) is False
    finally:
        manager.shutdown()
    assert event_types(store, task_id).count("APPROVAL_REQUIRED") == approvals_before
    assert marker_lines(marker) == [CRASH_TOOL]  # the tool never ran again
    final = store.get(task_id)
    assert final is not None and final.state is TaskState.PAUSED
