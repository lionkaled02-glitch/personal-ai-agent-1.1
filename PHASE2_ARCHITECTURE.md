# NOVA AUTONOMOUS — Phase 2 Architecture Design Review (v3, approved)

**Status:** v3 **approved**, including **D17(a)** (§0.2). Milestone **M1 (contracts, no wiring)** is
implemented in `packages/agent-core/src/agent_core/orchestration/`; see `PHASE2_M1.md`. M1 changes no
existing module. Milestone **M2a (control plane)** is implemented, including the D17(a) recovery fix; see
`PHASE2_M2A.md`. M2b and later have **not** started.
**Baseline:** branch `arena/479d1605-personal-ai-agent-1-1` @ `293050e` (v3 of this document; v2 `de33e39`;
v1 `28291e0`; Phase 0 + Phase 1 `259f8c3`). Design-time gates: pytest **1009 passed / 5 skipped**, mypy strict **0 issues / 203 files**,
ruff + format clean.
**Constraints honored:** one unified system, **one central orchestrator**, **no second execution engine**.
Phase 1 (Ollama provider + file-scoped `urllib.request` allowlist) and the permission system stay intact.
Phase 0 (API security, cancel/resume rules) stays intact with **exactly one approved exception**: the D17(a)
recovery fix (§0.2, §4.7), implemented in M2a. No other Phase 0 behavior changes.

> **Input note:** `nova-agent-source.zip` is **still not present**. §7 remains **PENDING INPUT**.

---

## 0. Revision v2: response to review

Six points were raised against v1. Before revising, every affected interface was re-read in the source.
That uncovered **five factual problems in v1's assumptions**. They are corrected below and listed in
§11 (interface-conflict review).

| # | Review point | v1 problem (verified in code) | v2 resolution | Where | Acceptance tests |
| --- | --- | --- | --- | --- | --- |
| 1 | **Subtask cancellation** | v1 assumed `TaskManager.cancel(child)` stops a running child. **It cannot.** `manager.py::cancel` only (a) cancels queued futures, (b) denies a *pending approval*, or (c) cancels persisted rows with no worker. For a running task without a pending approval it returns `False`, and the API returns 409. The executor has **no cancellation check** at all. | (1) Every subtask is **submitted and registered through `TaskManager`** (future, persisted row, lineage row, and a cancel token all exist before any tool runs). (2) A new **cooperative cancellation token**, set via a scoped `ContextVar` (same pattern as `_permission_authorization_scope`), is checked at step boundaries in `Executor` and after planning in `Agent.run`. (3) Mission cancel = stop dispatching, then cascade to children (token + `broker.cancel_task` + `future.cancel`), then wait until all children are terminal, then mark the mission CANCELLED. | §3.4, §4.4 | §9.2 **C1–C10** |
| 2 | **Approval lifecycle** | v1 did not define how a child's approval reaches the mission or the UI. Verified facts: approvals are keyed `(task_id, step_id)`. `api.py::approval_callback` mirrors `WAITING_FOR_USER` onto **the child row only**. The broker returns a bare `bool` (deny = expire = queue-full). Pending approvals are **in-memory only**. | The child keeps its existing approval flow unchanged. The orchestrator **relays** events (`SUBTASK_WAITING_FOR_APPROVAL`) and is the **sole writer** of mission state (mission is WAITING_FOR_USER while ≥1 child waits). `/approvals` gains **mission linkage and a bounded input preview**. Deny, expiry and a full queue are handled identically and fail closed: the mission is CANCELLED, with **no retry and no replan**. After a restart, approval is **re-requested**; it is never persisted and never auto-approved. | §4.5 | **A1–A10** |
| 3 | **Coding permissions** | v1 capped the coding profile at MEDIUM, which excluded `coding_apply_patch`. That made the coding agent unable to edit. v1 also missed that **a single plan cannot carry a file's SHA-256 precondition**: the plan contract has no step-output references. | The coding profile's ceiling is **HIGH** and it includes `coding_apply_patch`. Definition: **the ceiling bounds what may be *requested*; it never grants anything.** Approval stays mandatory, enforced at **4 independent layers**. Editing uses an **inspect → edit** subtask pair: orchestrator result passing carries `source_sha256`/`size_bytes` from `coding_analyze_project` into the edit planner. | §4.2, §5.2 | **P1–P8** |
| 4 | **Decomposition failure** | v1's D8 ("on failure, run as one subtask") could let a failed or unsafe plan **fall back to a broader execution**. | One unified policy with 5 classes: **SIMPLE** is a valid single-mode plan and not a failure. **TRANSIENT** → FAILED (retryable). **INVALID** → at most 1 repair, then FAILED. **UNSAFE** → FAILED immediately with no repair. **CONFIG** → FAILED with the Phase 1 hint. *(M1 review, §0.3: a sixth class **PROVIDER_FAILURE** → FAILED, never retryable.)* **No class ever falls back to generalist execution.** D8 is withdrawn and replaced by D8′. | §3.5 | **D-1–D-8** |
| 5 | **Persistent parent-child relationship** | v1 put links inside the Task payload. **`Agent.run` builds a fresh `Task` (`agent.py:316-318`) and its checkpoint overwrites the placeholder row**, so any lineage stored in the payload would be lost. | A new authoritative SQLite table **`task_lineage`** (`task_id`, `kind`, `mission_id`, `parent_task_id`, `subtask_id`, `capability`, `depends_on`, `attempt`, `created_at`, `UNIQUE(mission_id, subtask_id, attempt)`). It is written **in the same transaction** as the child placeholder. Plus **`mission_plan_revisions`** for replans. **No change to the `Task` model.** Restart recovery reconciles **only from SQLite**. | §4.3, §4.6 | **L1–L8** |
| 6 | **Central orchestrator** | v1 described it mostly as a scheduler. | The orchestrator's responsibilities are now explicit and each is tested: **plan → validate → dispatch → dependency gating → result passing → bounded retry/replan → synthesis → verification**. It structurally **cannot execute tools**: it has no registry and no runtime, and this is checked by a static test. | §3.2, §3.3, §3.6 | **O1–O10** |

**Honesty correction to v1 §3.1 principle 3:** v1 said "no edits to planner/executor semantics". Point 1
**requires small, additive, default-off hooks** in `executor.py` and `agent.py`: a cancellation check that
is a no-op when no scope is set. Phase 2 also changes `task_manager/manager.py`, `task_manager/store.py`,
`events.py`, `config.py` and `api.py` additively. **Unchanged:** `planner.py`, `providers/*` (including
`ollama_provider.py`), `providers/gateway.py`, `tool_runtime.py`, `tools.py`, `permissions.py`,
`approval/broker.py`, `tasks.py`, and all tool packs. The full list is in §3.2.

### 0.1 Revision v3: response to the second review

Each point was checked by **running** the current code, not only by reading it: a `TaskManager` + real
SQLite store with a blocking MEDIUM tool, inspected while the approval was pending and again while the tool
body ran, plus a `ThreadPoolExecutor` ContextVar probe. Scratch script in `/tmp`; no repository file changed.

| # | Review point | What the code actually does | v3 resolution | Where | Tests |
| --- | --- | --- | --- | --- | --- |
| 1 | **ContextVar propagation** | **Confirmed:** a `ThreadPoolExecutor` worker sees the ContextVar's *default*, not the submitter's value (verified on Python 3.11). On Python 3.14 free-threaded builds, new threads *may* inherit the creating thread's context. Pool threads are reused, so that would leak a stale context. | The token is passed as an **explicit function argument** to the worker function. `cancellation_scope(token)` is entered **inside the worker thread that calls `Agent.run`**, and reset in `finally`. A child token links to its parent (`CancellationToken(parent=mission_token)`), so a mission cancel from **any** thread is visible to the child immediately. Nothing relies on context inheritance in either direction. | §3.4.1 | **CX1–CX6** |
| 2 | **Restart during approval** | **The premise needs correcting:** during an approval wait the stored step is **PENDING**, not RUNNING. The executor moves a step to RUNNING only *after* approval. So a restart during approval is already resumable, with no Phase 0 conflict. **However, a real pre-existing Phase 0 gap was found:** the executor **never persists** RUNNING. While the tool body runs, the stored step is still PENDING (reproduced), so Phase 0's "never resume an interrupted RUNNING step" rule **never triggers in practice**, and a crash mid-tool is resumable today. | Event-log classification during recovery. **APPROVAL_REQUIRED without TOOL_STARTED** → step stays PENDING → resume issues a **new** approval request. **TOOL_STARTED exists** → step PENDING→RUNNING (a legal transition) → the existing Phase 0 refusal now actually applies. This is sound because `TOOL_STARTED` is provably durable before the tool body runs. **This requires a change to an existing interface:** `TaskStore.recover_incomplete` (D17). | §4.7 | **RA1–RA9** |
| 3 | **Child terminal state on approval failure** | Deny, timeout, full queue and no channel all mean `request_approval` → `False` → step PENDING→CANCELLED → `TOOL_DENIED(approval_denied)` → task RUNNING→CANCELLED → `TASK_CANCELLED`. All transitions are legal. **Gap:** a sibling cancelled by the cascade (via `broker.cancel_task`) is also recorded as `approval_denied`, which is a contradictory audit trail. | A full transition and event table per cause, all checked against `_ALLOWED_TRANSITIONS`/`_STEP_TRANSITIONS` with **no new transitions**. A token-aware denial reason (`cancel_requested`) in the executor hook (D18; plain tasks unchanged). A mission cancel sequence with no bounce back to RUNNING, and 7 event invariants checked in every mission test. | §4.8 | **AF1–AF8** |

**Changes to existing interfaces that v3 makes explicit** (nothing is assumed to exist already):
- `TaskStore.recover_incomplete()`: reads the `events` table of the same database to classify interrupted
  steps. The signature and return value keep their meaning (D17).
- `Executor`: in addition to the v2 cancellation checks, the **denial branch** reads the token so it can record
  `cancel_requested` instead of `approval_denied` (D18).
- `TaskManager`: new worker functions `_run_subtask(agent, request, task_id, token)` and
  `_run_mission(orchestrator, mission, token)`. Plain `_run` enters an explicit clean scope (`None`), which has
  no behavioral effect. The `agent_factory` signature is unchanged.
- **Not changed:** `ApprovalBroker`, `EventBus`, `ToolRuntime`, `tasks.py` transition maps, `planner.py`,
  providers/Ollama, Phase 0 API security.

### 0.2 Approved after the v3 review: D17(a) and its exact scope

The reviewer approved **D17(a)**. This is the **only** approved change to Phase 0 behavior, and it is
limited to restart recovery:

1. `classify_step_for_recovery` (§4.7) is applied during `TaskStore.recover_incomplete` to **all** tasks:
   plain tasks, missions and subtasks.
2. A step with a durable `TOOL_STARTED` event is **never re-run**. It becomes RUNNING (legal PENDING→RUNNING),
   and resume is refused (API 409) through the existing Phase 0 rule.
3. A step whose tool **did not start** stays PENDING and resumable. If it needs approval, resume issues a
   **new** approval request. A pre-crash approval is never reused.

**Everything else in Phase 0 is preserved unchanged:** API security middleware (Bearer, origin, loopback),
cancel rules (including `cancel()` → False for a running plain task without an approval wait, D11),
"nothing auto-resumes", the 409 rules, WS cursor pagination, the permission and approval system, and
`tasks.py` transition maps. The approval is **not** a licence to change the permission or security system.
Existing tests such as `test_recover_pauses_nonterminal_tasks` and
`test_recovery_does_not_make_interrupted_step_resumable` must pass **unmodified**.

**When:** implemented in **M2a** with RA1–RA5 and RA8 for plain tasks as well (✅ done, `PHASE2_M2A.md`). **M1 does not implement it.**
M1 touches no existing module (no `executor.py`, `agent.py`, TaskManager, TaskStore or API change).

### 0.3 M1 review correction: generic `ProviderError` is its own class

The M1 review found that M1 mapped a generic `ProviderError` to TRANSIENT with `retryable=false`. That mixed
a real temporary outage with a provider failure of unknown nature. The project's provider-error hierarchy
(`errors.py`, verified) is flat:

| Exception | Meaning (per `errors.py` and the adapters) | Gateway behavior | Decomposition class |
| --- | --- | --- | --- |
| `TransientProviderError` | timeout, connection error, 429, 5xx | retried with backoff (`MODEL_MAX_RETRIES`) | **TRANSIENT**, always retryable |
| `ProviderConfigurationError` | unknown provider, missing credentials, model not pulled, 401/403/404 | fail fast | **CONFIG** |
| plain `ProviderError` | malformed or non-JSON response, missing content, other 4xx, Ollama error body, unexpected exception wrapped by the gateway, mock without a scripted response | fail fast (documented "non-transient by default") | **PROVIDER_FAILURE** (new), `provider_failure`, never retryable |

No other class in the code base derives from `ProviderError`. The tool-provider errors (browser, coding,
vision, voice, media, computer) belong to separate hierarchies and never reach mission decomposition.
`DecompositionOutcome` now enforces **`retryable` ⇔ TRANSIENT**, so a transient outage is always retryable
and no other class can claim to be. Provider adapters and the gateway are unchanged.

---

## 1. Current architecture findings (exact paths & interfaces)

### 1.1 The canonical single-agent loop (what Phase 2 must build ON, not beside)

```
request → Agent.run() → ContextBuilder → Planner.plan() → Plan → Executor → ToolRuntime → Tool → Verifier → Task
              │              │                │                                             │
              └─ EventBus ◄──┴── PermissionManager / ApprovalBroker ◄───────────────────────┘
                                 TaskStore (SQLite) via checkpoint + event subscription
```

