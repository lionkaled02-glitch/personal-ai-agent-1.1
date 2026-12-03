"""M2a: TaskManager pools, token registry, submit_subtask, lineage-aware cancel.

PHASE2_ARCHITECTURE.md §3.4 / §3.4.1. Tests: C1, C2, C5, C10
(``test_plain_task_cancel_unchanged``), L7 (manager level), CX3, CX4, CX5,
AF4 (manager level), plus D13 refusals and mission-pool scoping.
"""

from __future__ import annotations

import contextvars
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from agent_core import Agent
from agent_core.cancellation import CancellationToken, cancellation_scope, current_cancellation
from agent_core.events import utc_now
from agent_core.permissions import PermissionLevel
from agent_core.task_manager import (
    DuplicateSubtaskError,
    LineageError,
    MissionControlError,
    TaskLineage,
    TaskManager,
    TaskStore,
)
from agent_core.tasks import StepStatus, Task, TaskState, TaskStep
from m2a_support import (
    BASELINE_EVENTS,
    FixedPlanner,
    RecordingTool,
    event_types,
    events_for_step,
    make_agent,
    wait_terminal,
    wait_until,
)


@pytest.fixture
def store(tmp_path: Path) -> TaskStore:
    return TaskStore(tmp_path / "tasks.sqlite3")


@pytest.fixture
def manager(store: TaskStore) -> Iterator[TaskManager]:
    mgr = TaskManager(lambda: None, store, max_workers=1)
    yield mgr
    mgr.shutdown(wait=False)


def _factory(
    store: TaskStore, tools: list[RecordingTool], plan: Any, **kwargs: Any
) -> Callable[[], Agent]:
    return lambda: make_agent(tools, plan, checkpoint=store.save, **kwargs)


def _submit(
    manager: TaskManager, mission_id: str, subtask_id: str, factory: Callable[[], Agent]
) -> str:
    return manager.submit_subtask(
        mission_id,
        subtask_id=subtask_id,
        capability="research",
        objective=f"objective {subtask_id}",
        agent_factory=factory,
    )


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def test_subtask_registered_before_execution(store: TaskStore, manager: TaskManager) -> None:
    """C1."""
    gate = threading.Event()
    tool = RecordingTool("alpha")
    mission_id = manager.register_mission("mission objective")
    child_id = _submit(
        manager, mission_id, "s1", _factory(store, [tool], FixedPlanner([("alpha", {})], gate=gate))
    )
    try:
        assert manager.active(child_id) is True
        assert store.get(child_id) is not None
        lineage = store.lineage(child_id)
        assert lineage is not None and lineage.kind == "subtask"
        assert lineage.mission_id == mission_id and lineage.subtask_id == "s1"
        child_token = manager.cancellation_token(child_id)
        assert child_token is not None
        assert child_token.parent is manager.cancellation_token(mission_id)
        assert tool.count == 0
    finally:
        gate.set()
    assert wait_terminal(store, child_id).state is TaskState.COMPLETED
    assert tool.count == 1
    # A completed child never makes the mission terminal by itself (M2b's
    # orchestrator owns mission completion).
    mission = store.get(mission_id)
    assert mission is not None and mission.state is TaskState.CREATED


def test_submit_subtask_refusals(store: TaskStore, manager: TaskManager) -> None:
    factory = _factory(store, [RecordingTool("alpha")], [("alpha", {})])
    with pytest.raises(MissionControlError):
        _submit(manager, "no-such-mission", "s1", factory)
    plain = Task.create("plain", now=utc_now())
    store.save(plain)
    with pytest.raises(MissionControlError):
        _submit(manager, plain.id, "s1", factory)
    mission_id = manager.register_mission("m")
    with pytest.raises(LineageError):
        manager.submit_subtask(
            mission_id,
            subtask_id="BAD ID",
            capability="research",
            objective="x",
            agent_factory=factory,
        )
    assert store.children(mission_id) == []
    assert manager.cancel(mission_id) is True
    with pytest.raises(MissionControlError):
        _submit(manager, mission_id, "s1", factory)
    assert store.children(mission_id) == []


