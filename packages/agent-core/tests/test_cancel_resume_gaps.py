"""Phase 0 regression tests: task cancellation and resume gap fixes.

Covers the review findings fixed in Phase 0:
- a persisted non-terminal task with no active in-process future (paused
  after a restart, or a placeholder that never started) must be cancellable;
- resume must fail fast when a step was interrupted mid-run instead of
  submitting a future that dies silently;
- an unexpected resume failure must be persisted on the durable task
  instead of vanishing inside a fire-and-forget future.
"""

from __future__ import annotations

from pathlib import Path
from time import monotonic, sleep
from typing import Any

from agent_core.approval import ApprovalBroker
from agent_core.events import utc_now
from agent_core.permissions import ApprovalRequest, PermissionLevel
from agent_core.task_manager import TaskManager, TaskStore
from agent_core.tasks import StepStatus, Task, TaskState, TaskStep


def _persisted(state: TaskState, step_status: StepStatus = StepStatus.PENDING) -> Task:
    now = utc_now()
    return Task(
        id="stored-task",
        request="resume me",
        state=state,
        created_at=now,
        updated_at=now,
        steps=[TaskStep(id="step-1", tool_name="demo", description="demo", status=step_status)],
    )


class _EventBusStub:
    def __init__(self) -> None:
        self.subscribed: list[Any] = []
        self.emitted: list[Any] = []

    def subscribe(self, callback: Any) -> None:
        self.subscribed.append(callback)

    def emit(
        self,
        event_type: Any,
        *,
        task_id: str | None = None,
        step_id: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        self.emitted.append((event_type, task_id, data))


# ---------------------------------------------------------------------------
# Cancellation: persisted tasks with no active future
# ---------------------------------------------------------------------------


def test_cancel_paused_task_after_restart(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks.sqlite3")
    store.save(_persisted(TaskState.PAUSED))
    # A fresh manager has no in-process future for this task (restart case).
    manager = TaskManager(lambda: None, store, max_workers=1)
    assert manager.cancel("stored-task") is True
    cancelled = manager.get("stored-task")
    manager.shutdown()
    assert cancelled is not None
    assert cancelled.state is TaskState.CANCELLED
    assert cancelled.error == "task cancelled"


def test_cancel_stuck_created_placeholder(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks.sqlite3")
    store.save(_persisted(TaskState.CREATED))
    manager = TaskManager(lambda: None, store, max_workers=1)
    assert manager.cancel("stored-task") is True
    cancelled = manager.get("stored-task")
    manager.shutdown()
    assert cancelled is not None
    assert cancelled.state is TaskState.CANCELLED


def test_cancel_terminal_task_returns_false(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks.sqlite3")
    store.save(_persisted(TaskState.COMPLETED))
    manager = TaskManager(lambda: None, store, max_workers=1)
    assert manager.cancel("stored-task") is False
    manager.shutdown()


def test_cancel_unknown_task_returns_false(tmp_path: Path) -> None:
    manager = TaskManager(lambda: None, TaskStore(tmp_path / "tasks.sqlite3"), max_workers=1)
    assert manager.cancel("missing") is False
    manager.shutdown()


# ---------------------------------------------------------------------------
# Resume: fail fast on interrupted steps; never fail silently
# ---------------------------------------------------------------------------


def test_resume_rejects_interrupted_running_step(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks.sqlite3")
    store.save(_persisted(TaskState.PAUSED, StepStatus.RUNNING))
    manager = TaskManager(lambda: None, store, max_workers=1)
    # Must not submit: the executor would refuse this task inside a
    # fire-and-forget future and the API would report a false success.
    assert manager.resume("stored-task") is False
    unchanged = manager.get("stored-task")
    manager.shutdown()
    assert unchanged is not None
    assert unchanged.state is TaskState.PAUSED
    assert unchanged.steps[0].status is StepStatus.RUNNING


class _BrokenResumeAgent:
    """Agent stand-in whose resume() fails after reaching RUNNING."""

    def __init__(self) -> None:
        self.events = _EventBusStub()

    def resume(self, task: Task) -> Task:
        task.transition(TaskState.RUNNING, now=task.updated_at)
        raise RuntimeError("simulated resume failure")


class _BrokenBeforeRunAgent:
    """Agent stand-in whose resume() fails while still PAUSED."""

    def __init__(self) -> None:
        self.events = _EventBusStub()

    def resume(self, task: Task) -> Task:
        raise RuntimeError("planner unavailable")


def _wait_for_error(store: TaskStore, task_id: str, timeout_s: float = 5.0) -> Task:
    deadline = monotonic() + timeout_s
    while monotonic() < deadline:
        task = store.get(task_id)
        if task is not None and task.error:
            return task
        sleep(0.01)
    raise AssertionError("resume failure was never persisted")


def test_resume_failure_after_running_is_persisted(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks.sqlite3")
    store.save(_persisted(TaskState.PAUSED))
    agent = _BrokenResumeAgent()
    manager = TaskManager(lambda: agent, store, max_workers=1)
    assert manager.resume("stored-task") is True
    failed = _wait_for_error(store, "stored-task")
    # The durable save happens before the event emit; wait for both.
    deadline = monotonic() + 5
    while monotonic() < deadline and not agent.events.emitted:
        sleep(0.01)
    manager.shutdown()
    assert failed.state is TaskState.FAILED
    assert failed.error is not None
    assert "simulated resume failure" in failed.error
    # The failure is also announced on the event bus for live listeners.
    assert any(event_type.value == "TASK_FAILED" for event_type, _, _ in agent.events.emitted)


def test_resume_failure_while_paused_keeps_state_and_records_error(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks.sqlite3")
    store.save(_persisted(TaskState.PAUSED))
    agent = _BrokenBeforeRunAgent()
    manager = TaskManager(lambda: agent, store, max_workers=1)
    assert manager.resume("stored-task") is True
    failed = _wait_for_error(store, "stored-task")
    manager.shutdown()
    # PAUSED -> FAILED is not a legal transition; the task stays resumable
    # but the error is durable and visible instead of silently swallowed.
    assert failed.state is TaskState.PAUSED
    assert failed.error is not None
    assert "planner unavailable" in failed.error


# ---------------------------------------------------------------------------
# Cooperative cancel of a running task blocked on an approval
# ---------------------------------------------------------------------------


class _BlockingApprovalAgent:
    """Agent that blocks inside a pending human approval while running."""

    def __init__(self, broker: ApprovalBroker) -> None:
        self.events = _EventBusStub()
        self.clock = utc_now
        self._broker = broker

    def run(self, request: str, *, task_id: str | None = None) -> Task:
        approved = self._broker.request(
            ApprovalRequest(
                task_id=task_id or "",
                step_id="step-1",
                tool_name="write_text_file",
                permission_level=PermissionLevel.MEDIUM,
                reason="write a file",
            )
        )
        now = utc_now()
        task = Task(
            id=task_id or "unknown",
            request=request,
            state=TaskState.RUNNING,
            created_at=now,
            updated_at=now,
            steps=[TaskStep(id="step-1", tool_name="demo", description="demo")],
        )
        if approved:
            task.transition(TaskState.COMPLETED, now=now)
        else:
            task.error = "approval denied for tool 'write_text_file'"
            task.transition(TaskState.CANCELLED, now=now)
        return task


def test_cancel_running_task_via_pending_approval(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks.sqlite3")
    broker = ApprovalBroker(timeout_s=10)
    agent = _BlockingApprovalAgent(broker)
    manager = TaskManager(lambda: agent, store, max_workers=1, approval_broker=broker)
    submitted = manager.submit("needs approval")
    # Wait until the worker is actually blocked on the approval.
    deadline = monotonic() + 5
    while monotonic() < deadline and not broker.list_pending():
        sleep(0.01)
    assert broker.list_pending(), "worker never reached the approval gate"
    # Denying the pending approval releases the blocked worker cooperatively.
    assert manager.cancel(submitted) is True
    deadline = monotonic() + 5
    while monotonic() < deadline:
        current = manager.get(submitted)
        if current is not None and current.is_terminal():
            break
        sleep(0.01)
    final = manager.get(submitted)
    manager.shutdown()
    assert final is not None
    assert final.state is TaskState.CANCELLED