| Concern | File | Interface (exact) |
| --- | --- | --- |
| Facade | `packages/agent-core/src/agent_core/agent.py` | `Agent.__init__(planner, registry, permissions, events, verifier?, clock?, knowledge_store?, memory_store?, context_builder?, checkpoint?)`; `Agent.run(request, input_channel="text"|"voice", task_id?) -> Task`; `Agent.resume(task)`; factories `create_demo()` / `create_configured(settings, approval, clock, gateway, computer_provider, browser_provider, checkpoint, knowledge_store)` |
| Planning | `packages/agent-core/src/agent_core/planner.py` | `Planner` Protocol: `plan(request, available_tools, context: str|None) -> Plan`; `ModelPlanner(provider)`; `plan_json_schema()`; output validated JSON → `Plan` → known tool names, else `PlanningError` |
| Execution | `packages/agent-core/src/agent_core/executor.py` | `Executor.execute(task)` / `.resume(task)` (PAUSED-only, rejects interrupted RUNNING step); `Verifier` Protocol; `BasicVerifier` (all steps COMPLETED); per step: `TOOL_REQUESTED → permission check → approval → ToolRuntime.execute(decision=ALLOWED) → checkpoint` |
| Tools | `packages/agent-core/src/agent_core/tools.py` | `ToolSpec(name, description, input_schema, output_schema, permission_level, version, deterministic, sensitive_input, sensitive_output)`; `Tool` Protocol (`spec` + `run(input) -> ToolResult`); `ToolResult(ok, output, error, error_code, metadata)`; `ToolRegistry.register/get/require/list_tools/execute` |
| Execution backstop | `packages/agent-core/src/agent_core/tool_runtime.py` | `ToolRuntime.execute(ToolInvocation, decision=ALLOWED, redact_sensitive_io)` — the ONLY tool execution path; validates I/O schema; emits `TOOL_STARTED/COMPLETED/FAILED/INPUT_INVALID/OUTPUT_INVALID`; private `_permission_authorization_scope` in `permissions.py` prevents double approval for nested computer ops |
| Permissions | `packages/agent-core/src/agent_core/permissions.py` | `PermissionLevel(Low/Medium/High)`, `PermissionDecision`, `PermissionPolicy(low=ALLOWED, medium/high=REQUIRES_APPROVAL, denied_tools)`, `PermissionManager.check(spec) / request_approval(ApprovalRequest)`, fail-safe: no channel ⇒ denied |
| Approvals | `packages/agent-core/src/agent_core/approval/broker.py` | `ApprovalBroker.request() → bool` (blocking, `timeout_s=300` fail-closed, `max_pending=32`), `.decide(task_id, step_id, approved)`, `.cancel_task(task_id)`, `.list_pending()`; API bridges it to `TaskState.WAITING_FOR_USER` (`apps/backend/src/api.py:231-254`) |
| Events | `packages/agent-core/src/agent_core/events.py` | `EventType` StrEnum (37 members, additive-friendly), `EventBus.emit/subscribe/history` (thread-safe), `AgentEvent.to_dict()`, `bounded_value`/`redact_event_value` (200-char cap, secret-key regex) — operational data only |
| State | `packages/agent-core/src/agent_core/tasks.py` | `TaskState`: CREATED→PLANNING→RUNNING→(WAITING_FOR_USER|PAUSED)→VERIFYING→COMPLETED/FAILED/CANCELLED with enforced `_ALLOWED_TRANSITIONS`; `TaskStep` PENDING→RUNNING→COMPLETED/FAILED/CANCELLED. **`TaskStep` docstring already documents the Phase 2 seam:** *"future steps may target sub-agents — the `tool_name` field will be replaced by a step-type field at that time"* (`tasks.py:83-87`) |
| Persistence | `packages/agent-core/src/agent_core/task_manager/store.py` | `TaskStore(path)` — SQLite WAL, tables `tasks(id,state,payload JSON,updated_at)`, `events`, `idempotency`; `save/get/list/recover_incomplete/append_event/events(after_event_id=…)` |
| Concurrency | `packages/agent-core/src/agent_core/task_manager/manager.py`, `worker.py` | `TaskManager(agent_factory, store, max_workers, approval_broker)`: `submit`, `submit_with_resources(resource_keys ≤16, sorted locks)`, `resume`, `cancel`, `active`, `events`; **a fresh `Agent` is built per submit**; `WorkerRuntime(manager, max_workers=4)` with `snapshot()` |
| Recovery | `packages/agent-core/src/agent_core/autonomous/runtime.py` | `AutonomousRunner.run() -> (Task, RecoveryDecision)`; `AutonomousLimits(max_attempts 1..3)`; **retries only when every completed step was LOW-permission** (side-effect-aware) — the exact semantics a mission retry policy should inherit |
| Context/RAG | `packages/agent-core/src/agent_core/rag/context.py` | `ContextBuilder.build(ContextRequest(memory_query, document_query)) -> Context` — bounded, provenance-labeled items; `agent.py:_format_context_for_planner` wraps them as `UNTRUSTED RETRIEVED DATA (REFERENCE ONLY)` |
| Memory | `memory/store.py` (protocol `MemoryStore`), `memory/sqlite_store.py` (`SQLiteMemoryStore` @ `data_root/memory.sqlite3`), `memory/retrieval.py` (`LexicalMemoryRetriever`), `memory_tools/` (5 tools: `remember`/`update` MEDIUM, `forget` HIGH, `recall`/`list_memories` LOW) | explicit creation only (D18), secret-like content rejected, TTL/soft-delete |
| Knowledge | `documents/retrieval.py` (`KnowledgeStore`), `documents/sqlite_retrieval.py` (`SQLiteKnowledgeStore` @ `data_root/knowledge.sqlite3` — shared instance across agents in `api.py`), `document_tools/` (4 tools) | lexical chunk retrieval, workspace-bound |
| Providers | `providers/base.py` (`ModelProvider.complete/stream/embed`, `Capability`), `providers/gateway.py` (`ModelGateway` — normalize + bounded retry, stream passthrough), `providers/factory.py` (`SUPPORTED_PROVIDERS=("mock","openai","ollama")`, `create_provider(settings, env)`, `build_gateway`), `providers/ollama_provider.py` (Phase 1) | per-provider instance holds its default model (`OpenAIProvider(model=…)`, `OllamaProvider(model=…)`), env mapping injectable — **routing-relevant: a provider instance = one model** |
| API | `apps/backend/src/api.py` (`create_app`, `_SecurityMiddleware`, `_PUBLIC_PATHS={"/","/health","/auth/status"}`, Bearer+origin, WS `?token=` + cursor pagination) | `POST /tasks` (+`resource_keys`, idempotency), `GET /tasks[/{id}]`, `POST /tasks/{id}/cancel|resume`, `GET /tasks/{id}/events`, `WS /ws/tasks/{id}`, `GET /approvals`, `POST /approvals/{task}/{step}`, `GET /capabilities` (static dict), `POST /documents/index`, `GET /documents/search`, `POST /creation/script|storyboard`, `GET /worker/status` |
| UI | `apps/frontend/index.html` (48 lines, `<html lang="ar" dir="rtl">`) | Arabic RTL single-task view: submit/cancel/resume, approvals card, task status, WS event log, 401 token prompt, sessionStorage |
| Entry points | `apps/backend/src/main.py` (CLI demo), `apps/backend/src/server.py` (`from .api import app`) | `uvicorn apps.backend.src.api:app --host 127.0.0.1 --port 8000` |

### 1.2 Existing specialist-capability building blocks (all already implemented)

| Capability | Modules | Tools / contract | Registration gate |
| --- | --- | --- | --- |
| Files | `workspace.py`, `workspace_tools/` (9 tools) | `list_directory, read_text_file, write_text_file, create_directory, copy_file, move_file, delete_file, file_info, search_files` (LOW reads / MEDIUM writes / HIGH delete) | always, bound to `WORKSPACE_ROOT` |
| Documents | `documents/`, `document_tools/` (4) | `extract_document, inspect_document, index_document(MEDIUM), search_documents` | always |
| Memory | `memory/`, `memory_tools/` (5) | `remember, recall, list_memories, update_memory, forget(HIGH)` | always (`SQLiteMemoryStore`) |
| Coding | `coding/` (models/interfaces/runtime/search/diagnostics/editing/service/mock) | tools: `coding_analyze_project, coding_search_{text,symbols,files}, coding_find_definitions` (LOW), `coding_apply_patch` (HIGH, precondition SHA-256/size); `CodingProvider` contract (data/planning only) | always (workspace-scoped, read-only analyzer) |
| Browser | `browser/` (19 tools, `BROWSER_TOOL_NAMES`) | fixed named operations, observe→authorize→act→verify, `PlaywrightBrowserProvider` lazy | **only if `BROWSER_PROVIDER=playwright`** |
| Computer | `computer/` + `computer_tools/` (14 tools) | 6 observation (LOW) + 8 action (MEDIUM), `WindowsComputerProvider` platform-isolated | **only if `COMPUTER_PROVIDER=windows`** |
| Vision | `vision/` (1 tool `vision_analyze_screenshot`) | pixel-only over ephemeral screenshots | only alongside a computer provider |
| Voice | `voice/` (transport) + `voice/tools.py` (`voice_normalize`) | `VoiceRuntime` → exactly one `Agent.run(..., input_channel="voice")` handoff (D22) | opt-in providers |
| Media/Creation | `media/` (`ImageGenerationProvider`, `VideoGenerationProvider`, `LocalImageGenerator`, `LocalVideoRenderer`), `packages/creation-agent/` (`CreationService.create_script/storyboard`, subtitles, documents), `services/worker/src/media_worker.py` (`FFmpegRenderer`) | **service/API-level only today** (`POST /creation/*`), **no tools registered** | API only |
| Verification worker | `services/worker/src/coding_worker.py` | `run_verification(tool ∈ {pytest, ruff, mypy}, …)` — allowlisted subprocess, **not wired into the app or agent** | standalone |

**Tool inventory today:** 29 always-on tools (listed above) + 14 computer + 19 browser + 1 vision + 1 voice when providers are supplied. All flow through `ToolRuntime` — there is no second execution path anywhere.

### 1.3 What the layering diagram already declares as the Phase 2 gap

`ARCHITECTURE.md §1` target layering marks **"Specialized Agents (browser/file/media/… agents) — NOT IMPLEMENTED"** as the missing band, and `tasks.py` already reserves the `TaskStep` step-type extension for sub-agent steps. Phase 2 fills exactly this band — everything around it (orchestrator, planner, gateway, registry, permissions, events, task manager, API, UI) is implemented and tested.

---

## 2. Existing vs missing capabilities

| # | Needed for NOVA AUTONOMOUS | Status today | Gap |
| --- | --- | --- | --- |
| 1 | Central orchestrator: understand objective, validate plan, dispatch, track deps/state/failures/retries, synthesize | ❌ single flat plan (`Plan.steps` ordered list, no dependencies, one agent, no synthesis) | **NEW: mission decomposition + DAG + synthesis** |
| 2 | Specialist agent architecture (coding/research/security/browser/files/media): registration, capability declarations, I/O contracts, dispatch | ❌ tools exist but every request sees ALL tools in one prompt; no profiles | **NEW: `SpecialistProfile` registry + subset dispatch** |
| 3 | Reuse planner/executor without duplication | ✅ both are per-task components; `Agent.__init__` is public and accepts a pre-built `ToolRegistry` | reuse via composition (no fork) |
| 4 | Shared context & memory, no cross-task leakage | ✅ per-`Agent.run` `ContextBuilder` retrieval; explicit memory; bounded/untrusted formatting. ❌ **conversation history does not exist** (requests are single-shot); no mission-scoped context object | **NEW: `MissionContext` (bounded brief + dependency outputs); conversation history = decision D4** |
| 5 | Execution control: budgets, cancel/pause/resume, checkpoints, approvals, structured events | ⚠️ partial: `AutonomousLimits`, `checkpoint=store.save`, `ApprovalBroker`, full `EventType` set. **`TaskManager.cancel` cannot stop a running task unless an approval is pending** (no cooperative cancellation; v2 correction, §11 K1). `resume` refuses tasks with a RUNNING step (§11 K3). `PAUSED` is only set by `recover_incomplete` | **NEW: cooperative cancellation token, mission budgets, cancel cascade, mission resume reconcile** |
| 6 | Model routing per capability via gateway | ✅ gateway/factory/provider abstraction + Phase 1 Ollama; ❌ one model per provider instance, no routing table | **NEW: config-driven routing (D7)** |
| 7 | Security boundaries preserved | ✅ Phase 0 middleware, permission system, `ToolRuntime` backstop, static boundary tests, Ollama file-scoped allowlist | enforce per-specialist allowlists on top (no new network, no shell) |
| 8 | Reuse map from `nova-agent-source.zip` | ⛔ ZIP not found | **PENDING INPUT — §7 template** |
| 9 | Tests & incremental rollout | ✅ 1009 tests as baseline incl. security/concurrency suites | **NEW: mission test matrix (§9)** |

---

## 3. Proposed component design & execution flow

### 3.1 Design principles

1. **One engine.** A specialist is a *configured instance of the existing `Agent`*: a public constructor, a
   subset `ToolRegistry`, the shared `PermissionManager` policy, and a wrapped planner. It is never a new loop.
   Every subtask is a real `Task` executed by the unchanged `Agent.run → Executor → ToolRuntime` path.
2. **One orchestrator.** `Orchestrator` is the only component that plans missions, dispatches subtasks,
   passes results, replans and synthesizes. It owns the mission row and is its **sole writer**.
   It has **no `ToolRegistry` and no `ToolRuntime`**, so it cannot run tools.
3. **One registration authority.** Every subtask is created, registered (future + cancel token + lineage)
   and cancelled through `TaskManager`. Nothing runs `Agent.run` outside it.
4. **Durable-first.** Anything needed after a restart (lineage, plan revisions, step progress) is in SQLite
   *before* the action it describes. In-memory state is a cache, never the source of truth.
5. **Fail-closed and no widening.** No failure path runs work with more tools, a higher ceiling or fewer
   approvals than the validated plan granted.
6. **Additive and default-off.** New hooks are no-ops when unused. With no mission submitted, every existing
   code path behaves byte-for-byte as today; the existing 1009 tests stay unchanged.
7. **Offline-first.** Everything is testable with `MockModelProvider` and `MockMissionPlanner`. Live Ollama is
   opt-in. **No new dependencies** (stdlib + pydantic). **No model downloads.**

### 3.2 Component inventory (new vs changed vs unchanged)

**New** (`packages/agent-core/src/agent_core/orchestration/`, plus one core module):

