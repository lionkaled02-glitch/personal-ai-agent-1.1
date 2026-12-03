"""M2a review: crash consistency of terminal checkpoints (cancel / deny / fail).

Review finding on ``837beab``: ``Executor._cancel_for_token`` checkpointed the
CANCELLED steps while the task was still RUNNING, and only then transitioned
the task and checkpointed again. A crash between the two left a RUNNING task
with CANCELLED steps; after ``recover_incomplete`` it was PAUSED, ``resume``
accepted it and the executor tried to run a CANCELLED step. The same ordering
existed on the Phase 0 denial paths (policy / approval / backstop) and on the
tool-failure path (FAILED step in a RUNNING task).

These tests are deterministic: a checkpoint function durably saves the task
and then raises a ``BaseException`` "crash" right after the k-th checkpoint,
which is exactly what a process death at that point leaves on disk (events
emitted before it are durable, nothing after it happens). Every scenario is
crashed at **every** checkpoint index, recovered with a fresh store, and then
resumed.

Review #2 on ``73df379``: the terminal checkpoint was written *before*
``TOOL_DENIED`` / ``TASK_CANCELLED`` / ``TASK_FAILED`` were emitted, so a crash
in between left a terminal task without its terminal audit events. The
terminal events are now persisted in the **same** SQLite transaction as the
terminal task (``TaskStore.save(task, events=...)``) and dispatched afterwards
with the same ids. Section 4 crashes inside that transaction, right after it,
and in the middle of the live dispatch, and checks that a restart never shows
a terminal task without its terminal events nor a duplicated event.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from agent_core import Agent, EventBus, PermissionManager, ToolRegistry
from agent_core.cancellation import CancellationToken, cancellation_scope
from agent_core.errors import TaskStateError
from agent_core.events import AgentEvent, EventType, utc_now
from agent_core.permissions import (
    ApprovalCallback,
    ApprovalRequest,
    PermissionLevel,
    PermissionPolicy,
)
from agent_core.task_manager import TaskLineage, TaskManager, TaskStore
from agent_core.task_manager.recovery import (
    INCONSISTENT_ERROR,
    inconsistent_terminal_step_error,
)
from agent_core.tasks import StepStatus, Task, TaskState, TaskStep
from agent_core.tools import ToolResult, ToolSpec
from m2a_support import FixedPlanner, RecordingTool, event_types, wait_terminal


class _SimulatedCrash(BaseException):
    """Process death right after a durable write (not an Exception: nothing
    in the agent, executor or manager may catch and "handle" it)."""


class _FailingTool:
    def __init__(self, name: str) -> None:
        self.spec = ToolSpec(
            name=name,
            description=f"failing tool {name}",
            input_schema={"type": "object"},
            output_schema={"type": "object"},
            permission_level=PermissionLevel.LOW,
        )
        self.count = 0

    def run(self, input: dict[str, Any]) -> ToolResult:
        self.count += 1
        return ToolResult(ok=False, error="boom", error_code="execution_error")


class _CrashingCheckpoint:
    """Saves every checkpoint durably; crashes right after checkpoint k.

    Same contract as the production checkpoint ``TaskStore.save``: terminal
    events passed as ``events=`` are written in the same transaction.
    """

    def __init__(self, store: TaskStore, crash_after: int | None) -> None:
        self._store = store
        self._crash_after = crash_after
        self.snapshots: list[Task] = []
        self.event_batches: list[list[str]] = []

    def __call__(self, task: Task, *, events: Sequence[Mapping[str, Any]] = ()) -> None:
        self._store.save(task, events=events)
        self.snapshots.append(task.model_copy(deep=True))
        self.event_batches.append([str(event["type"]) for event in events])
        if self._crash_after is not None and len(self.snapshots) == self._crash_after:
            raise _SimulatedCrash


@dataclass(frozen=True)
class _Scenario:
    plan: tuple[str, ...]
    uses_token: bool
    approval: str | None  # None | "cancel_then_approve" | "cancel_then_deny" | "deny"
    expected: TaskState
    denied_reason: str | None


SCENARIOS: dict[str, _Scenario] = {
    # token paths (missions/subtasks only)
    "token_before_next_step": _Scenario(
        ("trigger", "alpha", "alpha"), True, None, TaskState.CANCELLED, None
    ),
    "token_after_approval": _Scenario(
        ("alpha", "medium_tool", "alpha"),
        True,
        "cancel_then_approve",
        TaskState.CANCELLED,
        "cancel_requested",
    ),
    "token_denial_d18": _Scenario(
        ("alpha", "medium_tool", "alpha"),
        True,
        "cancel_then_deny",
        TaskState.CANCELLED,
        "cancel_requested",
    ),
    # adjacent Phase 0 paths (plain tasks)
    "plain_approval_denied": _Scenario(
        ("alpha", "medium_tool", "alpha"), False, "deny", TaskState.CANCELLED, "approval_denied"
    ),
    "plain_denied_by_policy": _Scenario(
        ("alpha", "blocked", "alpha"), False, None, TaskState.CANCELLED, "denied_by_policy"
    ),
    "plain_tool_failure": _Scenario(
        ("alpha", "broken", "alpha"), False, None, TaskState.FAILED, None
    ),
}


@dataclass
class _Built:
    agent: Agent
    token: CancellationToken | None
    counters: dict[str, Callable[[], int]] = field(default_factory=dict)


def _build(
    scenario: _Scenario,
    checkpoint: Callable[[Task], None],
    *,
    approval_override: ApprovalCallback | None = None,
    with_token: bool | None = None,
) -> _Built:
    use_token = scenario.uses_token if with_token is None else with_token
    token = CancellationToken(parent=CancellationToken()) if use_token else None

    def _cancel() -> None:
        if token is not None:
            token.set("mission_cancelled")

    def cancel_then_approve(request: ApprovalRequest) -> bool:
        _cancel()
        return True

    def cancel_then_deny(request: ApprovalRequest) -> bool:
        _cancel()
        return False

    def deny(request: ApprovalRequest) -> bool:
        return False

    approvals: dict[str | None, ApprovalCallback | None] = {
        None: None,
        "deny": deny,
        "cancel_then_approve": cancel_then_approve,
        "cancel_then_deny": cancel_then_deny,
    }
    tools: list[Any] = [
        RecordingTool("trigger", on_run=_cancel),
        RecordingTool("alpha"),
        RecordingTool("medium_tool", PermissionLevel.MEDIUM),
        RecordingTool("blocked"),
        _FailingTool("broken"),
    ]
    registry = ToolRegistry()
    for tool in tools:
        registry.register(tool)
    agent = Agent(
        planner=FixedPlanner([(name, {}) for name in scenario.plan]),
        registry=registry,
        permissions=PermissionManager(
            PermissionPolicy(denied_tools=frozenset({"blocked"})),
            approval_override if approval_override is not None else approvals[scenario.approval],
        ),
        events=EventBus(),
        checkpoint=checkpoint,
    )
    counters: dict[str, Callable[[], int]] = {}
    for tool in tools:
        counters[tool.spec.name] = _counter(tool)
    return _Built(agent, token, counters)


def _counter(tool: Any) -> Callable[[], int]:
    def count() -> int:
        return int(tool.count)

    return count


def _register_subtask(store: TaskStore, task_id: str) -> None:
    """Token scenarios run as real subtasks (tokens exist only for them)."""
    mission = Task.create("mission", now=utc_now())
    store.create_mission(mission)
    placeholder = Task.create("objective", now=utc_now()).model_copy(update={"id": task_id})
    store.create_subtask(
        placeholder,
        TaskLineage.for_subtask(
            task_id=task_id,
            mission_id=mission.id,
            subtask_id="s1",
            capability="research",
            created_at=placeholder.created_at.isoformat(),
        ),
    )


def _run(
    scenario: _Scenario,
    path: Path,
    crash_after: int | None,
    *,
    before_persist: Callable[[AgentEvent], None] | None = None,
    expect_crash: bool = False,
) -> tuple[str, _CrashingCheckpoint]:
    store = TaskStore(path)
    checkpoint = _CrashingCheckpoint(store, crash_after)
    built = _build(scenario, checkpoint)
    if before_persist is not None:
        # Dispatch order = subscription order: runs before the persister.
        built.agent.events.subscribe(before_persist)
    built.agent.events.subscribe(lambda event: store.append_event(event.to_dict()))
    task_id = str(uuid.uuid4())
    if scenario.uses_token:
        _register_subtask(store, task_id)
    with cancellation_scope(built.token):
        if crash_after is None and not expect_crash:
            final = built.agent.run("checkpoint consistency", task_id=task_id)
            assert final.state is scenario.expected
        else:
            with pytest.raises(_SimulatedCrash):
                built.agent.run("checkpoint consistency", task_id=task_id)
    return task_id, checkpoint


# ---------------------------------------------------------------------------
# 1. No durable intermediate state (every checkpoint is consistent)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_terminal_paths_write_a_single_terminal_checkpoint(tmp_path: Path, name: str) -> None:
    scenario = SCENARIOS[name]
    task_id, checkpoint = _run(scenario, tmp_path / "tasks.sqlite3", None)
    snapshots = checkpoint.snapshots
    # Never a non-terminal task with a CANCELLED/FAILED step on disk.
    assert [inconsistent_terminal_step_error(s) for s in snapshots] == [None] * len(snapshots)
    # Exactly one terminal checkpoint, and it is the last one.
    assert [s.is_terminal() for s in snapshots] == [False] * (len(snapshots) - 1) + [True]
    assert snapshots[-1].state is scenario.expected
    # Review #2: only the terminal checkpoint carries events, and exactly
    # the terminal ones, in emission order.
    expected_batches: list[list[str]] = [[]] * (len(snapshots) - 1) + [
        _expected_terminal_events(scenario)
    ]
    assert checkpoint.event_batches == expected_batches
    _assert_event_log_sound(TaskStore(tmp_path / "tasks.sqlite3"), task_id)
    # D18 / Phase 0 reasons and TOOL_DENIED → TASK_CANCELLED ordering preserved.
    stored = TaskStore(tmp_path / "tasks.sqlite3").events(task_id, limit=1000)
    types = [e["type"] for e in stored]
    denied = [e["data"]["reason"] for e in stored if e["type"] == "TOOL_DENIED"]
    assert denied == ([scenario.denied_reason] if scenario.denied_reason else [])
    if scenario.denied_reason:
        assert types[-2:] == ["TOOL_DENIED", "TASK_CANCELLED"]
    assert types[-1] == (
        "TASK_FAILED" if scenario.expected is TaskState.FAILED else "TASK_CANCELLED"
    )


# ---------------------------------------------------------------------------
# 2. Crash after every checkpoint → recover → resume is safe
# ---------------------------------------------------------------------------


def _checkpoint_count(scenario: _Scenario, path: Path) -> int:
    return len(_run(scenario, path, None)[1].snapshots)


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_crash_at_every_checkpoint_recovers_consistently(tmp_path: Path, name: str) -> None:
    scenario = SCENARIOS[name]
    total = _checkpoint_count(scenario, tmp_path / "dry.sqlite3")
    assert total >= 3
    for crash_after in range(1, total + 1):
        path = tmp_path / f"crash-{crash_after}.sqlite3"
        task_id, _ = _run(scenario, path, crash_after)
        store = TaskStore(path)  # a fresh store, as after a restart
        changed = store.recover_incomplete()
        recovered = store.get(task_id)
        assert recovered is not None
        assert inconsistent_terminal_step_error(recovered) is None, crash_after
        durable = event_types(store, task_id)
        if crash_after == total:
            # Crash right after the terminal checkpoint, before TOOL_DENIED /
            # TASK_CANCELLED / TASK_FAILED were dispatched: the terminal
            # events were committed with the terminal task (review #2).
            assert changed == 0 and recovered.state is scenario.expected
            assert _terminal_tail(durable) == _expected_terminal_events(scenario), crash_after
        else:
            # Crash before the terminal checkpoint: the previous consistent
            # state; no step is CANCELLED/FAILED and no denial is durable.
            assert changed == 1 and recovered.state is TaskState.PAUSED
            assert all(
                s.status in (StepStatus.PENDING, StepStatus.COMPLETED) for s in recovered.steps
            )
            assert "TOOL_DENIED" not in durable
            assert not set(durable) & TERMINAL_EVENTS, crash_after
        _assert_resume_is_safe(scenario, store, task_id, recovered)
        _assert_event_log_sound(store, task_id)


TERMINAL_EVENTS = {"TASK_CANCELLED", "TASK_FAILED", "TASK_COMPLETED"}


def _expected_terminal_events(scenario: _Scenario) -> list[str]:
    if scenario.expected is TaskState.FAILED:
        return ["TASK_FAILED"]
    return (["TOOL_DENIED"] if scenario.denied_reason else []) + ["TASK_CANCELLED"]


def _terminal_tail(types: list[str]) -> list[str]:
    """The durable TOOL_DENIED + lifecycle-terminal events, in stored order."""
    return [t for t in types if t == "TOOL_DENIED" or t in TERMINAL_EVENTS]


def _assert_event_log_sound(store: TaskStore, task_id: str) -> None:
    """No duplicated event and terminal events iff the task is terminal."""
    stored = store.events(task_id, limit=1000)
    ids = [e["event_id"] for e in stored]
    assert len(ids) == len(set(ids)), "duplicate event_id"
    task = store.get(task_id)
    assert task is not None
    terminal = [e["type"] for e in stored if e["type"] in TERMINAL_EVENTS]
    assert len(terminal) == (1 if task.is_terminal() else 0), terminal
    denied_steps = [e["step_id"] for e in stored if e["type"] == "TOOL_DENIED"]
    assert len(denied_steps) == len(set(denied_steps)), "duplicate TOOL_DENIED"


def _assert_resume_is_safe(
    scenario: _Scenario, store: TaskStore, task_id: str, recovered: Task
) -> None:
    approvals: list[ApprovalRequest] = []

    def deny(request: ApprovalRequest) -> bool:
        approvals.append(request)
        return False

    built: list[_Built] = []

    def factory() -> Agent:
        built.append(_build(scenario, store.save, approval_override=deny, with_token=False))
        return built[-1].agent

    finished = {s.id for s in recovered.steps if s.status is not StepStatus.PENDING}
    before = {
        s.id: [e["type"] for e in store.events(task_id, limit=1000) if e["step_id"] == s.id]
        for s in recovered.steps
    }
    manager = TaskManager(factory, store, max_workers=1)
    try:
        accepted = manager.resume(task_id)
        if recovered.is_terminal() or scenario.uses_token:
            # Terminal tasks are never resumed; subtasks are resumed only by
            # their mission (D13 / M2b).
            assert accepted is False
            assert built == []
            return
        assert accepted is True
        final = wait_terminal(store, task_id)
    finally:
        manager.shutdown()
    assert not (final.error or "").startswith("resume failed"), final.error
    for step_id in finished:
        after = [e["type"] for e in store.events(task_id, limit=1000) if e["step_id"] == step_id]
        assert after == before[step_id]  # a finished step is never requested again


# ---------------------------------------------------------------------------
# 3. Databases written by the old ordering (837beab and Phase 0) fail closed
# ---------------------------------------------------------------------------


def _event(store: TaskStore, task_id: str, step_id: str, event_type: EventType) -> None:
    store.append_event(
        AgentEvent(
            type=event_type,
            task_id=task_id,
            event_id=str(uuid.uuid4()),
            timestamp=utc_now(),
            step_id=step_id,
            data={"tool_name": "x"},
        ).to_dict()
    )


_T = EventType
LEGACY_STATES: dict[str, tuple[TaskState, list[tuple[str, StepStatus, list[EventType]]]]] = {
    # 837beab token cancel before step 2: steps checkpointed CANCELLED, task RUNNING.
    "token_before_next_step": (
        TaskState.RUNNING,
        [
            (
                "alpha",
                StepStatus.COMPLETED,
                [_T.TOOL_REQUESTED, _T.TOOL_STARTED, _T.TOOL_COMPLETED],
            ),
            ("alpha", StepStatus.CANCELLED, []),
            ("alpha", StepStatus.CANCELLED, []),
        ],
    ),
    # 837beab token cancel after approval: TOOL_DENIED not yet emitted.
    "token_after_approval": (
        TaskState.RUNNING,
        [
            ("medium_tool", StepStatus.CANCELLED, [_T.TOOL_REQUESTED, _T.APPROVAL_REQUIRED]),
            ("alpha", StepStatus.CANCELLED, []),
        ],
    ),
    # Phase 0 approval denial under the API mirror (row WAITING_FOR_USER).
    "plain_approval_denied": (
        TaskState.WAITING_FOR_USER,
        [
            (
                "alpha",
                StepStatus.COMPLETED,
                [_T.TOOL_REQUESTED, _T.TOOL_STARTED, _T.TOOL_COMPLETED],
            ),
            ("medium_tool", StepStatus.CANCELLED, [_T.TOOL_REQUESTED, _T.APPROVAL_REQUIRED]),
            ("alpha", StepStatus.PENDING, []),
        ],
    ),
    # Phase 0 tool failure: FAILED step checkpointed before the task failed.
    "plain_tool_failure": (
        TaskState.RUNNING,
        [("broken", StepStatus.FAILED, [_T.TOOL_REQUESTED, _T.TOOL_STARTED, _T.TOOL_FAILED])],
    ),
}


@pytest.mark.parametrize("name", sorted(LEGACY_STATES))
def test_legacy_intermediate_state_is_refused_not_resumed(tmp_path: Path, name: str) -> None:
    state, spec = LEGACY_STATES[name]
    store = TaskStore(tmp_path / "tasks.sqlite3")
    now = utc_now()
    steps = [
        TaskStep(id=f"step-{i}", tool_name=tool, description="d", status=status)
        for i, (tool, status, _) in enumerate(spec)
    ]
    store.save(
        Task(id="legacy", request="r", state=state, created_at=now, updated_at=now, steps=steps)
    )
    for i, (_, _, types) in enumerate(spec):
        for event_type in types:
            _event(store, "legacy", f"step-{i}", event_type)
    events_before = event_types(store, "legacy")

    assert store.recover_incomplete() == 1
    recovered = store.get("legacy")
    assert recovered is not None and recovered.state is TaskState.PAUSED
    assert recovered.error is not None and recovered.error.startswith(INCONSISTENT_ERROR)
    assert [s.status for s in recovered.steps] == [s.status for s in steps]  # untouched

    created: list[_Built] = []

    def factory() -> Agent:
        created.append(_build(SCENARIOS["plain_approval_denied"], store.save))
        return created[-1].agent

    manager = TaskManager(factory, store, max_workers=1)
    try:
        assert manager.resume("legacy") is False  # API 409; no worker submitted
        assert manager.active("legacy") is False
        assert created == []
        assert event_types(store, "legacy") == events_before  # nothing re-requested
        assert manager.cancel("legacy") is True  # inspect-then-cancel stays available
    finally:
        manager.shutdown()
    cancelled = store.get("legacy")
    assert cancelled is not None and cancelled.state is TaskState.CANCELLED


@pytest.mark.parametrize("status", [StepStatus.CANCELLED, StepStatus.FAILED])
def test_executor_resume_refuses_finished_unsuccessful_step(status: StepStatus) -> None:
    """Defense in depth below TaskManager: Executor.resume never runs such a step."""
    checkpoints: list[Task] = []
    built = _build(SCENARIOS["plain_approval_denied"], checkpoints.append, with_token=False)
    events: list[AgentEvent] = []
    built.agent.events.subscribe(events.append)
    now = utc_now()
    task = Task(
        id="paused",
        request="r",
        state=TaskState.PAUSED,
        created_at=now,
        updated_at=now,
        steps=[
            TaskStep(id="a", tool_name="alpha", description="d", status=StepStatus.COMPLETED),
            TaskStep(id="b", tool_name="medium_tool", description="d", status=status),
            TaskStep(id="c", tool_name="alpha", description="d"),
        ],
    )
    with pytest.raises(TaskStateError, match="CANCELLED or FAILED"):
        built.agent.resume(task)
    assert task.state is TaskState.PAUSED
    assert checkpoints == [] and events == []
    assert all(count() == 0 for count in built.counters.values())


# ---------------------------------------------------------------------------
# 4. Review #2: the terminal task and its terminal events are durable together
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_crash_inside_terminal_transaction_keeps_previous_checkpoint(
    tmp_path: Path, name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Death after the terminal task row and every terminal event row were
    written but before COMMIT: neither the terminal state nor any terminal
    event is durable; recovery sees the previous consistent checkpoint."""
    scenario = SCENARIOS[name]
    expected = _expected_terminal_events(scenario)
    original = TaskStore._insert_event_row

    def insert_then_die(db: Any, event: Mapping[str, Any]) -> None:
        original(db, event)  # row written inside the still-open transaction
        if event["type"] == expected[-1]:
            raise _SimulatedCrash

    monkeypatch.setattr(TaskStore, "_insert_event_row", staticmethod(insert_then_die))
    path = tmp_path / "tasks.sqlite3"
    task_id, checkpoint = _run(scenario, path, None, expect_crash=True)
    monkeypatch.undo()
    # The checkpoint call died inside the store: no terminal snapshot recorded.
    assert all(not s.is_terminal() for s in checkpoint.snapshots)

    store = TaskStore(path)  # restart
    before = store.get(task_id)
    assert before is not None and not before.is_terminal()
    durable = event_types(store, task_id)
    assert not set(durable) & TERMINAL_EVENTS and "TOOL_DENIED" not in durable
    assert store.recover_incomplete() == 1
    recovered = store.get(task_id)
    assert recovered is not None and recovered.state is TaskState.PAUSED
    assert inconsistent_terminal_step_error(recovered) is None
    interrupted = [s for s in recovered.steps if s.status is StepStatus.RUNNING]
    if scenario.expected is TaskState.FAILED:
        # The tool already ran (TOOL_STARTED/TOOL_FAILED are durable): the
        # §4.7 TOOL_INTERRUPTED class — fail closed, never re-run the tool.
        assert [s.tool_name for s in interrupted] == ["broken"]
        assert "TOOL_STARTED" in [
            e["type"]
            for e in store.events(task_id, limit=1000)
            if e["step_id"] == interrupted[0].id
        ]
        manager = TaskManager(lambda: None, store, max_workers=1)
        try:
            assert manager.resume(task_id) is False
        finally:
            manager.shutdown()
    else:
        assert interrupted == []
        assert all(s.status in (StepStatus.PENDING, StepStatus.COMPLETED) for s in recovered.steps)
        _assert_resume_is_safe(scenario, store, task_id, recovered)
    _assert_event_log_sound(store, task_id)


