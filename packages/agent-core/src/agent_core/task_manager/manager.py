"""Bounded asynchronous task manager around the synchronous Agent core.

Phase 2 / M2a control plane (PHASE2_ARCHITECTURE.md §3.4, §3.4.1):

- Three pools with no wait cycle: the existing plain-task pool (unchanged),
  a **mission pool** (``max_active_missions``, default 1, ≤2) and a
  **subtask pool** (size 1 in M2). Mission threads may wait on subtask
  futures; subtask threads never wait on mission threads.
- A cancellation-token registry for missions and subtasks only (D11). A
  child token is created with ``parent=mission_token`` and passed to the
  worker as an **explicit argument**; the worker enters
  ``cancellation_scope`` on its own thread. Plain workers enter
  ``cancellation_scope(None)`` so reused threads are always clean.
- ``submit_subtask`` registers a child atomically (checks, row + lineage in
  one transaction, token, future) under one lock, so a cancel cannot slip
  in between.
- ``cancel`` is lineage-aware. Plain tasks keep the Phase 0 behaviour
  exactly; a mission cancel cascades to its children; a subtask cannot be
  controlled directly (D13: the mission is the single point of control).

There is no mission runner here: ``Orchestrator``/``submit_mission`` are M2b.
"""

from __future__ import annotations

import builtins
import logging
import uuid
from collections.abc import Callable
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from contextlib import ExitStack
from threading import Lock, RLock
from typing import Any, Literal

from ..agent import Agent
from ..cancellation import CancellationToken, cancellation_scope
from ..events import AgentEvent, EventBus, EventType, bounded_text, utc_now
from ..tasks import StepStatus, Task, TaskState
from .recovery import inconsistent_terminal_step_error
from .store import LineageError, TaskLineage, TaskStore

_LOG = logging.getLogger("agent_core.task_manager")

#: Mission-pool ceiling (``NOVA_MAX_ACTIVE_MISSIONS``: default 1, ≤2).
MAX_ACTIVE_MISSIONS_LIMIT = 2
#: Subtask-pool size in M2 (serial). M4 may raise it to ≤2.
M2_PARALLEL_SUBTASKS = 1
MISSION_CANCEL_REASON = "mission_cancelled"
#: ``TASK_CANCELLED.data.reason`` (and ``error_code``) when an internal worker
#: failure had to end a child through CANCELLED because FAILED is not a legal
#: transition from its state (CREATED, PAUSED, WAITING_FOR_USER). Distinct
#: from a requested cancellation (``reason == "cancel_requested"``).
WORKER_FAILURE_REASON = "worker_failure"


class TerminalPersistenceError(RuntimeError):
    """A worker-failure path could not persist the terminal task + event.

    Nothing was published for it (fail closed). Raised from the worker so
    its future carries the error instead of a false success; also logged.
    """


class MissionControlError(RuntimeError):
    """A mission/subtask control-plane request was refused (nothing changed)."""