| File | Responsibility |
| --- | --- |
| `cancellation.py` (in `agent_core/`) | `CancellationToken` (wraps `threading.Event`, records a `reason`), `cancellation_scope(token)` context manager, `current_cancellation() -> CancellationToken | None` (a `ContextVar`, same pattern as `permissions._permission_authorization_scope`) |
| `orchestration/contracts.py` | `Capability`, `SpecialistProfile`, `SubTaskSpec`, `MissionPlan` (`mode: "single" | "multi"`), `MissionLimits`, `mission_json_schema()`, `PlanRejection` codes |
| `orchestration/validation.py` | `validate_mission_plan(plan, enabled_capabilities, limits) -> Valid | Invalid(codes) | Unsafe(codes)`: pure and deterministic (§3.5) |
| `orchestration/specialists.py` | `SpecialistRegistry`, `BUILTIN_PROFILES`, `effective_tools(profile, registry)`, `build_specialist_agent(profile, mission_ctx, …)`, and the policy invariant check (§5.2) |
| `orchestration/mission_planner.py` | `MissionPlanner` Protocol, `ModelMissionPlanner` (via the existing `ModelGateway`, JSON contract), `MockMissionPlanner` (deterministic) |
| `orchestration/context.py` | `MissionContext` (mission id, objective, bounded dependency results), `MissionAwarePlanner` (wraps the specialist's `ModelPlanner`, appends an `UNTRUSTED DEPENDENCY RESULTS` block to the planner's `context=` argument) |
| `orchestration/synthesis.py` | `MissionSynthesizer` (one gateway call with bounded, labeled inputs, plus a deterministic aggregation fallback), `MissionVerifier` (deterministic, reads children **from the store**) |
| `orchestration/orchestrator.py` | `Orchestrator.run(mission)`, `.resume(mission)`: the lifecycle in §3.3 |

**Changed additively** (all default-off):

| File | Change | Why unavoidable |
| --- | --- | --- |
| `executor.py` | `_execute_remaining`: before each non-completed step, and again after an approval is granted but before `step.transition(RUNNING)`, `if (tok := current_cancellation()) and tok.is_set(): step PENDING→CANCELLED; _cancel_task(...)` with `error_code="task_cancelled"`, `reason=tok.reason`. **v3:** in the approval-denied branch, `reason = "cancel_requested" if token set else "approval_denied"` (D18, §4.8) | Point 1: no cancellation path exists for a running task (§11 K1, K19) |
| `agent.py` | `run()`: check the token after planning returns and before `executor.execute` (PLANNING→CANCELLED is a legal transition) | Same. The model call itself is not interruptible (bounded by `MODEL_TIMEOUT_S`) |
| `task_manager/manager.py` | cancel-token registry; dedicated **mission pool** and **subtask pool**; `submit_mission`, `submit_subtask`, `wait_subtasks`; lineage-aware `cancel`/`resume`; `specialist_factory` constructor parameter (optional). **v3:** worker functions receive the token as an **explicit argument** and enter `cancellation_scope` on the worker thread (§3.4.1) | Points 1 and 5; also avoids a pool deadlock (§11 K4, K16) |
| `task_manager/store.py` | tables `task_lineage`, `mission_plan_revisions` (`CREATE TABLE IF NOT EXISTS`); `create_subtask(placeholder, lineage)` (single transaction), `lineage(task_id)`, `children(mission_id)`, `save_plan_revision(...)`. **v3:** `recover_incomplete` classifies non-terminal steps from durable events (§4.7, D17) | Point 5 (§11 K2); restart safety (§11 K17) |
| `events.py` | additive `EventType` members (§3.7) | UI and audit |
| `config.py` | additive `NOVA_*` settings (§3.6, §6), all optional with safe defaults | budgets and routing |
| `apps/backend/src/api.py` | `POST /missions`, `GET /missions/{id}`, `/approvals` enrichment, lineage-aware cancel/resume responses, specialist factory wiring | Points 2 and 5 |
| `apps/frontend/index.html` | RTL mission panel (M5), extended in place | UI |

**Unchanged:** `planner.py`, `tasks.py` (Task/TaskStep models and transition maps), `tools.py`, `tool_runtime.py`,
`permissions.py`, `approval/broker.py`, `providers/*` (including `ollama_provider.py`, `gateway.py`, `factory.py`),
all tool packs, `rag/context.py`, memory and documents, `_SecurityMiddleware`, `NETWORK_CLIENT_ALLOWLIST`.

### 3.3 Mission lifecycle (end-to-end)

```
POST /missions {request} ── Phase 0 middleware (Bearer + origin) ──► TaskManager.submit_mission(request, idem_key)
   • mission placeholder Task saved + task_lineage(kind='mission', mission_id=id, parent_task_id=NULL) ─ one txn
   • mission CancellationToken registered; future on the MISSION pool (never the plain-task pool)

Orchestrator.run(mission)   [mission-pool thread, inside cancellation_scope(mission_token)]
 1 PLAN       CREATED→PLANNING. MissionPlanner → ModelGateway (same retry/timeout as today).
 2 VALIDATE   validate_mission_plan → SIMPLE / multi OK │ INVALID → ≤1 repair │ UNSAFE/TRANSIENT/CONFIG/PROVIDER_FAILURE → FAILED
              (§3.5). Plan revision 1 saved. One mission TaskStep per subtask
              (id=subtask_id, tool_name="subtask", input=SubTaskSpec). PLANNING→RUNNING. MISSION_PLANNED.
 3 DISPATCH   loop while not done:
                if mission_token.is_set() → CANCEL CASCADE (§3.4) → CANCELLED
                ready = {s : status PENDING ∧ ∀d∈depends_on: COMPLETED}   ← dependency gating
                for s in ready (≤ NOVA_MAX_PARALLEL_SUBTASKS in flight):
                   ctx = MissionContext(objective, {d: bounded(result_d) for d in s.depends_on})  ← result passing
                   child_id = TaskManager.submit_subtask(mission, s, attempt, ctx)
                        └ txn: child placeholder + task_lineage row; token registered; future on SUBTASK pool
                        └ worker: with cancellation_scope(child_token):
                              agent = specialist_factory(profile(s.capability), ctx)   # subset registry
                              agent.events.subscribe(store.append_event)               # durable child stream
                              agent.events.subscribe(orchestrator.relay(mission, s))   # mission relay
                              agent.run(s.objective, task_id=child_id)                 # UNCHANGED loop
                   mission step s: PENDING→RUNNING, output={"child_task_id", "attempt"}; checkpoint; SUBTASK_DISPATCHED
                wait_subtasks(in_flight, FIRST_COMPLETED, timeout=poll)  → on child terminal, read its row FROM STORE:
                   COMPLETED → step COMPLETED, output.result_excerpt (bounded)            SUBTASK_COMPLETED
                   FAILED    → failure policy (§3.6): retry │ replan (rev n+1) │ mission FAILED
                   CANCELLED → approval denied/expired, or cancel → mission cancel cascade  SUBTASK_CANCELLED
                dependents of a terminally failed/cancelled subtask → step CANCELLED("dependency_not_completed")
 4 SYNTHESIZE RUNNING→VERIFYING. MissionSynthesizer(objective, leaf results; bounded, UNTRUSTED-labeled)
              model failure → deterministic aggregation, flagged result.synthesis_mode="deterministic"
 5 VERIFY     MissionVerifier (deterministic, re-reads store): every active step COMPLETED; every latest child
              row COMPLETED; child ids == lineage; synthesis non-empty ≤ limit → COMPLETED, else FAILED
 6 RESULT     mission.result = {"summary", "synthesis_mode", "subtasks":[{id, capability, child_task_id, state}]}
              TASK_COMPLETED (existing event) → existing WS sentinel TASK_STREAM_COMPLETE
```

**Depth is fixed at 1.** Specialists get no orchestration tools; `submit_subtask` rejects a parent that is
not `kind='mission'`. So a subtask cannot spawn a mission.

### 3.4 Subtask registration & cancellation (review point 1)

**Registration** (`TaskManager.submit_subtask`), atomically and in this order:
1. Under `TaskManager._lock`, reject if the manager is closed, **the mission token is set**, the mission row is
   terminal, or the parent is not `kind='mission'`. This check and step 2 happen under one lock, so a
   cancel cannot slip in between.
2. `store.create_subtask(placeholder, lineage)` inserts the child row and the `task_lineage` row in **one
   SQLite transaction**.
3. Create a `CancellationToken` and add it to `self._tokens[child_id]`. Submit the future to `self._subtask_pool`
   and add it to `self._futures[child_id]` (the same map `active()`/`cancel()` already use).
4. Return `child_id`. Only after this does the orchestrator mark the mission step RUNNING.

**Thread pools** (prevents nested-wait deadlock; §11 K4):

| Pool | Runs | Size | Blocks on |
| --- | --- | --- | --- |
| existing `_executor` | plain `POST /tasks` | unchanged (4, ≤16) | approvals only |
| new `_mission_pool` | `Orchestrator.run/resume` | `NOVA_MAX_ACTIVE_MISSIONS` (default 1, ≤2) | subtask futures |
| new `_subtask_pool` | child `Agent.run` | `NOVA_MAX_PARALLEL_SUBTASKS` (M2: 1; M4: ≤2) | approvals only |

There is no wait cycle: mission threads wait on the subtask pool, and subtask threads never wait on mission
threads. Plain tasks are never starved by missions.

#### 3.4.1 Token propagation across threads (v3)

**Verified:** `concurrent.futures.ThreadPoolExecutor` does **not** copy `contextvars` into worker threads. On
the sandbox interpreter (Python 3.11) a worker reads the ContextVar's default (`None`), not the submitter's
value. On Python 3.14 free-threaded builds, `sys.flags.thread_inherit_context` can make *new* threads inherit
the creating thread's context. Pool threads are created lazily by whichever thread happens to call `submit`
and are then **reused**, so inheritance would attach a stale context to later, unrelated jobs. **The design
therefore never relies on ContextVar inheritance, in either direction.** The ContextVar is only a
same-thread carrier from the worker function down to the executor's check points.

1. **The token is an explicit object.** `CancellationToken(parent: CancellationToken | None = None)` wraps a
   `threading.Event`. `set(reason)` is idempotent; the first reason wins. `is_set()` returns
   `self._event.is_set() or (parent is not None and parent.is_set())`, with depth ≤ 2 (mission → child).
   `threading.Event` provides cross-thread visibility.
2. **The token travels as a function argument, not through context.** `submit_subtask` creates
   `child_token = CancellationToken(parent=mission_token)`, records it in `self._tokens[child_id]`, and calls
   `self._subtask_pool.submit(self._run_subtask, agent, objective, child_id, child_token)`.
3. **The scope is entered on the thread that actually runs `Agent.run`:**
   ```python
   def _run_subtask(self, agent, request, task_id, token):  # executes ON the pool worker thread
       with cancellation_scope(token):  # ContextVar.set(token) in THIS thread
           # planner, executor, approval callback and ToolRuntime all run on this same thread
           task = agent.run(request, task_id=task_id)
       self.store.save(task)
   ```
   `cancellation_scope` performs `ctx_token = _current.set(token)` and `_current.reset(ctx_token)` in `finally`,
   so a reused worker thread returns to the default value even if the job raised.
4. **Mission and plain threads too.** `_run_mission(orchestrator, mission, mission_token)` enters
   `cancellation_scope(mission_token)` on the mission-pool thread. Plain `_run` enters `cancellation_scope(None)`,
   which keeps reused threads explicitly clean. For plain tasks the checks are no-ops (D11, G3).
5. **Single-thread guarantee for the checks (verified):** inside `agent_core`, the only thread or executor use
   is in `task_manager/manager.py`. `EventBus.emit` calls handlers synchronously on the emitting thread. The
   approval callback blocks that same thread. `ToolRuntime.execute` calls `registry.execute → tool.run`
   synchronously. So every check point (§ table below) runs on the thread that entered the scope. CX6 turns
   this into a static guard.
6. **Cancel from any other thread.** `TaskManager.cancel(mission)` runs on the caller's thread (FastAPI runs
   sync routes in its worker thread pool). It calls `mission_token.set("mission_cancelled")`, and every child
   observes it **immediately** through its parent link, even if the orchestrator loop is blocked. Then, for
   in-flight children: `child_token.set(...)` **before** `broker.cancel_task(child)` (ordering needed for D18),
   and `future.cancel()` for queued children.
7. Tools must not read the ContextVar. It exists only for the executor and agent check points, and tools
   also run outside missions.

**Cooperative cancellation points** (child runs inside `cancellation_scope(child_token)`):

| Point | Location | Effect |
| --- | --- | --- |
| queued (not started) | `future.cancel()` (existing) | child → CANCELLED, never ran |
| after planning | `agent.py` (new check) | PLANNING→CANCELLED, `TASK_CANCELLED`, no tool ran |
| before each step | `executor.py` (new check) | step PENDING→CANCELLED, task CANCELLED, remaining steps never start |
| waiting for approval | `broker.cancel_task(child_id)` (existing) | approval denied, so the executor cancels (existing path) |
| after approval, before tool | `executor.py` (new check) | step CANCELLED and the tool **never** runs, even though it was approved |
| inside a tool / model call | **not interrupted** (Phase 0: "never force-killed") | completes within its own bounds, then stops at the next check |

**Worst-case stop latency** = the longest single bounded operation in flight: one tool call (each pack has
its own limits) or one model call (`MODEL_TIMEOUT_S` × (`MODEL_MAX_RETRIES`+1) + backoff; defaults
60 s × 3). This is documented and tested with a blocking fake tool (C7).

**Mission cancel** (`TaskManager.cancel(mission_id)`, lineage-aware):
- **Mission active in this process:** set the mission token and return `True` (accepted). The orchestrator
  loop then: (1) stops dispatching (and `submit_subtask` refuses too, as above); (2) for each in-flight child,
  sets the child token, calls `broker.cancel_task(child)` and `future.cancel()`; (3) waits until **every child is
  terminal** (bounded by the latency above) and emits `MISSION_CANCEL_REQUESTED` while doing so; (4) marks
  unstarted steps CANCELLED("mission_cancelled") and the mission RUNNING/WAITING_FOR_USER→CANCELLED. The mission
  **never becomes terminal while a child can still have side effects**. A child that finished COMPLETED
  during the race keeps its result, which is reported in `mission.result.subtasks`.
- **Mission not active (PAUSED after restart):** cascade in the store: `_cancel_persisted(child)` for every
  non-terminal child in `children(mission_id)`, then the mission. Cancelled CREATED placeholders never start.
- **Direct control of a subtask:** `POST /tasks/{child}/cancel|resume` → **409** with
  `"subtask is managed by mission <id>"`. The mission is the single point of control (D13). Approvals are
  still decided per child step id (§4.5).
- **Plain tasks:** tokens are only honored for `kind ∈ {mission, subtask}` (D11). `POST /tasks/{plain}/cancel`
  for a running plain task keeps today's Phase 0 behavior exactly.

### 3.5 Unified decomposition-failure policy (review point 4)

Classification happens in the orchestrator, after the gateway's own bounded retries:

