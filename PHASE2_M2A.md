# NOVA AUTONOMOUS: Phase 2, Milestone M2a (Control Plane)

**Status:** implemented and waiting for review. **M2b has not started.**
**Branch:** `arena/479d1605-personal-ai-agent-1-1`, base `140415c` (M1 accepted).
**Spec followed:** `PHASE2_ARCHITECTURE.md` §3.4, §3.4.1, §4.3, §4.7, §4.8, §9.2, §9.3 (M2a row), D11, D13,
D17(a), D18.

## 1. Scope

| Delivered in M2a | Not in M2a (later milestone) |
| --- | --- |
| `cancellation.py`: parent-linked `CancellationToken` + ContextVar scope | `orchestrator.py`, `synthesis.py`, `submit_mission` (M2b) |
| Cooperative check points in `executor.py` and `agent.py` | mission resume/reconcile matrix (M2b) |
| D18: `cancel_requested` vs `approval_denied` in the denial branch | mission API routes, 409 detail texts, `/approvals` enrichment (M3) |
| D17(a): event-log recovery classification for **all** tasks | new `MISSION_*`/`SUBTASK_*` events (M3, §3.7) |
| `task_lineage` + `mission_plan_revisions` tables, atomic `create_mission`/`create_subtask` | model routing, parallel subtasks (> 1), budgets, replan (M4) |
| TaskManager: mission and subtask pools, token registry, `submit_subtask`, lineage-aware `cancel` | UI (M5) |

**Untouched, as required:** the Ollama provider, `ModelGateway`, planner, `ToolRuntime`, permissions,
`ApprovalBroker`, the transition maps in `tasks.py`, `api.py`, `config.py`, `events.py` and
`task_manager/worker.py`. No transition was added. There are no new dependencies. `data/*.sqlite3` is
byte-identical.

## 2. Changed and new files

### 2.1 Source

| File | Change |
| --- | --- |
| `agent_core/cancellation.py` (**new**, 112 lines) | `CancellationToken(parent=None)` wraps a `threading.Event`: `set(reason)` is idempotent and the first reason wins; `is_set()` also checks the parent; `reason` falls back to the parent's reason; depth ≤ 2 is enforced. Also `current_cancellation()`, `active_cancellation()` and `cancellation_scope(token \| None)`, which sets the ContextVar and resets it in `finally`. |
| `agent_core/executor.py` (+90/−5) | Check point **before each non-completed step** (no event for the unrequested step). Check point **after approval / for allowed tools, before `step.transition(RUNNING)`**. **D18** in the denial branch. New `_cancel_for_token`: the current step and all other PENDING steps → CANCELLED, checkpoint, `TOOL_DENIED{cancel_requested}` (only if the step had been requested), then `_cancel_task`. `_cancel_task` gains an optional `cancel_reason`; only token cancels add `reason`/`cancel_reason`/`error_code`. |
| `agent_core/agent.py` (+38/−1) | Check points **after PLANNING starts** (before the planner/model call) and **after planning, before `execute`**. Both use PLANNING→CANCELLED, mark planned steps CANCELLED and emit `TASK_CANCELLED{reason: cancel_requested}`. Voice redaction is respected. |
| `agent_core/task_manager/recovery.py` (**new**, 91 lines) | The pure `classify_step_for_recovery(stored_status, event_types)` → `NOT_STARTED / APPROVAL_INTERRUPTED / TOOL_INTERRUPTED / INCONSISTENT`, plus `recovery_action` (the §4.7 table). |
| `agent_core/task_manager/store.py` (+384/−4) | `TaskLineage`, `PlanRevision`, `LineageError`, `DuplicateSubtaskError`. Lazy lineage schema (§3). `create_mission`, `create_subtask` (one transaction; parent must be a live mission; strict field validation), `lineage`, `children`, `save_plan_revision` (a validated `MissionPlan` only; reason `initial\|repair\|replan:<code>`; append-only), `plan_revisions`. `recover_incomplete` now classifies every non-terminal step of every task it pauses from the durable events of that task, matched by `step_id`. |
| `agent_core/task_manager/manager.py` (+324/−7) | `_mission_pool` (`max_active_missions`, 1..2, default 1) and `_subtask_pool` (size 1 in M2; `subtask_executor=` can be injected for CX5). `_tokens` registry. `register_mission`, `cancellation_token`, `submit_subtask`, `_run_subtask`, `_submit_mission_job`/`_run_mission` (plumbing for M2b), lineage-aware `cancel`/`_cancel_mission`, `_maybe_finalize_mission`. Plain `_run`/`_resume` enter `cancellation_scope(None)`. |
| `agent_core/task_manager/__init__.py` | Also exports `MissionControlError`, `LineageError`, `DuplicateSubtaskError`, `TaskLineage`. |

