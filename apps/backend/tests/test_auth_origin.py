"""Phase 0 security baseline: bearer-token auth and browser origin policy.

Covers the two enforcement modes of ``_SecurityMiddleware``:

- token mode (``API_AUTH_TOKEN`` set / ``auth_token=...`` passed to
  ``create_app``): every non-public route requires ``Authorization:
  Bearer <token>``; the WebSocket accepts ``?token=``.
- origin mode (no token): browser requests carrying ``Origin``/``Referer``
  must be same-origin; non-browser clients are unaffected.

Every route group touched by the Phase 0 review is exercised: tasks,
approvals, documents, capabilities and the WebSocket stream.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from agent_core import Agent
from fastapi import FastAPI, WebSocketDisconnect
from fastapi.testclient import TestClient

from apps.backend.src.api import _cross_origin_reason, _netloc, _same_origin, create_app

TOKEN = "test-token-3f9a"


def _demo_app(tmp_path: Path, **kwargs: object) -> FastAPI:
    return create_app(
        lambda: Agent.create_demo(workspace_root=tmp_path / "workspace"),
        tmp_path / "tasks.sqlite3",
        **kwargs,
    )


# ---------------------------------------------------------------------------
# Unit tests: origin helpers
# ---------------------------------------------------------------------------


def test_netloc_parses_origins() -> None:
    assert _netloc("https://example.com") == "example.com"
    assert _netloc("http://localhost:3000") == "localhost:3000"
    assert _netloc("http://[::1]:8765") == "[::1]:8765"
    assert _netloc("null") is None  # sandboxed opaque origin


def test_same_origin_rules() -> None:
    assert _same_origin("localhost:8000", "localhost:8000")
    assert _same_origin("example.com", "example.com")
    # Local dev UI/API on different loopback ports are first-party.
    assert _same_origin("localhost:3000", "localhost:8000")
    assert _same_origin("127.0.0.1:5173", "127.0.0.1:8765")
    assert _same_origin("127.0.0.1:8765", "localhost:8765")
    # Cross-site pairings are never same-origin.
    assert not _same_origin("evil.example", "localhost:8765")
    assert not _same_origin("localhost:8765", "evil.example")
    assert not _same_origin("evil.example", "app.example")


def test_cross_origin_reason_http_scope() -> None:
    def scope(headers: list[tuple[bytes, bytes]]) -> dict[str, object]:
        return {"headers": [(b"host", b"app.example:8765"), *headers]}

    assert _cross_origin_reason(scope([(b"origin", b"https://app.example:8765")])) is None
    assert _cross_origin_reason(scope([(b"origin", b"https://evil.example")])) is not None
    assert _cross_origin_reason(scope([(b"referer", b"https://evil.example/x")])) is not None
    # No Origin/Referer: non-browser client (curl, script) -> allowed.
    assert _cross_origin_reason(scope([])) is None
    # Opaque Origin ("null") is treated as cross-site.
    assert _cross_origin_reason(scope([(b"origin", b"null")])) is not None


# ---------------------------------------------------------------------------
# Token mode
# ---------------------------------------------------------------------------


def test_token_mode_protects_api_routes(tmp_path: Path) -> None:
    app = _demo_app(tmp_path, auth_token=TOKEN)
    with TestClient(app) as client:
        # Public routes stay open: UI shell, health, auth indicator.
        assert client.get("/").status_code == 200
        assert client.get("/health").json() == {"status": "ok"}
        assert client.get("/auth/status").json() == {"auth_required": True}

        # Every reviewed API surface requires the bearer token.
        for method, url in [
            ("get", "/tasks"),
            ("get", "/capabilities"),
            ("get", "/approvals"),
            ("get", "/worker/status"),
            ("get", "/documents/search?q=alpha"),
        ]:
            response = getattr(client, method)(url)
            assert response.status_code == 401, url
            assert response.headers.get("www-authenticate") == "Bearer"
        # State-changing routes are blocked without the token (CSRF surface).
        assert client.post("/tasks", json={"request": "x"}).status_code == 401
        assert client.post("/documents/index?path=a.txt").status_code == 401
        assert client.post("/approvals/t/s?approved=true").status_code == 401
        assert client.post("/tasks/t/cancel").status_code == 401
        assert client.post("/tasks/t/resume").status_code == 401

        # Wrong token rejected, correct token accepted.
        wrong = client.get("/tasks", headers={"Authorization": "Bearer wrong"})
        assert wrong.status_code == 401
        ok = client.get("/tasks", headers={"Authorization": f"Bearer {TOKEN}"})
        assert ok.status_code == 200

        # Task creation works end-to-end with the token.
        created = client.post(
            "/tasks",
            headers={"Authorization": f"Bearer {TOKEN}"},
            json={"request": "Run the demo tool."},
        )
        assert created.status_code == 202


def test_token_read_from_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_AUTH_TOKEN", "env-secret")
    app = create_app(store_path=tmp_path / "tasks.sqlite3")
    with TestClient(app) as client:
        assert client.get("/auth/status").json() == {"auth_required": True}
        assert client.get("/tasks").status_code == 401
        authed = client.get("/tasks", headers={"Authorization": "Bearer env-secret"})
        assert authed.status_code == 200


def test_explicit_no_token_overrides_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("API_AUTH_TOKEN", "env-secret")
    app = create_app(store_path=tmp_path / "tasks.sqlite3", auth_token="")
    with TestClient(app) as client:
        assert client.get("/auth/status").json() == {"auth_required": False}
        assert client.get("/tasks").status_code == 200


# ---------------------------------------------------------------------------
# Origin mode (no token): same-origin for browsers, open for non-browsers
# ---------------------------------------------------------------------------


def test_origin_mode_blocks_cross_site_browsers(tmp_path: Path) -> None:
    app = _demo_app(tmp_path, auth_token="")
    with TestClient(app) as client:
        assert client.get("/auth/status").json() == {"auth_required": False}

        evil = {"Origin": "https://evil.example"}
        assert client.post("/tasks", json={"request": "x"}, headers=evil).status_code == 403
        assert client.get("/tasks", headers=evil).status_code == 403
        assert client.post("/approvals/t/s?approved=true", headers=evil).status_code == 403
        referer = {"Referer": "https://evil.example/p"}
        assert client.get("/documents/search?q=a", headers=referer).status_code == 403
        # Opaque origins are cross-site too.
        opaque = {"Origin": "null"}
        assert client.post("/tasks", json={"request": "x"}, headers=opaque).status_code == 403
        # The UI shell and health probe stay reachable for browsers.
        assert client.get("/", headers=evil).status_code == 200
        assert client.get("/health", headers=evil).status_code == 200

        # Same-origin browser requests pass.
        same = {"Origin": "http://testserver"}
        assert client.post("/tasks", json={"request": "x"}, headers=same).status_code == 202

        # Non-browser clients (no Origin/Referer) are unaffected.
        assert client.get("/tasks").status_code == 200


def test_origin_mode_websocket_policy(tmp_path: Path) -> None:
    app = _demo_app(tmp_path, auth_token="")
    with TestClient(app) as client:
        # Cross-site WebSocket handshakes are rejected before the route runs.
        with (
            pytest.raises(WebSocketDisconnect),
            client.websocket_connect(
                "/ws/tasks/whatever", headers={"Origin": "https://evil.example"}
            ),
        ):
            pass
        # Unknown task still closed politely after an allowed handshake.
        url = "/ws/tasks/missing"
        with client.websocket_connect(url, headers={"Origin": "http://testserver"}) as ws:
            message = ws.receive()
            assert message["type"] == "websocket.close"
            assert message["code"] == 1008


# ---------------------------------------------------------------------------
# Token mode: WebSocket
# ---------------------------------------------------------------------------


def test_token_mode_websocket_requires_token(tmp_path: Path) -> None:
    app = _demo_app(tmp_path, auth_token=TOKEN)
    auth = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(app) as client:
        # No token -> handshake rejected (close before accept).
        with (
            pytest.raises(WebSocketDisconnect),
            client.websocket_connect("/ws/tasks/whatever"),
        ):
            pass
        # Wrong token -> rejected.
        with (
            pytest.raises(WebSocketDisconnect),
            client.websocket_connect("/ws/tasks/whatever?token=wrong"),
        ):
            pass
        # A valid task with ?token= streams events to completion.
        created = client.post("/tasks", headers=auth, json={"request": "Run the demo tool."})
        task_id = created.json()["task_id"]
        for _ in range(200):
            task = client.get(f"/tasks/{task_id}", headers=auth).json()
            if task["state"] in {"COMPLETED", "FAILED", "CANCELLED"}:
                break
            time.sleep(0.01)
        assert task["state"] == "COMPLETED"

        with client.websocket_connect(f"/ws/tasks/{task_id}?token={TOKEN}") as ws:
            completed = False
            for _ in range(2000):
                message = ws.receive()
                if message["type"] != "websocket.send":
                    break
                payload = json.loads(message["text"])
                if payload.get("type") == "TASK_STREAM_COMPLETE":
                    completed = True
                    break
            assert completed, "stream never completed with a valid token"