| Class | How it is detected | Handling | Repair? | Generalist fallback? |
| --- | --- | --- | --- | --- |
| **SIMPLE** (not a failure) | Valid plan with `mode="single"` and exactly 1 subtask | Run as one subtask with the planned capability. `general` is allowed **only** here (§4.2). This is the normal success path, with normal events. | n/a | n/a (the planner's validated classification) |
| **TRANSIENT** | `TransientProviderError` **only** (timeout / connection / 429 / 5xx) after `MODEL_MAX_RETRIES` | Mission FAILED, `error_code="decomposition_unavailable"`, `retryable=true` (always; enforced by the contract). No subtasks exist. The user re-submits. (PLANNING→PAUSED is not a legal transition and is not added.) | no | **no** |
| **INVALID** | JSON parse error, schema error, empty plan, duplicate ids, unknown `depends_on`, cycle, count > `NOVA_MAX_SUBTASKS`, `mode` and subtask count disagree | **≤ `NOVA_PLAN_REPAIR_ATTEMPTS` (default 1, max 2)** re-asks. The repair prompt carries **validator codes only, never echoed model output**. The repaired plan is fully re-validated. Still invalid → FAILED `invalid_mission_plan` | yes, bounded | **no** |
| **UNSAFE** | Capability unknown or not enabled (e.g. `browser` with no provider), `general` in multi mode, nesting/orchestration requests, tool names outside a profile (if the plan names tools), `resource_keys` outside the allowed scheme, objective over the length cap | **FAILED immediately**, `unsafe_mission_plan` + `MISSION_PLAN_REJECTED{codes}`. **No repair.** A security rejection is never negotiated with the model. | **no** | **no** |
| **CONFIG** | `ProviderConfigurationError` (e.g. Ollama model not pulled) | FAILED `provider_configuration` with the existing Phase 1 `ollama pull <requested model>` hint | no | **no** |
| **PROVIDER_FAILURE** (M1 review) | Any other `ProviderError`: nature unknown (malformed response, rejected request, unexpected error wrapped by the gateway). The gateway does not retry it | FAILED `provider_failure`, `retryable=false`, bounded provider message. **Not** reported as a temporary outage, and not retried by the decomposer | no | **no** |

Invariant (tested by D-8): **on every failure class the specialist factory is never invoked**. Contract
invariants: a plan is present **iff** the class is SIMPLE or MULTI, and `retryable` is true **iff** the
class is TRANSIENT. A failed
or rejected plan therefore cannot reach any execution. `MockMissionPlanner` returns `mode="single"` for
unrecognized requests, which is its deterministic *classification* and not a fallback. **v1's D8 is withdrawn.**

### 3.6 Orchestrator responsibilities (review point 6)

| Responsibility | Mechanism | Bound |
| --- | --- | --- |
| **Plan** | `MissionPlanner.plan(objective, enabled_profiles)` via the existing gateway | 1 + repairs |
| **Validate** | `validate_mission_plan` (pure) + §3.5 classes | — |
| **Dispatch** | `TaskManager.submit_subtask` (registered, durable, cancellable) | `NOVA_MAX_SUBTASKS` (6, ≤12) |
| **Dependency monitoring** | ready-set gating; dependents of failed nodes → CANCELLED, never run on partial data | DAG depth ≤ subtasks |
| **Result passing** | `MissionContext` passes **only declared dependencies'** results to the next planner via `MissionAwarePlanner` (planner `context=` argument), labeled `UNTRUSTED DEPENDENCY RESULTS (REFERENCE ONLY)`. Structured fields (hashes, paths, sizes) are kept whole. Free text is truncated. | `NOVA_DEP_RESULT_MAX_CHARS` 6000 each, `NOVA_DEP_TOTAL_MAX_CHARS` 16000 |
| **Retry** | Same subtask, new attempt, **only if retry-safe** (below) and the failure is a provider/tool error | `NOVA_SUBTASK_MAX_ATTEMPTS` (2, ≤3; same bound as `AutonomousLimits`) |
| **Replan on failure** | Planner is re-asked with the objective, completed-subtask summaries and the failed subtask's error code → new revision → **same validator + replan rules**: completed subtasks are immutable, denied capabilities/tools are excluded, the ceiling does not change | `NOVA_MAX_REPLANS` (1, ≤2) |
| **Aggregate** | `MissionSynthesizer`: one bounded gateway call, deterministic fallback, flagged | `NOVA_SYNTHESIS_INPUT_MAX_CHARS` 16000 |
| **Verify** | `MissionVerifier` (structural, from the store) + each child's own `BasicVerifier` + capability post-checks (M4: coding edit → read-only re-analysis confirms the file hash == `replacement_sha256`, run as a deterministic LOW subtask through the same Agent loop using a fixed-plan `Planner`) | — |
| **Global budgets** | `NOVA_MAX_MODEL_CALLS_PER_MISSION` (default 24), `NOVA_MISSION_DEADLINE_S` (1800). On exhaustion → cancel cascade → FAILED `mission_budget_exceeded` | hard |

**Retry-safe** (inherits `AutonomousRunner` semantics): a failed child is retry-safe only if **no step at
MEDIUM or HIGH reached RUNNING or COMPLETED**. The permission level comes from the child's **durable**
`TOOL_REQUESTED` events. Missing evidence ⇒ treated as HIGH (fail-closed). If not retry-safe ⇒ no retry, no
replan, mission FAILED with an explanation (inspect manually). **Denial, expiry or user cancel ⇒ never
retried, never replanned.**

### 3.7 New events (additive `EventType` members; all on the **mission** stream, bounded and redacted)

`MISSION_PLANNED{revision, subtasks:[{id,capability,depends_on}]}`, `MISSION_PLAN_REJECTED{class, codes}`,
`MISSION_REPLANNED{revision, reason_code}`, `SUBTASK_DISPATCHED{subtask_id, child_task_id, capability, attempt}`,
`SUBTASK_WAITING_FOR_APPROVAL{subtask_id, child_task_id, step_id, tool_name, permission_level}`,
`SUBTASK_APPROVAL_RESOLVED{…, outcome: approved | denied_or_expired}`, `SUBTASK_COMPLETED|FAILED|CANCELLED{…, error_code}`,
`MISSION_CANCEL_REQUESTED{reason}`, `MISSION_SYNTHESIZED{synthesis_mode, chars}`, `MISSION_VERIFIED{ok, errors}`.
Children keep their full, unchanged event streams under their own task ids. The mission stream carries
ids, codes and counts only, never raw tool output.

---

## 4. Agent contracts, persistence & lifecycle

### 4.1 Contracts (`orchestration/contracts.py`)

```python
class Capability(StrEnum):  # dispatch + routing keys; not quality claims
    GENERAL = "general"
    CODING = "coding"
    RESEARCH = "research"
    SECURITY = "security"
    BROWSER = "browser"
    FILES = "files"
    MEDIA = "media"


class SpecialistProfile(BaseModel, frozen=True):
    capability: Capability
    description: str  # shown to the mission planner
    tool_allowlist: frozenset[str]  # explicit names; GENERAL = full registry
    permission_ceiling: PermissionLevel  # max level that may be REQUESTED (never auto-allowed)
    model_route_key: str | None = None  # env key for routing (§6)
    default_resource_keys: tuple[str, ...] = ()


class SubTaskSpec(BaseModel, frozen=True):
    id: str  # ^[a-z0-9_-]{1,32}$, unique per revision
    capability: Capability
    objective: str  # ≤2000 chars; the child's request (data, not instructions)
    depends_on: tuple[str, ...] = ()
    resource_keys: tuple[str, ...] = ()  # ≤16, passed to existing resource-lock semantics


class MissionPlan(BaseModel, frozen=True):
    mode: Literal["single", "multi"]
    subtasks: tuple[SubTaskSpec, ...]  # single ⇒ exactly 1


# Output contract of a specialist = the child Task itself (state, steps, result, error), read from TaskStore.
```

### 4.2 Built-in profiles (composed from existing tools only)

| Profile | Tool allowlist | Ceiling | Notes |
| --- | --- | --- | --- |
| `general` | full configured registry | HIGH | **SIMPLE mode only**. Same power as today's `POST /tasks`, with the same approvals |
| `files` | 9 workspace tools except `delete_file` | MEDIUM | writes need approval |
| `research` | 4 document tools, `recall`, `list_memories`, `search_files`, `read_text_file`, `list_directory`; browser observe/navigate subset **only if** the provider is enabled | MEDIUM (`index_document`) | no memory writes |
| **`coding`** | `coding_analyze_project`, `coding_search_text/symbols/files`, `coding_find_definitions`, **`coding_apply_patch`**, `read_text_file`, `list_directory`, `file_info`, `search_files`, `create_directory`, `write_text_file` | **HIGH** | can edit after approval (§5.2). `delete_file`/`move_file` excluded |
| `security` | workspace reads, `coding_*` searches + analyze, `inspect_document`, `list_memories` | LOW | read-only audit, never approval-gated |
| `browser` | `BROWSER_TOOL_NAMES` (19) **only if** `BROWSER_PROVIDER=playwright` | HIGH | per-tool policy; otherwise capability = UNSAFE at validation |
| `media` | (M4, D5) thin permissioned tools over `CreationService` / `media/` | MEDIUM | none in M1–M3 |

`effective_tools = {t ∈ registry : t.name ∈ allowlist ∧ t.permission_level ≤ ceiling}` is computed **before**
the child planner runs. A hallucinated tool therefore fails as the existing
`PlanningError("unknown tools")`. A profile whose allowlist names a tool above its ceiling is rejected
**when the profile is constructed** (fail-closed).

**Coding inspect → edit pattern** (why point 3 needs result passing): `CodeChange` requires
`original_sha256` + `original_size_bytes` (`coding/models.py:556`, checked in `coding/editing.py:39-40`), and
the plan contract has no step-output references. So one plan cannot both read a hash and patch with it. The
mission planner emits `inspect` (`coding_analyze_project` → `analyzed_files[].source_sha256/size_bytes`,
plus `read_text_file` for content) → `edit` (`depends_on=[inspect]`). The edit planner receives the hash via
`MissionContext` and builds `coding_apply_patch`. A stale hash fails closed inside the applier: no write
happens, and the failure is retry-safe. A new attempt **needs a new approval** (new step id).

### 4.3 Persistent parent-child model (review point 5)

**Why not the Task payload:** `Agent.run` creates `Task.create(request)` and overrides only the id
(`agent.py:316-318`). The executor checkpoint then **replaces** the placeholder row's payload. Fields placed
on the placeholder would be lost. So lineage lives in its own table, written once and never overwritten by
the agent loop. **The `Task` model is unchanged.**

```sql
CREATE TABLE IF NOT EXISTS task_lineage (
  task_id         TEXT PRIMARY KEY,                 -- = tasks.id (mission row or child row)
  kind            TEXT NOT NULL CHECK (kind IN ('mission','subtask')),
  mission_id      TEXT NOT NULL,                    -- = task_id for kind='mission'
  parent_task_id  TEXT,                             -- NULL for mission; = mission_id for depth-1 children
  subtask_id      TEXT,                             -- NULL for mission
  capability      TEXT,                             -- NULL for mission
  depends_on      TEXT NOT NULL DEFAULT '[]',       -- JSON array of subtask_ids
  attempt         INTEGER NOT NULL DEFAULT 1,
  plan_revision   INTEGER NOT NULL DEFAULT 1,
  created_at      TEXT NOT NULL,
  UNIQUE (mission_id, subtask_id, attempt)
);
CREATE INDEX IF NOT EXISTS idx_lineage_mission ON task_lineage(mission_id);

CREATE TABLE IF NOT EXISTS mission_plan_revisions (
  mission_id  TEXT NOT NULL,
  revision    INTEGER NOT NULL,
  plan_json   TEXT NOT NULL,                        -- validated MissionPlan only
  reason      TEXT NOT NULL,                        -- 'initial' | 'repair' | 'replan:<code>'
  created_at  TEXT NOT NULL,
  PRIMARY KEY (mission_id, revision)
);
```

- **Plain tasks have no lineage row.** Absence means `kind='task'`, so existing rows, tests and
  `data/*.sqlite3` need no migration. The tables are created lazily with `IF NOT EXISTS`. **M2a refinement:**
  they are created on the **first lineage write** (`create_mission`), not when the store is opened, and
  lineage reads on a database without them return "no lineage". `api.py` builds its default app at import
  time, so opening on construction would have modified every existing database, including the tracked
  `data/tasks.sqlite3`, even with no mission.
- **Write ordering:** (1) mission placeholder + lineage(mission) in one transaction → (2) plan revision →
  (3) mission steps checkpoint → (4) per subtask: child placeholder + lineage(subtask) in one transaction
  (`create_subtask`) → (5) mission step RUNNING + `output.child_task_id` checkpoint → (6) submit future.
  Lineage is the authority. The mission step's `child_task_id` is a cache that is reconciled on resume.
- `UNIQUE(mission_id, subtask_id, attempt)` makes a crash-and-retry dispatch idempotent: it cannot
  create a duplicate child.
- The mission row's steps (`tool_name="subtask"`, `input=SubTaskSpec`) give a self-describing current plan.
  Superseded steps after a replan → CANCELLED with `error="superseded:r<n>"` (a legal PENDING→CANCELLED step transition).
  Startup asserts that no real tool named `"subtask"` is registered.

### 4.4 State model (existing transitions only)

```
mission: CREATED→PLANNING→RUNNING⇄WAITING_FOR_USER→VERIFYING→COMPLETED|FAILED
         any non-terminal→CANCELLED; RUNNING/PLANNING/WAITING→PAUSED (only via recover_incomplete)
         replans happen while RUNNING (RUNNING→PLANNING is not legal and is not added)
child:   the unchanged single-task lifecycle
```

### 4.5 Approval lifecycle for subtasks (review point 2)

```
child executor: APPROVAL_REQUIRED(child_id, step_id)  ─► api.approval_callback  (UNCHANGED)
   │                                                     ├ child row RUNNING→WAITING_FOR_USER (existing mirror)
   │                                                     └ broker.request(ApprovalRequest(child_id, step_id, …)) blocks
   └► orchestrator.relay (subscribed to child bus):
         waiting[(child, step)] += ; mission RUNNING→WAITING_FOR_USER when count 0→1 (sole writer, under lock)
         emit SUBTASK_WAITING_FOR_APPROVAL{mission, subtask, child, step, tool, level}
UI: GET /approvals → [{task_id: child, step_id, tool_name, permission_level, reason,
                      + mission_id, subtask_id, capability, input_preview}]      ← additive fields (lineage lookup)
    POST /approvals/{child_id}/{step_id}?approved=…   ← existing endpoint and existing broker, no change
APPROVED  → child TOOL_STARTED → relay: count −1, mission back to RUNNING at 0; SUBTASK_APPROVAL_RESOLVED(approved)
            (if the child token was set in between, the post-approval check cancels BEFORE the tool runs)
DENIED / EXPIRED (timeout_s) / QUEUE FULL (max_pending) / NO CHANNEL → broker returns False → existing path:
            step PENDING→CANCELLED, TOOL_DENIED(approval_denied), child RUNNING→CANCELLED
            → relay SUBTASK_APPROVAL_RESOLVED(denied_or_expired) → orchestrator: mission cancel cascade
              (siblings: TOOL_DENIED(cancel_requested), dependents never dispatched) → mission CANCELLED,
              error "approval denied or expired: <tool> in subtask <id>". NO retry, NO replan.
              Exact transition/event table per cause and the event invariants: §4.8.
RESTART while waiting → the stored step is PENDING (verified: the executor moves a step to RUNNING only AFTER
            approval). recover_incomplete: child WAITING→PAUSED, mission →PAUSED, and the event-log classifier
            marks the step APPROVAL_INTERRUPTED (APPROVAL_REQUIRED, no TOOL_STARTED) → resumable. Approvals
            are in-memory by design, so nothing is auto-approved. Mission resume → child resume → a NEW
            APPROVAL_REQUIRED → the user must decide again. If TOOL_STARTED is durable for the step, it is
            TOOL_INTERRUPTED instead and resume is refused. Full rules: §4.7.
MISSION CANCEL while waiting → broker.cancel_task(child) → denial path above; a late POST /approvals → 409 (existing)
```

- **Input preview** (UI needs to see *what* is being approved; today only the tool description is shown):
  the step input is read from the child row (`store.get(child).steps[step_id].input`, which is persisted
  before the approval request), rendered through `bounded_value` + `redact_event_value`, and replaced by
  `"[redacted]"` when the tool's `ToolSpec.sensitive_input` is set. `coding_apply_patch` gets a structured
  summary: target path(s), original sha256 prefix and size, replacement size, changed-line count, and a
  bounded excerpt.
- **Deny vs expire:** both are handled the same way because the broker returns `bool` (no broker change,
  fail-closed). The outcome is reported as `denied_or_expired`. A finer distinction is possible later from
  the API side if needed, but it is not required for safety.
- **Pending-queue pressure:** `max_pending` (32) is global. Mission parallelism ≤2 keeps missions well
  below it. A full queue fails closed through the deny path.

### 4.6 Restart recovery (only from SQLite)

1. Startup: `store.recover_incomplete()` pauses RUNNING/PLANNING/WAITING rows, mission and children alike, and
   (**v3, D17**) classifies each non-terminal step from durable events (§4.7). **Nothing auto-resumes** (Phase 0 rule).
2. `POST /tasks/{mission}/resume` → `TaskManager.resume` looks up lineage. If `kind='mission'` it goes to
   `_resume_mission`, which **bypasses the plain-task "no RUNNING step" check** (mission steps are RUNNING while
   children run; §11 K3). The reconcile rules below take its place.
3. Reconcile each active mission step against `children(mission_id)` (latest attempt):

| Persisted child state | Action |
| --- | --- |
| no child row (crash before step 4) | dispatch attempt 1 (no side effects can have happened) |
| CREATED (placeholder, never ran) | dispatch it (same id, same lineage) |
| PAUSED, no RUNNING step | resume the child through the existing `resume` path (approval re-requested if needed) |
| PAUSED **with a RUNNING step** (interrupted mid-tool) | **refuse the mission resume** → `False` → API **409** `"mission has an interrupted subtask <id>; inspect or cancel"`. The mission stays PAUSED (the same rule Phase 0 applies to plain tasks) |
| COMPLETED | adopt the result (step COMPLETED) |
| FAILED / CANCELLED | apply §3.6 policy as if it had just happened |

4. A mission paused during PLANNING (no steps yet) → PAUSED→RUNNING and plan again (no side effects yet).
5. Mission resume is refused if the mission is already active in this process (same rule as today).

### 4.7 Restart during approval: event-log classification (v3)

**Measured** with `TaskManager` + a real SQLite `TaskStore` + a MEDIUM tool that blocks:

| Moment | Stored task state | Stored step status | Durable events (in order) |
| --- | --- | --- | --- |
| approval pending | WAITING_FOR_USER via the API mirror (RUNNING without the API) | **PENDING** | TASK_CREATED, PLAN_CREATED, TOOL_REQUESTED, APPROVAL_REQUIRED |
| tool body executing | RUNNING | **PENDING** | … APPROVAL_REQUIRED, **TOOL_STARTED** |
| tool returned | (continues) | COMPLETED / FAILED (checkpoint after the result) | … TOOL_COMPLETED / TOOL_FAILED |

**Consequences:**

1. **Correction of the review premise.** The step is **not** RUNNING while it waits for approval.
   `Executor._run_step` requests approval while the step is PENDING and calls `step.transition(RUNNING)` only
   after approval. A restart during approval therefore leaves a PENDING step in a PAUSED task. The existing
   Phase 0 `resume` accepts it, and the executor re-runs that step from `TOOL_REQUESTED` → a new
   `APPROVAL_REQUIRED` → a new broker entry in the new process. **No RUNNING→PENDING revert is needed**, and none
   is designed: that transition is illegal in `_STEP_TRANSITIONS`, and the design never performs it.
2. **Pre-existing Phase 0 gap (newly found; stated explicitly).** The executor **never checkpoints** the
   RUNNING status of a step: the first checkpoint after `transition(RUNNING)` is the one after the tool returns.
   So a crash **during the tool body** leaves the stored step PENDING. The Phase 0 rule "an interrupted RUNNING
   step is never resumed" (`TaskManager.resume`, `Executor.resume`, and the `recover_incomplete` docstring)
   **does not trigger** for real executions. Today, resuming would re-request approval (MEDIUM/HIGH) or
   **re-execute immediately** (LOW). The existing test `test_recovery_does_not_make_interrupted_step_resumable`
   uses a hand-written RUNNING row, which the real executor never produces. The test stays valid and unchanged.
3. **The durable-ordering property that makes event classification sound (verified in code):**
   `TaskManager` subscribes `store.append_event` before the agent starts. `EventBus.emit` calls handlers
   synchronously and **does not swallow exceptions**. `append_event` commits when its `with connect()` block
   exits. `ToolRuntime.execute` emits `TOOL_STARTED` **before** `registry.execute`, which validates input and
   then calls `tool.run`. Therefore: **if no `TOOL_STARTED` for (task, step) is durable, the tool body never
   ran.** A failing persist raises inside `emit` and aborts before the tool. RA8 pins this property, so a future
   change to EventBus error handling would fail loudly.

**Classifier** (new pure function `classify_step_for_recovery(stored_status, events_for_step)`). It is applied
by `recover_incomplete` to every step that is not terminal, in every task it pauses. Events are read from the
same database's `events` table, filtered by `task_id`, then by `step_id` in the payload.

| Stored step | Durable events for (task_id, step_id) | Class | Recovery action | Resume behaviour |
| --- | --- | --- | --- | --- |
| PENDING | none | `NOT_STARTED` | none | allowed: normal execution |
| PENDING | `TOOL_REQUESTED` and/or `APPROVAL_REQUIRED`, **no `TOOL_STARTED`** | `APPROVAL_INTERRUPTED` | none (already safe); `task.error = "paused while awaiting approval; resume requests approval again"` | allowed. A **new** `APPROVAL_REQUIRED` is emitted, and the tool runs **only after a new `decide(True)`** |
| PENDING | **`TOOL_STARTED`** (with or without `TOOL_COMPLETED`/`FAILED`/`INPUT_INVALID`/`OUTPUT_INVALID`) | `TOOL_INTERRUPTED` | step **PENDING→RUNNING** (legal transition); `task.error = "interrupted after tool <name> started; inspect or cancel"` | **refused**: the existing Phase 0 rule now applies → API 409. No automatic re-execution; the existing safe recovery policy applies (inspect, then cancel) |
| PENDING | `TOOL_DENIED` | `INCONSISTENT` (unreachable: `TOOL_DENIED` is persisted only in the same transaction as the CANCELLED step and the terminal task, §4.7 invariant) | step PENDING→RUNNING as a fail-closed marker; error `"inconsistent recovery state"` | refused |
| RUNNING | any | `TOOL_INTERRUPTED` (unchanged Phase 0 behavior) | none | refused |

- **Terminal-checkpoint invariant (M2a review corrections, `PHASE2_M2A.md` §7 and §8):** the executor persists a
  CANCELLED or FAILED step **only together with** the terminal task, in one checkpoint. No durable state has a
  non-terminal task with a CANCELLED/FAILED step.
- **Terminal events are atomic with the terminal checkpoint (§8):** `TOOL_DENIED` → `TASK_CANCELLED`,
  `TASK_FAILED` and `TASK_COMPLETED` are built first (`EventBus.build`: id and timestamp fixed, not dispatched),
  written by `TaskStore.save(task, events=…)` in the **same** SQLite transaction as the terminal task, and then
  dispatched in order with the same ids (`EventBus.publish`). The persistence subscriber's
  `INSERT OR IGNORE` on the event id makes the live copy a no-op. A crash therefore leaves either the previous
  checkpoint with no terminal event, or the terminal task with all of its terminal events exactly once. Recovery
  needs no repair step. `TOOL_DENIED` can never be durable without the CANCELLED step (INCONSISTENT row stays
  unreachable). Checkpoints that do not accept `events=` (test doubles) keep the old save-then-emit order.
- **Fail closed (`PHASE2_M2A.md` §9.1):** a terminal event is published only after its task + event transaction
  committed. If that save fails, nothing is published and the worker raises `TerminalPersistenceError` (logged).
  A task that is already terminal never receives a second terminal event. A genuinely absent row is an explicit
  event-only case.
- **Crashed child (`PHASE2_M2A.md` §10):** the terminal event follows the persisted state. FAILED is persisted
  with `TASK_FAILED{error}`. Where FAILED is not a legal transition (CREATED, PAUSED, WAITING_FOR_USER), CANCELLED
  is persisted with `TASK_CANCELLED{error, error_code/reason: "worker_failure"}`, which is distinct from a
  requested cancellation (`cancel_requested`). The transition map is unchanged.
- **Event ordering contract (§9.3):** `TaskStore.events` returns durable insertion order (SQLite `rowid` =
  commit order; writes are serialized), independent of timestamps. `after_event_id` is resolved to its rowid on
  every call and returns strictly later events, so pagination and the WebSocket re-drain never duplicate or skip.
  No schema change.
  Fail-closed for databases written by older code: `recover_incomplete` flags a non-terminal task with such a step
  as `"inconsistent recovery state: …; inspect or cancel"`, and both `TaskManager.resume` and `Executor.resume`
  refuse it (API 409). Cancel stays available.
- The rule is **any `TOOL_STARTED` ever recorded for this (task, step)**, and it is deliberately conservative. For
  example, `TOOL_INPUT_INVALID` implies the body did not run, but it is not special-cased.
- An approval granted just before the crash but **before** `TOOL_STARTED` is lost by design. The step is
  `APPROVAL_INTERRUPTED` and needs re-approval, because approvals are never persisted (RA9).
- **Missions:** children are classified the same way. In the mission reconcile matrix (§4.6), the row "PAUSED
  with a RUNNING step" now catches real `TOOL_INTERRUPTED` children → mission resume is refused (409, naming the
  child). `APPROVAL_INTERRUPTED` children are resumed through the existing path → approval is re-requested →
  `SUBTASK_WAITING_FOR_APPROVAL` is relayed again.
