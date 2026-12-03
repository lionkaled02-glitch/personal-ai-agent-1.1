"""Durable SQLite task/event persistence.

Phase 2 / M2a (PHASE2_ARCHITECTURE.md §4.3, §4.7) adds:

- ``task_lineage`` and ``mission_plan_revisions``, created lazily with
  ``IF NOT EXISTS`` on the **first lineage write** (never on open). Plain
  tasks have no lineage row (absence means ``kind='task'``), so existing
  databases need no migration and are not modified by merely opening them. Lineage lives
  in its own table because the agent's checkpoints replace the task payload.
- ``create_mission`` / ``create_subtask``, each writing the task row and its
  lineage row in **one** SQLite transaction.
- D17(a): ``recover_incomplete`` classifies every non-terminal step from the
  durable event log (see :mod:`.recovery`) and never makes a step whose tool
  already started resumable.
"""

from __future__ import annotations

import builtins
import json
import re
import sqlite3
import threading
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from ..tasks import StepStatus, Task, TaskState
from .recovery import (
    DEFAULT_RECOVERY_ERROR,
    RecoveryClass,
    classify_step_for_recovery,
    inconsistent_terminal_step_error,
    recovery_action,
)

if TYPE_CHECKING:
    from ..orchestration.contracts import MissionPlan

LineageKind = Literal["mission", "subtask"]

_SUBTASK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_CAPABILITY_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_REVISION_REASON_RE = re.compile(r"^(initial|repair|replan:[a-z0-9_]{1,64})$")
_MAX_DEPENDS_ON = 12
_MAX_PLAN_JSON_CHARS = 64_000


class LineageError(ValueError):
    """A lineage write was rejected; nothing was written."""


class DuplicateSubtaskError(LineageError):
    """(mission_id, subtask_id, attempt) already has a child task."""


@dataclass(frozen=True)
class TaskLineage:
    """One ``task_lineage`` row. Written once; never touched by the agent loop."""

    task_id: str
    kind: LineageKind
    mission_id: str
    parent_task_id: str | None
    subtask_id: str | None
    capability: str | None
    depends_on: tuple[str, ...]
    attempt: int
    plan_revision: int
    created_at: str

    @classmethod
    def for_mission(cls, mission_id: str, created_at: str) -> TaskLineage:
        return cls(
            task_id=mission_id,
            kind="mission",
            mission_id=mission_id,
            parent_task_id=None,
            subtask_id=None,
            capability=None,
            depends_on=(),
            attempt=1,
            plan_revision=1,
            created_at=created_at,
        )

    @classmethod
    def for_subtask(
        cls,
        *,
        task_id: str,
        mission_id: str,
        subtask_id: str,
        capability: str,
        created_at: str,
        depends_on: tuple[str, ...] = (),
        attempt: int = 1,
        plan_revision: int = 1,
    ) -> TaskLineage:
        return cls(
            task_id=task_id,
            kind="subtask",
            mission_id=mission_id,
            parent_task_id=mission_id,
            subtask_id=subtask_id,
            capability=capability,
            depends_on=tuple(depends_on),
            attempt=attempt,
            plan_revision=plan_revision,
            created_at=created_at,
        )


@dataclass(frozen=True)
class PlanRevision:
    mission_id: str
    revision: int
    plan_json: str
    reason: str
    created_at: str


_LINEAGE_COLUMNS = (
    "task_id,kind,mission_id,parent_task_id,subtask_id,capability,"
    "depends_on,attempt,plan_revision,created_at"
)


def _lineage_from_row(row: tuple[Any, ...]) -> TaskLineage:
    return TaskLineage(
        task_id=row[0],
        kind=row[1],
        mission_id=row[2],
        parent_task_id=row[3],
        subtask_id=row[4],
        capability=row[5],
        depends_on=tuple(json.loads(row[6])),
        attempt=int(row[7]),
        plan_revision=int(row[8]),
        created_at=row[9],
    )


