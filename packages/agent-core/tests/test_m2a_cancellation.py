"""M2a: cancellation tokens and the executor/agent check points.

PHASE2_ARCHITECTURE.md §3.4, §3.4.1, §4.8 (D18). Tests: C8, C10
(``test_no_scope_is_noop``), G3, AF4 (executor level), AF8, CX6, plus token
and scope unit tests.
"""

from __future__ import annotations

import re
import threading
from pathlib import Path

import pytest
from agent_core import Agent
from agent_core.approval import ApprovalBroker
from agent_core.cancellation import (
    CancellationToken,
    active_cancellation,
    cancellation_scope,
    current_cancellation,
)
from agent_core.events import AgentEvent
from agent_core.permissions import ApprovalRequest, PermissionLevel
from agent_core.task_manager import TaskManager, TaskStore
from agent_core.tasks import StepStatus, TaskState
from m2a_support import (
    BASELINE_EVENTS,
    FixedPlanner,
    RecordingTool,
    event_types,
    make_agent,
    wait_terminal,
    wait_until,
)

AGENT_CORE = Path(__file__).resolve().parents[1] / "src" / "agent_core"


def _recorded(agent: Agent) -> list[AgentEvent]:
    events: list[AgentEvent] = []
    agent.events.subscribe(events.append)
    return events


def _types(events: list[AgentEvent]) -> list[str]:
    return [event.type.value for event in events]


# ---------------------------------------------------------------------------
# Token and scope semantics
# ---------------------------------------------------------------------------


def test_token_first_reason_wins_and_is_idempotent() -> None:
    token = CancellationToken()
    assert not token.is_set() and token.reason is None
    assert token.set("first") is True
    assert token.set("second") is False
    assert token.is_set() and token.reason == "first"


def test_child_token_sees_parent_cancel_and_reason() -> None:
    parent = CancellationToken()
    child = CancellationToken(parent=parent)
    sibling = CancellationToken(parent=parent)
    child.set("own")
    assert child.reason == "own" and not parent.is_set() and not sibling.is_set()
    parent.set("mission_cancelled")
    assert sibling.is_set() and sibling.reason == "mission_cancelled"
    assert child.reason == "own"  # its own (first) reason still wins


def test_token_depth_is_limited_to_two() -> None:
    child = CancellationToken(parent=CancellationToken())
    with pytest.raises(ValueError):
        CancellationToken(parent=child)


def test_parent_cancel_from_foreign_thread_is_visible() -> None:
    parent = CancellationToken()
    child = CancellationToken(parent=parent)
    thread = threading.Thread(target=parent.set, args=("from another thread",))
    thread.start()
    thread.join(5)
    assert child.is_set() and child.reason == "from another thread"


def test_scope_sets_and_resets_even_on_error() -> None:
    outer = CancellationToken()
    inner = CancellationToken()
    assert current_cancellation() is None
    with cancellation_scope(outer):
        assert current_cancellation() is outer
        with pytest.raises(RuntimeError), cancellation_scope(inner):
            assert current_cancellation() is inner
            raise RuntimeError("boom")
        assert current_cancellation() is outer
        with cancellation_scope(None):
            assert current_cancellation() is None
        assert active_cancellation() is None
        outer.set("x")
        assert active_cancellation() is outer
    assert current_cancellation() is None


def test_scope_is_thread_local() -> None:
    token = CancellationToken()
    seen: list[CancellationToken | None] = []
    with cancellation_scope(token):
        thread = threading.Thread(target=lambda: seen.append(current_cancellation()))
        thread.start()
        thread.join(5)
    assert seen == [None]


# ---------------------------------------------------------------------------
# G3 / C10: no scope (plain tasks) => no behaviour change
# ---------------------------------------------------------------------------


def test_no_scope_is_noop_demo_event_sequence(tmp_path: Path) -> None:
    """G3: the demo request's event sequence equals the Phase 0/1 baseline."""
    agent = Agent.create_demo(workspace_root=tmp_path / "workspace")
    events = _recorded(agent)
    task = agent.run("Run the demo tool.")
    assert task.state is TaskState.COMPLETED
    assert _types(events) == BASELINE_EVENTS


def test_no_scope_is_noop() -> None:
    """C10: Executor/Agent with no scope or an unset token behave identically."""
    sequences = []
    for scope in (None, CancellationToken()):
        tool = RecordingTool("alpha")
        agent = make_agent([tool], [("alpha", {}), ("alpha", {})])
        events = _recorded(agent)
        with cancellation_scope(scope):
            task = agent.run("two steps")
        assert task.state is TaskState.COMPLETED and tool.count == 2
        sequences.append([(e.type.value, e.data) for e in events if e.type.value != "TASK_CREATED"])
    assert [t for t, _ in sequences[0]] == [t for t, _ in sequences[1]]
    assert [t for t, _ in sequences[0]] == [
        "PLAN_CREATED",
        "TOOL_REQUESTED",
        "TOOL_STARTED",
        "TOOL_COMPLETED",
        "TOOL_REQUESTED",
        "TOOL_STARTED",
        "TOOL_COMPLETED",
        "TASK_COMPLETED",
    ]