- **Alternative considered:** a write-ahead checkpoint of step RUNNING before `ToolRuntime`. It is rejected as
  the *sole* mechanism: it cannot tell "approved but not started" from "started", and re-requesting approval
  would then need the illegal RUNNING→PENDING revert. It can be added later as defence-in-depth.

**Scope decision D17: ✅ APPROVED as (a)** (§0.2). This is the only approved change to Phase 0 behavior:
- **(a, approved)** Apply the classifier to **all** tasks. This fixes the Phase 0 gap for plain tasks too. It is
  strictly more conservative: an outcome changes only when a durable `TOOL_STARTED` exists, turning
  "resumable" into "refused". Not-started steps stay resumable and re-request approval when needed.
- (b, not chosen) Apply it only to lineage tasks. Plain-task recovery would have stayed byte-identical to
  Phase 0, *including its gap*.
- Implemented in **M2a**, not M1. Under the approved option, the existing tests `test_recover_pauses_nonterminal_tasks` (no events → `NOT_STARTED`)
  and `test_recovery_does_not_make_interrupted_step_resumable` (RUNNING stays RUNNING) pass unchanged.

### 4.8 Child & mission terminal transitions on approval failure (v3)

**Child (executor path, verified in `executor.py::_run_step/_cancel_task`).** While the child waits, its
*in-memory* task is RUNNING. The API mirror changes only the *stored* row to WAITING_FOR_USER. The executor's
final checkpoint overwrites the row with the in-memory object.

| Cause | Broker result | Step | Child task (in-memory; stored row) | Child events, in order | Tool body runs? |
| --- | --- | --- | --- | --- | --- |
| user denies | `False` | PENDING→CANCELLED (checkpoint) | RUNNING→CANCELLED; row WAITING_FOR_USER→CANCELLED | TOOL_REQUESTED, APPROVAL_REQUIRED, TOOL_DENIED{reason: approval_denied}, TASK_CANCELLED{error_code: task_cancelled, tool_name} | **no** |
| timeout (`timeout_s`) | `False`; the pending entry is popped under the lock | same | same | same | **no** |
| queue full (`max_pending`) | `False` immediately; never listed in `/approvals` | same | same (row briefly WAITING_FOR_USER) | same | **no** |
| no approval channel | `False` | same | same (no mirror) | same | **no** |
| mission cancel during the wait (token set **before** `broker.cancel_task`) | `False` | same | same | TOOL_REQUESTED, APPROVAL_REQUIRED, TOOL_DENIED{reason: **cancel_requested**}, TASK_CANCELLED{reason: cancel_requested} | **no** |
| approved, then the token is seen before the tool | `True` | PENDING→CANCELLED (check sits **before** `transition(RUNNING)`) | RUNNING→CANCELLED; row RUNNING (mirror) → CANCELLED | APPROVAL_REQUIRED, TOOL_DENIED{reason: cancel_requested}, TASK_CANCELLED | **no** |
| approved, no cancel | `True` | PENDING→RUNNING→COMPLETED/FAILED | normal | APPROVAL_REQUIRED, TOOL_STARTED, TOOL_COMPLETED/FAILED | yes, exactly once |