def _task_json(task: Task) -> str:
    return json.dumps(task.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"))


class TaskStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        # Lineage tables are created on the first lineage write, not here, so
        # opening an existing database (plain tasks only) never modifies it.
        self._lineage_schema = False
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS tasks ("
                "id TEXT PRIMARY KEY, state TEXT NOT NULL, "
                "payload TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY, "
                "task_id TEXT, payload TEXT NOT NULL, timestamp TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS idempotency ("
                "key TEXT PRIMARY KEY, task_id TEXT NOT NULL, "
                "created_at TEXT NOT NULL)"
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, check_same_thread=False)

    def save(self, task: Task, *, events: Sequence[Mapping[str, Any]] = ()) -> None:
        """Upsert ``task``; with ``events``, persist them in the **same** transaction.

        ``events`` (``AgentEvent.to_dict()`` shape, all for ``task.id``) is
        how a terminal checkpoint makes the terminal task state and its
        terminal audit events durable atomically (M2a review): either both
        are on disk or neither is. Events use ``INSERT OR IGNORE`` on their
        id, exactly like :meth:`append_event`, so the later live dispatch of
        the same events through a persistence subscriber adds no duplicate.
        """
        for event in events:
            if event.get("task_id") != task.id:
                raise ValueError("checkpoint events must belong to the saved task")
        payload = json.dumps(
            task.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":")
        )
        with self._lock, self._connect() as db:
            db.execute(
                "INSERT INTO tasks(id,state,payload,updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET "
                "state=excluded.state,payload=excluded.payload,"
                "updated_at=excluded.updated_at",
                (task.id, task.state.value, payload, task.updated_at.isoformat()),
            )
            for event in events:
                self._insert_event_row(db, event)

    @staticmethod
    def _insert_event_row(db: sqlite3.Connection, event: Mapping[str, Any]) -> None:
        db.execute(
            "INSERT OR IGNORE INTO events(id,task_id,payload,timestamp) VALUES(?,?,?,?)",
            (
                event["event_id"],
                event.get("task_id"),
                json.dumps(dict(event), ensure_ascii=False, separators=(",", ":")),
                event["timestamp"],
            ),
        )

    def bind_idempotency(self, key: str, task_id: str, created_at: str) -> bool:
        """Atomically bind an idempotency key; return False if already bound."""
        with self._lock, self._connect() as db:
            cur = db.execute(
                "INSERT OR IGNORE INTO idempotency(key,task_id,created_at) VALUES(?,?,?)",
                (key, task_id, created_at),
            )
            return cur.rowcount == 1

    def task_for_idempotency(self, key: str) -> str | None:
        with self._lock, self._connect() as db:
            row = db.execute("SELECT task_id FROM idempotency WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def get(self, task_id: str) -> Task | None:
        with self._lock, self._connect() as db:
            row = db.execute("SELECT payload FROM tasks WHERE id=?", (task_id,)).fetchone()
        return Task.model_validate(json.loads(row[0])) if row else None

    def list(self, limit: int = 100) -> list[Task]:
        limit = max(1, min(limit, 1000))
        with self._lock, self._connect() as db:
            rows = db.execute(
                "SELECT payload FROM tasks ORDER BY updated_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [Task.model_validate(json.loads(row[0])) for row in rows]

    def recover_incomplete(self) -> int:
        """Safely pause tasks left non-terminal by a process restart.

        A RUNNING step is never auto-resumed because its side effect may have
        happened immediately before the crash. Such tasks remain paused and
        require explicit inspection rather than risking duplicate effects.

        D17(a) (PHASE2_ARCHITECTURE.md §4.7): the executor never persists a
        step's RUNNING status, so every non-terminal step of every paused task
        (plain, mission or subtask) is classified from the durable event log.
        A PENDING step with any durable ``TOOL_STARTED`` becomes RUNNING (a
        legal transition), which makes ``resume`` refuse it: a started tool is
        never re-run automatically. A step interrupted while awaiting approval
        stays PENDING; resuming it requests a new approval.
        """
        changed = 0
        with self._lock, self._connect() as db:
            rows = db.execute(
                "SELECT payload FROM tasks WHERE state IN (?, ?, ?)",
                ("RUNNING", "PLANNING", "WAITING_FOR_USER"),
            ).fetchall()
            for (payload,) in rows:
                task = Task.model_validate(json.loads(payload))
                if task.is_terminal():
                    continue
                task.state = task.state.__class__.PAUSED
                task.updated_at = task.updated_at
                task.error = self._classify_recovered_steps(db, task)
                db.execute(
                    "UPDATE tasks SET state=?,payload=?,updated_at=? WHERE id=?",
                    (
                        task.state.value,
                        json.dumps(
                            task.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":")
                        ),
                        task.updated_at.isoformat(),
                        task.id,
                    ),
                )
                changed += 1
        return changed

    @staticmethod
    def _step_event_types(db: sqlite3.Connection, task_id: str) -> dict[str, set[str]]:
        """Durable event types per step_id for one task (filtered by task_id)."""
        by_step: dict[str, set[str]] = defaultdict(set)
        for (payload,) in db.execute("SELECT payload FROM events WHERE task_id=?", (task_id,)):
            try:
                event = json.loads(payload)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            step_id = event.get("step_id")
            event_type = event.get("type")
            if isinstance(step_id, str) and isinstance(event_type, str):
                by_step[step_id].add(event_type)
        return by_step

    def _classify_recovered_steps(self, db: sqlite3.Connection, task: Task) -> str:
        """Apply the §4.7 classifier to ``task`` in place; return its error text.

        Fail closed first: a CANCELLED/FAILED step inside a non-terminal task
        (an interrupted terminal checkpoint written by older code) makes the
        task inconsistent; ``resume`` refuses it and it can only be cancelled.
        """
        inconsistent_error = inconsistent_terminal_step_error(task)
        events_by_step = self._step_event_types(db, task.id)
        interrupted_error: str | None = None
        approval_error: str | None = None
        for step in task.steps:
            if step.status not in (StepStatus.PENDING, StepStatus.RUNNING):
                continue
            recovery_class = classify_step_for_recovery(
                step.status, events_by_step.get(step.id, ())
            )
            action = recovery_action(step.status, recovery_class, step.tool_name)
            if action.mark_running:
                step.transition(StepStatus.RUNNING)
            if action.error is None:
                continue
            if recovery_class is RecoveryClass.APPROVAL_INTERRUPTED:
                approval_error = approval_error or action.error
            else:
                interrupted_error = interrupted_error or action.error
        return inconsistent_error or interrupted_error or approval_error or DEFAULT_RECOVERY_ERROR

    # ------------------------------------------------------------------
    # Lineage (Phase 2 / M2a, §4.3)
    # ------------------------------------------------------------------

    def _has_lineage_schema(self, db: sqlite3.Connection) -> bool:
        if self._lineage_schema:
            return True
        row = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_lineage'"
        ).fetchone()
        self._lineage_schema = row is not None
        return self._lineage_schema

    def _ensure_lineage_schema(self, db: sqlite3.Connection) -> None:
        """Create the lineage tables lazily (``IF NOT EXISTS``) on first write."""
        if self._lineage_schema:
            return
        db.execute(
            "CREATE TABLE IF NOT EXISTS task_lineage ("
            "task_id TEXT PRIMARY KEY, "
            "kind TEXT NOT NULL CHECK (kind IN ('mission','subtask')), "
            "mission_id TEXT NOT NULL, parent_task_id TEXT, subtask_id TEXT, "
            "capability TEXT, depends_on TEXT NOT NULL DEFAULT '[]', "
            "attempt INTEGER NOT NULL DEFAULT 1, "
            "plan_revision INTEGER NOT NULL DEFAULT 1, "
            "created_at TEXT NOT NULL, "
            "UNIQUE (mission_id, subtask_id, attempt))"
        )
        db.execute("CREATE INDEX IF NOT EXISTS idx_lineage_mission ON task_lineage(mission_id)")
        db.execute(
            "CREATE TABLE IF NOT EXISTS mission_plan_revisions ("
            "mission_id TEXT NOT NULL, revision INTEGER NOT NULL, "
            "plan_json TEXT NOT NULL, reason TEXT NOT NULL, "
            "created_at TEXT NOT NULL, PRIMARY KEY (mission_id, revision))"
        )
        db.commit()
        self._lineage_schema = True

    @staticmethod
    def _insert_task_row(db: sqlite3.Connection, task: Task) -> None:
        # Plain INSERT: a lineage placeholder must never overwrite a task.
        db.execute(
            "INSERT INTO tasks(id,state,payload,updated_at) VALUES(?,?,?,?)",
            (task.id, task.state.value, _task_json(task), task.updated_at.isoformat()),
        )

    @staticmethod
    def _insert_lineage_row(db: sqlite3.Connection, lineage: TaskLineage) -> None:
        db.execute(
            f"INSERT INTO task_lineage({_LINEAGE_COLUMNS}) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                lineage.task_id,
                lineage.kind,
                lineage.mission_id,
                lineage.parent_task_id,
                lineage.subtask_id,
                lineage.capability,
                json.dumps(list(lineage.depends_on), separators=(",", ":")),
                lineage.attempt,
                lineage.plan_revision,
                lineage.created_at,
            ),
        )

    def create_mission(self, placeholder: Task) -> TaskLineage:
        """Insert a mission row and its ``lineage(kind='mission')`` atomically."""
        if placeholder.state is not TaskState.CREATED or placeholder.steps:
            raise LineageError("a mission placeholder must be CREATED with no steps")
        lineage = TaskLineage.for_mission(placeholder.id, placeholder.created_at.isoformat())
        try:
            with self._lock, self._connect() as db:
                self._ensure_lineage_schema(db)
                self._insert_task_row(db, placeholder)
                self._insert_lineage_row(db, lineage)
        except sqlite3.IntegrityError as exc:
            raise LineageError("mission id already exists") from exc
        return lineage

    @staticmethod
    def _validate_subtask_lineage(placeholder: Task, lineage: TaskLineage) -> None:
        if lineage.kind != "subtask":
            raise LineageError("create_subtask requires kind='subtask'")
        if lineage.task_id != placeholder.id:
            raise LineageError("lineage task_id must equal the placeholder id")
        if placeholder.state is not TaskState.CREATED or placeholder.steps:
            raise LineageError("a subtask placeholder must be CREATED with no steps")
        if lineage.parent_task_id != lineage.mission_id or lineage.task_id == lineage.mission_id:
            raise LineageError("subtasks are depth-1 children of their mission")
        if lineage.subtask_id is None or not _SUBTASK_ID_RE.fullmatch(lineage.subtask_id):
            raise LineageError("invalid subtask_id")
        if lineage.capability is None or not _CAPABILITY_RE.fullmatch(lineage.capability):
            raise LineageError("invalid capability")
        if len(lineage.depends_on) > _MAX_DEPENDS_ON or not all(
            _SUBTASK_ID_RE.fullmatch(dep) for dep in lineage.depends_on
        ):
            raise LineageError("invalid depends_on")
        if not 1 <= lineage.attempt <= 3 or lineage.plan_revision < 1:
            raise LineageError("invalid attempt or plan_revision")

    def create_subtask(self, placeholder: Task, lineage: TaskLineage) -> None:
        """Insert a child row and its lineage row in **one** transaction.

        Rejected (and nothing written) if the parent is not a live mission or
        (mission_id, subtask_id, attempt) already exists (§4.3, L1/L7).
        """
        self._validate_subtask_lineage(placeholder, lineage)
        with self._lock, self._connect() as db:
            if not self._has_lineage_schema(db):
                raise LineageError("parent is not a mission")
            parent = db.execute(
                "SELECT l.kind, t.state FROM task_lineage l JOIN tasks t ON t.id = l.task_id "
                "WHERE l.task_id=?",
                (lineage.mission_id,),
            ).fetchone()
            if parent is None or parent[0] != "mission":
                raise LineageError("parent is not a mission")
            if TaskState(parent[1]) in {
                TaskState.COMPLETED,
                TaskState.FAILED,
                TaskState.CANCELLED,
            }:
                raise LineageError("mission is terminal")
            try:
                self._insert_task_row(db, placeholder)
                self._insert_lineage_row(db, lineage)
            except sqlite3.IntegrityError as exc:
                db.rollback()
                raise DuplicateSubtaskError(
                    "subtask attempt already exists for this mission"
                ) from exc

    def lineage(self, task_id: str) -> TaskLineage | None:
        with self._lock, self._connect() as db:
            if not self._has_lineage_schema(db):
                return None
            row = db.execute(
                f"SELECT {_LINEAGE_COLUMNS} FROM task_lineage WHERE task_id=?", (task_id,)
            ).fetchone()
        return _lineage_from_row(row) if row else None

    def children(self, mission_id: str) -> builtins.list[TaskLineage]:
        with self._lock, self._connect() as db:
            if not self._has_lineage_schema(db):
                return []
            rows = db.execute(
                f"SELECT {_LINEAGE_COLUMNS} FROM task_lineage "
                "WHERE mission_id=? AND kind='subtask' ORDER BY created_at ASC, rowid ASC",
                (mission_id,),
            ).fetchall()
        return [_lineage_from_row(row) for row in rows]

    def save_plan_revision(
        self,
        mission_id: str,
        revision: int,
        plan: MissionPlan,
        reason: str,
        created_at: str,
    ) -> None:
        """Persist one validated ``MissionPlan`` revision (append-only)."""
        from ..orchestration.contracts import MissionPlan

        if not isinstance(plan, MissionPlan):
            raise LineageError("only a validated MissionPlan can be stored")
        if revision < 1 or not _REVISION_REASON_RE.fullmatch(reason):
            raise LineageError("invalid plan revision or reason")
        plan_json = plan.model_dump_json()
        if len(plan_json) > _MAX_PLAN_JSON_CHARS:
            raise LineageError("plan is too large")
        try:
            with self._lock, self._connect() as db:
                if not self._has_lineage_schema(db):
                    raise LineageError("parent is not a mission")
                kind = db.execute(
                    "SELECT kind FROM task_lineage WHERE task_id=?", (mission_id,)
                ).fetchone()
                if kind is None or kind[0] != "mission":
                    raise LineageError("parent is not a mission")
                db.execute(
                    "INSERT INTO mission_plan_revisions"
                    "(mission_id,revision,plan_json,reason,created_at) VALUES(?,?,?,?,?)",
                    (mission_id, revision, plan_json, reason, created_at),
                )
        except sqlite3.IntegrityError as exc:
            raise LineageError("plan revision already exists") from exc

    def plan_revisions(self, mission_id: str) -> builtins.list[PlanRevision]:
        with self._lock, self._connect() as db:
            if not self._has_lineage_schema(db):
                return []
            rows = db.execute(
                "SELECT mission_id,revision,plan_json,reason,created_at "
                "FROM mission_plan_revisions WHERE mission_id=? ORDER BY revision ASC",
                (mission_id,),
            ).fetchall()
        return [PlanRevision(r[0], int(r[1]), r[2], r[3], r[4]) for r in rows]

    def append_event(self, event: dict[str, Any]) -> None:
        with self._lock, self._connect() as db:
            self._insert_event_row(db, event)

    def events(
        self, task_id: str, limit: int = 200, after_event_id: str | None = None
    ) -> builtins.list[dict[str, Any]]:
        """Events of ``task_id`` in **durable insertion order** (M2a review).

        Ordering contract: SQLite ``rowid`` order, i.e. commit order. Writes
        are serialised (``self._lock`` + SQLite's single writer), so rowids
        grow with every committed insert and a reader can never see a later
        rowid before an earlier one. For one task this is its creation
        order: a task's events are emitted sequentially by its worker, and
        a terminal checkpoint inserts its events in build order. It does not
        depend on timestamps, so equal timestamps (fixed clock, coarse OS
        clock) keep creation order; timestamps stay in the payload as data.

        ``after_event_id`` is resolved to its rowid on every call and returns
        strictly later events, so pagination and the WebSocket re-drain never
        duplicate or skip an event. An unknown cursor still restarts from the
        first event (unchanged). Cursors are event ids, never raw rowids.
        """
        limit = max(1, min(limit, 1000))
        with self._lock, self._connect() as db:
            cursor_row = None
            if after_event_id:
                cursor_row = db.execute(
                    "SELECT rowid FROM events WHERE id=? AND task_id=?",
                    (after_event_id, task_id),
                ).fetchone()
            if cursor_row:
                rows = db.execute(
                    "SELECT payload FROM events WHERE task_id=? AND rowid > ? "
                    "ORDER BY rowid ASC LIMIT ?",
                    (task_id, cursor_row[0], limit),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT payload FROM events WHERE task_id=? ORDER BY rowid ASC LIMIT ?",
                    (task_id, limit),
                ).fetchall()
        return [json.loads(row[0]) for row in rows]
