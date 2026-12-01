# NOVA AUTONOMOUS — Phase 2 Architecture Design Review

**Status:** DESIGN REVIEW ONLY — no code has been written or changed for Phase 2.
**Baseline:** branch `arena/479d1605-personal-ai-agent-1-1` @ `259f8c3` (Phase 0 + Phase 1 complete,
gates: pytest **1009 passed / 5 skipped**, mypy strict **0 issues / 203 files**, ruff + format clean).
**Constraint honored:** one unified system, one central orchestrator, no second agent engine,
no changes to existing files in this task.

> **Input note:** `nova-agent-source.zip` was requested for the reuse analysis (§7) but is **not
> present** in the workspace, git history, or filesystem. Per your instruction this report proceeds
> without it; §7 is a ready-to-fill template that will be completed the moment the ZIP is provided.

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
| 5 | Execution control: budgets, cancel/pause/resume, checkpoints, approvals, structured events | ✅ mostly: `AutonomousLimits`, `TaskManager.cancel/resume`, `checkpoint=store.save`, `ApprovalBroker`, full `EventType` set; `PAUSED`/`TASK_PAUSED` modeled but not driven (only `WAITING_FOR_USER` is) | **NEW: mission-level budgets + cancel cascade + mission resume rules** |
| 6 | Model routing per capability via gateway | ✅ gateway/factory/provider abstraction + Phase 1 Ollama; ❌ one model per provider instance, no routing table | **NEW: config-driven routing (D7)** |
| 7 | Security boundaries preserved | ✅ Phase 0 middleware, permission system, `ToolRuntime` backstop, static boundary tests, Ollama file-scoped allowlist | enforce per-specialist allowlists on top (no new network, no shell) |
| 8 | Reuse map from `nova-agent-source.zip` | ⛔ ZIP not found | **PENDING INPUT — §7 template** |
| 9 | Tests & incremental rollout | ✅ 1009 tests as baseline incl. security/concurrency suites | **NEW: mission test matrix (§9)** |

---

## 3. Proposed component design & execution flow

### 3.1 Design principles (derived from your constraints + AGENTS.md)

1. **One engine.** Specialists are *configured instances of the existing `Agent`* (public constructor, subset registry) — never a new loop. The mission runs the existing `Task`/`TaskStore`/`EventBus`/`ApprovalBroker`.
2. **One orchestrator.** A new `Orchestrator` component replaces nothing; it sits *above* `Agent` exactly like `TaskManager` does, and is the only thing that dispatches subtasks.
3. **Additive only.** New subpackage `agent_core/orchestration/`; new `EventType` members; new additive `Settings` fields; new API route; no edits to planner/executor/tool runtime semantics.
4. **Fail-closed everywhere.** Invalid mission plans never dispatch; unknown capabilities fail planning; permission ceilings strip tools *before* the planner sees them; approval/expiry behavior unchanged.
5. **Offline-first.** Everything testable with `MockModelProvider` + `MockMissionPlanner`; live Ollama strictly opt-in; no new dependencies (stdlib + pydantic only).

### 3.2 New components (proposed — `packages/agent-core/src/agent_core/orchestration/`)

```
orchestration/
├── __init__.py            # exports only
├── contracts.py           # Capability(StrEnum), SpecialistProfile, SubTaskSpec, MissionPlan,
│                          #   mission_json_schema() — Pydantic, mirrors planner.py pattern (D11)
├── specialists.py         # SpecialistRegistry + BUILTIN_PROFILES + build_specialist_agent()
│                          #   (subset ToolRegistry + SHARED stores/bus/permissions/checkpoint)
├── mission_planner.py     # MissionPlanner Protocol + ModelMissionPlanner (gateway JSON contract)
│                          #   + MockMissionPlanner (deterministic tests / mock provider default)
└── orchestrator.py        # Orchestrator: plan → validate → schedule DAG → dispatch → track →
                           #   synthesize → verify; budgets; cancel/resume hooks
```

Dependency direction: `orchestration → {agent, planner, providers, task_manager, events}` — nothing below imports it (respects D1/AGENTS.md layering; `agent.py` untouched).

