"""Shared helpers for the Phase 2 / M2a control-plane tests.

Everything runs through the real ``Agent`` → ``Executor`` → ``ToolRuntime``
path. Only the planner (a fixed plan) and the tools (counters, optional
``threading.Event`` gates) are fakes. Waits are bounded; there are no
sleeps used as synchronisation (polling with a deadline only).

``run_crash_child`` is the entry point of the real ``multiprocessing``
**spawn** child used by RA1/RA2 (spawn also works on Windows).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from agent_core import Agent, EventBus, PermissionManager, ToolRegistry
from agent_core.approval import ApprovalBroker
from agent_core.cancellation import CancellationToken, current_cancellation
from agent_core.permissions import ApprovalCallback, PermissionLevel
from agent_core.planner import Plan, PlanStep
from agent_core.task_manager import TaskManager, TaskStore
from agent_core.tasks import Task
from agent_core.tools import ToolResult, ToolSpec

WAIT_S = 10.0

BASELINE_EVENTS = [
    "TASK_CREATED",
    "PLAN_CREATED",
    "TOOL_REQUESTED",
    "TOOL_STARTED",
    "TOOL_COMPLETED",
    "TASK_COMPLETED",
]


def wait_until(predicate: Callable[[], bool], timeout_s: float = WAIT_S) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError("condition not reached within the deadline")


class FixedPlanner:
    """Returns a fixed plan; can block or run a hook while planning."""

    def __init__(
        self,
        steps: Sequence[tuple[str, dict[str, Any]]],
        *,
        gate: threading.Event | None = None,
        on_plan: Callable[[], object] | None = None,
    ) -> None:
        self._steps = list(steps)
        self._gate = gate
        self._on_plan = on_plan
        self.calls = 0

    def plan(
        self, request: str, available_tools: Sequence[ToolSpec], *, context: str | None = None
    ) -> Plan:
        self.calls += 1
        if self._gate is not None:
            assert self._gate.wait(WAIT_S), "planner gate never opened"
        if self._on_plan is not None:
            self._on_plan()
        return Plan(
            steps=[
                PlanStep(tool_name=name, description=f"run {name}", input=dict(data))
                for name, data in self._steps
            ]
        )


class RecordingTool:
    """A tool that records each call, its thread and the visible token.

    ``block`` (optional) holds the body until the event is set; ``entered``
    is set as soon as the body starts. ``marker`` (optional) gets one line
    appended per body execution, flushed before any blocking.
    """

    def __init__(
        self,
        name: str,
        level: PermissionLevel = PermissionLevel.LOW,
        *,
        block: threading.Event | None = None,
        marker: Path | None = None,
        on_run: Callable[[], object] | None = None,
    ) -> None:
        self.spec = ToolSpec(
            name=name,
            description=f"test tool {name}",
            input_schema={"type": "object"},
            output_schema={"type": "object"},
            permission_level=level,
        )
        self._block = block
        self._marker = marker
        self._on_run = on_run
        self._lock = threading.Lock()
        self.entered = threading.Event()
        self.calls: list[dict[str, Any]] = []
        self.thread_ids: list[int] = []
        self.tokens_seen: list[CancellationToken | None] = []

    @property
    def count(self) -> int:
        with self._lock:
            return len(self.calls)

    def run(self, input: dict[str, Any]) -> ToolResult:
        with self._lock:
            self.calls.append(dict(input))
            self.thread_ids.append(threading.get_ident())
            self.tokens_seen.append(current_cancellation())
        if self._marker is not None:
            with self._marker.open("a", encoding="utf-8") as handle:
                handle.write(f"{self.spec.name}\n")
                handle.flush()
        if self._on_run is not None:
            self._on_run()
        self.entered.set()
        if self._block is not None:
            assert self._block.wait(WAIT_S * 3), "tool gate never opened"
        return ToolResult(ok=True, output={"tool": self.spec.name})


def make_agent(
    tools: Sequence[RecordingTool],
    plan: Sequence[tuple[str, dict[str, Any]]] | FixedPlanner,
    *,
    approval: ApprovalCallback | None = None,
    checkpoint: Callable[[Task], None] | None = None,
) -> Agent:
    registry = ToolRegistry()
    for tool in tools:
        registry.register(tool)
    planner = plan if isinstance(plan, FixedPlanner) else FixedPlanner(plan)
    return Agent(
        planner=planner,
        registry=registry,
        permissions=PermissionManager(approval=approval),
        events=EventBus(),
        checkpoint=checkpoint,
    )


def event_types(store: TaskStore, task_id: str) -> list[str]:
    return [str(event["type"]) for event in store.events(task_id, limit=1000)]


def events_for_step(store: TaskStore, task_id: str, step_id: str) -> list[dict[str, Any]]:
    return [event for event in store.events(task_id, limit=1000) if event["step_id"] == step_id]


def wait_terminal(store: TaskStore, task_id: str, timeout_s: float = WAIT_S) -> Task:
    def _done() -> bool:
        task = store.get(task_id)
        return task is not None and task.is_terminal()

    wait_until(_done, timeout_s)
    task = store.get(task_id)
    assert task is not None
    return task


def marker_lines(marker: Path) -> list[str]:
    if not marker.exists():
        return []
    return [line for line in marker.read_text(encoding="utf-8").splitlines() if line]


# ---------------------------------------------------------------------------
# Real-crash child process (RA1 / RA2)
# ---------------------------------------------------------------------------

CRASH_TOOL = "crash_marker_tool"


def crash_agent_factory(
    store: TaskStore,
    marker: Path,
    level: PermissionLevel,
    approval: ApprovalCallback | None,
    *,
    block: threading.Event | None = None,
) -> Callable[[], Agent]:
    def factory() -> Agent:
        tool = RecordingTool(CRASH_TOOL, level, block=block, marker=marker)
        return make_agent(
            [tool], [(CRASH_TOOL, {"note": "crash"})], approval=approval, checkpoint=store.save
        )

    return factory


def run_crash_child(db_path: str, marker_path: str, mode: str, level_value: int) -> None:
    """Spawn-child body: run one plain task, then block until killed.

    ``mode="approval"``: the HIGH tool waits for an approval that never comes.
    ``mode="started"``: approval (if any) is auto-granted; the tool body
    appends its marker and then blocks forever.
    """
    store = TaskStore(Path(db_path))
    marker = Path(marker_path)
    level = PermissionLevel(level_value)
    forever = threading.Event()
    if mode == "approval":
        broker = ApprovalBroker(timeout_s=3600)
        approval: ApprovalCallback = broker.request
        factory = crash_agent_factory(store, marker, level, approval)
        manager = TaskManager(factory, store, max_workers=1, approval_broker=broker)
    else:
        factory = crash_agent_factory(store, marker, level, lambda request: True, block=forever)
        manager = TaskManager(factory, store, max_workers=1)
    manager.submit("crash test request")
    forever.wait(3600)