def test_duplicate_attempt_rejected_without_duplicate_future(
    store: TaskStore, manager: TaskManager
) -> None:
    """L7 (manager level)."""
    gate = threading.Event()
    factory = _factory(store, [RecordingTool("alpha")], FixedPlanner([("alpha", {})], gate=gate))
    mission_id = manager.register_mission("m")
    first = _submit(manager, mission_id, "s1", factory)
    futures_before = len(manager._futures)
    with pytest.raises(DuplicateSubtaskError):
        _submit(manager, mission_id, "s1", factory)
    assert len(manager._futures) == futures_before
    assert [c.task_id for c in store.children(mission_id)] == [first]
    gate.set()
    wait_terminal(store, first)


# ---------------------------------------------------------------------------
# Lineage-aware cancellation
# ---------------------------------------------------------------------------


def test_mission_cancel_stops_running_child_at_step_boundary(
    store: TaskStore, manager: TaskManager
) -> None:
    """C2 (+ the C7 property that the mission stays non-terminal mid-tool)."""
    release = threading.Event()
    first = RecordingTool("first", block=release)
    later = RecordingTool("later")
    mission_id = manager.register_mission("m")
    child_id = _submit(
        manager,
        mission_id,
        "s1",
        _factory(store, [first, later], [("first", {}), ("later", {}), ("later", {})]),
    )
    assert first.entered.wait(10)
    assert manager.cancel(mission_id) is True
    child_token = manager.cancellation_token(child_id)
    assert child_token is not None and child_token.is_set()
    mission = store.get(mission_id)
    assert mission is not None and not mission.is_terminal()  # tool still in flight
    release.set()
    child = wait_terminal(store, child_id)
    final_mission = wait_terminal(store, mission_id)
    assert child.state is TaskState.CANCELLED
    assert final_mission.state is TaskState.CANCELLED
    assert [s.status for s in child.steps] == [
        StepStatus.COMPLETED,
        StepStatus.CANCELLED,
        StepStatus.CANCELLED,
    ]
    assert first.count == 1 and later.count == 0
    for step in child.steps[1:]:
        assert not [
            e for e in events_for_step(store, child_id, step.id) if e["type"] == "TOOL_STARTED"
        ]
    assert "TASK_CANCELLED" in event_types(store, child_id)
    assert "TASK_CANCELLED" in event_types(store, mission_id)
    assert manager.cancellation_token(mission_id) is None  # registry cleaned
    assert manager.cancel(mission_id) is False  # terminal now


def test_mission_cancel_cancels_queued_child(store: TaskStore, manager: TaskManager) -> None:
    """C5: subtask pool (size 1) saturated; the queued child never starts."""
    release = threading.Event()
    blocker = RecordingTool("blocker", block=release)
    queued_tool = RecordingTool("queued")
    mission_id = manager.register_mission("m")
    running_id = _submit(manager, mission_id, "s1", _factory(store, [blocker], [("blocker", {})]))
    assert blocker.entered.wait(10)
    queued_id = _submit(manager, mission_id, "s2", _factory(store, [queued_tool], [("queued", {})]))
    queued_future = manager._futures[queued_id]
    assert manager.cancel(mission_id) is True
    assert queued_future.cancelled()
    queued = store.get(queued_id)
    assert queued is not None and queued.state is TaskState.CANCELLED
    assert queued.error == "task cancelled before execution"
    release.set()
    wait_terminal(store, running_id)
    assert wait_terminal(store, mission_id).state is TaskState.CANCELLED
    assert event_types(store, queued_id) == []  # never emitted TASK_CREATED
    assert queued_tool.count == 0


def test_child_no_channel_transitions_via_manager(store: TaskStore, manager: TaskManager) -> None:
    """AF4 (manager level): no approval channel → child CANCELLED, counter 0."""
    tool = RecordingTool("medium_tool", PermissionLevel.MEDIUM)
    mission_id = manager.register_mission("m")
    child_id = _submit(
        manager, mission_id, "s1", _factory(store, [tool], [("medium_tool", {})], approval=None)
    )
    child = wait_terminal(store, child_id)
    assert child.state is TaskState.CANCELLED and tool.count == 0
    assert child.steps[0].status is StepStatus.CANCELLED
    stored = store.events(child_id, limit=1000)
    assert [e["type"] for e in stored] == [
        "TASK_CREATED",
        "PLAN_CREATED",
        "TOOL_REQUESTED",
        "APPROVAL_REQUIRED",
        "TOOL_DENIED",
        "TASK_CANCELLED",
    ]
    assert stored[4]["data"]["reason"] == "approval_denied"