**Interface changes (all additive, all stated):**
- `TaskManager.__init__` adds keyword-only `max_active_missions=1` and `subtask_executor=None`. Existing calls
  are unchanged.
- New public `TaskManager` methods: `register_mission`, `cancellation_token`, `submit_subtask`, `lineage`,
  `children`.
- `TaskManager.cancel`: dispatches on lineage first. Plain tasks keep the exact Phase 0 code path.
- `TaskManager.resume`: returns `False` for any lineage task (D13 for subtasks; mission resume is M2b).
- New public `TaskStore` methods: `create_mission`, `create_subtask`, `lineage`, `children`,
  `save_plan_revision`, `plan_revisions`. `recover_incomplete` changes behavior per D17(a) (approved).
- `Executor._cancel_task` adds an optional keyword (private method). `TASK_CANCELLED` payloads change **only**
  for token cancels.

### 2.2 Tests (68 new; no existing test modified)

| File | Tests | Covers |
| --- | --- | --- |
| `tests/m2a_support.py` (helper, not collected) | – | fixed planner, gated/recording tools on the real Agent→Executor→ToolRuntime path, bounded waits, spawn-child entry point |
| `tests/test_m2a_cancellation.py` | 20 | token/scope semantics, **C8**, **C10** (`test_no_scope_is_noop`), **G3**, D18, agent check points, **AF4** (executor level), **AF8** ×3, **CX6**, "tools never read the ContextVar" |
| `tests/test_m2a_task_manager.py` | 14 | **C1**, **C2** (+ the C7 property "mission non-terminal while the tool is in flight"), **C5**, **C10** (`test_plain_task_cancel_unchanged`), **L7** (manager), **CX3**, **CX4**, **CX5** ×2 (standard pool and a `copy_context()` pool emulating 3.14 inheritance; includes the CX1 cancel outcome), **AF4** (manager), D13 refusals, persisted mission cascade, mission-pool scope |
| `tests/test_m2a_lineage_store.py` | 8 | **L1**, **L2**, **L3**, **L6 = G4**, **L7** (store), validation, plan revisions, repo DB copy stays byte-identical |
| `tests/test_m2a_recovery.py` | 26 | **RA3** (11 matrix rows + 3 terminal rejections), **RA4**, **RA5**, **RA8** (i) and (ii), multi-step and task/step filtering, INCONSISTENT, in-process approval-interrupted resume, **RA1** ×2 (approve/deny) and **RA2** ×2 (LOW/HIGH) as **real `multiprocessing` spawn + `Process.kill()`** crashes |

## 3. Deviations and decisions (for review)

1. **Lineage schema on first write, not on open** (refines §4.3; doc updated). `api.py` runs
   `app = create_app()` at import, and that opens `data/tasks.sqlite3`. Creating the tables in
   `TaskStore.__init__` changed the tracked DB during the backend test suite, and would alter every user's
   database on first start even with no missions. The tables are now created by `create_mission` (the first
   lineage write). Lineage reads on a DB without them return `None`/`[]`. G4 pins this: opening, listing,
   recovering and resuming an old-schema DB leaves its schema unchanged, and the tables appear only with the
   first mission.
2. **`register_mission(request)`** is a new manager method. It persists the mission row + lineage
   atomically and registers the root token; it plans and runs nothing. M2a needs it because `submit_subtask`
   requires an in-process mission token. M2b's `submit_mission` builds on it.
3. **Who finalizes a cancelled mission in M2a.** §3.4 gives this to the orchestrator loop, which does not
   exist yet. M2a's `_maybe_finalize_mission` marks the mission CANCELLED (+ `TASK_CANCELLED` on the mission
   stream) only once **every** child future and any mission job are done. It runs from the cancel call and
   from each worker's `finally`. The invariant holds: a mission is never terminal while a child can still
   act. If a mission job is running (M2b), the manager defers to it. `MISSION_CANCEL_REQUESTED` is not
   emitted, because new event types are M3 (§3.7).
