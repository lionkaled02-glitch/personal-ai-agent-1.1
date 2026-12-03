"""M2a: persistent parent-child lineage in TaskStore (§4.3).

Tests: L1, L2, L3, L6 (= G4), L7 (store level), plan revisions, and the
write-time validation of lineage rows.
"""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
import threading
from pathlib import Path

import pytest
from agent_core import Agent
from agent_core.events import utc_now
from agent_core.orchestration.contracts import Capability, MissionPlan, SubTaskSpec
from agent_core.task_manager import (
    DuplicateSubtaskError,
    LineageError,
    TaskLineage,
    TaskManager,
    TaskStore,
)
from agent_core.tasks import StepStatus, Task, TaskState, TaskStep
from m2a_support import FixedPlanner, RecordingTool, make_agent, wait_terminal

REPO_DATA = Path(__file__).resolve().parents[3] / "data"


def _mission(store: TaskStore) -> str:
    placeholder = Task.create("mission objective", now=utc_now())
    store.create_mission(placeholder)
    return placeholder.id


def _child(
    mission_id: str, subtask_id: str = "s1", attempt: int = 1, **kwargs: object
) -> tuple[Task, TaskLineage]:
    child = Task.create(f"objective {subtask_id}", now=utc_now())
    lineage = TaskLineage.for_subtask(
        task_id=child.id,
        mission_id=mission_id,
        subtask_id=subtask_id,
        capability="research",
        created_at=child.created_at.isoformat(),
        attempt=attempt,
        **kwargs,  # type: ignore[arg-type]
    )
    return child, lineage


def _row_counts(path: Path) -> tuple[int, int]:
    with sqlite3.connect(path) as db:
        tasks = db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        lineage = db.execute("SELECT COUNT(*) FROM task_lineage").fetchone()[0]
    return int(tasks), int(lineage)


class _FailingLineageStore(TaskStore):
    """Injects a failure after the child row was inserted, inside the transaction."""

    @staticmethod
    def _insert_lineage_row(db: sqlite3.Connection, lineage: TaskLineage) -> None:
        if lineage.kind == "subtask":
            raise RuntimeError("injected failure inside the transaction")
        TaskStore._insert_lineage_row(db, lineage)


def test_create_subtask_is_atomic(tmp_path: Path) -> None:
    """L1."""
    path = tmp_path / "tasks.sqlite3"
    store = _FailingLineageStore(path)
    mission_id = _mission(store)
    before = _row_counts(path)
    child, lineage = _child(mission_id)
    with pytest.raises(RuntimeError, match="injected"):
        store.create_subtask(child, lineage)
    assert store.get(child.id) is None
    assert store.lineage(child.id) is None
    assert _row_counts(path) == before


def test_duplicate_attempt_rejected(tmp_path: Path) -> None:
    """L7 (store level): rolled back as a whole, the first child is untouched."""
    path = tmp_path / "tasks.sqlite3"
    store = TaskStore(path)
    mission_id = _mission(store)
    first, first_lineage = _child(mission_id)
    store.create_subtask(first, first_lineage)
    before = _row_counts(path)
    duplicate, duplicate_lineage = _child(mission_id)
    with pytest.raises(DuplicateSubtaskError):
        store.create_subtask(duplicate, duplicate_lineage)
    assert store.get(duplicate.id) is None
    assert _row_counts(path) == before
    retry, retry_lineage = _child(mission_id, attempt=2)
    store.create_subtask(retry, retry_lineage)
    assert [c.attempt for c in store.children(mission_id)] == [1, 2]