@pytest.mark.parametrize("position", ["first", "last"])
@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_crash_between_terminal_persistence_and_dispatch_loses_nothing(
    tmp_path: Path, name: str, position: str
) -> None:
    """Death while the committed terminal events are being dispatched.

    ``first``: before the first terminal event reaches any subscriber (i.e.
    right after the terminal transaction). ``last``: after the earlier
    terminal events were dispatched and re-persisted by the subscriber.
    """
    scenario = SCENARIOS[name]
    expected = _expected_terminal_events(scenario)
    target = expected[0] if position == "first" else expected[-1]
    dispatched: list[str] = []

    def die_on_target(event: AgentEvent) -> None:
        if event.type.value == target:
            raise _SimulatedCrash
        dispatched.append(event.type.value)

    path = tmp_path / "tasks.sqlite3"
    task_id, checkpoint = _run(
        scenario, path, None, before_persist=die_on_target, expect_crash=True
    )
    assert checkpoint.event_batches[-1] == expected
    assert target not in dispatched

    store = TaskStore(path)  # restart
    assert store.recover_incomplete() == 0  # already terminal: nothing to repair
    recovered = store.get(task_id)
    assert recovered is not None and recovered.state is scenario.expected
    assert _terminal_tail(event_types(store, task_id)) == expected
    denied = [
        e["data"]["reason"] for e in store.events(task_id, limit=1000) if e["type"] == "TOOL_DENIED"
    ]
    assert denied == ([scenario.denied_reason] if scenario.denied_reason else [])
    _assert_resume_is_safe(scenario, store, task_id, recovered)  # refused: terminal
    _assert_event_log_sound(store, task_id)


