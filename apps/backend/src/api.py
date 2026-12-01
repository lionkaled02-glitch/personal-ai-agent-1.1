"""FastAPI application for the task manager.

The API exposes bounded task submission/status/events. It does not expose an
arbitrary shell, Python execution endpoint, or raw filesystem endpoint.

Security baseline (Phase 0):

- Optional bearer-token authentication via the ``API_AUTH_TOKEN`` env var
  (read here, never in ``Settings``, which stays secret-free). When set,
  every non-public route requires ``Authorization: Bearer <token>``; the
  WebSocket additionally accepts ``?token=`` because browsers cannot set
  headers on a WebSocket handshake.
- Without a token, browser requests (those carrying ``Origin``/``Referer``)
  must be same-origin. This blocks cross-site request forgery and
  cross-site WebSocket event eavesdropping while leaving non-browser
  clients (curl, scripts) unaffected.
- No CORS policy is registered: cross-origin XHR stays blocked by the
  browser default. The app is a local, single-user trust model.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from agent_core import Agent, ApprovalBroker, Settings, TaskState, build_gateway
from agent_core.browser.playwright_provider import PlaywrightBrowserProvider
from agent_core.computer.windows import WindowsComputerProvider
from agent_core.document_tools._common import load_document
from agent_core.documents.chunking import chunk_document
from agent_core.documents.sqlite_retrieval import SQLiteKnowledgeStore
from agent_core.permissions import ApprovalRequest
from agent_core.task_manager import TaskManager, TaskStore, WorkerRuntime
from agent_core.workspace import Workspace
from creation_agent import CreationService, ScriptRequest
from fastapi import FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.types import ASGIApp, Receive, Scope, Send

# Routes reachable without authentication: the UI shell, health probes and
# the auth indicator itself (it reveals no secrets).
_PUBLIC_PATHS = frozenset({"/", "/health", "/auth/status"})
_LOOPBACK_HOSTS = frozenset({"localhost", "::1"})


class TaskRequest(BaseModel):
    request: str = Field(min_length=1, max_length=20_000)
    resource_keys: list[str] = Field(default_factory=list, max_length=16)


class TaskResponse(BaseModel):
    task_id: str


def _header(scope: Scope, name: str) -> str | None:
    target = name.encode("ascii")
    for key, value in scope.get("headers") or ():
        if key.lower() == target:
            decoded: str = value.decode("latin-1")
            return decoded
    return None


def _netloc(value: str) -> str | None:
    """Lowercased ``host[:port]`` of an Origin/Referer URL, or None."""
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    return parts.netloc.lower() or None


def _host_only(netloc: str) -> str:
    """Hostname from ``host[:port]`` or ``[ipv6]:port``."""
    if netloc.startswith("["):
        return netloc[1:].split("]", 1)[0]
    return netloc.split(":", 1)[0]


def _is_loopback(netloc: str) -> bool:
    host = _host_only(netloc)
    return host in _LOOPBACK_HOSTS or host.startswith("127.")


def _same_origin(origin_netloc: str, host_netloc: str) -> bool:
    if origin_netloc == host_netloc:
        return True
    # Local dev often serves the UI and API on different loopback ports;
    # loopback-to-loopback is still first-party.
    return _is_loopback(origin_netloc) and _is_loopback(host_netloc)


def _cross_origin_reason(scope: Scope) -> str | None:
    """Return a reason string when a browser request is cross-origin."""
    host = (_header(scope, "host") or "").lower()
    if not host:
        return "cross-origin request blocked"
    origin = _header(scope, "origin")
    if origin is not None:
        origin_netloc = _netloc(origin)
        if origin_netloc is None or not _same_origin(origin_netloc, host):
            return "cross-origin request blocked"
        return None
    referer = _header(scope, "referer")
    if referer is not None:
        referer_netloc = _netloc(referer)
        if referer_netloc is None or not _same_origin(referer_netloc, host):
            return "cross-origin request blocked"
    return None


def _bearer_authorized(scope: Scope, token: str) -> bool:
    header = _header(scope, "authorization")
    if header is None or not header.startswith("Bearer "):
        return False
    supplied = header[len("Bearer ") :].encode("utf-8")
    return hmac.compare_digest(supplied, token.encode("utf-8"))


def _websocket_authorized(scope: Scope, token: str) -> bool:
    # Browsers cannot set headers on a WebSocket handshake; accept ?token=.
    query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
    supplied = (query.get("token") or [None])[0]
    if supplied is None:
        header = _header(scope, "authorization")
        if header is not None and header.startswith("Bearer "):
            supplied = header[len("Bearer ") :]
    if supplied is None:
        return False
    return hmac.compare_digest(supplied.encode("utf-8"), token.encode("utf-8"))


def _http_problem(scope: Scope, token: str | None) -> tuple[int, str] | None:
    if token is not None:
        if not _bearer_authorized(scope, token):
            return (401, "not authenticated")
        # A valid token also satisfies the origin policy so proxied or
        # scripted integrations keep working.
        return None
    reason = _cross_origin_reason(scope)
    return (403, reason) if reason is not None else None


def _websocket_problem(scope: Scope, token: str | None) -> str | None:
    if token is not None:
        if not _websocket_authorized(scope, token):
            return "not authenticated"
        return None
    return _cross_origin_reason(scope)


async def _send_json(
    send: Send,
    status: int,
    payload: dict[str, object],
    extra_headers: Iterable[tuple[bytes, bytes]] = (),
) -> None:
    body = json.dumps(payload).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
        *extra_headers,
    ]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class _SecurityMiddleware:
    """ASGI middleware applying token auth and browser origin policy.

    Runs for both HTTP and WebSocket scopes. Public paths (``_PUBLIC_PATHS``)
    are always reachable; WebSocket rejections are sent as a close-before-
    accept so the handshake never completes.
    """

    def __init__(self, app: ASGIApp, token: str | None = None) -> None:
        self._app = app
        self._token = token or None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope_type = scope.get("type")
        if scope_type == "http":
            if scope.get("path") in _PUBLIC_PATHS:
                await self._app(scope, receive, send)
                return
            problem = _http_problem(scope, self._token)
            if problem is not None:
                status, detail = problem
                await _send_json(
                    send,
                    status,
                    {"detail": detail},
                    extra_headers=((b"www-authenticate", b"Bearer"),) if status == 401 else (),
                )
                return
        elif scope_type == "websocket":
            reason = _websocket_problem(scope, self._token)
            if reason is not None:
                await send({"type": "websocket.close", "code": 1008, "reason": reason[:120]})
                return
        await self._app(scope, receive, send)


# Sentinel: distinguish "read API_AUTH_TOKEN from the environment" from an
# explicitly disabled token (auth_token=None or "").
_UNSET: object = object()


def create_app(
    agent_factory: Callable[[], Agent] | None = None,
    store_path: Path | None = None,
    auth_token: str | object | None = _UNSET,
) -> FastAPI:
    if auth_token is _UNSET:
        auth_token = os.environ.get("API_AUTH_TOKEN", "")
    token: str | None = auth_token.strip() if isinstance(auth_token, str) else ""
    token = token or None
    settings = Settings.from_env()
    broker = ApprovalBroker(settings.approval_timeout_s, settings.approval_max_pending)
    store = TaskStore(store_path or (settings.workspace_root.parent / "tasks.sqlite3"))
    store.recover_incomplete()

    def approval_callback(request: ApprovalRequest) -> bool:
        # Mirror the approval wait into the durable task view so the UI can
        # show WAITING_FOR_USER while the worker is safely blocked.
        task = store.get(request.task_id)
        if task is not None and not task.is_terminal():
            try:
                task.transition(TaskState.WAITING_FOR_USER, now=task.updated_at)
                store.save(task)
            except Exception:
                pass
        approved = broker.request(request)
        task = store.get(request.task_id)
        if approved and task is not None and not task.is_terminal():
            try:
                task.transition(TaskState.RUNNING, now=task.updated_at)
                store.save(task)
            except Exception:
                pass
        return approved

    workspace = Workspace.from_settings(settings)
    knowledge_store = SQLiteKnowledgeStore(
        settings.data_root / "knowledge.sqlite3",
    )
    computer_provider = None
    browser_provider = None
    if settings.computer_provider == "windows":
        computer_provider = WindowsComputerProvider()
    if settings.browser_provider == "playwright":
        browser_provider = PlaywrightBrowserProvider()
        browser_provider.launch()

    if agent_factory is None:

        def agent_factory() -> Agent:
            gateway = build_gateway(settings)
            return Agent.create_configured(
                settings=settings,
                gateway=gateway,
                approval=approval_callback,
                checkpoint=store.save,
                computer_provider=computer_provider,
                browser_provider=browser_provider,
                knowledge_store=knowledge_store,
            )

    manager = TaskManager(agent_factory, store, approval_broker=broker)
    worker = WorkerRuntime(manager, max_workers=4)
    worker.start()
    creation = CreationService()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        yield
        worker.shutdown(wait=True)
        if browser_provider is not None:
            browser_provider.close_browser()
        knowledge_store.close()

    app = FastAPI(title="Personal AI Agent", version="1.0.0", lifespan=lifespan)
    app.add_middleware(_SecurityMiddleware, token=token)
    app.state.task_manager = manager
    app.state.approval_broker = broker
    app.state.worker_runtime = worker
    app.state.knowledge_store = knowledge_store
    app.state.computer_provider = computer_provider
    app.state.browser_provider = browser_provider
    app.state.auth_required = token is not None

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(Path(__file__).resolve().parents[2] / "frontend" / "index.html")

    @app.get("/capabilities")
    def capabilities() -> dict[str, Any]:
        return {
            "model_provider": settings.model_provider,
            "computer": settings.computer_provider or "none",
            "browser": settings.browser_provider or "none",
            "persistent_memory": True,
            "persistent_knowledge": True,
            "voice_transport": "provider-neutral",
            "creation": True,
        }

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/auth/status")
    def auth_status() -> dict[str, bool]:
        """Whether this deployment requires a bearer token (no secret leaks)."""
        return {"auth_required": token is not None}

    @app.post("/documents/index")
    def index_document(path: str) -> dict[str, Any]:
        try:
            document, _ = load_document(workspace, path, knowledge_store.limits)
            result = chunk_document(document, knowledge_store.limits)
            knowledge_store.add_document(document, result.chunks)
            return {
                "document_id": document.document_id,
                "source_path": document.source_path,
                "chunks": len(result.chunks),
                "truncated": document.truncated or result.truncated,
            }
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/documents/search")
    def search_documents(q: str, limit: int = 10) -> list[dict[str, Any]]:
        limit = max(1, min(limit, knowledge_store.limits.max_search_results))
        try:
            hits = knowledge_store.search(q, limit=limit)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return [
            {
                "chunk_id": hit.chunk.chunk_id,
                "document_id": hit.chunk.document_id,
                "title": hit.document_title,
                "score": hit.score,
                "text": hit.chunk.text,
                "location": hit.chunk.location,
            }
            for hit in hits
        ]

    @app.post("/creation/script")
    def create_script(payload: ScriptRequest) -> dict[str, Any]:
        return creation.create_script(payload).model_dump(mode="json")

    @app.post("/creation/storyboard")
    def create_storyboard(payload: ScriptRequest, scenes: int = 5) -> dict[str, Any]:
        script = creation.create_script(payload)
        return creation.storyboard(script, scenes=scenes).model_dump(mode="json")

    @app.get("/approvals")
    def list_approvals() -> list[dict[str, Any]]:
        return [
            {
                "task_id": item.request.task_id,
                "step_id": item.request.step_id,
                "tool_name": item.request.tool_name,
                "permission_level": item.request.permission_level.name,
                "reason": item.request.reason,
            }
            for item in broker.list_pending()
        ]

    @app.post("/approvals/{task_id}/{step_id}")
    def decide_approval(task_id: str, step_id: str, approved: bool) -> dict[str, bool]:
        if manager.get(task_id) is None:
            raise HTTPException(status_code=404, detail="task not found")
        if not broker.decide(task_id, step_id, approved):
            raise HTTPException(status_code=409, detail="approval is no longer pending")
        return {"approved": approved}

    @app.post("/tasks", response_model=TaskResponse, status_code=202)
    def create_task(
        payload: TaskRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> TaskResponse:
        if idempotency_key is not None:
            idempotency_key = idempotency_key.strip() or None
            if idempotency_key is not None and len(idempotency_key) > 200:
                raise HTTPException(status_code=400, detail="Idempotency-Key is too long")
        try:
            return TaskResponse(
                task_id=worker.submit_with_resources(
                    payload.request,
                    resource_keys=payload.resource_keys,
                    idempotency_key=idempotency_key,
                )
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/worker/status")
    def worker_status() -> dict[str, Any]:
        return worker.snapshot().__dict__

    @app.get("/tasks")
    def list_tasks(limit: int = 100) -> list[dict[str, Any]]:
        return [task.model_dump(mode="json") for task in manager.list(limit)]

    @app.get("/tasks/{task_id}")
    def get_task(task_id: str) -> dict[str, Any]:
        task = manager.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="task not found")
        return task.model_dump(mode="json")

    @app.post("/tasks/{task_id}/resume")
    def resume_task(task_id: str) -> dict[str, bool]:
        if manager.get(task_id) is None:
            raise HTTPException(status_code=404, detail="task not found")
        if not manager.resume(task_id):
            raise HTTPException(
                status_code=409,
                detail="task is not resumable: it is not paused, is already "
                "running, or was interrupted mid-step",
            )
        return {"resumed": True}

    @app.post("/tasks/{task_id}/cancel")
    def cancel_task(task_id: str) -> dict[str, bool]:
        if manager.get(task_id) is None:
            raise HTTPException(status_code=404, detail="task not found")
        if not manager.cancel(task_id):
            raise HTTPException(status_code=409, detail="task already started or finished")
        return {"cancelled": True}

    @app.get("/tasks/{task_id}/events")
    def get_events(
        task_id: str, limit: int = 200, after_event_id: str | None = None
    ) -> list[dict[str, Any]]:
        if manager.get(task_id) is None:
            raise HTTPException(status_code=404, detail="task not found")
        return manager.events(task_id, limit, after_event_id)

    @app.websocket("/ws/tasks/{task_id}")
    async def task_events(websocket: WebSocket, task_id: str) -> None:
        await websocket.accept()
        if manager.get(task_id) is None:
            await websocket.close(code=1008, reason="task not found")
            return
        # Cursor pagination: keep draining pages via after_event_id so tasks
        # with more events than one page never lose events (the old code
        # re-read only the first 200 events and silently dropped the rest).
        cursor: str | None = None
        page_size = 200
        try:
            while True:
                while True:
                    events = manager.events(task_id, page_size, after_event_id=cursor)
                    if not events:
                        break
                    for event in events:
                        await websocket.send_json(event)
                    next_cursor = events[-1].get("event_id")
                    if not isinstance(next_cursor, str):
                        # append_event always persists event_id; this is a
                        # fail-closed guard against cursor spin.
                        await websocket.close(code=1011, reason="malformed event stream")
                        return
                    cursor = next_cursor
                    if len(events) < page_size:
                        break
                task = manager.get(task_id)
                if task is not None and task.is_terminal():
                    # Terminal state is checkpointed just before the final
                    # lifecycle event is appended; re-drain once so a task
                    # that just finished cannot lose its trailing event.
                    tail = manager.events(task_id, page_size, after_event_id=cursor)
                    if tail:
                        for event in tail:
                            await websocket.send_json(event)
                        next_cursor = tail[-1].get("event_id")
                        if not isinstance(next_cursor, str):
                            await websocket.close(code=1011, reason="malformed event stream")
                            return
                        cursor = next_cursor
                        continue
                    await websocket.send_json({"type": "TASK_STREAM_COMPLETE", "task_id": task_id})
                    return
                await asyncio.sleep(0.25)
        except WebSocketDisconnect:
            return

    return app


app = create_app()