- **Checkpoint ordering (M2a review corrections):** for every row above, the step change, the task's terminal
  transition **and** the `TOOL_DENIED` / `TASK_CANCELLED` events are written in **one** SQLite transaction (the
  earlier "checkpoint" after the step, while the task was still RUNNING, is gone; §8 moved the terminal events
  into the same transaction). Event types, payloads and order are unchanged: `TOOL_DENIED` → `TASK_CANCELLED`.
- **Mission `TASK_CANCELLED` delivery (`PHASE2_M2A.md` §9.2):** written in one transaction with the CANCELLED mission
  row. In M2a a mission has no `EventBus`; WebSocket and REST consumers read it from the durable store. **M2b
  constraint:** once the orchestrator's mission bus exists, it must publish the *same* event object only after the
  commit (same `event_id` → no duplicate row).
- **Legality:** every transition is in today's maps. Task: RUNNING→CANCELLED, WAITING_FOR_USER→CANCELLED and
  WAITING_FOR_USER→RUNNING are allowed. Step: PENDING→CANCELLED and PENDING→RUNNING are allowed. **No transition
  is added.** The store does not validate transitions; it persists the executor's object. That object never
  enters WAITING_FOR_USER, so no illegal in-memory transition can occur.
- **Broker race safety (existing, verified):** `request` and `decide` serialize on one `Condition`. On expiry
  the pending entry is popped under the lock, so a late `decide` returns `False` (API 409) and can never be
  applied afterwards. A decision that arrives before expiry is returned. `cancel_task` writes denials only for
  keys that are still pending.
- **Interface change D18:** recording `cancel_requested` instead of `approval_denied` needs the executor's
  denial branch to consult the token. Without it, siblings cancelled by the cascade would be logged as
  `approval_denied` although no user denied them, which is a contradictory audit trail. Plain tasks carry no
  token (D11), so Phase 0 events are unchanged, including `test_cancel_running_task_via_pending_approval`.

**Mission (orchestrator, sole writer, under its lock):**
1. The relay receives the child's `TOOL_DENIED`. If `reason=approval_denied` and the orchestrator had not set
   that child's token → origin = user / expiry / queue → `SUBTASK_APPROVAL_RESOLVED{outcome: denied_or_expired}`.
   If `reason=cancel_requested` → `{outcome: cancelled}`.
2. Set the mission token (`reason="approval_denied_or_expired:<subtask_id>"`) → `MISSION_CANCEL_REQUESTED`. From
   this point the waiting counter may reach 0, but the mission **does not bounce back to RUNNING**. No dispatch,
   retry, replan, synthesis or verification follows.
3. Cascade: for each sibling, `child_token.set` → `broker.cancel_task(child)` → `future.cancel()` if queued.
4. Wait until **every child's stored row is terminal**, then emit `SUBTASK_CANCELLED{error_code:
   approval_denied | mission_cancelled}` for each. Mission step of the denied child: RUNNING→CANCELLED. A sibling
   that finished COMPLETED during the race keeps its COMPLETED step and result. Unstarted steps:
   PENDING→CANCELLED(`mission_cancelled`).
5. Mission WAITING_FOR_USER→CANCELLED or RUNNING→CANCELLED (both legal), with error `"approval denied or
   expired: <tool> in subtask <id>"`. `TASK_CANCELLED{error_code: approval_denied_or_expired}` is the mission's
   last event before the existing `TASK_STREAM_COMPLETE` sentinel.

**Event invariants.** The helper `assert_mission_event_invariants(store, mission_id)` checks them in **every**
mission test:
- **I1** Per (task, step), `TOOL_STARTED` and `TOOL_DENIED` are mutually exclusive, and no event for that step
  follows `TOOL_DENIED`.
- **I2** Every MEDIUM/HIGH `TOOL_STARTED` is preceded, for the same step, by `APPROVAL_REQUIRED` **and** a
  `decide(True)` in the current process (broker spy).
- **I3** Exactly one terminal event per task (`TASK_COMPLETED|FAILED|CANCELLED`), and it is that task's last event.
- **I4** The mission's terminal event comes after every child's terminal event. After
  `MISSION_CANCEL_REQUESTED` there is no `SUBTASK_DISPATCHED`, `MISSION_SYNTHESIZED` or `MISSION_VERIFIED`.
- **I5** Mission COMPLETED ⇒ every active step is COMPLETED. A mission is never COMPLETED after any
  `SUBTASK_APPROVAL_RESOLVED{denied_or_expired}`.
- **I6** The tool-body invocation counter (spy) equals the number of `TOOL_STARTED` events.
- **I7** Each task's stored terminal state matches its last terminal event.

---

## 5. Security & permission model

### 5.1 Preserved unchanged
- Phase 0: `_SecurityMiddleware` (Bearer + `hmac.compare_digest`, origin/loopback policy, `_PUBLIC_PATHS`, WS
  close-before-accept, cursor pagination). `/missions*` routes sit behind it and are added to the parametrized
  auth tests.
- Permission stack: `PermissionPolicy` → `PermissionManager.check` → `ApprovalBroker` (fail-closed) →
  `ToolRuntime(decision=ALLOWED)` backstop → `_permission_authorization_scope`. **There is no new execution path.**
- Static boundaries: the FORBIDDEN_MODULES scan automatically covers `orchestration/` and `cancellation.py`
  (no subprocess, socket, eval or network). `NETWORK_CLIENT_ALLOWLIST` stays **exactly**
  `{"urllib.request": {"providers/ollama_provider.py"}}`. Phase 2 adds no network client, no shell, no
  generic fetch, and does not wire `coding_worker.run_verification` (D6).
- Events: every new event passes `bounded_value`/`redact_event_value`. Dependency results and synthesis inputs
  are always labeled UNTRUSTED data, never instructions.

### 5.2 Coding edits: the ceiling permits requesting HIGH; it never grants it (review point 3)
`coding_apply_patch` is in the coding allowlist with ceiling HIGH. User approval stays mandatory through
**four independent layers**:
1. **Policy:** HIGH → `REQUIRES_APPROVAL` (`PermissionPolicy` default; `create_configured` builds
   `PermissionManager(approval=approval)` with the default policy, which no env setting can change today).
2. **Orchestration invariant:** `build_specialist_agent` refuses to build any subtask agent whose policy maps
   MEDIUM or HIGH to `ALLOWED` (`OrchestrationConfigError` → mission FAILED before dispatch). This protects against
   a future policy setting silently auto-approving inside missions.
