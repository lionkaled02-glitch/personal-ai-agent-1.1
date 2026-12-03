"""Restart-recovery classification from durable events (D17(a), M2a).

PHASE2_ARCHITECTURE.md §4.7. The executor never checkpoints a step's RUNNING
status, so after a crash during a tool body the stored step is still PENDING.
The durable event log is therefore the evidence for whether a tool started:

``TaskManager`` subscribes ``store.append_event`` before the agent runs,
``EventBus.emit`` calls handlers synchronously and lets their exceptions
propagate, and ``ToolRuntime.execute`` emits ``TOOL_STARTED`` before
``registry.execute``. Therefore, if no ``TOOL_STARTED`` for (task, step) is
durable, the tool body never ran (pinned by test RA8).

The rule is deliberately conservative: **any** ``TOOL_STARTED`` ever recorded
for the step means "interrupted after the tool started". Such a step is never
re-run automatically.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from ..events import EventType
from ..tasks import StepStatus, Task


class RecoveryClass(StrEnum):
    NOT_STARTED = "NOT_STARTED"
    APPROVAL_INTERRUPTED = "APPROVAL_INTERRUPTED"
    TOOL_INTERRUPTED = "TOOL_INTERRUPTED"
    INCONSISTENT = "INCONSISTENT"


APPROVAL_INTERRUPTED_ERROR = "paused while awaiting approval; resume requests approval again"
INCONSISTENT_ERROR = "inconsistent recovery state"
DEFAULT_RECOVERY_ERROR = "task paused after service restart; explicit resume required"


def tool_interrupted_error(tool_name: str) -> str:
    return f"interrupted after tool {tool_name[:120]} started; inspect or cancel"


#: Step statuses that must never appear in a non-terminal task. The executor
#: persists them only together with the terminal task (single checkpoint);
#: databases written by older code can still hold the intermediate state.
UNFINISHED_TASK_FORBIDDEN_STEPS = frozenset({StepStatus.CANCELLED, StepStatus.FAILED})


def inconsistent_terminal_step_error(task: Task) -> str | None:
    """Fail-closed check: a non-terminal task with a CANCELLED/FAILED step.

    Returns the recovery error text, or None when the task is consistent.
    Such a task must never be resumed: its finished step would be handed to
    the executor again (an illegal transition) or, worse, re-requested.
    """
    if task.is_terminal():
        return None
    for step in task.steps:
        if step.status in UNFINISHED_TASK_FORBIDDEN_STEPS:
            return (
                f"{INCONSISTENT_ERROR}: step {step.id[:64]} is {step.status.value} "
                "while the task was not terminal; inspect or cancel"
            )
    return None


_PRE_START = frozenset({EventType.TOOL_REQUESTED.value, EventType.APPROVAL_REQUIRED.value})


def classify_step_for_recovery(
    stored_status: StepStatus, event_types: Iterable[str]
) -> RecoveryClass:
    """Classify one non-terminal step from its durable event types.

    ``event_types`` are the ``type`` values of every durable event recorded
    for (task_id, step_id). The function is pure and has no side effects.
    """
    if stored_status is StepStatus.RUNNING:
        return RecoveryClass.TOOL_INTERRUPTED
    if stored_status is not StepStatus.PENDING:
        raise ValueError(f"terminal step status {stored_status.value} is not classified")
    seen = {str(value) for value in event_types}
    if EventType.TOOL_STARTED.value in seen:
        return RecoveryClass.TOOL_INTERRUPTED
    if EventType.TOOL_DENIED.value in seen:
        return RecoveryClass.INCONSISTENT
    if seen & _PRE_START:
        return RecoveryClass.APPROVAL_INTERRUPTED
    return RecoveryClass.NOT_STARTED


@dataclass(frozen=True)
class StepRecovery:
    """The action ``recover_incomplete`` takes for one classified step."""

    recovery_class: RecoveryClass
    mark_running: bool
    error: str | None


def recovery_action(
    stored_status: StepStatus, recovery_class: RecoveryClass, tool_name: str
) -> StepRecovery:
    """Map a class to its §4.7 recovery action (no state is touched here)."""
    if recovery_class is RecoveryClass.TOOL_INTERRUPTED:
        if stored_status is StepStatus.RUNNING:
            # Unchanged Phase 0 behaviour: already refused by resume.
            return StepRecovery(recovery_class, False, None)
        return StepRecovery(recovery_class, True, tool_interrupted_error(tool_name))
    if recovery_class is RecoveryClass.INCONSISTENT:
        return StepRecovery(recovery_class, True, INCONSISTENT_ERROR)
    if recovery_class is RecoveryClass.APPROVAL_INTERRUPTED:
        return StepRecovery(recovery_class, False, APPROVAL_INTERRUPTED_ERROR)
    return StepRecovery(recovery_class, False, None)