# ---------------------------------------------------------------------------
# Check points
# ---------------------------------------------------------------------------


def test_token_set_before_run_cancels_in_planning_without_planner_call() -> None:
    tool = RecordingTool("alpha")
    planner = FixedPlanner([("alpha", {})])
    agent = make_agent([tool], planner)
    events = _recorded(agent)
    token = CancellationToken()
    token.set("mission_cancelled")
    with cancellation_scope(token):
        task = agent.run("x")
    assert task.state is TaskState.CANCELLED
    assert planner.calls == 0 and tool.count == 0
    assert _types(events) == ["TASK_CREATED", "TASK_CANCELLED"]
    assert events[-1].data["reason"] == "cancel_requested"
    assert events[-1].data["cancel_reason"] == "mission_cancelled"


def test_cancel_after_planning_before_execution() -> None:
    """Agent check: PLANNING→CANCELLED; no step was requested; steps CANCELLED."""
    token = CancellationToken()
    tool = RecordingTool("alpha")
    agent = make_agent(
        [tool], FixedPlanner([("alpha", {}), ("alpha", {})], on_plan=lambda: token.set("stop"))
    )
    events = _recorded(agent)
    with cancellation_scope(token):
        task = agent.run("x")
    assert task.state is TaskState.CANCELLED
    assert [step.status for step in task.steps] == [StepStatus.CANCELLED] * 2
    assert tool.count == 0
    assert _types(events) == ["TASK_CREATED", "PLAN_CREATED", "TASK_CANCELLED"]


def test_cancel_before_next_step_stops_remaining_steps() -> None:
    token = CancellationToken()
    first = RecordingTool("first", on_run=lambda: token.set("mission_cancelled"))
    second = RecordingTool("second")
    agent = make_agent([first, second], [("first", {}), ("second", {}), ("second", {})])
    events = _recorded(agent)
    with cancellation_scope(token):
        task = agent.run("x")
    assert task.state is TaskState.CANCELLED
    assert [s.status for s in task.steps] == [
        StepStatus.COMPLETED,
        StepStatus.CANCELLED,
        StepStatus.CANCELLED,
    ]
    assert first.count == 1 and second.count == 0
    later = {s.id for s in task.steps[1:]}
    assert not [e for e in events if e.step_id in later]  # never requested
    assert _types(events)[-1] == "TASK_CANCELLED"
    assert events[-1].data["reason"] == "cancel_requested"
    assert task.error == "task cancelled: mission_cancelled"


def test_cancel_after_approval_before_tool() -> None:
    """C8 / §4.8: approved, then the token is seen before the tool → never runs."""
    token = CancellationToken()

    def approve_then_cancel(request: ApprovalRequest) -> bool:
        token.set("mission_cancelled")
        return True

    tool = RecordingTool("medium_tool", PermissionLevel.MEDIUM)
    agent = make_agent([tool], [("medium_tool", {})], approval=approve_then_cancel)
    events = _recorded(agent)
    with cancellation_scope(token):
        task = agent.run("x")
    assert tool.count == 0
    assert task.state is TaskState.CANCELLED
    assert task.steps[0].status is StepStatus.CANCELLED
    assert _types(events) == [
        "TASK_CREATED",
        "PLAN_CREATED",
        "TOOL_REQUESTED",
        "APPROVAL_REQUIRED",
        "TOOL_DENIED",
        "TASK_CANCELLED",
    ]
    assert events[4].data["reason"] == "cancel_requested"
    assert events[5].data["reason"] == "cancel_requested"
    assert events[5].data["error_code"] == "task_cancelled"


def test_denial_caused_by_cancel_is_cancel_requested() -> None:
    """D18: token set before the broker releases the wait → cancel_requested."""
    token = CancellationToken()

    def cancel_then_deny(request: ApprovalRequest) -> bool:
        token.set("mission_cancelled")
        return False

    tool = RecordingTool("medium_tool", PermissionLevel.MEDIUM)
    agent = make_agent(
        [tool], [("medium_tool", {}), ("medium_tool", {})], approval=cancel_then_deny
    )
    events = _recorded(agent)
    with cancellation_scope(token):
        task = agent.run("x")
    assert tool.count == 0 and task.state is TaskState.CANCELLED
    assert [s.status for s in task.steps] == [StepStatus.CANCELLED] * 2
    denied = [e for e in events if e.type.value == "TOOL_DENIED"]
    assert len(denied) == 1 and denied[0].data["reason"] == "cancel_requested"
    assert events[-1].data["reason"] == "cancel_requested"


