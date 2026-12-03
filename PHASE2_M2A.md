# NOVA AUTONOMOUS: Phase 2, Milestone M2a (Control Plane)

**Status:** implemented; review corrections applied (§7–§10) and waiting for review. **M2b has not started.**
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
| pytest (`-o addopts="" -q`) | 1162 passed / 5 skipped | **1230 passed / 5 skipped** (after §7: **1248 / 5**; after §8: **1272 / 5**; after §9: **1289 / 5**; after §10: **1297 / 5**) |
| mypy strict | 0 issues / 214 files | **0 issues / 221 files** (after §7 and §8: **0 / 222**; after §9 and §10: **0 / 224**) |
| ruff format --check | 240 files | **248 files formatted** (after §7 and §8: **249**; after §9 and §10: **251**) |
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

## 7. Review correction: terminal-checkpoint crash window

**Finding (review of `837beab`):** `Executor._cancel_for_token` (1) marked the current and remaining PENDING
steps CANCELLED, (2) **checkpointed while the task was still RUNNING**, (3) emitted `TOOL_DENIED`, and (4)
called `_cancel_task`, which transitioned the task and checkpointed again. A crash between (2) and (4) left a
RUNNING task with CANCELLED steps on disk. `recover_incomplete` paused it, the classifier skipped the terminal
steps, `TaskManager.resume` accepted it (no RUNNING step), and `_execute_remaining`, which skips only
COMPLETED, handed a CANCELLED step to `_run_step`. For a MEDIUM/HIGH step that meant a new
`TOOL_REQUESTED`/`APPROVAL_REQUIRED` for a cancelled step, followed by an illegal-transition error.

**Adjacent paths inspected:**

