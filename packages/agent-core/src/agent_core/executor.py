"""Step executor: run a planned task through the tool runtime and permissions.

Responsibilities — and only these:

- enforce the task/step state machine,
- check permissions before every tool call (and route approvals),
- execute tools through the :class:`~agent_core.tool_runtime.ToolRuntime`,
  which requires the executor's ALLOWED decision and owns the tool
  lifecycle events (started/completed/failed + validation events),
- emit a structured event for every task/step transition.

Verification is delegated to a pluggable :class:`Verifier`. The default
(:class:`BasicVerifier`) only confirms that every step completed; real
output verification is a later phase.

Approval-denied steps end the task as CANCELLED (a user-initiated stop),
while tool failures end it as FAILED.

Cooperative cancellation (Phase 2 / M2a, PHASE2_ARCHITECTURE.md §3.4): when a
:class:`~agent_core.cancellation.CancellationToken` is installed on the
running thread and set, the executor stops at its next check point (before
each step, and after approval but before the tool starts). Unstarted steps
become CANCELLED and the task becomes CANCELLED with
``reason="cancel_requested"``. A tool that already started is never
interrupted. Without a token in scope (plain tasks) every check is a no-op.

Crash consistency (M2a review): every terminal path moves the step(s) and
the task to their terminal states **in memory first** and then writes exactly
**one** checkpoint (:meth:`Executor.checkpoint_terminal`). No checkpoint ever
persists a non-terminal task together with a CANCELLED or FAILED step.

Terminal audit events (``TOOL_DENIED`` → ``TASK_CANCELLED``, ``TASK_FAILED``,
``TASK_COMPLETED``) are built *before* that checkpoint and, when the
checkpoint accepts ``events=`` (``TaskStore.save`` does), written in the
**same** SQLite transaction as the terminal task. They are dispatched live
afterwards with the same ids, so a persistence subscriber deduplicates them.
A crash at any point therefore leaves either the previous consistent
checkpoint (no terminal state, no terminal events) or the terminal task
together with all of its terminal events, each exactly once.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from .cancellation import CancellationToken, active_cancellation
from .errors import (
    PermissionDeniedError,
    TaskStateError,
    ToolNotFoundError,
)
from .events import AgentEvent, Clock, EventBus, EventType, utc_now
from .permissions import (
    ApprovalRequest,
    PermissionDecision,
    PermissionManager,
    _permission_authorization_scope,
)
from .tasks import StepStatus, Task, TaskState, TaskStep
from .tool_runtime import ToolInvocation, ToolRuntime
from .tools import ToolRegistry


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    errors: list[str] = field(default_factory=list)


class Verifier(Protocol):
    """Checks a fully-executed task before it can be marked COMPLETED."""

    def verify(self, task: Task) -> VerifyResult: ...


class BasicVerifier:
    """Default verifier: the task is verified iff every step completed."""

    def verify(self, task: Task) -> VerifyResult:
        pending = [step.tool_name for step in task.steps if step.status is not StepStatus.COMPLETED]
        if pending:
            return VerifyResult(ok=False, errors=[f"steps not completed: {pending}"])
        return VerifyResult(ok=True)


class Executor:
    """Executes the steps of a PLANNING-state task to a terminal state."""

    def __init__(
        self,
        registry: ToolRegistry,
        permissions: PermissionManager,
        events: EventBus,
        verifier: Verifier | None = None,
        clock: Clock | None = None,
        runtime: ToolRuntime | None = None,
        checkpoint: Callable[[Task], None] | None = None,
    ) -> None:
        self._registry = registry
        self._permissions = permissions
        self._events = events
        self._verifier: Verifier = verifier or BasicVerifier()
        self._clock: Clock = clock or utc_now
        # Phase 2: the runtime is the only execution path for tool calls.
        # Auto-built from the same registry/events/clock when not supplied.
        self._runtime = runtime or ToolRuntime(registry=registry, events=events, clock=self._clock)
        self._checkpoint = checkpoint
        # A checkpoint that accepts ``events=`` persists terminal events in
        # the same transaction as the terminal task (TaskStore.save does).
        self._atomic_checkpoint: Callable[..., Any] | None = (
            checkpoint if checkpoint is not None and _accepts_events(checkpoint) else None
        )

    @property
    def runtime(self) -> ToolRuntime:
        return self._runtime

    def execute(self, task: Task, *, redact_sensitive_events: bool = False) -> Task:
        if task.state is not TaskState.PLANNING:
            raise TaskStateError(f"executor requires a task in PLANNING, got {task.state.value}")
        task.transition(TaskState.RUNNING, now=self._clock())
        self._checkpoint_task(task)
        return self._execute_remaining(task, redact_sensitive_events=redact_sensitive_events)

    def resume(self, task: Task, *, redact_sensitive_events: bool = False) -> Task:
        """Resume a safely paused task without replanning or repeating completed steps."""
        if task.state is not TaskState.PAUSED:
            raise TaskStateError(f"executor requires a task in PAUSED, got {task.state.value}")
        if any(step.status is StepStatus.RUNNING for step in task.steps):
            raise TaskStateError("cannot safely resume a task with an interrupted RUNNING step")
        if any(step.status in (StepStatus.CANCELLED, StepStatus.FAILED) for step in task.steps):
            # Fail closed: a non-terminal task never legitimately carries a
            # finished-unsuccessful step; such a step must never be re-run.
            raise TaskStateError("cannot safely resume a task with a CANCELLED or FAILED step")
        task.transition(TaskState.RUNNING, now=self._clock())
        self._checkpoint_task(task)
        return self._execute_remaining(task, redact_sensitive_events=redact_sensitive_events)

    def _execute_remaining(self, task: Task, *, redact_sensitive_events: bool) -> Task:
        for step in task.steps:
            if step.status is StepStatus.COMPLETED:
                continue
            # Cancellation check point: before the step is picked up. No event
            # is emitted for this step, because it was never requested.
            token = active_cancellation()
            if token is not None:
                self._cancel_for_token(
                    task,
                    step,
                    token,
                    step_requested=False,
                    redact_sensitive_events=redact_sensitive_events,
                )
                return task
            if not self._run_step(
                task,
                step,
                redact_sensitive_events=redact_sensitive_events,
            ):
                return task  # task reached a terminal state

        task.transition(TaskState.VERIFYING, now=self._clock())
        self._checkpoint_task(task)
        verdict = self._verifier.verify(task)
        if verdict.ok:
            task.result = task.steps[-1].output if task.steps else None
            task.transition(TaskState.COMPLETED, now=self._clock())
            self.checkpoint_terminal(
                task,
                [
                    self._events.build(
                        EventType.TASK_COMPLETED,
                        task_id=task.id,
                        data={"steps_completed": len(task.steps)}
                        if redact_sensitive_events
                        else {"result": task.result, "steps_completed": len(task.steps)},
                    )
                ],
            )
        else:
            task.error = "verification failed: " + "; ".join(verdict.errors)
            task.transition(TaskState.FAILED, now=self._clock())
            self.checkpoint_terminal(
                task,
                [
                    self._events.build(
                        EventType.TASK_FAILED,
                        task_id=task.id,
                        data={"error": "agent task verification failed"}
                        if redact_sensitive_events
                        else {"error": task.error},
                    )
                ],
            )
        return task

    def _run_step(
        self,
        task: Task,
        step: TaskStep,
        *,
        redact_sensitive_events: bool,
    ) -> bool:
        """Execute one step. Returns False when the task reached a terminal state."""
        try:
            tool = self._registry.require(step.tool_name)
        except ToolNotFoundError as exc:
            self._fail_task(
                task,
                str(exc),
                redact_sensitive_events=redact_sensitive_events,
            )
            return False

        # Phase 2: the step is picked up (observable before any permission work).
        self._events.emit(
            EventType.TOOL_REQUESTED,
            task_id=task.id,
            step_id=step.id,
            data={
                "tool_name": step.tool_name,
                "permission_level": tool.spec.permission_level.name,
            },
        )

        decision = self._permissions.check(tool.spec)
        if decision is PermissionDecision.DENIED:
            step.transition(StepStatus.CANCELLED)
            return self._cancel_task(
                task,
                step,
                f"tool {step.tool_name!r} denied by permission policy",
                redact_sensitive_events=redact_sensitive_events,
                denied_reason="denied_by_policy",
            )
        if decision is PermissionDecision.REQUIRES_APPROVAL:
            self._events.emit(
                EventType.APPROVAL_REQUIRED,
                task_id=task.id,
                step_id=step.id,
                data={
                    "tool_name": step.tool_name,
                    "permission_level": tool.spec.permission_level.name,
                    "reason": tool.spec.description,
                },
            )
            approved = self._permissions.request_approval(
                ApprovalRequest(
                    task_id=task.id,
                    step_id=step.id,
                    tool_name=step.tool_name,
                    permission_level=tool.spec.permission_level,
                    reason=tool.spec.description,
                )
            )
            if not approved:
                # D18: a denial caused by a cancel request (the token was set
                # before the broker released the wait) is recorded as
                # cancel_requested, not as a user denial. Without a token
                # (plain tasks) this branch is unchanged.
                token = active_cancellation()
                if token is not None:
                    return self._cancel_for_token(
                        task,
                        step,
                        token,
                        step_requested=True,
                        redact_sensitive_events=redact_sensitive_events,
                    )
                step.transition(StepStatus.CANCELLED)
                return self._cancel_task(
                    task,
                    step,
                    f"approval denied for tool {step.tool_name!r}",
                    redact_sensitive_events=redact_sensitive_events,
                    denied_reason="approval_denied",
                )

        # Cancellation check point: after approval (or for an allowed tool)
        # and before the tool starts. An approved tool never runs after a
        # cancel request.
        token = active_cancellation()
        if token is not None:
            return self._cancel_for_token(
                task,
                step,
                token,
                step_requested=True,
                redact_sensitive_events=redact_sensitive_events,
            )

        step.transition(StepStatus.RUNNING)
        invocation = ToolInvocation(
            task_id=task.id,
            step_id=step.id,
            tool_name=step.tool_name,
            input=dict(step.input),
        )
        try:
            # The runtime re-checks the decision (backstop) and emits the
            # tool lifecycle events (started / completed / failed / invalid).
            # The scoped authorization also lets nested computer operations
            # reuse this completed check without requesting approval twice.
            with _permission_authorization_scope(
                task_id=task.id,
                step_id=step.id,
                tool_name=tool.spec.name,
                permission_level=tool.spec.permission_level,
            ):
                result = self._runtime.execute(
                    invocation,
                    decision=PermissionDecision.ALLOWED,
                    redact_sensitive_io=redact_sensitive_events,
                )
        except PermissionDeniedError as exc:
            # Unreachable via this path (we only pass ALLOWED); treated as a
            # denial so no code path can execute an unapproved tool.
            step.transition(StepStatus.CANCELLED)
            return self._cancel_task(
                task,
                step,
                str(exc),
                redact_sensitive_events=redact_sensitive_events,
                denied_reason="permission_backstop",
            )

        if result.ok:
            step.transition(StepStatus.COMPLETED)
            step.output = result.output
            self._checkpoint_task(task)
            return True

        # The FAILED step is persisted together with the FAILED task by
        # _fail_task's single checkpoint (never a FAILED step in a RUNNING
        # task on disk).
        step.transition(StepStatus.FAILED)
        step.error = result.error
        self._fail_task(
            task,
            result.error or "tool failed without an error message",
            redact_sensitive_events=redact_sensitive_events,
        )
        return False

    def _checkpoint_task(self, task: Task) -> None:
        if self._checkpoint is not None:
            self._checkpoint(task)

    def checkpoint_terminal(self, task: Task, events: Sequence[AgentEvent]) -> None:
        """Persist a terminal task with its terminal events, then dispatch them.

        ``events`` were created with ``EventBus.build`` (ids and timestamps
        fixed, nothing dispatched yet). With an events-aware checkpoint the
        task row and the events are written in **one** transaction; then the
        same events are published in order (a persistence subscriber ignores
        the already-stored ids). With a plain checkpoint the task is saved
        first and the events are published afterwards (pre-M2a behaviour).
        """
        if not task.is_terminal():
            raise TaskStateError("checkpoint_terminal requires a terminal task")
        if self._atomic_checkpoint is not None:
            self._atomic_checkpoint(task, events=[event.to_dict() for event in events])
        else:
            self._checkpoint_task(task)
        for event in events:
            self._events.publish(event)

    def _tool_denied_event(self, task: Task, step: TaskStep, reason: str) -> AgentEvent:
        """Structured observation of a permission refusal (Phase 2)."""
        return self._events.build(
            EventType.TOOL_DENIED,
            task_id=task.id,
            step_id=step.id,
            data={"tool_name": step.tool_name, "reason": reason},
        )

    def _cancel_for_token(
        self,
        task: Task,
        step: TaskStep,
        token: CancellationToken,
        *,
        step_requested: bool,
        redact_sensitive_events: bool,
    ) -> bool:
        """Stop the task cooperatively because its cancellation token is set.

        The current step and every other unstarted step become CANCELLED
        (PENDING→CANCELLED is legal) **in memory only**; ``_cancel_task`` then
        persists them together with the CANCELLED task in one checkpoint.
        ``TOOL_DENIED{cancel_requested}`` is emitted (after that checkpoint)
        only if the step was already requested (``TOOL_REQUESTED``).
        """
        if step.status is StepStatus.PENDING:
            step.transition(StepStatus.CANCELLED)
        for other in task.steps:
            if other is not step and other.status is StepStatus.PENDING:
                other.transition(StepStatus.CANCELLED)
        cancel_reason = token.reason or "cancelled"
        return self._cancel_task(
            task,
            step,
            f"task cancelled: {cancel_reason}",
            redact_sensitive_events=redact_sensitive_events,
            cancel_reason=cancel_reason,
            denied_reason="cancel_requested" if step_requested else None,
        )

    def _cancel_task(
        self,
        task: Task,
        step: TaskStep,
        reason: str,
        *,
        redact_sensitive_events: bool,
        cancel_reason: str | None = None,
        denied_reason: str | None = None,
    ) -> bool:
        """End the task as CANCELLED with exactly one (terminal) checkpoint.

        Callers have already moved the affected step(s) to CANCELLED in
        memory. Order: task → CANCELLED; build ``TOOL_DENIED{denied_reason}``
        (if given) and ``TASK_CANCELLED``; **one** checkpoint that persists the
        task and both events atomically; then dispatch them in that order.
        ``TOOL_DENIED`` is never durable without the CANCELLED step (the §4.7
        property that keeps PENDING + ``TOOL_DENIED`` unreachable).
        """
        task.error = reason
        task.transition(TaskState.CANCELLED, now=self._clock())
        events: list[AgentEvent] = []
        if denied_reason is not None:
            events.append(self._tool_denied_event(task, step, denied_reason))
        data: dict[str, object] = (
            {"error_code": "task_cancelled", "tool_name": step.tool_name}
            if redact_sensitive_events
            else {"error": reason, "tool_name": step.tool_name}
        )
        if cancel_reason is not None:
            # Token-driven cancellation only (missions/subtasks). Plain-task
            # TASK_CANCELLED payloads are unchanged.
            data["error_code"] = "task_cancelled"
            data["reason"] = "cancel_requested"
            data["cancel_reason"] = cancel_reason
        events.append(self._events.build(EventType.TASK_CANCELLED, task_id=task.id, data=data))
        # One transaction: CANCELLED task + TOOL_DENIED + TASK_CANCELLED.
        self.checkpoint_terminal(task, events)
        return False

    def _fail_task(
        self,
        task: Task,
        error: str,
        *,
        redact_sensitive_events: bool,
    ) -> None:
        task.error = error
        task.transition(TaskState.FAILED, now=self._clock())
        self.checkpoint_terminal(
            task,
            [
                self._events.build(
                    EventType.TASK_FAILED,
                    task_id=task.id,
                    data={"error": "agent task failed"}
                    if redact_sensitive_events
                    else {"error": error},
                )
            ],
        )


def _accepts_events(checkpoint: Callable[..., Any]) -> bool:
    """True if ``checkpoint`` takes an ``events`` keyword (atomic terminal save)."""
    try:
        parameter = inspect.signature(checkpoint).parameters.get("events")
    except (TypeError, ValueError):
        return False
    return parameter is not None and parameter.kind in (
        inspect.Parameter.KEYWORD_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    )