def test_voice_redaction_kept_on_token_cancel() -> None:
    token = CancellationToken()
    tool = RecordingTool("alpha", on_run=lambda: token.set("secret reason"))
    agent = make_agent([tool], [("alpha", {}), ("alpha", {})])
    events = _recorded(agent)
    with cancellation_scope(token):
        agent.run("x", input_channel="voice")
    cancelled = events[-1]
    assert cancelled.type.value == "TASK_CANCELLED"
    assert "error" not in cancelled.data and cancelled.data["error_code"] == "task_cancelled"


# ---------------------------------------------------------------------------
# AF4 / AF8: denial paths without a cancel request are unchanged
# ---------------------------------------------------------------------------


def test_child_no_channel_transitions() -> None:
    """AF4 (executor level): approval=None inside a child scope → approval_denied."""
    tool = RecordingTool("medium_tool", PermissionLevel.MEDIUM)
    agent = make_agent([tool], [("medium_tool", {})], approval=None)
    events = _recorded(agent)
    with cancellation_scope(CancellationToken(parent=CancellationToken())):
        task = agent.run("x")
    assert tool.count == 0
    assert task.state is TaskState.CANCELLED
    assert task.steps[0].status is StepStatus.CANCELLED
    assert _types(events) == [
        "TASK_CREATED",
        "PLAN_CREATED",
        "TOOL_REQUESTED",
        "APPROVAL_REQUIRED",
        "TOOL_DENIED",
        "TASK_CANCELLED",
    ]
    assert events[4].data["reason"] == "approval_denied"
    assert events[5].data == {
        "error": "approval denied for tool 'medium_tool'",
        "tool_name": "medium_tool",
    }


@pytest.mark.parametrize("how", ["decide_false", "broker_cancel_task", "manager_cancel"])
def test_plain_task_denial_events_unchanged(tmp_path: Path, how: str) -> None:
    """AF8: plain tasks (no token) keep the Phase 0 denial sequence and payloads."""
    store = TaskStore(tmp_path / "tasks.sqlite3")
    broker = ApprovalBroker(timeout_s=10)
    tool = RecordingTool("medium_tool", PermissionLevel.MEDIUM)

    def factory() -> Agent:
        return make_agent(
            [tool], [("medium_tool", {})], approval=broker.request, checkpoint=store.save
        )

    manager = TaskManager(factory, store, max_workers=1, approval_broker=broker)
    try:
        task_id = manager.submit("needs approval")
        wait_until(lambda: bool(broker.list_pending()))
        if how == "decide_false":
            step_id = broker.list_pending()[0].request.step_id
            assert broker.decide(task_id, step_id, False) is True
        elif how == "broker_cancel_task":
            assert broker.cancel_task(task_id) == 1
        else:
            assert manager.cancel(task_id) is True
        final = wait_terminal(store, task_id)
    finally:
        manager.shutdown()
    assert final.state is TaskState.CANCELLED and tool.count == 0
    assert final.error == "approval denied for tool 'medium_tool'"
    stored = store.events(task_id, limit=1000)
    assert [e["type"] for e in stored] == [
        "TASK_CREATED",
        "PLAN_CREATED",
        "TOOL_REQUESTED",
        "APPROVAL_REQUIRED",
        "TOOL_DENIED",
        "TASK_CANCELLED",
    ]
    assert stored[4]["data"]["reason"] == "approval_denied"
    assert stored[5]["data"] == {
        "error": "approval denied for tool 'medium_tool'",
        "tool_name": "medium_tool",
    }
    assert event_types(store, task_id).count("TOOL_STARTED") == 0


# ---------------------------------------------------------------------------
# CX6: single-thread guarantee behind §3.4.1 item 5 (static guard)
# ---------------------------------------------------------------------------

_THREAD_HOP = re.compile(
    r"threading\.Thread\b|\bThread\(|ThreadPoolExecutor|copy_context|to_thread|run_in_executor"
)


def test_agent_core_has_no_hidden_thread_hops() -> None:
    offenders = []
    for path in sorted(AGENT_CORE.rglob("*.py")):
        relative = path.relative_to(AGENT_CORE).as_posix()
        if relative.startswith("task_manager/") or relative == "cancellation.py":
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if _THREAD_HOP.search(line):
                offenders.append(f"{relative}:{number}: {line.strip()}")
    assert offenders == []


def test_tools_do_not_read_the_cancellation_contextvar() -> None:
    """§3.4.1 item 7: only the executor and agent consult the token."""
    readers = sorted(
        path.relative_to(AGENT_CORE).as_posix()
        for path in AGENT_CORE.rglob("*.py")
        if "cancellation" in path.read_text(encoding="utf-8") and path.name != "cancellation.py"
    )
    assert readers == ["agent.py", "executor.py", "task_manager/manager.py"]