def test_lineage_survives_restart(tmp_path: Path) -> None:
    """L2."""
    path = tmp_path / "tasks.sqlite3"
    store = TaskStore(path)
    mission_id = _mission(store)
    a, a_lineage = _child(mission_id, "inspect")
    b, b_lineage = _child(mission_id, "edit", depends_on=("inspect",), plan_revision=2)
    b_lineage = TaskLineage.for_subtask(
        task_id=b.id,
        mission_id=mission_id,
        subtask_id="edit",
        capability="coding",
        created_at=b.created_at.isoformat(),
        depends_on=("inspect",),
        attempt=2,
        plan_revision=2,
    )
    store.create_subtask(a, a_lineage)
    store.create_subtask(b, b_lineage)
    reopened = TaskStore(path)
    assert reopened.children(mission_id) == [a_lineage, b_lineage]
    edit = reopened.children(mission_id)[1]
    assert (edit.subtask_id, edit.capability, edit.depends_on) == ("edit", "coding", ("inspect",))
    assert (edit.attempt, edit.parent_task_id, edit.plan_revision) == (2, mission_id, 2)
    mission = reopened.lineage(mission_id)
    assert mission is not None and mission.kind == "mission"
    assert mission.parent_task_id is None and mission.mission_id == mission_id


def test_agent_checkpoint_does_not_erase_lineage(tmp_path: Path) -> None:
    """L3: the child's Agent.run checkpoints replace the payload, not lineage."""
    store = TaskStore(tmp_path / "tasks.sqlite3")
    manager = TaskManager(lambda: None, store, max_workers=1)
    gate = threading.Event()
    tool = RecordingTool("alpha")
    try:
        mission_id = manager.register_mission("m")
        child_id = manager.submit_subtask(
            mission_id,
            subtask_id="s1",
            capability="research",
            objective="objective",
            depends_on=(),
            agent_factory=lambda: make_agent(
                [tool],
                FixedPlanner([("alpha", {}), ("alpha", {})], gate=gate),
                checkpoint=store.save,
            ),
        )
        before = store.lineage(child_id)
        gate.set()
        child = wait_terminal(store, child_id)
    finally:
        gate.set()
        manager.shutdown()
    assert child.state is TaskState.COMPLETED and len(child.steps) == 2
    assert store.lineage(child_id) == before
    assert before is not None and before.mission_id == mission_id