def test_direct_subtask_cancel_and_resume_refused(store: TaskStore, manager: TaskManager) -> None:
    """D13 (manager level; the API 409 is M3)."""
    gate = threading.Event()
    mission_id = manager.register_mission("m")
    child_id = _submit(
        manager,
        mission_id,
        "s1",
        _factory(store, [RecordingTool("alpha")], FixedPlanner([("alpha", {})], gate=gate)),
    )
    assert manager.cancel(child_id) is False
    assert manager.resume(child_id) is False
    token = manager.cancellation_token(child_id)
    assert token is not None and not token.is_set()
    gate.set()
    assert wait_terminal(store, child_id).state is TaskState.COMPLETED
    # Still refused once it is no longer active in this process.
    assert manager.cancel(child_id) is False


def test_cancel_persisted_mission_cascades_without_workers(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks.sqlite3")
    first = TaskManager(lambda: None, store, max_workers=1)
    mission_id = first.register_mission("m")
    first.shutdown()
    now = utc_now()
    children = []
    for index, state in enumerate((TaskState.CREATED, TaskState.COMPLETED)):
        child = Task.create(f"child {index}", now=now)
        store.create_subtask(
            child,
            TaskLineage.for_subtask(
                task_id=child.id,
                mission_id=mission_id,
                subtask_id=f"s{index}",
                capability="research",
                created_at=now.isoformat(),
            ),
        )
        if state is TaskState.COMPLETED:
            child.state = TaskState.COMPLETED
            store.save(child)
        children.append(child.id)
    paused = Task(
        id="paused-child",
        request="paused",
        state=TaskState.PAUSED,
        created_at=now,
        updated_at=now,
        steps=[TaskStep(id="x", tool_name="alpha", description="d")],
    )
    store.create_subtask(
        Task.create("paused", now=now).model_copy(update={"id": "paused-child"}),
        TaskLineage.for_subtask(
            task_id="paused-child",
            mission_id=mission_id,
            subtask_id="s9",
            capability="research",
            created_at=now.isoformat(),
        ),
    )
    store.save(paused)
    fresh = TaskManager(lambda: None, store, max_workers=1)
    try:
        assert fresh.cancel(mission_id) is True
        assert fresh.active(mission_id) is False
    finally:
        fresh.shutdown()
    states = {}
    for cid in [*children, "paused-child"]:
        stored = store.get(cid)
        assert stored is not None
        states[cid] = stored.state
    assert states == {
        children[0]: TaskState.CANCELLED,
        children[1]: TaskState.COMPLETED,
        "paused-child": TaskState.CANCELLED,
    }
    mission = store.get(mission_id)
    assert mission is not None and mission.state is TaskState.CANCELLED


def test_plain_task_cancel_unchanged(store: TaskStore) -> None:
    """C10: a running plain task without an approval wait → cancel() is False."""
    release = threading.Event()
    tool = RecordingTool("alpha", block=release)
    manager = TaskManager(_factory(store, [tool], [("alpha", {})]), store, max_workers=1)
    try:
        task_id = manager.submit("plain")
        assert tool.entered.wait(10)
        assert manager.cancel(task_id) is False
        release.set()
        assert wait_terminal(store, task_id).state is TaskState.COMPLETED
        assert manager.cancellation_token(task_id) is None
    finally:
        release.set()
        manager.shutdown()


# ---------------------------------------------------------------------------
# CX3-CX5: token propagation across threads
# ---------------------------------------------------------------------------


def test_scope_reset_on_reused_worker_thread(store: TaskStore, manager: TaskManager) -> None:
    """CX3: child A (cancelled) and child B share the single subtask thread."""
    release = threading.Event()
    tool_a = RecordingTool("a_tool", block=release)
    later_a = RecordingTool("a_later")
    mission_a = manager.register_mission("a")
    child_a = _submit(
        manager,
        mission_a,
        "a",
        _factory(store, [tool_a, later_a], [("a_tool", {}), ("a_later", {})]),
    )
    assert tool_a.entered.wait(10)
    assert manager.cancel(mission_a) is True
    release.set()
    assert wait_terminal(store, child_a).state is TaskState.CANCELLED
    assert later_a.count == 0

    tool_b = RecordingTool("b_tool")
    mission_b = manager.register_mission("b")
    gate = threading.Event()
    child_b = _submit(
        manager,
        mission_b,
        "b",
        _factory(store, [tool_b], FixedPlanner([("b_tool", {})], gate=gate)),
    )
    token_b = manager.cancellation_token(child_b)
    gate.set()
    assert wait_terminal(store, child_b).state is TaskState.COMPLETED
    assert tool_b.thread_ids == tool_a.thread_ids  # same reused worker thread
    assert tool_b.tokens_seen[0] is token_b
    assert token_b is not None and not token_b.is_set()


def test_plain_task_worker_has_clean_scope(store: TaskStore) -> None:
    """CX4: submitted from a thread holding an active (set) scope."""
    tool = RecordingTool("alpha")
    manager = TaskManager(_factory(store, [tool], [("alpha", {})]), store, max_workers=1)
    unrelated = CancellationToken()
    unrelated.set("unrelated")
    try:
        with cancellation_scope(unrelated):
            task_id = manager.submit("plain")
        final = wait_terminal(store, task_id)
    finally:
        manager.shutdown()
    assert final.state is TaskState.COMPLETED
    assert tool.tokens_seen == [None]
    assert event_types(store, task_id) == BASELINE_EVENTS


class ContextCopyingExecutor(Executor):
    """Runs each job inside the *submitter's* ``copy_context()``.

    Emulates Python 3.14 free-threaded context inheritance (§3.4.1, K16).
    """

    def __init__(self) -> None:
        self._inner = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ctx-copy")

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
        context = contextvars.copy_context()
        return self._inner.submit(context.run, fn, *args, **kwargs)

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        self._inner.shutdown(wait=wait, cancel_futures=cancel_futures)


@pytest.mark.parametrize("pool_kind", ["standard", "context_copying"])
def test_propagation_independent_of_context_inheritance(store: TaskStore, pool_kind: str) -> None:
    """CX5 (with the CX1 cancel outcome, manager level)."""
    pool: Executor = (
        ThreadPoolExecutor(max_workers=1) if pool_kind == "standard" else ContextCopyingExecutor()
    )
    manager = TaskManager(lambda: None, store, max_workers=1, subtask_executor=pool)
    release = threading.Event()
    first = RecordingTool("first", block=release)
    second = RecordingTool("second")
    unrelated = CancellationToken()
    unrelated.set("unrelated submitter scope")
    try:
        mission_id = manager.register_mission("m")
        with cancellation_scope(unrelated):
            child_id = _submit(
                manager,
                mission_id,
                "s1",
                _factory(store, [first, second], [("first", {}), ("second", {})]),
            )
        child_token = manager.cancellation_token(child_id)
        assert first.entered.wait(10)
        assert first.tokens_seen == [child_token]
        assert first.tokens_seen[0] is child_token and child_token is not None
        assert first.thread_ids[0] != threading.get_ident()
        assert current_cancellation() is None
        assert manager.cancel(mission_id) is True
        assert child_token.is_set()  # visible while tool 1 is still blocked
        release.set()
        child = wait_terminal(store, child_id)
        mission = wait_terminal(store, mission_id)
    finally:
        release.set()
        manager.shutdown()
        pool.shutdown(wait=True)
    assert child.state is TaskState.CANCELLED and mission.state is TaskState.CANCELLED
    assert child.steps[1].status is StepStatus.CANCELLED and second.count == 0
    assert events_for_step(store, child_id, child.steps[1].id) == []  # no REQUESTED/STARTED
    cancelled = [e for e in store.events(child_id, limit=1000) if e["type"] == "TASK_CANCELLED"]
    assert len(cancelled) == 1 and cancelled[0]["data"]["reason"] == "cancel_requested"


def test_mission_job_runs_on_mission_pool_inside_mission_scope(
    store: TaskStore, manager: TaskManager
) -> None:
    seen: dict[str, Any] = {}
    done = threading.Event()

    def job(token: CancellationToken) -> None:
        seen["token"] = token
        seen["current"] = current_cancellation()
        seen["thread"] = threading.current_thread().name
        done.set()

    mission_id = manager.register_mission("m")
    manager._submit_mission_job(mission_id, job)
    assert done.wait(10)
    wait_until(lambda: not manager.active(mission_id))
    assert seen["current"] is seen["token"] is manager.cancellation_token(mission_id)
    assert str(seen["thread"]).startswith("agent-mission")