4. **The agent also checks before the planner call**, in addition to the specified after-planning check. A
   child cancelled before it starts never makes a model call. This is additive and a no-op without a token.
5. **All remaining PENDING steps become CANCELLED** on a token stop, as C2 requires ("steps 2–3
   CANCELLED"). Steps that were never reached get no events.
6. **`_run_subtask` records an unexpected `agent.run` exception** as FAILED (bounded message, exception
   type only). This applies only to the new subtask path, so a mission can never wait on a dead child.
7. **The subtask pool is fixed at 1** (M2 serial; there is no size parameter). `max_active_missions` is a
   constructor argument; reading `NOVA_*` environment variables is left to the wiring milestones, so
   `config.py` is untouched.
8. **Lineage-aware cancel keeps the plain fast path.** My first draft queried the store before
   `future.cancel()`. That widened a timing window and made the pre-existing
   `test_task_manager_cancels_queued_task` fail. Dispatch now uses the in-memory token registry first, and
   the store is consulted only on the inactive path. That test passes unmodified, and 25 stress runs had 0
   failures.
9. **CX4 limitation (honest note):** on CPython 3.11 the plain pool never inherits context. CX4 therefore
   cannot detect removal of the defensive `cancellation_scope(None)` in plain `_run` (mutation 5 below
   survives). The scope is there for 3.14-style inheritance. CX5 proves the subtask path against an
   inheriting executor.
10. **RA1/RA2 use the broker directly, without the API mirror**, so the stored task is RUNNING at the crash.
    The mirror case (stored WAITING_FOR_USER) goes through the same classifier; it is covered at store level
    (`test_recovery_inconsistent_denied_step_fails_closed` uses a WAITING_FOR_USER row).

## 4. Results

| Gate | M1 fix (`140415c`) | **M2a** |
| --- | --- | --- |
| pytest (`-o addopts="" -q`) | 1162 passed / 5 skipped | **1230 passed / 5 skipped** |
| mypy strict | 0 issues / 214 files | **0 issues / 221 files** |
| ruff format --check | 240 files | **248 files formatted** |
| ruff check | clean | **clean** |
| `git diff --quiet -- data` | clean | **clean** (sha256 of all 3 DBs verified after the full run) |
| stress: 8 control-plane/recovery files × 25 runs | – | **0 failures** (85 tests per run) |

**Mutation checks** (temporarily breaking each mechanism; every source file restored afterwards):

| Mutation | Caught by |
| --- | --- |
| 1. `recover_incomplete` without the classifier | 8 tests fail (RA1 ×2, RA2 ×2, RA4, filtering, INCONSISTENT, in-process re-approval) |
| 2. no after-approval check | C8 fails |
| 3. no before-step check | `test_cancel_before_next_step…` and CX5 ×2 fail |
| 4. no D18 token check in the denial branch | `test_denial_caused_by_cancel_is_cancel_requested` fails |
| 5. plain `_run` without `cancellation_scope(None)` | not detectable on 3.11 (see §3.9) |

**Security and regression suites:** all pre-existing suites pass unmodified, including Phase 0
cancel/resume/auth/WS, Phase 1 Ollama, `test_security_boundaries` (static scans, allowlist) and both tests
in `test_resume_recovery.py`.

## 5. Behavior summary

- **Plain tasks:** cancel/resume and event payloads are unchanged (C10, G3, AF8, CX4). The only change is
  D17(a): after a restart, a step whose `TOOL_STARTED` is durable becomes RUNNING, so `resume` → `False`
  (API 409). A step interrupted during approval stays PENDING, and resuming it asks for a **new** approval.
- **Missions/subtasks (control plane only):** a child is registered before it can execute (C1). A mission
  cancel from any thread is visible to every child through the parent link at once. Running children stop
  at the next boundary (C2, CX5), queued children never start (C5), and approved-but-not-started tools never
  run (C8). The mission becomes CANCELLED only after all children are terminal.

## 6. Next

Stop for review. After acceptance: **M2b** (orchestrator, serial): `orchestrator.py`, `synthesis.py`,
`submit_mission`, recovery reconcile; tests C3, C4, C6, C7, D-2, D-3, D-7, D-8, L4, O1, O2, O5–O8, P2–P4, P6,
CX1, CX2, RA6, RA7, RA9, AF1, AF6, AF7.
