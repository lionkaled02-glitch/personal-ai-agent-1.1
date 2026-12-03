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
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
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
    """Saves every checkpoint durably; crashes right after checkpoint k."""

    def __init__(self, store: TaskStore, crash_after: int | None) -> None:
        self._store = store
        self._crash_after = crash_after
        self.snapshots: list[Task] = []

    def __call__(self, task: Task) -> None:
        self._store.save(task)
        self.snapshots.append(task.model_copy(deep=True))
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
    scenario: _Scenario, path: Path, crash_after: int | None
) -> tuple[str, _CrashingCheckpoint]:
    store = TaskStore(path)
    checkpoint = _CrashingCheckpoint(store, crash_after)
    built = _build(scenario, checkpoint)
    built.agent.events.subscribe(lambda event: store.append_event(event.to_dict()))
    task_id = str(uuid.uuid4())
    if scenario.uses_token:
        _register_subtask(store, task_id)
    with cancellation_scope(built.token):
        if crash_after is None:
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
            # Crash after the terminal checkpoint, before TOOL_DENIED /
            # TASK_CANCELLED / TASK_FAILED were emitted: already terminal.
            assert changed == 0 and recovered.state is scenario.expected
            assert "TOOL_DENIED" not in durable
        else:
            # Crash before the terminal checkpoint: the previous consistent
            # state; no step is CANCELLED/FAILED and no denial is durable.
            assert changed == 1 and recovered.state is TaskState.PAUSED
            assert all(
                s.status in (StepStatus.PENDING, StepStatus.COMPLETED) for s in recovered.steps
            )
            assert "TOOL_DENIED" not in durable
        _assert_resume_is_safe(scenario, store, task_id, recovered)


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