def test_create_subtask_validation(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks.sqlite3")
    mission_id = _mission(store)
    plain = Task.create("plain", now=utc_now())
    store.save(plain)
    child, lineage = _child(plain.id)
    with pytest.raises(LineageError, match="not a mission"):
        store.create_subtask(child, lineage)
    child, lineage = _child(mission_id, "BAD")
    with pytest.raises(LineageError):
        store.create_subtask(child, lineage)
    child, lineage = _child(mission_id, attempt=9)
    with pytest.raises(LineageError):
        store.create_subtask(child, lineage)
    child, lineage = _child(mission_id)
    started = child.model_copy(update={"state": TaskState.PLANNING})
    with pytest.raises(LineageError):
        store.create_subtask(started, lineage)
    terminal = store.get(mission_id)
    assert terminal is not None
    terminal.transition(TaskState.CANCELLED, now=utc_now())
    store.save(terminal)
    with pytest.raises(LineageError, match="terminal"):
        store.create_subtask(child, lineage)
    assert store.children(mission_id) == []
    with pytest.raises(LineageError):
        store.create_mission(
            Task.create("dup", now=utc_now()).model_copy(update={"id": mission_id})
        )


def _plan() -> MissionPlan:
    return MissionPlan(
        mode="single",
        subtasks=(SubTaskSpec(id="s1", capability=Capability.RESEARCH, objective="look up"),),
    )


def test_plan_revisions_append_only(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks.sqlite3")
    mission_id = _mission(store)
    now = utc_now().isoformat()
    store.save_plan_revision(mission_id, 1, _plan(), "initial", now)
    store.save_plan_revision(mission_id, 2, _plan(), "replan:tool_failed", now)
    with pytest.raises(LineageError):
        store.save_plan_revision(mission_id, 2, _plan(), "repair", now)
    with pytest.raises(LineageError):
        store.save_plan_revision(mission_id, 3, _plan(), "free text reason", now)
    with pytest.raises(LineageError):
        store.save_plan_revision("not-a-mission", 1, _plan(), "initial", now)
    with pytest.raises(LineageError):
        store.save_plan_revision(mission_id, 3, {"mode": "single"}, "initial", now)  # type: ignore[arg-type]
    revisions = TaskStore(tmp_path / "tasks.sqlite3").plan_revisions(mission_id)
    assert [(r.revision, r.reason) for r in revisions] == [
        (1, "initial"),
        (2, "replan:tool_failed"),
    ]
    assert MissionPlan.model_validate_json(revisions[0].plan_json) == _plan()


# ---------------------------------------------------------------------------
# L6 / G4: old-schema databases
# ---------------------------------------------------------------------------


def _old_schema_db(path: Path) -> None:
    """Exactly the pre-M2a schema (tasks, events, idempotency) plus one task."""
    now = utc_now()
    task = Task(
        id="old-task",
        request="Run the demo tool.",
        state=TaskState.PAUSED,
        created_at=now,
        updated_at=now,
        steps=[
            TaskStep(
                id="step-1",
                tool_name="demo_tool",
                description="Run the demo tool",
                input={"message": "hello"},
            )
        ],
    )
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE tasks (id TEXT PRIMARY KEY, state TEXT NOT NULL, "
            "payload TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        db.execute(
            "CREATE TABLE events (id TEXT PRIMARY KEY, task_id TEXT, "
            "payload TEXT NOT NULL, timestamp TEXT NOT NULL)"
        )
        db.execute(
            "CREATE TABLE idempotency (key TEXT PRIMARY KEY, task_id TEXT NOT NULL, "
            "created_at TEXT NOT NULL)"
        )
        db.execute(
            "INSERT INTO tasks VALUES (?,?,?,?)",
            (task.id, task.state.value, task.model_dump_json(), now.isoformat()),
        )


def test_old_schema_db_compatible(tmp_path: Path) -> None:
    """L6 = G4: opens, lists and resumes as before; new tables created lazily.

    Opening, listing, recovering and resuming plain tasks never adds the
    lineage tables; they appear only with the first mission write.
    """
    path = tmp_path / "old.sqlite3"
    _old_schema_db(path)
    old_tables = _tables(path)
    store = TaskStore(path)
    assert [t.id for t in store.list()] == ["old-task"]
    assert store.lineage("old-task") is None
    assert store.children("old-task") == []
    assert store.plan_revisions("old-task") == []
    store.recover_incomplete()
    manager = TaskManager(
        lambda: Agent.create_demo(workspace_root=tmp_path / "workspace"), store, max_workers=1
    )
    try:
        assert manager.resume("old-task") is True
        resumed = wait_terminal(store, "old-task")
    finally:
        manager.shutdown()
    assert resumed.state is TaskState.COMPLETED
    assert resumed.steps[0].status is StepStatus.COMPLETED
    assert _tables(path) == old_tables  # plain usage never changes the schema
    _mission(store)
    assert {"task_lineage", "mission_plan_revisions"} <= _tables(path)
    assert {"task_lineage", "mission_plan_revisions"}.isdisjoint(old_tables)


def _tables(path: Path) -> set[str]:
    with sqlite3.connect(path) as db:
        return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_repository_data_db_opens_on_a_copy_and_stays_byte_identical(tmp_path: Path) -> None:
    original = REPO_DATA / "tasks.sqlite3"
    if not original.exists():
        pytest.skip("repository data/tasks.sqlite3 not present")
    digest = hashlib.sha256(original.read_bytes()).hexdigest()
    copy = tmp_path / "tasks.sqlite3"
    shutil.copyfile(original, copy)
    store = TaskStore(copy)
    store.list()
    for task in store.list():
        assert store.lineage(task.id) is None
    assert hashlib.sha256(original.read_bytes()).hexdigest() == digest
    # Opening and reading (what `import api` does at startup) leaves even the
    # copy byte-identical: no lineage tables are created on open.
    assert hashlib.sha256(copy.read_bytes()).hexdigest() == digest