### 3.3 Execution flow (mission lifecycle)

```
POST /missions {request}                                   [Phase 0 security middleware applies]
  → TaskManager.submit_orchestration(request, idempotency_key)     # additive method, same store/futures
  → mission Task (CREATED) persisted; WS already serves its stream (task_id = mission id)

Orchestrator.run(mission)  [worker thread]:
  1. PLANNING   → ModelMissionPlanner via ModelGateway (same provider, same retry/timeout)
                  contract: {subtasks:[{id, capability, objective, depends_on[], resource_keys[]}]}
                  validation: JSON→MissionPlan schema→capability known→DAG acyclic→bounds
                  (≤ NOVA_MAX_SUBTASKS)→objective non-empty. Failure ⇒ mission FAILED
                  with a controlled error (exact analogue of PlanningError).
  2. steps      → one TaskStep per subtask (additive `step_type="subtask"` field, see D1),
                  status PENDING; PLAN_CREATED emitted (existing event).
  3. RUNNING    → topological schedule of ready subtasks:
                  dispatch(profile) → build_specialist_agent(profile) → agent.run(subtask brief)
                     • subtask = a REAL Task (own id, own events, own persistence, own approval
                       flow, WAITING_FOR_USER while the broker blocks)
                     • planner of the sub-agent sees ONLY the profile's tool subset
                     • context = MissionContext(brief + dependency outputs only) via ContextBuilder
                  serial in M2; bounded-parallel in M4 on a DEDICATED orchestrator executor
                  (never nested inside the TaskManager pool — see risk R1)
                  SUBTASK_CREATED/COMPLETED/FAILED emitted on the mission stream (bounded, +subtask_id)
  4. failures   → subtask FAILED ⇒ mission policy: bounded retry only if retry-safe
                  (inherit AutonomousRunner semantics: no retry after MEDIUM/HIGH side effects),
                  else mission FAILED (aggregated, bounded error). Approval denial ⇒ cascade CANCELLED.
                  cancel(mission) ⇒ cancel active subtasks via TaskManager.cancel(id) ⇒ mission CANCELLED.
  5. VERIFYING  → synthesis: one ModelGateway call combining subtask results (bounded input budget);
                  deterministic fallback = join of subtask results if the model call fails (keeps
                  the default mock/offline path honest and working). Verifier = all steps COMPLETED
                  (BasicVerifier semantics reused).
  6. COMPLETED  → mission.result = synthesis; TASK_COMPLETED (existing event/flow).
```

**Why this satisfies "one unified system":** the mission *is* a `Task` (same state machine, store,
events, WS, UI polling, idempotency, approvals); each subtask *is* a `Task` run by the unchanged
canonical `Agent.run` loop; the orchestrator only *schedules and synthesizes* — it never executes
tools and never talks to a model except through the existing gateway.

---

## 4. Agent contracts & orchestration lifecycle

### 4.1 Specialist contract (`contracts.py`)

```python
class Capability(StrEnum):            # routing + dispatch keys, NOT quality claims
    GENERAL = "general"; CODING = "coding"; RESEARCH = "research"
    SECURITY = "security"; BROWSER = "browser"; FILES = "files"; MEDIA = "media"

class SpecialistProfile(BaseModel):   # registration = entry in SpecialistRegistry
    capability: Capability
    description: str                  # what this specialist is for (goes into mission prompt)
    tool_allowlist: frozenset[str]    # explicit tool names (empty ⇒ generalist full registry)
    permission_ceiling: PermissionLevel   # effective tools = allowlist ∩ level ≤ ceiling
    model_hint: str | None = None     # ROUTING KEY only (env lookup), never a quality assertion
    resource_keys: tuple[str, ...] = ()   # default locks (e.g. files→workspace key)

class SubTaskSpec(BaseModel):
    id: str; capability: Capability; objective: str
    depends_on: list[str] = []; resource_keys: list[str] = []

class MissionPlan(BaseModel):
    objective: str; subtasks: list[SubTaskSpec]   # + helper: topological_order(), validate()
```

**Built-in profiles (M1, all composed from existing tools only):**