| Path | Same problem? | Action |
| --- | --- | --- |
| `_cancel_for_token` (token, M2a) | **yes** | fixed |
| `denied_by_policy`, `approval_denied`, `permission_backstop` (Phase 0) | **yes**: step CANCELLED checkpointed before the task | fixed (same single checkpoint) |
| tool failure (Phase 0) | **yes**: step FAILED checkpointed in a RUNNING task | fixed (`_fail_task`'s checkpoint persists both) |
| step COMPLETED checkpoint | no: a legitimate resumable state | unchanged |
| verification COMPLETED/FAILED, `_fail_task` | no: one terminal checkpoint | unchanged |
| `Agent._cancel_before_execution` | no: no checkpoint; the manager saves once, terminal | unchanged |
| `_mark_cancelled_before_execution`, `_cancel_persisted`, `_maybe_finalize_mission`, `_record_subtask_failure` | no: one save each | unchanged |
| `recover_incomplete` | no: one UPDATE per task, in one transaction | unchanged |

Observation outside the scope of this fix: a crash during verification leaves a VERIFYING row, which
`recover_incomplete` (Phase 0) does not pause. It is not a cancellation path and is not reachable with
CANCELLED steps. Left as is, reported only.

**Correction:**
1. **Executor: a single terminal checkpoint.** `_cancel_task` now takes `denied_reason`. Every cancel path moves
   the step(s) to CANCELLED **in memory**, then the task to CANCELLED, writes **one** checkpoint, and only then
   emits `TOOL_DENIED{denied_reason}` → `TASK_CANCELLED`. The tool-failure path persists the FAILED step
   (including `step.error`) with the FAILED task in `_fail_task`'s single checkpoint. Event types, order and
   payloads are unchanged, including D18 (`cancel_requested` vs `approval_denied`) and the plain-task
   `TASK_CANCELLED` payloads. The final stored task is identical. The only difference is that the inconsistent
   intermediate checkpoint is never written.
2. **Recovery fails closed for old databases** (rows written by `837beab` or earlier Phase 0 code):
   `inconsistent_terminal_step_error(task)` in `task_manager/recovery.py` flags any non-terminal task with a
   CANCELLED or FAILED step. `recover_incomplete` pauses it with
   `"inconsistent recovery state: step <id> is <status> while the task was not terminal; inspect or cancel"`
   (this message takes precedence). The steps are left untouched. The D17(a) classifier is unchanged and
   still applied.
3. **Resume refuses such tasks at both layers.** `TaskManager.resume` returns `False` (API 409, no worker
   submitted). `Executor.resume` raises `TaskStateError` before any transition, checkpoint or event (defense in
   depth for direct `Agent.resume` callers). `cancel` remains available (inspect, then cancel).

**Behavior impact:** for plain tasks, events, final states and API results are unchanged. The only
differences: one fewer intermediate checkpoint on the deny/fail paths, and refusal of a PAUSED task that
carries a CANCELLED/FAILED step. Before this fix, such a task re-requested the step and then failed with an
illegal transition. No transition was added; Ollama, Gateway, Planner, ToolRuntime, permissions,
ApprovalBroker, API and transition maps are untouched.

**Regression tests:** `tests/test_m2a_checkpoint_consistency.py`, 18 tests, all deterministic. The crash is a
`BaseException` raised right after the k-th durable checkpoint, so no code can catch it.

| Test | What it proves |
| --- | --- |
| `test_terminal_paths_write_a_single_terminal_checkpoint` ×6 | Scenarios: 3 token paths (before next step, after approval, D18 denial) and 3 Phase 0 paths (approval denied, policy denied, tool failure). No checkpoint ever holds a non-terminal task with a CANCELLED/FAILED step; exactly one terminal checkpoint, which is the last; `TOOL_DENIED` reasons and the `TOOL_DENIED → TASK_CANCELLED` order are preserved. |
| `test_crash_at_every_checkpoint_recovers_consistently` ×6 | Crash after **every** checkpoint index → fresh store → `recover_incomplete`. Never inconsistent. A crash before the terminal checkpoint leaves only PENDING/COMPLETED steps and no durable `TOOL_DENIED`. A crash after it leaves the task terminal (`recover` → 0). Then `resume`: refused for terminal tasks and subtasks (no worker); for plain tasks it is accepted and finishes with no "resume failed" error, and no finished step is ever requested again. |
| `test_legacy_intermediate_state_is_refused_not_resumed` ×4 | The exact intermediate rows from the old ordering (837beab token before-step and after-approval, Phase 0 approval denial under the WAITING_FOR_USER mirror, Phase 0 tool failure) plus their durable events → PAUSED with the inconsistent error; steps untouched; `resume` → `False` with no worker and no new events; `cancel` → CANCELLED. |
| `test_executor_resume_refuses_finished_unsuccessful_step` ×2 | `Agent.resume` on a PAUSED task with a CANCELLED or FAILED step → `TaskStateError`; zero checkpoints, events and tool calls. |

**Mutation checks** (each reverted afterwards):

| Mutation | Result |
| --- | --- |
| exact `837beab` `executor.py` restored | **14 of 18 fail** (all six single-checkpoint tests, all six crash-at-every-checkpoint tests, both executor-resume tests) |
| recovery inconsistency guard removed | 4 fail (legacy) |
| `TaskManager.resume` guard removed | 4 fail (legacy) |
| `Executor.resume` guard removed | 2 fail (executor-resume) |

**Note for M2b (no change now):** §4.3 plans "superseded" steps (CANCELLED with `superseded:r<n>`) inside a
still-RUNNING mission row after a replan (M4). The new fail-closed rule would flag such a mission row as
inconsistent after a restart. M2b's mission reconcile must therefore treat superseded mission steps
explicitly, for example by recognising `superseded:` on `kind='mission'` rows only, rather than weakening the
rule for plain tasks or subtasks. In M2a, mission rows have no steps and mission resume is refused anyway.

**Gates after the correction:** pytest **1248 passed / 5 skipped** (1230 + 18; no existing test changed);
mypy strict **0 issues / 222 files**; ruff format **249 files** clean; ruff check clean; `data/*.sqlite3`
byte-identical (sha256 verified after the full run). Stress: 9 control-plane/recovery files × 25 runs →
**0 failures** (103 tests per run).

## 8. Review correction #2: terminal-event durability

**Finding (review of `73df379`):** every terminal path wrote the terminal checkpoint first and only then emitted
`TOOL_DENIED` / `TASK_CANCELLED` / `TASK_FAILED`. Those events become durable only when the synchronous
persistence subscriber (`store.append_event`) runs, so a crash between the checkpoint and the emits left a
terminal task with missing terminal audit events. `test_crash_at_every_checkpoint_recovers_consistently`
explicitly accepted that state (`"TOOL_DENIED" not in durable` after the terminal checkpoint).

**Q1. Is the window acceptable under the existing contract? No.** Nothing documents it as allowed. The design
requires the opposite: "Durable-first: anything needed after a restart is in SQLite" (`PHASE2_ARCHITECTURE.md` §3.1 principle 4), the D18
audit trail and the §4.8 event invariants. The only trace of the window was the websocket re-drain comment in
`api.py`, which handles a *live* reader racing the final append, not a crash. The window was also observable
by M2b: a CANCELLED child without `TASK_CANCELLED` (or without `TOOL_DENIED{cancel_requested}`) is a
contradictory audit trail.

**Q2. Can the task and its terminal events be persisted atomically? Yes, without weakening the invariant.** Both
tables live in the same SQLite file, and `append_event` already inserts with `INSERT OR IGNORE` on the event id.
The single terminal checkpoint stays single; it now also carries the terminal events:
1. **`EventBus`** (`events.py`): `emit` is now `publish(build(...))`. `build` creates the bounded, redacted
   event with its id and timestamp without dispatching it. `publish` appends it to `history` and dispatches it.
   `emit`'s behaviour is unchanged.
2. **`TaskStore.save(task, *, events=())`** (`store.py`): upserts the task row and inserts the events in the
   **same** transaction (`INSERT OR IGNORE`, shared with `append_event` through `_insert_event_row`). Events for
   another task id are rejected with `ValueError` before anything is written. `save(task)` without events is
   unchanged.
3. **`Executor.checkpoint_terminal(task, events)`** (`executor.py`) requires a terminal task. It calls the
   checkpoint with `events=[…to_dict()]` when the checkpoint accepts an `events` keyword (`store.save` does;
   detected once with `inspect.signature`), then publishes the same events in order. The persistence subscriber
   then inserts nothing new. Callers: `_cancel_task` (`TOOL_DENIED{reason}` if any, then `TASK_CANCELLED`),
   `_fail_task` (`TASK_FAILED`), and verification (`TASK_COMPLETED` / `TASK_FAILED`). A checkpoint without
   `events` (plain test doubles such as `list.append`) keeps the previous save-then-emit order.
4. **Agent terminal paths without a checkpoint before** (`agent.py`): planning failure (`TASK_FAILED`) and
   `_cancel_before_execution` (`TASK_CANCELLED`) now go through `checkpoint_terminal`. Previously these emitted
   the event and the manager saved the terminal task afterwards: the reverse window (event durable, task not
   terminal). Same final state and events; one extra, terminal, checkpoint.
5. **TaskManager terminal paths** (`manager.py`): the resume-failure path and `_record_subtask_failure` use
   `_save_with_event`, which (for a real `EventBus`) builds the `TASK_FAILED` event, saves it atomically with the
   terminal task, then publishes it. *(Superseded by §9.1: a failed save no longer publishes and is no longer
   swallowed.)* A duck-typed bus without `build`/`publish` keeps the old order (used by
   `test_cancel_resume_gaps.py`, unmodified). `_maybe_finalize_mission` now writes the CANCELLED mission row
   and its `TASK_CANCELLED` in one `save(..., events=[...])` call instead of `save` + `append_event`.

**Q3. Recovery repair? Not needed, deliberately not added.** With atomic persistence there is no durable state to
repair. Repair would have meant synthesising audit events after the fact: guessing the original reason and
payload (for example, D18's `cancel_requested` vs `approval_denied` cannot be derived from the task row) and
writing events with invented timestamps. It would also need a deduplication rule against a late live copy.
Atomic persistence avoids all of that.

**Paths not changed, and why:**

| Path | Events? | Why unchanged |
| --- | --- | --- |
| `TaskManager.cancel` (queued future), `_cancel_persisted`, `_mark_cancelled_before_execution` | **none emitted** (Phase 0 behaviour) | no event, so no window. Adding events would change plain-task behaviour (out of scope) |
| step COMPLETED checkpoint; non-terminal step events (`TOOL_*`, `APPROVAL_REQUIRED`) | per-step | covered by the §4.7 classifier (`TOOL_STARTED` durable before the tool body) |
| `recover_incomplete` | none | one UPDATE per task in one transaction (unchanged) |
| `TaskManager._run` / `_resume` / `_run_subtask` re-save after the agent returns | none | idempotent re-save of the same terminal row |

**Behavior impact:** event types, payloads, reasons (D18) and order are unchanged; `history` and live subscribers
see the same sequence. Final stored tasks are unchanged. Differences: a terminal task and its terminal events
are now committed together, and the two agent paths above write one terminal checkpoint. No transition was
added; Ollama, Gateway, Planner, ToolRuntime, permissions, ApprovalBroker, API and transition maps are untouched.

**Tests** (`tests/test_m2a_checkpoint_consistency.py`, now 42; +24 new; no other test file changed):

| Test | What it proves |
| --- | --- |
| `_CrashingCheckpoint` (helper) | Now has the production `store.save` signature and forwards `events=`; records each checkpoint's event batch. |
| `test_terminal_paths_write_a_single_terminal_checkpoint` ×6 (**strengthened**) | Only the terminal checkpoint carries events, and exactly the expected terminal ones in order; no duplicate event id or terminal event in the store. |
| `test_crash_at_every_checkpoint_recovers_consistently` ×6 (**strengthened**) | A crash right after the terminal checkpoint now **requires** the durable tail `TOOL_DENIED → TASK_CANCELLED` (or `TASK_FAILED`). A crash before it requires that no terminal event is durable. After restart, recovery and resume, the log has no duplicate event id, no duplicate `TOOL_DENIED` per step, and exactly one terminal lifecycle event iff the task is terminal. |
| `test_crash_inside_terminal_transaction_keeps_previous_checkpoint` ×6 | The task row and all terminal event rows are written, then the process dies before COMMIT. After restart neither the terminal state nor any terminal event is durable; recovery pauses the previous checkpoint. Token and deny scenarios resume safely. In `plain_tool_failure`, `TOOL_STARTED`/`TOOL_FAILED` were already durable, so the step is §4.7 `TOOL_INTERRUPTED` and resume is refused (the tool is never re-run). |
| `test_crash_between_terminal_persistence_and_dispatch_loses_nothing` ×12 | Death during the live dispatch, either before the first terminal event reaches any subscriber or at the last one, after the earlier ones were re-persisted. After restart: terminal, `recover` → 0, the exact terminal events and D18 reasons each once, resume refused. |
| `test_store_save_events_is_idempotent_and_validated` | Repeated `save(events=…)` plus `append_event` with the same id → one row. Events for another task are rejected with nothing written. |
| `test_manager_resume_failure_persists_task_failed_atomically` ×2 | With and without a crash while `TASK_FAILED` is dispatched: FAILED + exactly one `TASK_FAILED`. |
| `test_manager_subtask_failure_persists_task_failed_atomically` ×2 | Same for `_record_subtask_failure` through `submit_subtask`. |
| `test_mission_cancel_finalization_is_atomic` | A crash inside the finalize transaction leaves the mission non-terminal with no `TASK_CANCELLED`. The retry gives CANCELLED + exactly one `TASK_CANCELLED`. |

**Mutation checks** (each reverted afterwards; sources verified byte-identical):

| Mutation | Result (of 42) |
| --- | --- |
| M1: executor saves the terminal task without events, then publishes (the `73df379` behaviour) | **30 fail** |
| M2: `TaskStore.save` drops `events` | **27 fail** |
| M3: `TaskStore.save` commits the task before inserting events (two transactions) | **7 fail** (all in-transaction tests) |
| M4: executor re-emits with new event ids instead of publishing the persisted ones | **15 fail** (duplicates) |
| M5: manager `_save_with_event` saves without events | **2 fail** |
| M6: mission finalize `save` + separate `append_event` | **1 fail** |
| M7: terminal events published before the terminal checkpoint | **16 fail** |

**Design constraints retained (unchanged by this correction):**
- **VERIFYING-recovery gap:** a crash during verification leaves a VERIFYING row that `recover_incomplete`
  (Phase 0) does not pause. It is still not fixed. Its terminal events are now atomic with the COMPLETED/FAILED
  checkpoint once verification finishes.
- **M2b superseded mission steps:** mission reconcile must handle superseded CANCELLED mission steps
  (`superseded:r<n>`, `kind='mission'`) explicitly, without weakening the plain/subtask fail-closed rule (§7).
- **Observation (resolved in §9.3):** `TaskStore.events` ordered by `(timestamp, id)`. Two events with
  an identical timestamp are therefore read back in event-id (random UUID) order. This was equally true before
  §8, since ids and timestamps are assigned the same way, and no test with the real clock has hit it.
  Reported only.

**Gates after correction #2:** pytest **1272 passed / 5 skipped** (1248 + 24); mypy strict **0 issues / 222
files**; ruff format **249 files** clean; ruff check clean; `data/*.sqlite3` byte-identical (`git diff --quiet --
data` and sha256 verified after the full run). Stress: 9 control-plane/recovery files × 25 runs → **0 failures**
(127 tests per run).

## 9. Review correction #3: final audit of `feaef16`

Three points, each fixed in place. The one-transaction terminal checkpoint is unchanged.

### 9.1 Fail-closed worker-failure paths (`TaskManager._save_with_event`)

**Finding:** the atomic `store.save(task, events=[…])` was wrapped in `suppress(Exception)`, and `bus.publish(event)`
ran regardless. A failed save could therefore still publish a terminal event (the inverse inconsistency), and the
failure was silent.

**Contract now** (`manager.py`, docstrings of `_save_with_event` and `_record_subtask_failure`):

| Situation | Saved | Published | Result |
| --- | --- | --- | --- |
| task present, save **succeeds** | task + event, one transaction | the same event, after the commit | `"persisted"` |
| task present, save **fails** | nothing | **nothing** | `TerminalPersistenceError` (new; chained to the cause), logged at ERROR on `agent_core.task_manager` |
| task **genuinely absent** (no row; subtask path only) | nothing | `TASK_FAILED` **event-only**; the persistence subscriber stores it once | `"event_only"` |
| subtask row **already terminal** | nothing | **nothing** (its terminal events were committed with its terminal checkpoint) | — |
| subtask row **unreadable** (`store.get` raises) | nothing | **nothing** | `TerminalPersistenceError`, logged |
| resume failure with the in-memory task **already terminal** | nothing | **nothing** | the original exception is re-raised, logged |
| live subscriber fails **after** a successful commit | — | partially | logged, not propagated: the durable record is complete |

The last three rows also remove a second way to get contradictory audit trails. Before, a failure at or after a
task's own terminal checkpoint added a second terminal event (for example `TASK_FAILED` after a committed
`TASK_CANCELLED`).

**Error visibility and cleanup:** the worker raises instead of returning a task, so its future carries the error
rather than a false success, and the failure is logged (task id, event type and exception class only; no
payloads). The durable row is left as it was, never falsely FAILED. Cleanup is unchanged: `_run_subtask`'s
`finally` still runs `_maybe_finalize_mission`, and a mission cancel still cascades to the stranded non-terminal
child (`_cancel_persisted`) and finalizes the mission (tested).

**Plain-task behaviour preserved:** a resume failure on a PAUSED task (PAUSED→FAILED is illegal) still durably
records `"resume failed: …"` and still emits `TASK_FAILED`. Only now that event is published after the commit.
`test_cancel_resume_gaps.py` is unmodified and green; its duck-typed bus keeps save-then-emit under the same
fail-closed rule.

### 9.2 Mission terminal event dispatch

**Finding:** `_maybe_finalize_mission` writes `TASK_CANCELLED` through `TaskStore.save(events=…)` but never
publishes it.

**Event-consumer contract (inspected):**
- **WebSocket `/ws/tasks/{id}` and REST `/tasks/{id}/events` read the durable store** (`TaskManager.events` →
  `TaskStore.events`, cursor-paginated, polled every 0.25 s, with a re-drain once the task is terminal). They never
  subscribe to an `EventBus`, so they **do** receive the mission's `TASK_CANCELLED`. Now tested end to end.
- **In-process `EventBus` subscribers:** a mission has **no agent and no `EventBus` in M2a**
  (`register_mission` only writes the row, lineage and token). There is no live subscriber to publish to, and
  creating a bus with no subscribers would be dead code.

**Decision:** live in-process dispatch of mission events is **intentionally deferred to M2b**, the milestone
that introduces the orchestrator's mission bus and relay (`PHASE2_ARCHITECTURE.md` §3.3). The review asked
whether this was deferred to M3; it belongs in M2b because that is where the bus first exists. Constraint
recorded in code and in §4.8: M2b must publish the **same** `cancelled` `AgentEvent` object only after the
commit, so the same `event_id` means no duplicate row. The event is now held in a named variable for exactly
that purpose.

### 9.3 Deterministic event ordering

**Finding:** `TaskStore.events` ordered by `(timestamp, id)`. With equal timestamps (fixed clock or a coarse OS
clock), random UUID ids scrambled creation order. The `(timestamp, id)` cursor could also skip an event committed
with an earlier timestamp after a reader had passed it.

**Ordering contract (`store.py`, `TaskStore.events` docstring; `PHASE2_ARCHITECTURE.md` §4.7):**
- **Order is the durable insertion order: SQLite `rowid`, which is commit order.** Writes are serialized (the
  store lock plus SQLite's single writer), so rowids grow with every committed insert, and a reader never sees a
  later rowid before an earlier one. Within a task this is creation order: the worker emits sequentially, and a
  terminal checkpoint inserts its events in build order (`TOOL_DENIED` before `TASK_CANCELLED`).
- **`after_event_id`** is resolved to its rowid on every call and returns strictly later rows. Pagination and the
  WebSocket re-drain therefore never duplicate or skip, even while a writer appends between pages. An unknown
  cursor still restarts from the first event (unchanged). Cursors stay event ids, never raw rowids.
- **No schema change.** `events` is an ordinary rowid table, so `data/*.sqlite3` is not touched and existing
  databases get the same contract on read. No code deletes events or runs `VACUUM`. A future `VACUUM` could
  renumber rowids, but cursors are re-resolved by event id on every call.

### 9.4 Tests

New file `packages/agent-core/tests/test_m2a_event_delivery.py` (15 tests):

| Test | Proves |
| --- | --- |
| `test_resume_failure_with_failing_atomic_save_publishes_nothing` | A store whose atomic save raises leads to no live and no durable `TASK_FAILED`, a row still PAUSED with no error, an ERROR log, and a worker that raises `TerminalPersistenceError` (cause: the I/O error). |
| `test_subtask_failure_with_failing_atomic_save_publishes_nothing_and_stays_cancellable` | Same for a subtask; a mission cancel then still ends the child (CANCELLED) and the mission. |
| `test_subtask_failure_with_unreadable_store_publishes_nothing` | `store.get` raising leads to nothing published or stored, and an ERROR log. |
| `test_subtask_failure_for_absent_row_is_event_only` | No row means nothing saved, no row recreated, and `TASK_FAILED` published and stored exactly once with the same id. |
| `test_save_with_event_outcomes` | `"event_only"` versus `"persisted"`; one stored row, not two. |
| `test_subtask_failure_after_terminal_checkpoint_adds_no_terminal_event` | A committed `TASK_CANCELLED` stays the only terminal event. |
| `test_resume_failure_after_terminal_in_memory_adds_no_terminal_event` | Nothing published or claimed, an ERROR log, and the original error re-raised. |
| `test_executor_terminal_checkpoint_failure_publishes_no_terminal_event` | The executor's atomic checkpoint failing means neither `TOOL_DENIED` nor `TASK_CANCELLED` is live or durable; the previous checkpoint is kept. |
| `test_mission_cancelled_event_is_available_through_the_read_path` | The mission `TASK_CANCELLED` (D18 payload) is readable via `TaskManager.events`; the cursor after it is empty; the event survives a restart. |
| `test_fixed_clock_events_keep_creation_order` ×5 | All events share one timestamp; durable order equals `EventBus.history` order; the tail is `TOOL_DENIED → TASK_CANCELLED`. |
| `test_pagination_with_identical_timestamps_never_skips_or_duplicates` | 250 or more events with one timestamp and random ids; pages of 7 while a writer appends give exact order with no duplicate or skip; an unknown cursor restarts; other tasks don't leak in. |

New file `apps/backend/tests/test_m2a_event_delivery_ws.py` (2 tests): the mission `TASK_CANCELLED` arrives over
the WebSocket (then `TASK_STREAM_COMPLETE`) and REST; 451 events with identical timestamps and random ids,
ending `TOOL_DENIED → TASK_CANCELLED`, stream in insertion order exactly once across page boundaries.

**Mutation checks** (each reverted; sources verified byte-identical), over the 59 tests of the two new files plus
`test_m2a_checkpoint_consistency.py`:

| Mutation | Fails |
| --- | --- |
| A: a failed save is swallowed and the event still published (`feaef16` behaviour) | 2 |
| B: `_resume` terminal guard removed (second terminal event) | 1 |
| C: `_record_subtask_failure` publishes for an already-terminal row | 1 |
| D: unreadable store treated as absent (event published) | 1 |
| E: `feaef16` `(timestamp, id)` ordering restored | 7 |
| F: cursor `rowid >= ?` (re-delivers the cursor event) | 4 |

### 9.5 Deferred and observations

- **Deferred to M2b:** live in-process publish of mission events (§9.2).
- **Observation (resolved in §10):** a crashed child whose row was still CREATED (CREATED→FAILED is illegal)
  became CANCELLED but carried `TASK_FAILED`.
- **Retained constraints:** the VERIFYING-recovery gap (§7) and the M2b handling of superseded CANCELLED mission
  steps (§7) are unchanged.

**Gates after correction #3:** pytest **1289 passed / 5 skipped** (1272 + 17); mypy strict **0 issues / 224
files**; ruff format **251 files** clean; ruff check clean; `data/*.sqlite3` byte-identical. Stress: 10
control-plane/recovery files × 25 runs → **0 failures** (142 tests per run).

## 10. Final correction: a crashed child's terminal event matches its state

**Finding (review of `9f75d9d`):** `TaskManager._record_subtask_failure` moved a non-terminal child to FAILED, or
to CANCELLED where FAILED is not a legal transition, and then always emitted `TASK_FAILED`. A child that failed
while still CREATED was therefore persisted as CANCELLED with a `TASK_FAILED` terminal event.

**Correction (`manager.py`, only this method plus one constant):** the transition map is unchanged, and the event
now follows the persisted state.

| Child state when the worker fails | Persisted | Terminal event (one) | Data |
| --- | --- | --- | --- |
| PLANNING, RUNNING, VERIFYING (FAILED legal) | FAILED, `error = "subtask failed: <ExcType>"` | `TASK_FAILED` | `{"error": …}` (unchanged) |
| CREATED, PAUSED, WAITING_FOR_USER (FAILED illegal) | CANCELLED, same `error` | **`TASK_CANCELLED`** | `{"error": …, "error_code": "worker_failure", "reason": "worker_failure"}` |
| already terminal | unchanged | none (its own terminal event is already committed) | — |
| row absent | nothing | `TASK_FAILED`, event-only (unchanged) | `{"error": …}` |

- **Stable reason:** `WORKER_FAILURE_REASON = "worker_failure"` (module constant) is used for both `reason` and
  `error_code`. It separates an internal worker failure that had to end through CANCELLED from a requested
  cancellation (`reason: "cancel_requested"`, D18) and from plain-task cancel payloads.
- **Kept unchanged:**
  - task and event are committed in one transaction and published after the commit with the same id;
  - a failed save publishes nothing and raises `TerminalPersistenceError` (§9.1);
  - exactly one terminal event per task.
- **Plain tasks are unaffected:** `_record_subtask_failure` runs only for subtasks, and the Phase 0 paths and
  payloads did not change.

**Tests:**
- **New, in `tests/test_m2a_event_delivery.py` (+8):**
  - `test_subtask_failure_terminal_event_agrees_with_persisted_state` ×6 covers each non-terminal starting state
    (CREATED, PAUSED, WAITING_FOR_USER, PLANNING, RUNNING, VERIFYING). The row is moved there along legal
    transitions before the worker fails. Legality is read from the real transition map. After a restart the test
    checks:
    - the state is FAILED or CANCELLED, as the map dictates;
    - `task.error` is kept;
    - there is exactly one terminal event, of the matching type, with the exact data above;
    - there are no duplicate ids;
    - the event was published exactly once, after the commit, with the persisted id.
  - `test_subtask_failure_persistence_failure_publishes_nothing_in_either_branch` ×2 (CREATED → `TASK_CANCELLED`
    branch, RUNNING → `TASK_FAILED` branch) makes the child's terminal save fail. Nothing is published, nothing is
    stored, the row is unchanged with no error, and the failure is logged.
- **Updated (expectations corrected, assertions tightened, nothing removed):**
  - `test_m2a_checkpoint_consistency.py`: the test encoding the old mismatch is renamed to
    `test_manager_subtask_failure_persists_terminal_event_atomically` ×2. It now asserts CANCELLED, the preserved
    error, a single `TASK_CANCELLED{reason: worker_failure}`, and a clean event log. Its crash handler now fires on
    either terminal event type, so the crash variant still crashes.
  - `test_m2a_event_delivery.py::test_subtask_failure_with_failing_atomic_save_publishes_nothing_and_stays_cancellable`:
    the injected save failure now targets the child's terminal save of either type. Before, it matched only
    `TASK_FAILED` and would silently have stopped failing.

**Mutation checks** (each reverted; source verified byte-identical), over the 65 tests in
`test_m2a_event_delivery.py` and `test_m2a_checkpoint_consistency.py`:

| Mutation | Fails |
| --- | --- |
| CANCELLED state with a `TASK_FAILED` event (the `9f75d9d` mismatch) | 7 |
| worker failure labelled `reason: "cancel_requested"` | 5 |
| failure detail (`error`) dropped from `TASK_CANCELLED` | 3 |
| a second terminal event (`TASK_FAILED` after `TASK_CANCELLED`) | 4 |

**Gates after the final correction:** pytest **1297 passed / 5 skipped** (1289 + 8); mypy strict **0 issues / 224
files**; ruff format **251 files** clean; ruff check clean; `data/*.sqlite3` byte-identical. Stress: 10
control-plane/recovery files × 25 runs → **0 failures** (150 tests per run).