class TaskManager:
    def __init__(
        self,
        agent_factory: Callable[[], Any],
        store: TaskStore,
        max_workers: int = 4,
        approval_broker: Any = None,
        *,
        max_active_missions: int = 1,
        subtask_executor: Executor | None = None,
    ) -> None:
        """Create the manager.

        ``max_active_missions`` sizes the mission pool (clamped to 1..2).
        ``subtask_executor`` replaces the default single-worker subtask pool;
        it exists for tests that prove token propagation does not depend on
        ContextVar inheritance (CX5). The manager does not shut down an
        injected executor.
        """
        self._agent_factory = agent_factory
        self.store = store
        self._approval_broker = approval_broker
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, min(max_workers, 16)), thread_name_prefix="agent-task"
        )
        self._mission_pool = ThreadPoolExecutor(
            max_workers=max(1, min(max_active_missions, MAX_ACTIVE_MISSIONS_LIMIT)),
            thread_name_prefix="agent-mission",
        )
        self._owns_subtask_pool = subtask_executor is None
        self._subtask_pool: Executor = subtask_executor or ThreadPoolExecutor(
            max_workers=M2_PARALLEL_SUBTASKS, thread_name_prefix="agent-subtask"
        )
        self._lock = RLock()
        self._futures: dict[str, Future[Any]] = {}
        self._tokens: dict[str, CancellationToken] = {}
        self._resource_locks: dict[str, Lock] = {}
        self._closed = False

    def submit(self, request: str, *, idempotency_key: str | None = None) -> str:
        with self._lock:
            if self._closed:
                raise RuntimeError("task manager is shut down")
        if idempotency_key is not None:
            existing = self.store.task_for_idempotency(idempotency_key)
            if existing is not None:
                task = self.store.get(existing)
                if task is not None and task.request != request:
                    raise ValueError("idempotency key is already bound to a different request")
                return existing
        agent = self._agent_factory()
        placeholder = Task.create(request, now=agent.clock())
        if idempotency_key is not None and not self.store.bind_idempotency(
            idempotency_key, placeholder.id, placeholder.created_at.isoformat()
        ):
            existing = self.store.task_for_idempotency(idempotency_key)
            if existing is None:
                raise RuntimeError("idempotency binding failed")
            task = self.store.get(existing)
            if task is not None and task.request != request:
                raise ValueError("idempotency key is already bound to a different request")
            return existing
        self.store.save(placeholder)
        agent.events.subscribe(self._persist_event)
        future = self._executor.submit(self._run, agent, request, placeholder.id)
        with self._lock:
            self._futures[placeholder.id] = future
        return placeholder.id

    def _run(self, agent: Agent, request: str, task_id: str) -> Task:
        # Plain tasks carry no token (D11). The explicit None scope keeps a
        # reused pool thread clean regardless of any context inheritance.
        with cancellation_scope(None):
            task = agent.run(request, task_id=task_id)
        self.store.save(task)
        return task

    def _persist_event(self, event: AgentEvent) -> None:
        self.store.append_event(event.to_dict())

    def submit_with_resources(
        self,
        request: str,
        *,
        resource_keys: tuple[str, ...] = (),
        idempotency_key: str | None = None,
    ) -> str:
        with self._lock:
            if self._closed:
                raise RuntimeError("task manager is shut down")
        if len(resource_keys) > 16:
            raise ValueError("too many resource keys")
        keys = tuple(sorted({key.strip() for key in resource_keys if key and key.strip()}))
        if not keys:
            return self.submit(request, idempotency_key=idempotency_key)
        if idempotency_key is not None:
            existing = self.store.task_for_idempotency(idempotency_key)
            if existing is not None:
                task = self.store.get(existing)
                if task is not None and task.request != request:
                    raise ValueError("idempotency key is already bound to a different request")
                return existing
        agent = self._agent_factory()
        placeholder = Task.create(request, now=agent.clock())
        if idempotency_key is not None and not self.store.bind_idempotency(
            idempotency_key, placeholder.id, placeholder.created_at.isoformat()
        ):
            existing = self.store.task_for_idempotency(idempotency_key)
            if existing is None:
                raise RuntimeError("idempotency binding failed")
            return existing
        self.store.save(placeholder)
        agent.events.subscribe(self._persist_event)
        future = self._executor.submit(
            self._run_with_resources, agent, request, placeholder.id, keys
        )
        with self._lock:
            self._futures[placeholder.id] = future
        return placeholder.id

    def _resource_lock(self, key: str) -> Lock:
        with self._lock:
            return self._resource_locks.setdefault(key, Lock())

    def _run_with_resources(
        self, agent: Agent, request: str, task_id: str, keys: tuple[str, ...]
    ) -> Task:
        with ExitStack() as stack:
            for key in keys:
                lock = self._resource_lock(key)
                stack.enter_context(lock)
            return self._run(agent, request, task_id)

    def resume(self, task_id: str) -> bool:
        """Resume a persisted PAUSED task in a fresh worker.

        Returns False (surfacing as an API 409) when the task is not paused,
        is already running in this process, or carries an interrupted RUNNING
        step that cannot be safely resumed — the executor would refuse it,
        and submitting anyway would fail silently inside a fire-and-forget
        future.
        """
        with self._lock:
            if task_id in self._futures and not self._futures[task_id].done():
                return False
        if self.store.lineage(task_id) is not None:
            # Missions are resumed by the orchestrator (M2b) and subtasks only
            # through their mission (D13); never through the plain path.
            return False
        task = self.store.get(task_id)
        if task is None or task.state.value != "PAUSED":
            return False
        if any(step.status is StepStatus.RUNNING for step in task.steps):
            return False
        if inconsistent_terminal_step_error(task) is not None:
            # A PAUSED task with a CANCELLED/FAILED step is inconsistent
            # (interrupted terminal checkpoint); never hand it to a worker.
            return False
        agent = self._agent_factory()
        agent.events.subscribe(self._persist_event)
        future = self._executor.submit(self._resume, agent, task)
        with self._lock:
            self._futures[task_id] = future
        return True

    def _resume(self, agent: Agent, task: Task) -> Task:
        try:
            with cancellation_scope(None):
                result = agent.resume(task)
        except Exception as exc:
            # A resume failure must never vanish inside a fire-and-forget
            # future: the API already reported success, so the durable task
            # is the only place the user can see what went wrong.
            if task.is_terminal():
                # Failure at or after the terminal checkpoint: its terminal
                # events were committed atomically with it (or not at all).
                # Never add a second, contradictory terminal event.
                _LOG.error(
                    "resume of task %s failed after it became terminal: %s",
                    task.id,
                    type(exc).__name__,
                )
                raise
            task.error = f"resume failed: {exc}"
            if task.can_transition(TaskState.FAILED):
                task.transition(TaskState.FAILED, now=task.updated_at)
            # Raises TerminalPersistenceError (nothing published) if the
            # task + TASK_FAILED transaction fails: never a false success.
            self._save_with_event(agent, task, EventType.TASK_FAILED, {"error": task.error})
            return task
        self.store.save(result)
        return result

    def cancel(self, task_id: str) -> bool:
        """Cancel a task that is not actively executing in this process.

        - Queued futures are cancelled directly and marked CANCELLED.
        - A running task is only cancelled cooperatively: if a human
          approval is pending for it, denying that approval releases the
          blocked worker, which then cancels the task itself. Running tasks
          without a pending approval are never force-killed.
        - A persisted non-terminal task with no active in-process future
          (paused after a restart, or a placeholder that never started) is
          cancelled directly in the store — nothing is executing it here.

        Phase 2 (lineage-aware): a mission id cancels the mission and its
        children (:meth:`_cancel_mission`); a subtask id is refused (D13).
        Plain tasks (no lineage row) follow the Phase 0 rules above exactly.
        """
        with self._lock:
            token = self._tokens.get(task_id)
        if token is not None:
            # In-process mission (root token) or subtask (parent-linked token).
            return self._cancel_mission(task_id) if token.parent is None else False
        with self._lock:
            future = self._futures.get(task_id)
            active = future is not None and not future.done()
            cancelled = future is not None and not future.done() and future.cancel()
            if (
                not cancelled
                and active
                and self._approval_broker is not None
                and self._approval_broker.cancel_task(task_id)
            ):
                return True
        if cancelled:
            task = self.store.get(task_id)
            if task is not None and not task.is_terminal():
                task.transition(TaskState.CANCELLED, now=task.updated_at)
                task.error = "task cancelled before execution"
                self.store.save(task)
            return True
        if not active:
            lineage = self.store.lineage(task_id)
            if lineage is not None:
                # Persisted mission (e.g. PAUSED after a restart) or subtask.
                return self._cancel_mission(task_id) if lineage.kind == "mission" else False
            return self._cancel_persisted(task_id)
        return False

    def _cancel_persisted(self, task_id: str) -> bool:
        """Cancel a non-terminal task that no worker owns in this process."""
        task = self.store.get(task_id)
        if task is None or task.is_terminal():
            return False
        try:
            task.transition(TaskState.CANCELLED, now=task.updated_at)
        except Exception:
            # Illegal transition means the state changed concurrently.
            return False
        task.error = "task cancelled"
        self.store.save(task)
        return True

    # ------------------------------------------------------------------
    # Missions and subtasks (Phase 2 / M2a control plane)
    # ------------------------------------------------------------------

    def register_mission(self, request: str) -> str:
        """Persist a mission row + ``lineage(kind='mission')`` and its token.

        Control-plane registration only: nothing is planned or run. M2b's
        ``submit_mission`` builds on this and adds the orchestrator.
        """
        with self._lock:
            if self._closed:
                raise RuntimeError("task manager is shut down")
            placeholder = Task.create(request, now=utc_now())
            self.store.create_mission(placeholder)
            self._tokens[placeholder.id] = CancellationToken()
        return placeholder.id

    def cancellation_token(self, task_id: str) -> CancellationToken | None:
        """The registered token of an in-process mission or subtask."""
        with self._lock:
            return self._tokens.get(task_id)

    def submit_subtask(
        self,
        mission_id: str,
        *,
        subtask_id: str,
        capability: str,
        objective: str,
        depends_on: tuple[str, ...] = (),
        attempt: int = 1,
        plan_revision: int = 1,
        agent_factory: Callable[[], Any] | None = None,
    ) -> str:
        """Register and start one child of an in-process mission (§3.4).

        Under one lock: refuse if the manager is closed, the mission has no
        token here, the mission token is set, or the parent is not a live
        mission; then insert the child row + lineage in one transaction,
        create the parent-linked child token and submit the future. Returns
        the child task id. Raises :class:`MissionControlError` or
        :class:`~agent_core.task_manager.store.LineageError` with nothing
        registered.
        """
        agent = (agent_factory or self._agent_factory)()
        with self._lock:
            if self._closed:
                raise MissionControlError("task manager is shut down")
            mission_token = self._tokens.get(mission_id)
            if mission_token is None:
                raise MissionControlError("mission is not active in this process")
            if mission_token.is_set():
                raise MissionControlError("mission is cancelled")
            parent = self.store.lineage(mission_id)
            if parent is None or parent.kind != "mission":
                raise MissionControlError("parent is not a mission")
            placeholder = Task.create(objective, now=agent.clock())
            lineage = TaskLineage.for_subtask(
                task_id=placeholder.id,
                mission_id=mission_id,
                subtask_id=subtask_id,
                capability=capability,
                created_at=placeholder.created_at.isoformat(),
                depends_on=tuple(depends_on),
                attempt=attempt,
                plan_revision=plan_revision,
            )
            # One transaction; also re-checks that the mission is not terminal
            # and rejects a duplicate (mission, subtask, attempt).
            self.store.create_subtask(placeholder, lineage)
            child_token = CancellationToken(parent=mission_token)
            self._tokens[placeholder.id] = child_token
            agent.events.subscribe(self._persist_event)
            future = self._subtask_pool.submit(
                self._run_subtask, agent, objective, placeholder.id, mission_id, child_token
            )
            self._futures[placeholder.id] = future
        return placeholder.id

    def _run_subtask(
        self,
        agent: Agent,
        request: str,
        task_id: str,
        mission_id: str,
        token: CancellationToken,
    ) -> Task | None:
        """Runs ON the subtask-pool thread; the token arrives as an argument."""
        task: Task | None = None
        try:
            with cancellation_scope(token):
                task = agent.run(request, task_id=task_id)
            self.store.save(task)
            return task
        except Exception as exc:
            # Never leave a child non-terminal behind a dead future: the
            # mission cannot become terminal while a child looks alive.
            self._record_subtask_failure(agent, task_id, exc)
            return None
        finally:
            self._maybe_finalize_mission(mission_id, finished_task_id=task_id)

    def _record_subtask_failure(self, agent: Agent, task_id: str, exc: Exception) -> None:
        """Make a crashed child terminal (fail closed; see ``_save_with_event``).

        - row present, non-terminal, FAILED legal (PLANNING/RUNNING/VERIFYING)
          → FAILED + ``TASK_FAILED{error}``;
        - row present, non-terminal, FAILED **not** legal (CREATED, PAUSED,
          WAITING_FOR_USER; the transition map is not widened) → CANCELLED +
          ``TASK_CANCELLED{error, error_code/reason: "worker_failure"}``, so
          the terminal event always agrees with the persisted state;
          either way task + event commit in one transaction, then publish;
        - row already terminal → nothing: its terminal events were committed
          with its terminal checkpoint; a second terminal event would
          contradict them;
        - row genuinely absent → event-only ``TASK_FAILED`` (defined below);
        - store unreadable or the save fails → ``TerminalPersistenceError``,
          nothing published.
        """
        error = bounded_text(f"subtask failed: {type(exc).__name__}", 200)
        try:
            stored = self.store.get(task_id)
        except Exception as read_exc:
            _LOG.error(
                "cannot read subtask %s to record its failure: %s",
                task_id,
                type(read_exc).__name__,
            )
            raise TerminalPersistenceError(
                f"cannot record failure of subtask {task_id}"
            ) from read_exc
        if stored is not None and stored.is_terminal():
            return
        event_type = EventType.TASK_FAILED
        data: dict[str, Any] = {"error": error}
        if stored is not None:
            stored.error = error
            if stored.can_transition(TaskState.FAILED):
                stored.transition(TaskState.FAILED, now=utc_now())
            else:
                stored.transition(TaskState.CANCELLED, now=utc_now())
                event_type = EventType.TASK_CANCELLED
                data = {
                    "error": error,
                    "error_code": WORKER_FAILURE_REASON,
                    "reason": WORKER_FAILURE_REASON,
                }
        # Absent row: unchanged event-only TASK_FAILED{error}.
        self._save_with_event(agent, stored, event_type, data, task_id=task_id)

    def _save_with_event(
        self,
        agent: Agent,
        task: Task | None,
        event_type: EventType,
        data: dict[str, Any],
        *,
        task_id: str | None = None,
    ) -> Literal["persisted", "event_only"]:
        """Terminal save + event for worker-failure paths (fail closed).

        ``task`` given → the task row and the event commit in **one**
        transaction (real :class:`EventBus`: built first, then published
        with the same id, which the persistence subscriber ignores). The
        event is published **only after that commit succeeded**. If the save
        raises, nothing is published and :class:`TerminalPersistenceError` is
        raised (chained, logged): the failure is never reported as success.
        Returns ``"persisted"``.

        ``task is None`` → the row is genuinely absent (never created or
        removed out of band). **Event-only:** nothing is written to the task
        table; the event is published so live listeners and the persistence
        subscriber still record that the worker failed for ``task_id``.
        Returns ``"event_only"``.

        After a successful commit, a failing live subscriber is logged and
        not propagated: the durable record is already complete.
        A duck-typed bus without ``build``/``publish`` keeps save-then-emit,
        with the same fail-closed rule.
        """
        target = task.id if task is not None else task_id
        bus = agent.events
        event = (
            bus.build(event_type, task_id=target, data=data) if isinstance(bus, EventBus) else None
        )
        if task is not None:
            try:
                if event is not None:
                    self.store.save(task, events=[event.to_dict()])
                else:
                    self.store.save(task)
            except Exception as exc:
                _LOG.error(
                    "terminal save of task %s failed; %s not published: %s",
                    target,
                    event_type.value,
                    type(exc).__name__,
                )
                raise TerminalPersistenceError(
                    f"terminal state of task {target} was not persisted"
                ) from exc
        try:
            if event is not None:
                bus.publish(event)
            else:
                bus.emit(event_type, task_id=target, data=data)
        except Exception as exc:
            _LOG.error(
                "live dispatch of %s for task %s failed: %s",
                event_type.value,
                target,
                type(exc).__name__,
            )
        return "persisted" if task is not None else "event_only"

    def _submit_mission_job(self, mission_id: str, job: Callable[[CancellationToken], Any]) -> None:
        """Run a mission-level job on the mission pool inside the mission scope.

        Plumbing for M2b's orchestrator (``Orchestrator.run/resume``); the
        mission token is passed explicitly and scoped on the mission thread.
        """
        with self._lock:
            if self._closed:
                raise MissionControlError("task manager is shut down")
            token = self._tokens.get(mission_id)
            if token is None:
                raise MissionControlError("mission is not active in this process")
            existing = self._futures.get(mission_id)
            if existing is not None and not existing.done():
                raise MissionControlError("mission is already running")
            self._futures[mission_id] = self._mission_pool.submit(
                self._run_mission, job, mission_id, token
            )

    def _run_mission(
        self, job: Callable[[CancellationToken], Any], mission_id: str, token: CancellationToken
    ) -> Any:
        """Runs ON the mission-pool thread."""
        try:
            with cancellation_scope(token):
                return job(token)
        finally:
            self._maybe_finalize_mission(mission_id, finished_task_id=mission_id)

    def _cancel_mission(self, mission_id: str) -> bool:
        """Lineage-aware mission cancel (§3.4 "Mission cancel")."""
        with self._lock:
            mission = self.store.get(mission_id)
            if mission is None or mission.is_terminal():
                return False
            mission_token = self._tokens.get(mission_id)
            if mission_token is None:
                # Not active in this process (e.g. PAUSED after a restart):
                # cascade in the store. No worker is started.
                for child in self.store.children(mission_id):
                    self._cancel_persisted(child.task_id)
                return self._cancel_persisted(mission_id)
            # Every child observes this immediately through its parent link.
            mission_token.set(MISSION_CANCEL_REASON)
            for child in self.store.children(mission_id):
                child_token = self._tokens.get(child.task_id)
                if child_token is not None:
                    # Must precede broker.cancel_task (D18 audit trail).
                    child_token.set(MISSION_CANCEL_REASON)
                future = self._futures.get(child.task_id)
                if future is not None and not future.done():
                    if self._approval_broker is not None:
                        self._approval_broker.cancel_task(child.task_id)
                    if future.cancel():
                        self._mark_cancelled_before_execution(child.task_id)
                else:
                    self._cancel_persisted(child.task_id)
        self._maybe_finalize_mission(mission_id)
        return True

    def _mark_cancelled_before_execution(self, task_id: str) -> None:
        task = self.store.get(task_id)
        if task is not None and not task.is_terminal():
            task.transition(TaskState.CANCELLED, now=task.updated_at)
            task.error = "task cancelled before execution"
            self.store.save(task)

    def _maybe_finalize_mission(self, mission_id: str, finished_task_id: str | None = None) -> None:
        """Mark a cancelled mission CANCELLED once nothing can still act for it.

        The mission never becomes terminal while a child (or its mission job)
        is still running. ``finished_task_id`` is the worker that is calling
        this from its own ``finally`` block.
        """
        with self._lock:
            token = self._tokens.get(mission_id)
            if token is None or not token.is_set():
                return
            children = self.store.children(mission_id)
            for task_id in (mission_id, *(child.task_id for child in children)):
                if task_id == finished_task_id:
                    continue
                future = self._futures.get(task_id)
                if future is not None and not future.done():
                    return
            for child in children:
                self._cancel_persisted(child.task_id)
            mission = self.store.get(mission_id)
            if mission is not None and not mission.is_terminal():
                reason = token.reason or MISSION_CANCEL_REASON
                for step in mission.steps:
                    if step.status is StepStatus.PENDING:
                        step.transition(StepStatus.CANCELLED)
                        step.error = reason
                mission.transition(TaskState.CANCELLED, now=utc_now())
                mission.error = f"mission cancelled: {reason}"
                cancelled = AgentEvent(
                    type=EventType.TASK_CANCELLED,
                    task_id=mission_id,
                    event_id=str(uuid.uuid4()),
                    timestamp=utc_now(),
                    data={
                        "error_code": "task_cancelled",
                        "reason": "cancel_requested",
                        "cancel_reason": reason,
                    },
                )
                # Terminal mission + TASK_CANCELLED in one transaction.
                # Delivery contract (M2a): a mission has no agent and hence no
                # in-process EventBus, so there is no live subscriber to
                # publish to. Consumers read mission events from the durable
                # store (``TaskManager.events``: REST ``/events`` and the
                # WebSocket, which polls it). M2b's orchestrator introduces the
                # mission bus; it must publish this same ``cancelled`` object
                # only after this commit (same event_id → no duplicate row).
                self.store.save(mission, events=[cancelled.to_dict()])
            for child in children:
                self._tokens.pop(child.task_id, None)
            self._tokens.pop(mission_id, None)

    def lineage(self, task_id: str) -> TaskLineage | None:
        return self.store.lineage(task_id)

    def children(self, mission_id: str) -> builtins.list[TaskLineage]:
        return self.store.children(mission_id)

    def active(self, task_id: str) -> bool:
        with self._lock:
            future = self._futures.get(task_id)
            return bool(future is not None and not future.done())

    def get(self, task_id: str) -> Task | None:
        return self.store.get(task_id)

    def list(self, limit: int = 100) -> list[Task]:
        return self.store.list(limit)

    def events(
        self, task_id: str, limit: int = 200, after_event_id: str | None = None
    ) -> builtins.list[dict[str, Any]]:
        return self.store.events(task_id, limit, after_event_id)

    def shutdown(self, wait: bool = True) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._executor.shutdown(wait=wait, cancel_futures=False)
        self._mission_pool.shutdown(wait=wait, cancel_futures=False)
        if self._owns_subtask_pool:
            self._subtask_pool.shutdown(wait=wait, cancel_futures=False)


__all__ = ["LineageError", "MissionControlError", "TaskManager"]
