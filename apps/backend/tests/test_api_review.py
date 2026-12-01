"""Phase 0 review coverage: approval and document endpoints.

Approval endpoints: pending-list shape, unknown-task 404, unknown-step 409,
and a full list -> decide round trip through the durable broker.

Document endpoints: workspace confinement (traversal and absolute paths
rejected, no host-path or content leakage in errors), successful
index/search flow, and the search result limit clamp.
"""

from __future__ import annotations

from pathlib import Path
from threading import Thread
from time import sleep

import pytest
from agent_core import Agent
from agent_core.permissions import ApprovalRequest, PermissionLevel
from fastapi.testclient import TestClient

from apps.backend.src.api import create_app


def test_approval_endpoints_list_decide_and_errors(tmp_path: Path) -> None:
    app = create_app(
        lambda: Agent.create_demo(workspace_root=tmp_path / "workspace"),
        tmp_path / "tasks.sqlite3",
        auth_token="",
    )
    with TestClient(app) as client:
        assert client.get("/approvals").json() == []

        # Unknown task -> 404 (before touching the broker).
        missing = client.post("/approvals/no-such-task/step-1?approved=true")
        assert missing.status_code == 404

        # Known task with nothing pending -> 409.
        created = client.post("/tasks", json={"request": "Run the demo tool."})
        task_id = created.json()["task_id"]
        for _ in range(200):
            task = client.get(f"/tasks/{task_id}").json()
            if task["state"] in {"COMPLETED", "FAILED", "CANCELLED"}:
                break
            sleep(0.01)
        stale = client.post(f"/approvals/{task_id}/ghost-step?approved=true")
        assert stale.status_code == 409

        # Full round trip: a worker registers an approval, the API lists it
        # with the documented shape, then a decision releases the worker.
        broker = app.state.approval_broker
        results: list[bool] = []
        request = ApprovalRequest(
            task_id=task_id,
            step_id="step-42",
            tool_name="write_text_file",
            permission_level=PermissionLevel.MEDIUM,
            reason="write a report file",
        )
        worker = Thread(target=lambda: results.append(broker.request(request)), daemon=True)
        worker.start()
        pending: list[dict[str, object]] = []
        for _ in range(200):
            pending = client.get("/approvals").json()
            if pending:
                break
            sleep(0.01)
        assert len(pending) == 1
        assert pending[0] == {
            "task_id": task_id,
            "step_id": "step-42",
            "tool_name": "write_text_file",
            "permission_level": "MEDIUM",
            "reason": "write a report file",
        }

        decided = client.post(f"/approvals/{task_id}/step-42?approved=true")
        assert decided.status_code == 200
        assert decided.json() == {"approved": True}
        worker.join(timeout=2)
        assert results == [True]
        assert client.get("/approvals").json() == []

        # A second decision for the same step is now stale -> 409.
        again = client.post(f"/approvals/{task_id}/step-42?approved=false")
        assert again.status_code == 409


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Point the app's workspace and durable data at tmp_path."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("WORKSPACE_ROOT", str(workspace))
    monkeypatch.setenv("DATA_ROOT", str(tmp_path / "data"))
    return workspace, tmp_path / "data"


def test_document_endpoints_are_workspace_confined(isolated_env: tuple[Path, Path]) -> None:
    workspace, _ = isolated_env
    (workspace / "note.txt").write_text("alpha persistent knowledge", encoding="utf-8")
    (workspace.parent / "secret.txt").write_text("TOP SECRET OUTSIDE WORKSPACE", encoding="utf-8")

    app = create_app(store_path=workspace.parent / "tasks.sqlite3", auth_token="")
    with TestClient(app) as client:
        # Happy path: index a workspace file, then retrieve it via search.
        indexed = client.post("/documents/index", params={"path": "note.txt"})
        assert indexed.status_code == 200
        assert indexed.json()["chunks"] >= 1
        hits = client.get("/documents/search", params={"q": "alpha"}).json()
        assert hits, "indexed document was not searchable"
        assert "alpha persistent knowledge" in hits[0]["text"]
        # No host path ever leaks out of the endpoint.
        assert (
            str(workspace.parent) not in client.get("/documents/search", params={"q": "alpha"}).text
        )

        # The search limit is clamped to the configured maximum (10).
        bounded = client.get("/documents/search", params={"q": "alpha", "limit": 99_999})
        assert len(bounded.json()) <= 10

        # Traversal out of the workspace is rejected, and neither the
        # secret content nor the host path appears in the error.
        traversal = client.post("/documents/index", params={"path": "../secret.txt"})
        assert traversal.status_code == 400
        detail = traversal.json()["detail"]
        assert "TOP SECRET" not in detail
        assert str(workspace.parent) not in detail

        # Absolute paths are rejected by the same boundary.
        absolute = client.post("/documents/index", params={"path": str(workspace / "note.txt")})
        assert absolute.status_code == 400
        assert "absolute paths are not allowed" in absolute.json()["detail"]


def test_document_search_requires_query(isolated_env: tuple[Path, Path]) -> None:
    app = create_app(store_path=isolated_env[1] / "tasks.sqlite3", auth_token="")
    with TestClient(app) as client:
        # FastAPI request validation rejects a missing `q` (422) before the
        # handler runs — no unbounded empty-query scan.
        assert client.get("/documents/search").status_code == 422