| Profile | Tools (from §1.2) | Ceiling |
| --- | --- | --- |
| `generalist` | full registered registry (today's behavior) | policy-driven (no ceiling) |
| `files` | 9 workspace tools | MEDIUM (no `delete_file`) |
| `research` | documents(4) + memory reads(`recall`,`list_memories`) + `search_files`/`read_text_file` + browser observe/navigate **iff browser provider configured** | LOW |
| `coding` | coding(6) + workspace read/search subset | MEDIUM (`coding_apply_patch` excluded unless profile config raises ceiling → still HIGH ⇒ approval) |
| `security` | read-only audit set: workspace reads, `coding_*` searches, `inspect_document`, `list_memories` | LOW |
| `media` | M4: new thin tools wrapping `CreationService` (script/storyboard/subtitles) + `media/` providers (D5) | MEDIUM |
| `browser` | 19 `BROWSER_TOOL_NAMES` **iff** provider registered | per-tool policy |

Dispatch rule: `effective_tools = [t for t in registry if t.name ∈ allowlist and t.spec.permission_level ≤ ceiling]`
— computed **before** the sub-agent's planner runs, so a hallucinated tool name fails as
`PlanningError: unknown tools` exactly like today. The specialist agent is constructed with
`Agent(planner=ModelPlanner(gateway_for(capability)), registry=subset, permissions=<shared>,
events=<shared bus>, knowledge_store=<shared>, memory_store=<shared>, checkpoint=store.save)` —
all public, all existing.

### 4.2 Mission persistence (D1 decision below)

Mission = `Task` with `step_type="subtask"` steps; subtask identity stored in the step
(`tool_name="subtask"`, `input={"subtask_id":…}` additive fields, payload JSON is schema-tolerant).
No new tables in M2-M3; `TaskStore.recover_incomplete()` + `checkpoint=store.save` already give
durable mission progress; subtask tasks are ordinary rows, browsable via `GET /tasks?…`.

### 4.3 Lifecycle states & transitions (all existing)

`CREATED → PLANNING → RUNNING (subtasks in flight; approval ⇒ subtask WAITING_FOR_USER, mission stays RUNNING)
 → VERIFYING (synthesis) → COMPLETED | FAILED | CANCELLED`.
Pause/resume: mission `PAUSED` reserved for an explicit future pause button (D-decision: not in
M2-M4 scope; approval already provides the user-blocking mechanism). Resume of an interrupted
mission (process restart) = re-derive from persisted steps: COMPLETED steps skipped; a step whose
subtask task is terminal is adopted; a step whose subtask vanished/interrupted is re-dispatched
**only if retry-safe**, otherwise mission FAILED with a controlled error (mirrors Phase 0's
"no silent replay" rule for interrupted RUNNING steps).

---

## 5. Security & permission model

Preserved **unchanged** (byte-for-byte unless noted):

- Phase 0 API/WS surface: `_SecurityMiddleware`, Bearer + `hmac.compare_digest`, origin policy,
  `_PUBLIC_PATHS`, no CORS, WS close-before-accept, cursor pagination — new `/missions` route sits
  behind the same middleware (covered by parametrized auth tests).
- Permission stack: `PermissionPolicy` → `PermissionManager.check` → `ApprovalBroker` (fail-closed,
  300 s expiry) → `ToolRuntime(decision=ALLOWED)` backstop → `_permission_authorization_scope`.
  Specialists receive the **same shared** `PermissionManager` instance — no per-agent policy drift,
  no bypass path (the orchestrator has no registry and cannot call `ToolRuntime` at all).
- Static boundaries: `test_security_boundaries.py` FORBIDDEN_MODULES scan covers the new
  `orchestration/` package automatically (no `subprocess`/`socket`/`eval`/shell there);
  `NETWORK_CLIENT_ALLOWLIST` stays exactly `{urllib.request: providers/ollama_provider.py}` —
  **Phase 2 adds no network client** (browser stays opt-in provider; no web-fetch tool is added).
- Events: all mission/subtask events pass `bounded_value` + `redact_event_value`; synthesis and
  mission-plan events carry counts/ids/status only — never raw model output beyond bounded excerpts.
- Model output remains untrusted data: mission plan validated before dispatch (same D11 posture);
  subtask objectives are data, not instructions to the orchestrator.
- Explicit non-goals: no shell tool, no generic browser action, no `run_verification` exposure
  (D6), no new credentials, no model downloads, no public-network binding.

**New enforcement (additive):** profile `permission_ceiling` filtering (fail-closed: profile
construction raises on allowlist entries above ceiling unless explicitly permitted) + unit tests
proving a specialist planner never receives, and can never dispatch, an out-of-profile tool.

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
   `MODEL_NAME`. `SpecialistProfile.model_hint` is only the *name of the env key* it reads.
3. **Degenerate cases:** `MODEL_PROVIDER=mock` ⇒ all routing collapses to the mock (offline
   default unchanged); a hint naming a missing Ollama model ⇒ the existing Phase 1
   `ProviderConfigurationError` with the `ollama pull` hint, surfaced as a controlled subtask
   failure (never a crash); synthesis has the deterministic fallback (§3.3 step 5) so a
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

## 8. Risks, trade-offs, unresolved decisions

### 8.1 Risks & mitigations

| ID | Risk | Mitigation |
| --- | --- | --- |
| R1 | **Nested-pool deadlock**: mission occupies a `WorkerRuntime` thread while waiting on subtasks submitted to the same 4-thread pool | M2 runs subtasks *serially inside the mission thread*; M4 gives the orchestrator its **own bounded executor** (size `NOVA_MAX_PARALLEL ≤ 2`), so a mission never waits on its own pool; two-mission concurrency covered by tests |
| R2 | Mission-as-Task overloads `TaskStep` meaning | exactly the extension `tasks.py:83-87` reserves; additive `step_type` field with default `"tool"` keeps every existing test/payload valid; steps UI shows capability labels |
| R3 | Small local models produce bad mission plans (bad JSON, cyclic DAG, unknown capability) | same D11 posture: validated before dispatch, controlled `PlanningError`-class failure; graceful degradation: if decomposition fails once at low confidence → **single-subtask fallback = today's behavior** (config-gated, default ON for mock) |
| R4 | Mission resume after crash is subtle (partial side effects) | adopt Phase 0 rules: never re-run a terminal subtask; interrupted non-terminal subtask re-dispatched only if its recorded steps were all LOW (read `TOOL_REQUESTED.permission_level` from the durable event log — already persisted) else FAILED with explanation |
| R5 | Context leakage between missions/subtasks | `MissionContext` is an explicit dataclass passed only to that sub-agent's planner; tests assert recorded `ModelRequest`s of mission A never contain mission B's brief (shared stores are data, not prompt, and memory writes remain explicit/D18) |
| R6 | Event volume / UI flooding | mission stream carries bounded `SUBTASK_*` summaries; full detail lives on each subtask's own stream; existing `bounded_value` caps apply |
| R7 | Approval stalls block a whole mission | already bounded (`APPROVAL_TIMEOUT_S=300` fail-closed) + `cancel_task` denies pending approvals on cascade cancel; mission surfaces `WAITING_FOR_USER` per subtask via existing API bridge |
| R8 | Windows + Ollama sync HTTP in threads | unchanged: `OllamaProvider` is blocking with transport timeouts; all model calls stay on worker threads (D7: core remains synchronous) — no asyncio introduced |
| R9 | Scope creep toward "second engine" | §3.1 principle 1 is test-enforced: specialists constructed only via `build_specialist_agent()` which takes an `Agent`-compatible composition; code review checklist item |

### 8.2 Trade-offs chosen (vs alternatives rejected)

- **Mission-as-Task** vs new `Mission` table/entity → rejected a parallel entity: it would fork
  persistence, events, WS, and UI (four duplicates) for zero gain; D-decision D1 below.
- **Registry-subset specialists** vs per-specialist planner prompts over all tools → subsets win on
  security (hard allowlist), prompt size (local Ollama context limits), and testability.
- **Serial-first** → parallel only after correctness (M4), with the R1 design.
- **Deterministic synthesis fallback** vs fail-on-synthesis → keeps offline/mock honest; a failed
  *decomposition* still fails the mission (never fake capability).

### 8.3 Unresolved decisions — **require your approval before implementation**

| # | Decision | Options | Recommendation |
| --- | --- | --- | --- |
| **D1** | Mission representation | (a) mission = `Task` + additive `TaskStep.step_type`/subtask refs, no new tables · (b) separate `Mission` entity + `missions` table + own state machine | **(a)** — maximal reuse of store/events/WS/UI/resume; matches the reserved `tasks.py` extension |
| **D2** | API entry point | (a) new `POST /missions` returning `{task_id}` (task then flows through all existing GET/cancel/resume/WS routes) · (b) `mode` field on `POST /tasks` | **(a)** — additive, keeps single-task contract untouched |
| **D3** | Parallelism scope | (a) M2 serial, M4 bounded-parallel on dedicated executor · (b) serial-only all Phase 2 | **(a)** — correctness first; R1 handled |
| **D4** | Conversation history | (a) defer (today's single-shot + memory/context stays) · (b) add bounded `ConversationStore` (SQLite, N turns, labeled untrusted) in M3 | **(a) defer** — you listed it as an investigation item; adding history is privacy-sensitive and not required for orchestration MVP. Revisit as M6 if wanted |
| **D5** | Media/creation integration | (a) wrap `CreationService` as permissioned tools in M4 (uniform events/approvals) · (b) orchestrator calls service directly (like today's API) | **(a)** — one execution path for everything a specialist does |
| **D6** | `coding_worker.run_verification` (subprocess pytest/ruff/mypy allowlist) | (a) keep unwired from agents · (b) expose as HIGH-approval tool in M4+ | **(a) keep unwired** — Phase 2 adds no subprocess surface; revisit only with an explicit security review |
| **D7** | Model routing env scheme | (a) `NOVA_MODEL_<CAPABILITY>` optional overrides + per-capability gateway instances (§6) · (b) single model everywhere | **(a)** — zero core changes, opt-in, no quality assumptions |
| **D8** | Decomposition fallback | (a) on failed/absent decomposition ⇒ run objective as ONE subtask (= today's behavior) · (b) mission fails | **(a)** — graceful degradation; config-gated |
| **D9** | `nova-agent-source.zip` | provide the file → I complete §7 as a follow-up | pending your upload |

---

## 9. Testing & rollout plan

Baseline under test: **1009 passed / 5 skipped**, mypy 0/203, ruff clean — every milestone must
end with *all* of these green plus its new tests (existing tests may never be deleted/weakened).

### 9.1 Test matrix (new, per milestone)

| Layer | Cases |
| --- | --- |
| **Unit — contracts** | `MissionPlan` schema validation; DAG cycle/dup/unknown-id rejection; unknown capability rejected; `NOVA_MAX_SUBTASKS` bound; ceiling∩allowlist filtering (incl. fail-closed construction errors); `MockMissionPlanner` determinism |
| **Unit — orchestrator** | state transitions on the mission Task (legal/illegal); ready-set computation; retry-safe vs unsafe failure policy; synthesis fallback on provider error; cancel between subtasks; budget exhaustion |
| **Integration — mission e2e (mock)** | 3-subtask mission with dependencies executes real tools through `ToolRuntime`+permissions; `SUBTASK_*` events on mission stream + full events on subtask streams; result = synthesis; `TaskStore` round-trip incl. `recover_incomplete` |
| **Integration — approvals** | MEDIUM subtask → `APPROVAL_REQUIRED` → `WAITING_FOR_USER` → `decide()` → mission continues; deny → mission CANCELLED cascade; expiry → fail-closed FAILED/CANCELLED (never silent success) |
| **Integration — cancel/resume** | `POST /missions/{id}/cancel` cancels in-flight subtask via `TaskManager.cancel`; crash-resume adopts terminal subtasks, re-dispatches only LOW-safe ones (Phase 0 rules) |
| **Security** | specialist planner request contains ONLY profile tools (recorded `ModelRequest`); hallucinated tool ⇒ `PlanningError`; ceiling strips HIGH; mission events pass `redact_event_value`; parametrized auth tests extended to `/missions`; FORBIDDEN_MODULES scan over `orchestration/`; Ollama allowlist unchanged (exact-match assertion) |
| **Concurrency** | two missions in parallel with disjoint resources (no context bleed in recorded requests); shared resource_keys serialize via existing locks; dedicated-executor saturation does not starve plain tasks; approval expiry under load |
| **Failure scenarios** | invalid mission JSON / cycle / unknown capability ⇒ controlled FAILED; transient provider during decomposition ⇒ gateway retry then controlled failure; subtask tool failure ⇒ aggregated mission error; synthesis failure ⇒ deterministic fallback |
| **UI/E2E** | backend API+WS mission flow (FastAPI TestClient, cursor pagination reused); RTL mission view renders subtask progress (manual checklist in M5); optional live Ollama mission `OLLAMA_LIVE=1` — **never downloads models** |
| **Regression** | full existing suites (agent-core, creation, backend, worker) unchanged green; `data/*.sqlite3` byte-identical outside tests |

### 9.2 Incremental milestones (each = shippable, gated, reported; stop for review between)

| Milestone | Scope | Acceptance criteria (measurable) |
| --- | --- | --- |
| **M1 — Contracts** | `orchestration/contracts.py`, `specialists.py`, `mission_planner.py` + tests; no wiring | new unit suites green; all 1009 baseline tests unchanged; mypy/ruff clean; zero changes to existing modules (diff proves it) |
| **M2 — Orchestrator (serial)** | `orchestrator.py`, `TaskManager.submit_orchestration`, `step_type` additive field, `MockMissionPlanner`, synthesis fallback | mission e2e (mock, 3 subtasks, deps) green; cancel/resume unit+integration green; persistence round-trip green; gates green |
| **M3 — API & events** | `POST /missions`, mission `SUBTASK_*` events, approval cascade, auth/origin coverage, `.env.example` budgets block | backend suite extended green (auth parametrization includes `/missions`); WS mission stream + cursor test green; Phase 0 security tests untouched & green |
| **M4 — Routing + budgets + parallel** | §6 routing, `NOVA_*` budgets, dedicated orchestrator executor, retry-safe policy from events, media tools (if D5a) | routing tests (env overlay per capability, mock collapse) green; parallel+concurrency matrix green; no nested-pool usage (static assertion/test) |
| **M5 — UI + docs + report** | RTL mission view in `apps/frontend/index.html` (extend, don't replace), ARCHITECTURE D25 + layering band flip, SECURITY rows, BUILD_STATUS, live-Ollama opt-in mission test | UI checklist passed; docs updated; full gates green; Phase 2 report (`PHASE2_IMPLEMENTATION.md`) written; **stop before Phase 3** |
| **M6 (optional, if D4b/D6 change)** | conversation history / verification tool — each behind its own approval | separate design note first |

Working local validation command (unchanged from Phase 1, plus mission route after M3):

```bash
uvicorn apps.backend.src.api:app --host 127.0.0.1 --port 8000   # API_AUTH_TOKEN=<long-random> for token mode
.venv/bin/python -m pytest && .venv/bin/mypy && .venv/bin/ruff check .
# opt-in live (never downloads): OLLAMA_LIVE=1 OLLAMA_MODEL=<pulled> .venv/bin/python -m pytest -m live -k ollama
```

---

## 10. Summary

The repository already contains every primitive NOVA AUTONOMOUS needs — task state machine,
persistence, permissions/approvals, events, tool runtime, gateway with local Ollama, specialist
*toolsets* for all six capability areas, and a UI/API/event stream. What is missing is precisely
the band ARCHITECTURE.md has always marked as future work: **capability profiles + a central
orchestrator that decomposes an objective into dependency-tracked subtasks, runs each through the
existing Agent loop with a filtered toolset and isolated context, and synthesizes one result** —
implemented as a new additive subpackage with no second engine, no new dependencies, and no
changes to the Phase 0/1 foundations.

**Stop point:** awaiting your approval on **D1–D8** (and the ZIP for D9/§7) before any Phase 2
code is written.