def test_store_save_events_is_idempotent_and_validated(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks.sqlite3")
    task = Task.create("r", now=utc_now())
    event = EventBus().build(EventType.TASK_FAILED, task_id=task.id, data={"error": "x"})
    store.save(task, events=[event.to_dict()])
    store.save(task, events=[event.to_dict()])  # checkpoint retried
    store.append_event(event.to_dict())  # live dispatch through the persister
    assert [e["event_id"] for e in store.events(task.id, limit=10)] == [event.event_id]

    other = EventBus().build(EventType.TASK_FAILED, task_id="someone-else", data={})
    changed = task.model_copy(update={"error": "must not be written"})
    with pytest.raises(ValueError, match="belong to the saved task"):
        store.save(changed, events=[other.to_dict()])
    stored = store.get(task.id)
    assert stored is not None and stored.error is None
    assert store.events("someone-else", limit=10) == []


class _ResumeFailsAgent:
    """Real EventBus; resume() fails after reaching RUNNING. With ``crash``,
    the process dies while the terminal event (TASK_FAILED, or TASK_CANCELLED
    for a CREATED subtask) is being dispatched (the crash handler is
    subscribed before the manager's persister)."""

    def __init__(self, *, crash: bool) -> None:
        self.events = EventBus()
        self.clock = utc_now
        if crash:
            self.events.subscribe(self._die_on_failure)

    @staticmethod
    def _die_on_failure(event: AgentEvent) -> None:
        if event.type in (EventType.TASK_FAILED, EventType.TASK_CANCELLED):
            raise _SimulatedCrash

    def resume(self, task: Task) -> Task:
        task.transition(TaskState.RUNNING, now=task.updated_at)
        raise RuntimeError("simulated resume failure")

    def run(self, request: str, *, task_id: str | None = None) -> Task:
        raise RuntimeError("simulated subtask failure")


@pytest.mark.parametrize("crash", [False, True])
def test_manager_resume_failure_persists_task_failed_atomically(
    tmp_path: Path, crash: bool
) -> None:
    path = tmp_path / "tasks.sqlite3"
    store = TaskStore(path)
    now = utc_now()
    store.save(
        Task(
            id="paused",
            request="r",
            state=TaskState.PAUSED,
            created_at=now,
            updated_at=now,
            steps=[TaskStep(id="a", tool_name="alpha", description="d")],
        )
    )
    agent = _ResumeFailsAgent(crash=crash)
    manager = TaskManager(lambda: agent, store, max_workers=1)
    assert manager.resume("paused") is True
    manager.shutdown(wait=True)
    restarted = TaskStore(path)
    failed = restarted.get("paused")
    assert failed is not None and failed.state is TaskState.FAILED
    assert event_types(restarted, "paused") == ["TASK_FAILED"]
    _assert_event_log_sound(restarted, "paused")


@pytest.mark.parametrize("crash", [False, True])
def test_manager_subtask_failure_persists_terminal_event_atomically(
    tmp_path: Path, crash: bool
) -> None:
    path = tmp_path / "tasks.sqlite3"
    store = TaskStore(path)
    manager = TaskManager(lambda: None, store, max_workers=1)
    mission_id = manager.register_mission("m")
    child_id = manager.submit_subtask(
        mission_id,
        subtask_id="s1",
        capability="research",
        objective="objective",
        agent_factory=lambda: _ResumeFailsAgent(crash=crash),
    )
    wait_terminal(store, child_id)
    manager.shutdown(wait=True)
    restarted = TaskStore(path)
    child = restarted.get(child_id)
    # The child failed while still CREATED (CREATED→FAILED is illegal): it is
    # CANCELLED, and its single terminal event agrees (M2a final correction).
    assert child is not None and child.state is TaskState.CANCELLED
    assert child.error == "subtask failed: RuntimeError"
    stored = restarted.events(child_id, limit=10)
    assert [e["type"] for e in stored] == ["TASK_CANCELLED"]
    assert stored[0]["data"]["reason"] == "worker_failure"
    _assert_event_log_sound(restarted, child_id)


def test_mission_cancel_finalization_is_atomic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The CANCELLED mission row and its TASK_CANCELLED commit together."""
    path = tmp_path / "tasks.sqlite3"
    store = TaskStore(path)
    manager = TaskManager(lambda: None, store, max_workers=1)
    try:
        mission_id = manager.register_mission("m")
        original = TaskStore._insert_event_row

        def insert_then_die(db: Any, event: Mapping[str, Any]) -> None:
            original(db, event)
            raise _SimulatedCrash

        monkeypatch.setattr(TaskStore, "_insert_event_row", staticmethod(insert_then_die))
        with pytest.raises(_SimulatedCrash):
            manager.cancel(mission_id)  # no children: finalizes synchronously
        monkeypatch.undo()
        restarted = TaskStore(path)
        mission = restarted.get(mission_id)
        assert mission is not None and not mission.is_terminal()
        assert event_types(restarted, mission_id) == []

        assert manager.cancel(mission_id) is True  # retry after the "restart"
        final = TaskStore(path)
        cancelled = final.get(mission_id)
        assert cancelled is not None and cancelled.state is TaskState.CANCELLED
        assert event_types(final, mission_id) == ["TASK_CANCELLED"]
        _assert_event_log_sound(final, mission_id)
    finally:
        manager.shutdown(wait=True)