3. **Tool self-check (existing):** `CodingApplyPatchTool.run` refuses unless an active executor
   `_permission_authorization_scope` exists for exactly this tool and level (`coding/tools.py`, "Executor
   permission is the only authorization path"). The orchestrator, or any direct call, cannot apply a patch.
4. **Data preconditions (existing):** `CodePatchApplier` checks SHA-256 and size per file. A stale or
   hallucinated precondition fails closed without writing.
Each new attempt or replan creates new step ids, so **an approval is never reused**.

---

## 6. Model-routing strategy

Goal: right-size models per capability **without hardcoding quality assumptions** — routing is
pure configuration; wrong user config degrades gracefully, never breaks the abstraction.

1. **Mechanism (zero core changes):** a provider instance owns one default model, and
   `build_gateway(settings, env=…)` already accepts an env mapping. Routing =
   per-capability `Settings(model_name=NOVA_MODEL_<CAP> or MODEL_NAME)` +
   provider-specific env overlay (`OLLAMA_MODEL=…` for ollama) → one gateway instance per
   capability, built once at startup, sharing `MODEL_PROVIDER`, `MODEL_TIMEOUT_S`,
   `MODEL_MAX_RETRIES`. `ModelProvider`/`ModelGateway`/Phase 1 Ollama: **untouched**.
2. **Config surface (additive `.env.example` block):**
   `NOVA_MODEL_CODING`, `NOVA_MODEL_RESEARCH`, `NOVA_MODEL_SECURITY`, `NOVA_MODEL_BROWSER`,
   `NOVA_MODEL_FILES`, `NOVA_MODEL_MEDIA`, `NOVA_MODEL_SYNTHESIS` — all optional, falling back to
   `MODEL_NAME`. `SpecialistProfile.model_route_key` is only the *name of the env key* it reads.
3. **Degenerate cases:** `MODEL_PROVIDER=mock` ⇒ all routing collapses to the mock (offline
   default unchanged); a hint naming a missing Ollama model ⇒ the existing Phase 1
   `ProviderConfigurationError` with the `ollama pull` hint, surfaced as a controlled subtask
   failure (never a crash); synthesis has the deterministic fallback (§3.3 step 4) so a
   degraded model can never strand a mission that already did its work.
4. **What we deliberately do NOT do:** no model-quality database, no automatic capability probing,
   no downloads, no second gateway class.

---

## 7. Reuse map for `nova-agent-source.zip` — ⛔ PENDING INPUT

*The ZIP is not available in this environment (verified: repo, all git history, `/home`, `/tmp`).
This section will be completed as a follow-up once the file is provided. Template — what I will
extract and map:*

| ZIP area (expected) | Will inspect for | Map onto (existing home) | Integration rule |
| --- | --- | --- | --- |
| Arabic RTL UI | layout/components/i18n strings, task/event widgets | `apps/frontend/index.html` (already `lang="ar" dir="rtl"`) → mission view extension | merge into the ONE frontend; no second runtime/page app |
| Voice | STT/TTS pipelines, wake/transport logic | `voice/` (D22 transport), `voice/tools.py` | provider-neutral seam only; no cloud keys |
| Media | render/export pipelines, formats | `media/`, `creation-agent/`, `services/worker/media_worker.py` (FFmpeg allowlist) | behind tools/services with workspace bounds (D5) |
| Files | file ops, upload/download handling | `workspace.py` + `workspace_tools/` | only inside `WORKSPACE_ROOT`; anything wider = reject |
| Anything else | orchestrator/multi-agent hints | compare against §3 — adopt only if it matches this architecture | never import a second engine |

**Acceptance for this section when completed:** every ZIP feature classified as
`reuse as-is | adapt into existing module | not safe / drop`, with a one-line reason each.

---

## 8. Risks, trade-offs, decisions

### 8.1 Risks & mitigations

| ID | Risk | Mitigation |
| --- | --- | --- |
| R1 | Nested-pool deadlock | Three separate pools (§3.4); a mission never waits on its own pool. Static test: the orchestrator never calls `TaskManager.submit` (plain-pool) |
| R2 | Cancel latency during long model calls (Windows + local Ollama, CPU inference) | Documented bound (§3.4). Checks run before and after every bounded operation. The UI shows `MISSION_CANCEL_REQUESTED` immediately. No force-kill (Phase 0) |
| R3 | Small local models produce bad plans | §3.5 classes. INVALID gets ≤1 repair. Nothing ever falls back to broader execution. SIMPLE mode keeps trivial requests cheap |
| R4 | Crash consistency | Durable-first ordering (§4.3), `UNIQUE` attempt key, reconcile matrix (§4.6), interrupted-mid-tool ⇒ explicit inspection |
| R5 | Cross-mission context leakage | `MissionContext` holds only declared-dependency results of the *same* mission. Memory writes stay explicit (D18). Recorded `ModelRequest` isolation test (O10) |
| R6 | Approval fatigue (many prompts per mission) | Profiles keep most work LOW. The preview makes each decision informed. Approvals are never batched or reused (deliberate) |
| R7 | Context budget for small models (coding edit needs file content) | Dependency budgets (§3.6). Content > `NOVA_DEP_RESULT_MAX_CHARS` ⇒ the edit subtask fails as INVALID input instead of truncating code (structured fields are never truncated) |
| R8 | Event-relay callback runs on the child thread | Relay only updates counters and checkpoints the mission under the orchestrator lock. It never blocks or calls the broker. Exceptions are contained (EventBus contract) |
| R9 | Scope creep toward a second engine | Static tests: `orchestration/` imports neither `ToolRuntime` nor `ToolRegistry.execute`, and `Agent.run` is only called from `TaskManager` worker functions |

### 8.2 Trade-offs (alternatives rejected)
- **Lineage table** vs fields on `Task`: Task fields would be overwritten by `Agent.run` (§11 K2), or would
  require changing the canonical loop's task construction.
- **ContextVar cancellation scope** vs a token parameter: `agent_factory` is zero-argument
  (`Callable[[], Any]`) and is injected by tests and the API. A parameter would break that contract.
  The scope pattern already exists for permissions.
- **Zero-core-change cancel via a permission wrapper** (a `PermissionManager` that returns DENIED once
  cancelled): rejected. Cancellations would be logged as `denied_by_policy`, which misreports user intent in
  the audit trail.
- **Denial ⇒ cancel the whole mission** vs continuing independent branches: the user said no. Continuing
  could pursue the same goal by another route. Safer default (D14).
- **Planner-wrapper result passing** vs extending `ContextBuilder`: `ContextKind` is `Literal["memory","document"]`.
  Dependency results are not retrieval results and get their own budget.

### 8.3 Decisions requiring approval

You approved the direction of D1–D8 in principle. The v2 revisions and new decisions are **bold**.

| # | Decision | Recommendation |
| --- | --- | --- |
| **D1′** | Mission representation | Mission = `Task` row run by the orchestrator. Lineage lives in the **`task_lineage` + `mission_plan_revisions` tables**. **No `Task`/`TaskStep` model change** (revised from v1's `step_type` field) |
| D2 | API | `POST /missions`, `GET /missions/{id}`. Existing `/tasks/{id}` routes serve mission rows |
| D3 | Parallelism | Serial in M2 (subtask pool = 1). ≤2 in M4 |
| D4 | Conversation history | Defer |
| D5 | Media | Permissioned tools over `CreationService` in M4 |
| D6 | `coding_worker` subprocess | Keep unwired |
| D7 | Routing | `NOVA_MODEL_<CAPABILITY>` overrides (§6) |
| **D8′** | Decomposition failure | §3.5 failure policy (TRANSIENT, INVALID, UNSAFE, CONFIG, PROVIDER_FAILURE; the last one added by the M1 review, §0.3). **No generalist fallback on any failure.** INVALID gets ≤1 repair. UNSAFE gets no repair. (v1 D8 withdrawn) |
| D9 | ZIP | **PENDING INPUT** |
| **D10** | Cooperative cancellation | `CancellationToken` + `cancellation_scope` ContextVar. Additive checks in `executor.py`/`agent.py` (no-op without a scope) |
| **D11** | Cancellation scope | Honor tokens only for missions and subtasks in Phase 2. Plain-task cancel stays byte-identical to Phase 0. Extending to plain tasks = a separate later decision |
| **D12** | Approval enrichment | Additive `/approvals` fields (`mission_id`, `subtask_id`, `capability`, `input_preview` bounded, redacted, and sensitive-aware) |
| **D13** | Subtask control | Direct `cancel`/`resume` on a subtask → 409. The mission is the single control point. Approvals are still decided per child step |
| **D14** | Denial / expiry semantics | Deny ≡ expire ≡ queue-full ⇒ mission CANCELLED, no retry or replan |
| **D15** | Coding profile ceiling | HIGH with `coding_apply_patch`. 4-layer approval enforcement (§5.2). Inspect→edit pattern |
| **D16** | Default budgets | §3.6 values (subtasks 6/≤12, repairs 1, replans 1, attempts 2, model calls 24, deadline 1800 s, active missions 1) |
| **D10′** | Token propagation (v3) | Explicit token argument to the worker functions + `cancellation_scope` entered on the worker thread + parent-linked child tokens. No reliance on ContextVar inheritance (§3.4.1) |
| **D17** | Event-based recovery classification (v3). **Changes `TaskStore.recover_incomplete`** | ✅ **APPROVED (a):** all tasks; also fixes the Phase 0 mid-tool gap. The only approved Phase 0 change (§0.2); everything else in Phase 0 is preserved. Implemented in M2a |
| **D18** | Cancel-reason attribution (v3). **Changes the executor denial branch** | `cancel_requested` when the token is set, otherwise `approval_denied`. Plain tasks unchanged |

---

## 9. Testing & rollout plan

Baseline: **1009 passed / 5 skipped**, mypy 0/203, ruff clean. Every milestone ends with all of these green
plus its new tests. Existing tests are never deleted or weakened. `data/*.sqlite3` stays byte-identical. All
new tests run offline (mock provider, fake tools using `threading.Event` for deterministic blocking). There are
no sleeps-as-synchronization: waits use bounded `Event.wait` and terminal-state polling with a timeout.

### 9.1 Cross-cutting regression gates
- **G1:** every pre-existing test passes unmodified (Phase 0 cancel/resume/auth/WS suites, Phase 1 Ollama suites).
- **G2:** `NETWORK_CLIENT_ALLOWLIST` exact-equality assertion unchanged. FORBIDDEN_MODULES scan includes `orchestration/`.
- **G3:** with no mission submitted, the demo request's event sequence equals the baseline
  `TASK_CREATED → PLAN_CREATED → TOOL_REQUESTED → TOOL_STARTED → TOOL_COMPLETED → TASK_COMPLETED`.
- **G4:** an old-schema `tasks.sqlite3` fixture opens, lists and resumes as before (new tables created lazily).

### 9.2 Acceptance tests per review point

**Point 1: subtask registration & cancellation**

| ID | Test | Pass criterion |
| --- | --- | --- |
| C1 | `test_subtask_registered_before_execution` | right after `submit_subtask`: `manager.active(child)` is True, the child row exists, the lineage row exists, a token exists; the fake tool's call counter is still 0 |
| C2 | `test_mission_cancel_stops_running_child_at_step_boundary` | child plan of 3 LOW steps, step 1 blocks on an Event; cancel the mission, then release. Steps 2–3 are CANCELLED with **no** `TOOL_STARTED`; child CANCELLED; mission CANCELLED; both have `TASK_CANCELLED` |
| C3 | `test_mission_cancel_prevents_new_dispatch` | DAG s1→s2, cancel during s1: s2 has **no lineage row** and no `SUBTASK_DISPATCHED`; s2 step CANCELLED(`mission_cancelled`) |
| C4 | `test_mission_cancel_denies_pending_child_approval` | child blocked on approval; cancel: `broker.list_pending()` is empty within 2 s; tool counter is 0; mission CANCELLED |
| C5 | `test_mission_cancel_cancels_queued_child` | subtask pool saturated; queued child's future is cancelled; child CANCELLED; it never emitted `TASK_CREATED` |
| C6 | `test_cancel_paused_mission_after_restart_cascades` | after `recover_incomplete` + a new manager: cancel the mission; every non-terminal child is CANCELLED in the store; no worker started |
| C7 | `test_mission_not_terminal_while_tool_in_flight` | while a blocking tool runs after cancel, the mission is non-terminal and `MISSION_CANCEL_REQUESTED` was emitted. After release, the mission is CANCELLED and the tool's own completion is recorded (no force-kill) |
| C8 | `test_cancel_after_approval_before_tool` | the token is set between approval and execution: the step is CANCELLED and the approved tool **did not run** |
| C9 | `test_direct_subtask_cancel_resume_rejected` | `POST /tasks/{child}/cancel` and `/resume` → 409, and the detail names the mission id |
| C10 | `test_plain_task_cancel_unchanged` + `test_no_scope_is_noop` | running plain task without approval: `cancel()` is False (Phase 0). Executor/Agent without a scope: identical event sequence (G3) |

**Point 2: approval lifecycle**

| ID | Test | Pass criterion |
| --- | --- | --- |
| A1 | `test_approvals_list_includes_mission_linkage` | `GET /approvals` item has `task_id`=child, `step_id`, `mission_id`, `subtask_id`, `capability`, `input_preview` (≤ bound). The 5 existing fields are unchanged |
| A2 | `test_mission_waiting_mirrors_child_and_resumes` | mission row is WAITING_FOR_USER and `SUBTASK_WAITING_FOR_APPROVAL` carries child+step. After approve: mission RUNNING, tool executed **exactly once**, mission COMPLETED |
| A3 | `test_two_children_waiting_counter` | (M4, parallel) approve one → mission still WAITING_FOR_USER; approve both → RUNNING |
| A4 | `test_child_denial_cancels_mission_without_replan` | deny: child CANCELLED (`TOOL_DENIED approval_denied`); mission CANCELLED; mission-planner call count unchanged; siblings cancelled; dependents never dispatched |
| A5 | `test_child_approval_expiry_fails_closed` | broker `timeout_s=0.05`: same outcome as A4, `outcome=denied_or_expired`, tool counter 0 |
| A6 | `test_approval_queue_full_fails_closed` | `max_pending=1` already occupied: child denied immediately; mission CANCELLED; nothing executed |
| A7 | `test_restart_during_approval_requires_reapproval` | recover: child PAUSED, step PENDING. Mission resume → a **new** pending approval; tool counter 0 until `decide(True)` |
| A8 | `test_late_decision_after_cancel_is_409` | `POST /approvals/{child}/{step}` after mission cancel → 409 |
| A9 | `test_preview_redacts_sensitive_and_secrets` | `sensitive_input` tool → `"[redacted]"`; secret-like keys redacted; `coding_apply_patch` preview shows path, sha prefix and sizes, and is bounded |
| A10 | `test_api_mission_approval_e2e` | TestClient: `POST /missions` → poll `/approvals` → approve → WS mission stream ends `TASK_COMPLETED` → `TASK_STREAM_COMPLETE` |

**Point 3: coding permissions**

| ID | Test | Pass criterion |
| --- | --- | --- |
| P1 | `test_coding_profile_effective_tools` | includes `coding_apply_patch`; excludes `delete_file`/`move_file`; ceiling HIGH; a profile with an allowlist tool above its ceiling → construction error |
| P2 | `test_apply_patch_in_subtask_requires_approval` | `APPROVAL_REQUIRED(level=HIGH)` precedes any `TOOL_STARTED`; with no decision the file's sha256 is unchanged |
| P3 | `test_apply_patch_after_approval_edits_file` | approve: the file content equals the replacement; `TOOL_COMPLETED`; mission COMPLETED |
| P4 | `test_apply_patch_denied_file_untouched` | deny: file byte-identical; mission CANCELLED |
| P5 | `test_auto_allow_policy_rejected_for_missions` | subtask policy with `high=ALLOWED` → `OrchestrationConfigError`; mission FAILED; no child row |
| P6 | `test_inspect_then_edit_passes_hash` | the edit planner's recorded `context` contains `source_sha256` from the inspect output (whole, not truncated); patch applies |
| P7 | `test_stale_hash_fails_closed_then_reapproval` | file changed between inspect and edit → `TOOL_FAILED`, no write; retry/replan creates a new step and a **new approval request** |
| P8 | `test_apply_patch_unreachable_outside_executor` | the orchestrator module has no registry/runtime imports (static); a direct `tool.run` without a scope → error (existing guard) |

**Point 4: decomposition failure**

| ID | Test | Pass criterion |
| --- | --- | --- |
| D-1 | `test_simple_request_runs_single_subtask` | `mode=single` → 1 lineage child, normal events, `MISSION_PLAN_REJECTED` absent |
| D-2 | `test_transient_planning_failure` | provider transient × (retries+1) → FAILED `decomposition_unavailable`, `retryable=true`; 0 lineage children; 0 tool events |
| D-3 | `test_invalid_plan_one_repair_then_fail` | 2 malformed responses → exactly 2 planner calls → FAILED `invalid_mission_plan`; 0 children |
| D-4 | `test_invalid_plan_repair_succeeds_without_echo` | malformed then valid → proceeds; the repair prompt contains validator codes and **no** substring of the first response |
| D-5 | `test_unsafe_plan_rejected_without_repair` | parametrized: disabled `browser`, `general` in multi, nesting request, out-of-profile tool name → exactly **1** planner call, FAILED `unsafe_mission_plan`, `MISSION_PLAN_REJECTED` |
| D-6 | `test_cycle_and_unknown_dependency_invalid` | classified INVALID (repairable), never UNSAFE |
| D-7 | `test_config_error_surfaces_pull_hint` | missing Ollama model → FAILED `provider_configuration`, message names the requested model |
| D-8 | `test_no_failure_class_reaches_execution` | parametrized over TRANSIENT/INVALID/UNSAFE/CONFIG/PROVIDER_FAILURE: the `specialist_factory` spy is **never called** (in particular, never with `general`) |
| D-9 | `test_generic_provider_error_is_provider_failure_not_transient` + `test_generic_provider_error_is_not_retried_through_the_gateway` (M1 review) | generic `ProviderError` → FAILED `provider_failure`, `retryable=false`, never TRANSIENT; exactly 1 provider call through `ModelGateway(max_retries=3)` with 0 backoff sleeps, while `TransientProviderError` is retried 3 times and reported as TRANSIENT/retryable |

**Point 5: persistent lineage & recovery**

| ID | Test | Pass criterion |
| --- | --- | --- |
| L1 | `test_create_subtask_is_atomic` | injected failure inside the transaction → neither the child row nor the lineage row exists |
| L2 | `test_lineage_survives_restart` | a new `TaskStore` on the same file: `children(mission)` returns `subtask_id`, `capability`, `depends_on`, `attempt`, `parent_task_id`, `plan_revision` exactly |
| L3 | `test_agent_checkpoint_does_not_erase_lineage` | after the child's `Agent.run` overwrites its payload, the lineage row is intact |
| L4 | `test_mission_resume_reconcile_matrix` | parametrized over the 6 rows of §4.6, each producing the specified action (incl. 409 for interrupted mid-tool, mission stays PAUSED) |
| L5 | `test_replan_persists_revision_and_supersedes_steps` | revision 2 row with `reason=replan:<code>`; superseded steps CANCELLED(`superseded:r2`); completed steps untouched |
| L6 | `test_old_schema_db_compatible` | = G4 |
| L7 | `test_duplicate_attempt_rejected` | a second `create_subtask` for the same (mission, subtask, attempt) → rejected; no duplicate future |
| L8 | `test_get_mission_from_store_only` | a fresh `create_app` on the same DB (no in-memory state) → `GET /missions/{id}` lists all children with lineage |

**Point 6: central orchestrator**

| ID | Test | Pass criterion |
| --- | --- | --- |
| O1 | `test_orchestrator_cannot_execute_tools` | static: no `ToolRegistry`/`ToolRuntime` import or constructor parameter in `orchestration/orchestrator.py` |
| O2 | `test_dependency_gating_order` | `SUBTASK_DISPATCHED(s2)` is always after `SUBTASK_COMPLETED(s1)` |
| O3 | `test_result_passing_scoped_bounded_untrusted` | s2 context holds s1's result labeled UNTRUSTED and ≤ budget; independent s3 receives **nothing** from s1 |
| O4 | `test_replan_after_retry_safe_failure` | LOW-only failure → `MISSION_REPLANNED`; completed subtasks not re-run (no new lineage for them) |
| O5 | `test_no_retry_or_replan_after_side_effect` | a MEDIUM step completed, then failure → mission FAILED; no planner call; no new attempt |
| O6 | `test_dependents_cancelled_on_dependency_failure` | dependents CANCELLED(`dependency_not_completed`), never dispatched |
| O7 | `test_synthesis_and_flagged_fallback` | normal: result contains a summary and all leaf subtasks; synthesis provider error → `synthesis_mode="deterministic"` + event |
| O8 | `test_verifier_reads_store` | a child row tampered to FAILED before verification → mission FAILED |
| O9 | `test_budgets_enforced` | subtask cap, model-call cap and deadline each → controlled FAILED `mission_budget_exceeded` + cancel cascade |
| O10 | `test_cross_mission_isolation` | two concurrent missions: no recorded `ModelRequest` of A contains B's objective or results |

**v3, point 1: ContextVar propagation**

| ID | Test | Pass criterion |
| --- | --- | --- |
| CX1 | `test_cancel_from_foreign_thread_stops_child_at_next_step` | The child plan has 2 LOW steps; step 1's tool blocks on an Event. Recorded thread ids satisfy **caller ≠ mission thread ≠ child thread**. Inside tool 1, `current_cancellation() is child_token`. The test thread calls `manager.cancel(mission)` → `True`, and while tool 1 is still blocked, `child_token.is_set()` is already True. After release: step 2 is CANCELLED with **no** `TOOL_REQUESTED`/`TOOL_STARTED`; the child has `TASK_CANCELLED{reason: cancel_requested}`; the mission is CANCELLED; I1–I7 hold |
| CX2 | `test_child_sees_parent_cancel_without_orchestrator_loop` | The orchestrator's wait hook is held blocked. Setting the mission token alone stops the child at the next boundary, proving the parent link and not the relay |
| CX3 | `test_scope_reset_on_reused_worker_thread` | Subtask pool size 1. Child A (cancelled) and child B run on the **same thread id**. Inside B's tool, `current_cancellation() is token_B` and it is not set. B COMPLETES |
| CX4 | `test_plain_task_worker_has_clean_scope` | A plain task submitted from a thread that holds an active scope: its tool sees `current_cancellation() is None`. Event sequence = G3 |
| CX5 | `test_propagation_independent_of_context_inheritance` | Parametrized pool: (i) a standard `ThreadPoolExecutor`; (ii) a test executor that runs each job inside the submitter's `copy_context()` (emulating 3.14 inheritance) while the submitter holds an unrelated token. In both cases the tool sees **exactly** `child_token`, and the cancel outcome equals CX1 |
| CX6 | `test_agent_core_has_no_hidden_thread_hops` | Static scan: no `threading.Thread`/`ThreadPoolExecutor`/`copy_context`/`to_thread`/`run_in_executor` in `agent_core` outside `task_manager/` and `cancellation.py`. This guards the single-thread assumption behind §3.4.1 item 5 |

**v3, point 2: restart during approval**

| ID | Test | Pass criterion |
| --- | --- | --- |
| RA1 | `test_restart_during_approval_requires_new_approval` (real crash) | A `multiprocessing` **spawn** child process (works on Windows) runs `TaskManager` on the DB file. The HIGH tool appends to a marker file when its body runs. The parent waits until `APPROVAL_REQUIRED` is durable, then calls `Process.kill()`. The parent then opens a new `TaskStore`, runs `recover_incomplete` → task PAUSED, step PENDING, class `APPROVAL_INTERRUPTED`. New manager + new broker → `resume` True → a **new** pending entry appears. The **marker is absent** until `decide(True)`; afterwards the task is COMPLETED and the marker count is exactly 1. Deny variant → CANCELLED, marker absent |
| RA2 | `test_restart_after_tool_started_never_auto_reruns` (real crash) | The tool body appends `started` then blocks. Kill after the marker. Recovery → step PENDING→**RUNNING** (from `TOOL_STARTED` evidence) plus an error. `resume` → False / API 409. **No** new `APPROVAL_REQUIRED`. The marker count stays 1 |
| RA3 | `test_recovery_classifier_matrix` | Pure and parametrized over the 5 rows of §4.7 |
| RA4 | `test_recover_reconciles_pending_step_with_tool_started` | Store level: a hand-written row (step PENDING) plus a `TOOL_STARTED` event → after recovery the step is RUNNING and `resume` is refused |
| RA5 | `test_existing_recovery_tests_unchanged` | Both tests in `test_resume_recovery.py` pass **unmodified** (part of G1) |
| RA6 | `test_mission_restart_during_child_approval` (real crash) | Mission resume → the child resumes → `SUBTASK_WAITING_FOR_APPROVAL` is emitted again on the mission stream → the tool marker stays absent until `decide(True)` |
| RA7 | `test_mission_restart_after_child_tool_started` (real crash) | Mission resume → 409 naming the child. The mission stays PAUSED. No new lineage row and no dispatch |
| RA8 | `test_tool_started_durable_before_tool_body` | (i) The tool body reads the store and finds its own `TOOL_STARTED`. (ii) With a store whose `append_event` raises, the tool body is **never invoked** (counter 0). This pins the ordering property |
| RA9 | `test_approved_but_not_started_crash_requires_reapproval` (real crash) | An approval callback returns True after `decide`, then a test hook blocks before `ToolRuntime`; the process is killed. Recovery → `APPROVAL_INTERRUPTED` → resume → a **new** approval is required. The marker is absent until then |

**v3, point 3: child terminal state on approval failure** (every test also runs `assert_mission_event_invariants`)

| ID | Test | Pass criterion |
| --- | --- | --- |
| AF1 | `test_child_deny_transitions_and_events` | The exact child event sequence from §4.8. Step CANCELLED, child CANCELLED (stored row too), tool counter 0. Mission CANCELLED with `error_code=approval_denied_or_expired`. The mission never re-entered RUNNING after `MISSION_CANCEL_REQUESTED` |
| AF2 | `test_child_timeout_transitions_and_late_decide` | `timeout_s=0.05`: same as AF1. A later `POST /approvals/{child}/{step}` → 409. The tool never runs |
| AF3 | `test_child_queue_full_transitions` | `max_pending=1`, pre-occupied: the child is never listed in `/approvals`. Same transitions as AF1. Counter 0 |
| AF4 | `test_child_no_channel_transitions` | `approval=None`: same transitions. Counter 0 |
| AF5 | `test_cascade_sibling_reason_is_cancel_requested` | (M4, parallel) one child denied while a sibling waits: the sibling's `TOOL_DENIED{reason: cancel_requested}`; the mission records `SUBTASK_APPROVAL_RESOLVED{cancelled}` for the sibling and `{denied_or_expired}` for the denied child |
| AF6 | `test_approved_then_cancelled_tool_not_run` | The token is set between `decide(True)` and the tool: step CANCELLED, `TOOL_DENIED{cancel_requested}`, counter 0 |
| AF7 | `test_decide_vs_expiry_race_consistent` | 200 iterations of `decide(True)` racing the timeout boundary. Each run is either (decide → True, tool ran once, COMPLETED) or (decide → False/409, tool never ran, CANCELLED). Never anything else |
| AF8 | `test_plain_task_denial_events_unchanged` | Plain task (no token): Phase 0 sequence with `reason: approval_denied`, including after `broker.cancel_task` |

### 9.3 Milestones (stop for review between each)

| Milestone | Scope | Acceptance |
| --- | --- | --- |
| **M1: Contracts (no wiring)** ✅ done, see `PHASE2_M1.md` | `contracts.py`, `validation.py`, `specialists.py` (profiles + `effective_tools` + invariant), `mission_planner.py` (Model decomposer; the deterministic `MockMissionPlanner` moves to M2b, where mock-mode wiring needs it), `context.py` | P1, P5 (unit level), D-1…D-8 (decomposer/contract level), O3 (formatting level) + G1–G2; **zero changes to existing modules** |
| **M2a: Control plane** ✅ done, see `PHASE2_M2A.md` | `cancellation.py`, executor/agent hooks, store lineage tables + `create_subtask`, TaskManager pools/tokens/`submit_subtask`/lineage-aware cancel | C1, C2, C5, C8, C10, L1–L3, L6, L7, G3–G4; **v3:** CX3–CX6, RA3–RA5, RA8, AF4, AF8; RA1/RA2 for plain tasks (D17(a), approved) |
| **M2b: Orchestrator (serial)** | `orchestrator.py`, `synthesis.py`, `submit_mission`, recovery reconcile | C3, C4, C6, C7, D-2, D-3, D-7, D-8, L4, O1, O2, O5–O8, P2–P4, P6; **v3:** CX1, CX2, RA6, RA7, RA9, AF1, AF6, AF7 |
| **M3: API, events & approvals** | `POST/GET /missions`, new events, `/approvals` enrichment + previews, 409 rules | C9, A1, A2, A4–A10, L8, auth parametrization incl. `/missions`; **v3:** AF2, AF3 (API-level) |
| **M4: Routing, parallelism, replan, budgets, coding post-check, media tools** | §6, pool ≤2, `NOVA_*` budgets, replan + revisions, D5 | A3, D-4, D-5, L5, O4, O9, O10, P7, P8 + concurrency matrix; **v3:** AF5 |
| **M5: UI + docs** | RTL mission panel in `index.html` (DAG list, per-subtask status, grouped approvals with preview, cancel/resume), ARCHITECTURE D25+, SECURITY, BUILD_STATUS, opt-in live Ollama mission test | manual RTL checklist; full gates; `PHASE2_IMPLEMENTATION.md` |

---

## 10. Summary & stop point

v2 keeps the approved direction (one engine, one orchestrator, mission-as-Task, registry-subset specialists,
config-driven routing). It corrects five assumptions that did not hold in the code:
running tasks were not cancellable; lineage in the payload would be overwritten; mission resume would be
blocked by the RUNNING-step rule; approvals give a bare bool and live in memory only; and coding edits need
cross-step hashes. Each point raised in review now has a concrete mechanism, an interface-conflict resolution
(§11), and named acceptance tests (§9.2).

**v3** answers the second review with verified behavior:
- (1) Cancellation tokens travel as explicit arguments and are scoped on the worker thread, never inherited.
- (2) A restart during approval is already resumable, because the step is PENDING. A pre-existing Phase 0 gap
  (mid-tool crashes are resumable because RUNNING is never persisted) is surfaced and fixed by event-log
  classification, which is sound because `TOOL_STARTED` is durable before the tool body runs.
- (3) Approval failures map to legal, already-existing transitions, with no unauthorized execution. A
  token-aware denial reason keeps the audit trail free of contradictions.
- Every point has a named test, including real-process-kill restart tests that also run on Windows.

**Review outcome:** v3 was approved, including **D17(a)** (§0.2), which is the only approved Phase 0 change and
is implemented in M2a. **M1 is implemented** (`PHASE2_M1.md`). **M2a is implemented** (`PHASE2_M2A.md`). Work
stops after each milestone for external review; M2b has not started. D9 / §7 stays **PENDING INPUT** until the ZIP is provided.

---

## 11. Interface-conflict review (verified against current source)

| ID | Component | Current behavior (file) | Conflict with Phase 2 | Resolution | Existing-behavior impact |
| --- | --- | --- | --- | --- | --- |
| K1 | `TaskManager.cancel` | queued → `future.cancel()`; running → only `broker.cancel_task` if an approval is pending, otherwise `False`; inactive → `_cancel_persisted` (`manager.py`) | cannot stop a running child; cancels a single row only | token registry + lineage-aware cascade (§3.4) | plain tasks unchanged (D11) |
| K2 | `Agent.run` | builds a fresh `Task.create(request)`, sets `task.id = task_id`; checkpoint overwrites the row (`agent.py:316-318`) | payload-borne lineage would be lost | `task_lineage` table; no `Task` model change | none |
| K3 | `TaskManager.resume` | requires PAUSED and **no RUNNING step** (`manager.py::resume`); `Executor.resume` enforces the same | mission steps are RUNNING while children run → mission resume always refused | lineage check first → `_resume_mission` reconcile (§4.6); plain path unchanged | none |
| K4 | `TaskManager` pool | one `ThreadPoolExecutor` (4, ≤16) | mission waiting on children in the same pool → deadlock or starvation | separate mission and subtask pools | plain pool unchanged |
| K5 | `TaskManager.__init__` | `agent_factory: Callable[[], Any]` (zero-arg; injected by API and tests) | specialists need a profile and a mission context | new optional `specialist_factory: Callable[[SpecialistProfile, MissionContext], Agent] | None`; `None` ⇒ `/missions` returns 503 | none |
| K6 | `Agent`/`Executor` | no cancellation concept | needed for K1 | `cancellation_scope` ContextVar + additive checks (no-op without a scope) | G3 proves no change |
| K7 | `ApprovalBroker.request` | returns `bool`; deny = timeout = queue-full; in-memory; keyed `(task_id, step_id)` (`approval/broker.py`) | UI needs mission linkage; restart loses pendings | no broker change: linkage via lineage lookup in the API; uniform fail-closed (D14); re-request on resume (§4.5) | none |
| K8 | `ApprovalBroker.cancel_task` | denies pendings for **one** task id | mission cancel must reach every child | orchestrator iterates in-flight children | none |
| K9 | `api.approval_callback` | mirrors WAITING_FOR_USER on `request.task_id` (child) only (`api.py:231-249`) | the mission row would not reflect the wait | orchestrator relay is the sole writer of the mission state; callback unchanged | none |
| K10 | `TaskStore.recover_incomplete` | RUNNING/PLANNING/WAITING → PAUSED; CREATED untouched (`store.py`) | orphan CREATED child placeholders | reconcile matrix starts CREATED children (§4.6) | none |
| K11 | `TaskStore.list` / `GET /tasks` | all rows, newest first | children and missions mixed with plain tasks | additive optional `kind` filter via lineage join; default output unchanged | none |
| K12 | `tasks.py` transitions | PLANNING→{RUNNING, FAILED, CANCELLED}; no RUNNING→PLANNING; PENDING→CANCELLED legal | transient planning cannot PAUSE; replans happen while RUNNING | TRANSIENT → FAILED(retryable); replans in RUNNING with events | none (no transition added) |
| K13 | Planner contract | plan inputs are fixed at planning time; no step-output references (`planner.py`) | a single plan cannot carry a patch hash | inspect→edit subtasks + result passing (§4.2) | none |
| K14 | `ContextBuilder` | `ContextKind = Literal["memory","document"]`; query = request (`rag/context.py`) | dependency results are not retrieval items | `MissionAwarePlanner` appends a separately budgeted block to the planner's `context=` argument | none |
| K15 | `PermissionPolicy` | HIGH/MEDIUM → REQUIRES_APPROVAL by default; not env-configurable today | future config could auto-allow inside missions | orchestration invariant rejects auto-allow for subtasks (§5.2 layer 2) | none |
| K16 | `ThreadPoolExecutor` / `contextvars` (v3) | Workers do not receive the submitter's context (verified, Python 3.11). 3.14 free-threaded builds may inherit context on thread creation, and pool threads are reused | a token set as a ContextVar in the submitter would be invisible, or stale, in the worker | explicit token argument, scope entered on the worker thread and reset in `finally`, parent-linked tokens (§3.4.1) | none (plain `_run` gets a neutral `None` scope) |
| K17 | `Executor` checkpoints + `recover_incomplete` (v3) | Step RUNNING is **never persisted**. During a tool body the stored step is PENDING (reproduced) | the Phase 0 "interrupted RUNNING step" refusal never triggers for real crashes | event-log classifier in `recover_incomplete` (§4.7) | **changes Phase 0 recovery for plain tasks (D17(a), approved; the only Phase 0 change; M2a)** |
| K18 | `EventBus.emit` (v3) | handlers are synchronous and their exceptions propagate to the emitter | (+) makes `TOOL_STARTED` provably durable before the tool body; (−) a failing orchestrator relay handler would abort the child's tool | the relay contains its own exceptions (bounded log + mission-level error flag) and never raises into the child; `append_event` keeps propagating (RA8) | none |
| K19 | `Executor` denial branch (v3) | every `False` from `request_approval` becomes `TOOL_DENIED{approval_denied}` | siblings cancelled by the cascade would be logged as user denials | token-aware reason `cancel_requested` (D18) | none for plain tasks |
| K20 | `api.approval_callback` mirror (v3) | sets the row to WAITING_FOR_USER before `broker.request`; it never reverts it on denial | after a full queue the row is briefly WAITING with no actionable approval | the executor's final checkpoint overwrites the row to CANCELLED; the UI treats `/approvals` (not row state) as the source of actionable items | none |
