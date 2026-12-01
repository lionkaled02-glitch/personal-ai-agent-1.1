# NOVA AUTONOMOUS — Phase 0 Baseline Report

Branch: `arena/479d1605-personal-ai-agent-1-1` (based on `2fa77ba` of `main`)
Environment: Python 3.11.2, Linux, fresh venv installed from `requirements-dev.txt`, offline tests only.

---

## 1. Reproducible baseline commands

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt   # includes test-only deps (see §2)

.venv/bin/python -m pytest                      # all four suites, one command
.venv/bin/mypy                                  # strict type check
.venv/bin/ruff check .                          # lint
.venv/bin/ruff format --check .                 # format
.venv/bin/python -m compileall -q packages apps services
```

Start the server (loopback only — never bind publicly without a token):

```bash
.venv/bin/python -m uvicorn apps.backend.src.api:app --host 127.0.0.1 --port 8000
# with authentication:
API_AUTH_TOKEN=<long-random> .venv/bin/python -m uvicorn apps.backend.src.api:app --host 127.0.0.1 --port 8000
```

---

## 2. Test results: before vs. after

### Before (base commit, fresh environment)

| Run | Result | Notes |
| --- | --- | --- |
| `pytest` (default testpaths) | **collection ERROR** | `starlette 1.10` TestClient requires `httpx2`, not declared anywhere |
| `pytest` after adding `httpx2` | **901 passed, 23 failed, 7 skipped** | all 23 failures = missing optional extras (`agent-core[docs]`, `[media-image]`) that the previous build environment had installed but nothing declared |
| `pytest services/worker/tests` | **collection ERROR** | `services/worker/src` not on import path; worker suite not in `testpaths` |
| `pytest packages/creation-agent/tests` | 3 passed | suite not in `testpaths`, so the default run never executed it |
| `mypy` | **aborted**: 2 errors, 0 files checked | duplicate module names (`src.api` vs `apps.backend.src.api`) prevented checking entirely; the real strict-error backlog was invisible |
| `ruff check .` / `compileall` | PASS / PASS | |

### After (this change set)

| Run | Result |
| --- | --- |
| `pytest` (agent-core + creation-agent + backend + worker, one command) | **956 passed, 4 skipped** |
| `mypy` (strict) | **Success: no issues in 200 source files** |
| `ruff check .` | **All checks passed** |
| `ruff format --check .` | **223 files already formatted** |
| `compileall` | **PASS** |

Test accounting: 901 → 956 = +23 new Phase 0 regression tests (8
cancellation/resume/recovery, 9 auth/origin/WebSocket policy, 3 WebSocket
pagination, 3 approval/document endpoint review tests) + 6 previously
unwired tests now running (3 creation-agent, 3 worker). The 4 skips are
opt-in by design: `openai` extra (×3) and one live API test (`OPENAI_API_KEY`
unset). No test was removed, weakened, or marked skip to pass.

Real-server smoke test (uvicorn, loopback only, isolated `DATA_ROOT`):
cross-site HTTP → 403; cross-site WebSocket upgrade → HTTP 403; same-origin
and no-Origin (curl) → 200/stream to `TASK_STREAM_COMPLETE`; token mode →
401 without/with wrong token, 200 with `Bearer`, `/health` exempt.

---

## 3. Changes made (and why)

### 3.1 Security: authentication + browser-origin protection *(tasks 3, 4)*

Model chosen in review: **optional bearer token + same-origin policy** (no
CORS additions, UI token prompt enabled).

- **`API_AUTH_TOKEN` (env, read only in the backend).** When set, every route
  except `/`, `/health`, `/auth/status` requires `Authorization: Bearer …`
  (constant-time compare, `401` + `WWW-Authenticate` on failure). WebSocket
  accepts `?token=` (browsers cannot set WS headers). `Settings` stays
  secret-free per SECURITY.md §2.
- **No token (default local mode):** requests with `Origin`/`Referer` must be
  same-origin versus `Host` (loopback↔loopback on different ports allowed;
  `Origin: null` = cross-site). Blocks cross-site CSRF and cross-site
  WebSocket event eavesdropping; curl/scripts unaffected. Rejections happen
  in ASGI middleware, before routes (WS rejected close-before-accept →
  uvicorn answers 403).
- **`GET /auth/status`** (`{"auth_required": bool}`, public) so clients can
  detect the mode; **UI**: Arabic RTL page now attaches the bearer header,
  prompts once on 401 (sessionStorage), and appends `?token=` to the WS URL.
- **Document endpoints reviewed, unchanged by design:** all paths go through
  `Workspace.resolve` (absolute/traversal/symlink fail-closed), errors carry
  no host paths, search `limit` is clamped. Now covered by API-level tests
  (traversal, absolute path, leak checks, clamp).
- **Approval endpoints reviewed:** keyed `(task_id, step_id)` via the broker,
  unknown task → 404, non-pending → 409, timeout fails closed (pre-existing);
  full list→decide round trip now tested through the API.

### 3.2 Reliability: WebSocket event pagination *(task 5)*

- The WS handler previously called `events(task_id, 200)` **without a
  cursor** — always the *first* 200 events; once a task crossed one page,
  `events[sent:]` was forever empty: events #201+ were silently dropped and
  `TASK_STREAM_COMPLETE` was still sent.
- Fixed with an `after_event_id` cursor: drain every page (200/page) →
  re-drain once at terminal detection (covers the checkpoint-before-final-
  emit window) → then `TASK_STREAM_COMPLETE`. Malformed events (no
  `event_id`) fail the stream closed (`1011`) instead of spinning.
- Tests: 450-event stream delivered in order exactly once + reconnect replay
  + HTTP cursor pagination (before: **zero** WS coverage at all).

### 3.3 Reliability: cancellation, resume, recovery *(task 6 — review + 2 fixes)*

Reviewed and confirmed sound (kept as-is): executor checkpoint-at-every-
transition, `recover_incomplete()` pausing RUNNING/PLANNING/WAITING on
start-up with no auto-resume of interrupted side effects, approval-broker
fail-closed timeouts, idempotency binding. Fixed two gaps + hardened one:

1. **Cancelled persisted tasks with no worker.** `TaskManager.cancel` used to
   return `False` whenever no in-process future existed, so a task paused
   after restart (or a stuck `CREATED` placeholder) could never be cancelled
   — API always 409. Now non-terminal tasks with no active future are
   transitioned to `CANCELLED` in the store; running tasks keep the
   cooperative semantics (queued → cancel; running + pending approval → deny
   releases worker; running without approval → 409, never force-killed).
2. **Silent resume failure.** `manager.resume` submitted work to a
   fire-and-forget future: an interrupted `RUNNING` step made
   `executor.resume` raise inside the future → API had already returned
   `{"resumed": true}` and the task stayed stuck forever with no visible
   error. Now resume pre-validates the interrupted step (`409`), and any
   unexpected resume exception is persisted (`resume failed: …`), transitioned
   to `FAILED` when legal, saved, and announced as `TASK_FAILED`.
3. *Documented, not fixed (per review decision):* resuming a hypothetical
   zero-step task would complete via the verifier — unreachable through the
   normal flow (planning precedes the first checkpoint); recorded as a
   residual risk in SECURITY.md.

### 3.4 Dependencies & Python-version compatibility *(task 7)*

- `requirements-dev.txt` now declares `httpx2` (starlette ≥1 TestClient),
  `agent-core[docs,media-image]` (the optional parsers/Pillow the suite has
  always required), and the backend's runtime deps (`fastapi`, `uvicorn`)
  directly.
- **Removed `-e apps/backend`**: its wheel packages a top-level `src`
  package (shadowing the documented `uvicorn apps.backend.src.api:app`
  layout) and made mypy register every backend file under two module names,
  aborting the entire strict check. The backend is documented as
  run-directly from the repo root; its dependencies are now declared
  explicitly instead.
- `agent-core` stays minimal (`pydantic` only); no paid services, no new AI
  models, no network deps added.
- Python `>=3.11` requirement matches the environment (3.11.2); ruff/mypy
  target py311 consistently.

### 3.5 Test wiring *(tasks 1, 2, 8)*

- Root `pytest` config now runs **all four suites** (`agent-core`,
  `creation-agent`, `backend`, `worker`) with `pythonpath = ["services/worker/src"]`;
  renamed `creation-agent/tests/test_documents.py` →
  `test_creation_documents.py` (pytest basename collision with agent-core).
- Fixed the latent `agent_core.__all__` (24 imported names missing,
  5 stale entries that would break `from agent_core import *`; now verified
  truthfulness at test time) and `agent_core.coding.__all__`; added
  `creation-agent` `py.typed` marker.
- Mypy now actually runs: `explicit_package_bases` resolves the namespace
  layout; strict annotations completed across src and tests (94 latent
  errors → 0). Typing-only changes — runtime behavior proven unchanged by
  the full suite.

### 3.6 Tooling/doc updates

- `.env.example`: `API_AUTH_TOKEN` section (placeholder only, generation
  hint). `SECURITY.md`: new "Local API security baseline (Phase 0)" section +
  status-table rows. `BUILD_STATUS.md`: commands + results table.
  `CONTRIBUTING.md` setup now points at `requirements-dev.txt`.

---

## 4. Files changed and why

| File | Why |
| --- | --- |
| `requirements-dev.txt` | declare `httpx2`, docs/media test extras, backend runtime deps; drop top-level-`src` editable install |
| `pyproject.toml` | all four test suites in `testpaths` + worker `pythonpath`; mypy `explicit_package_bases` |
| `apps/backend/src/api.py` | ASGI security middleware (token + origin), `/auth/status`, cursor-paginated WS handler, resume/cancel error messages, strict typing |
| `apps/frontend/index.html` | bearer header on all fetches, one-time 401 token prompt (sessionStorage), `?token=` on WS |
| `packages/agent-core/src/agent_core/task_manager/manager.py` | cancel of worker-less persisted tasks; resume pre-validation + persisted resume failures |
| `packages/agent-core/src/agent_core/task_manager/store.py` | typing fix (`builtins.list`) for events cursor API |
| `packages/agent-core/src/agent_core/task_manager/worker.py` | typing fix (getattr → typed return) |
| `packages/agent-core/src/agent_core/tools.py` | `Tool.spec` protocol member made read-only so property-backed tools (coding search) satisfy the protocol |
| `packages/agent-core/src/agent_core/__init__.py`, `coding/__init__.py` | truthful `__all__` (24 missing + 5 stale entries) |
| `packages/agent-core/src/agent_core/{autonomous/runtime,coding/{search,service},memory/sqlite_store,providers/openai_provider}.py` | strict-mypy annotations only (Literal cast, Iterator/Iterable, Workspace/PermissionDecision types, `**kwargs: Any`) |
| `packages/creation-agent/src/creation_agent/py.typed` | PEP 561 marker so mypy can type-check imports of it |
| `apps/backend/tests/test_auth_origin.py` | token-mode, origin-mode, WS-policy, env-overrides (25 assertions groups) |
| `apps/backend/tests/test_ws_pagination.py` | >1-page event stream regression + reconnect + HTTP cursor |
| `apps/backend/tests/test_api_review.py` | approval endpoints (404/409/round trip) + document confinement/clamp tests |
| `packages/agent-core/tests/test_cancel_resume_gaps.py` | worker-less cancel, interrupted-step resume fail-fast, persisted resume failure, cooperative approval cancel |
| `packages/creation-agent/tests/test_creation_documents.py` | renamed for unique pytest basename |
| `packages/agent-core/tests/test_{worker_runtime,autonomous,agent_context_integration,task_manager,sqlite_memory,sqlite_memory_store,provider,voice,browser}.py`, `apps/backend/tests/test_api.py` | strict-mypy annotations only |
| `.env.example`, `SECURITY.md`, `BUILD_STATUS.md`, `CONTRIBUTING.md`, `PHASE0_BASELINE.md` | documented commands, model, results, risks |

---

## 5. Remaining security risks

1. **DNS rebinding (no-token mode).** A hostile page resolving to loopback
   presents matching `Origin`/`Host` and passes the same-origin check.
   Mitigation: set `API_AUTH_TOKEN`. (Same limitation class as the
   pre-existing documented browser SSRF/DNS-rebinding gap.)
2. **Single-user trust model.** No per-task ownership or per-user
   authorization: any token holder (or loopback client without a token) can
   list all tasks, read all events/documents, and decide any approval.
   Full authn/authz remains Phase 12 scope.
3. **WS token in query string** (`?token=`) — visible to local proxy/process
   logs; acceptable for loopback single-user use.
4. **Zero-step resume would verify-complete** — unreachable via the normal
   flow (planning precedes the first checkpoint); documented rather than
   changed. Crash-created oddities should be cancelled (now possible) and
   resubmitted.
5. **Pre-existing, unchanged:** browser adapter has no host allowlist/SSRF
   defense (documented limitation); audit log still Phase 12; approval is a
   same-user synchronous channel (no second factor); event/state ordering
   window between terminal checkpoint and final event append is closed by a
   terminal re-drain but not by transactional ordering.
6. **Runtime-dependent integrations untested here** (unchanged): Windows UI
   Automation, Playwright/Chromium, real providers, FFmpeg, mic/STT/TTS.

---

## 6. Readiness assessment — Phase 1: Ollama integration

**READY.** Phase 0 goals are met without architectural change:

- **Baseline is green and reproducible:** 956 tests / strict mypy / ruff /
  format / compileall, all from one `requirements-dev.txt` install, all
  commands documented in `BUILD_STATUS.md`.
- **The provider seam is untouched and proven.** `build_gateway(settings)` +
  `MODEL_PROVIDER`/`MODEL_NAME`/`OPENAI_BASE_URL`-style env config already
  route provider selection; provider-factory and gateway suites pass. An
  Ollama adapter is an additive module behind the existing `ModelProvider`
  contract (like `OpenAIProvider`), plus `MODEL_PROVIDER=ollama` in the
  factory and `.env.example` entries — no core edits required.
- **Local-first constraints hold:** Ollama is a local HTTP service (no paid
  service, no model downloads performed by this repo — model pulling stays
  the user's explicit action), matching the offline-by-default posture.
- **Security surface is prepared:** the API layer a local UI/provider setup
  talks through now has token auth + origin protection; the documented
  residual risks (DNS rebinding, single-user model) do not block Phase 1.
- **Guardrails preserved:** architecture unchanged, agent core not replaced,
  no functionality removed, nothing exposed to public networks, no new AI
  models or paid dependencies added, no multi-agent work begun.

Recommended first Phase 1 steps: (1) add
`packages/agent-core/src/agent_core/providers/ollama_provider.py` behind the
existing provider interface with mock-first tests; (2) register
`ollama` in the provider factory + `.env.example`; (3) keep live tests
opt-in (`live` marker) so the offline default stays intact.
