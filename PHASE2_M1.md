# PHASE 2 · M1 — Orchestration Contracts (no wiring)

**Status:** IMPLEMENTED · Branch `arena/479d1605-personal-ai-agent-1-1` · Baseline `293050e` (design v3,
approved together with D17(a)). Design reference: `PHASE2_ARCHITECTURE.md` §3.5, §3.6, §4.1, §4.2, §5.2, §9.3.

**Stop point:** work stops here for external review. **M2a has not started.**

> **ملخص بالعربية:** تم تنفيذ المرحلة M1 فقط، وهي العقود والتحقق من الخطط وملفات تعريف المتخصصين
> ومُفكِّك المهام وتمرير نتائج الاعتماديات، كلها وحدات نقية بلا تنفيذ أدوات وبلا ربط بالنظام الحالي.
> لم يتغير أي ملف موجود سوى وثيقة التصميم. لم يُنفَّذ D17 ولا D18 (موعدهما M2a). صلاحية HIGH لا تمنح
> موافقة تلقائية أبداً. النتائج: ‏1162 اختباراً ناجحاً و5 متخطاة (1009 سابقة + 153 جديدة)، وmypy strict
> بلا أخطاء، وRuff نظيف.

---

## 1. Scope coverage

| # | Requirement (M1 authorization) | Status |
| --- | --- | --- |
| 1 | `contracts.py` | ✅ typed contracts, limits, rejection codes, decomposition outcome |
| 2 | `validation.py` | ✅ deterministic INVALID / UNSAFE / VALID classifier |
| 3 | `specialists.py` | ✅ built-in profiles from existing tools, `effective_tools`, subset registry, policy guard |
| 4 | `mission_planner.py` | ✅ `ModelMissionPlanner` over the existing `ModelProvider` |
| 5 | `context.py` | ✅ bounded, redacted, scoped dependency results + planner wrapper |
| 6 | Tests for these components only | ✅ 153 tests in 5 new files |
| 7 | Full tests + Ruff + mypy strict, no existing behavior changed | ✅ §6 |
| 8 | Doc: remove the "Phase 0 unchanged" vs D17(a) contradiction | ✅ `PHASE2_ARCHITECTURE.md` §0.2 and related rows |
| — | Wiring into Agent / TaskManager / TaskStore / API | ⛔ not done (out of scope, M2+) |
| — | D17 (recovery classifier), D18 (denial attribution) | ⛔ not implemented (M2a) |

## 2. Files

**New** (package `agent_core.orchestration`; not imported by any existing module and not re-exported from
`agent_core/__init__.py`):

| File | Lines | Purpose |
| --- | --- | --- |
| `orchestration/__init__.py` | 101 | Public exports of the M1 package |
| `orchestration/contracts.py` | 416 | Errors, `Capability`, `SpecialistProfile`, `SubTaskSpec`, `MissionPlan`, `topological_order`, `mission_json_schema`, `MissionLimits`, `PlanRejectionCode`/`UNSAFE_CODES`, `DecompositionClass`, `DecompositionOutcome` |
| `orchestration/validation.py` | 272 | `validate_mission_plan` → `PlanValidation(verdict, plan, codes)` |
| `orchestration/specialists.py` | 229 | `BUILTIN_PROFILES`, `effective_tools`, `build_subset_registry`, `SpecialistRegistry`, `assert_mission_policy` |
| `orchestration/mission_planner.py` | 222 | `MissionPlanner` protocol, `ModelMissionPlanner` |
| `orchestration/context.py` | 238 | `bound_dependency_result`, `build_mission_context`, `format_dependency_block`, `MissionAwarePlanner` |
| `tests/test_orchestration_contracts.py` | 324 | 39 tests |
| `tests/test_orchestration_validation.py` | 224 | 48 tests |
| `tests/test_orchestration_specialists.py` | 302 | 23 tests |
| `tests/test_orchestration_mission_planner.py` | 343 | 30 tests |
| `tests/test_orchestration_context.py` | 193 | 13 tests |

(Source paths are relative to `packages/agent-core/src/agent_core/`; test paths to `packages/agent-core/`.)

**Changed:** `PHASE2_ARCHITECTURE.md` only (D17(a) approval and scope; M1 row). **No other existing file
changed**, including `executor.py`, `agent.py`, `task_manager/*`, `apps/backend/src/api.py`, the tests and
`data/*.sqlite3`.

## 3. Design

### 3.1 Contracts (`contracts.py`)
- **Valid by construction.** `MissionPlan` re-checks every structural invariant in its validators: mode vs
  count, unique ids, `general` only in `single`, and a known, acyclic dependency graph. An invalid plan cannot
  be represented.
- **`DecompositionOutcome`.** Its validator enforces that a plan is present **if and only if** the class is
  SIMPLE or MULTI. `error_code` must match the class (`decomposition_unavailable`, `invalid_mission_plan`,
  `unsafe_mission_plan`, `provider_configuration`, `provider_failure`), and `retryable` is true **if and only
  if** the class is TRANSIENT. No failure can
  carry a plan, so no failure can reach execution, and there is **no generalist fallback** (D8′).
- **`MissionLimits`.** Uses the D16 defaults with hard upper bounds (subtasks 6/≤12, repairs 1/≤2, model
  calls 24/≤64, parallel ≤2, dependency budgets).
- **`SpecialistProfile`.** `permission_ceiling` bounds what may be *requested*; it never grants. GENERAL must
  have an empty allowlist (the full registry). Every other capability needs an explicit allowlist.

### 3.2 Validation (`validation.py`)
- A pure function. The same input always gives the same verdict and the same sorted codes. Parsing accepts
  one wrapping code fence, the same tolerance as the existing planner.
- **UNSAFE codes take precedence:** unknown or disabled capability, `general` in multi, nested orchestration
  keys, a tool outside the profile, a resource key outside `workspace|browser|computer|memory|knowledge:`
  (no `..`, no absolute paths), or an objective over the cap.
- Every item is scanned, including items beyond the subtask cap, so an unsafe item can never hide behind an
  invalid one and earn a repair.
- Structural problems (JSON, schema, ids, `depends_on`, cycles, counts) are **INVALID**, which is repairable
  (D-6).

### 3.3 Specialists (`specialists.py`)
- Profiles are composed only of tool names that exist today. A test verifies this against a real registry
  with every registrar, including browser.
  - **FILES** (MEDIUM): no `delete_file`.
  - **RESEARCH** (MEDIUM): no memory writes.
  - **CODING** (HIGH): analyze, search, read, `write_text_file`, `coding_apply_patch`.
  - **SECURITY** (LOW): strictly read-only.
  - **BROWSER** (MEDIUM): all 19 browser tools.
  - **GENERAL** (HIGH): the full registry, the same as a plain task.
  - **MEDIA** has no profile until M4, so a plan that requests it is UNSAFE.
- `effective_tools` = allowlist ∩ registered ∩ ceiling. It **fails closed**: if a registered, allowlisted
  tool is above the ceiling, it raises `ProfileConfigurationError`.
- Specs are returned unchanged, so the ceiling never rewrites a tool's level.
- `build_subset_registry` registers the **same tool objects**, with no wrapping or second engine. Execution in
  M2 still goes through the unchanged `ToolRuntime` and permission path.
- **D15:** the CODING ceiling of HIGH lets a specialist *request* `coding_apply_patch`. The default
  `PermissionManager` still returns `REQUIRES_APPROVAL` for it, and `denied_tools` still wins.
- `assert_mission_policy` refuses any policy that auto-allows MEDIUM or HIGH for mission subtasks (§5.2
  layer 2). Stricter (deny) policies are accepted.

### 3.4 Decomposition (`mission_planner.py`)
- One `ModelRequest` uses `response_format={"type": "json_object", "schema": mission_json_schema(enabled)}`.
  The schema enum and the prompt list **only enabled** capabilities.
- `TransientProviderError` → TRANSIENT (always retryable). The gateway owns retries; the decomposer adds
  none.
- Any other (generic) `ProviderError` → **PROVIDER_FAILURE** (`provider_failure`, never retryable). Its nature
  is unknown (malformed response, rejected request, wrapped unexpected error), so it is neither reported nor
  retried as a temporary outage. This was corrected after the M1 review (§7).
- `ProviderConfigurationError` → CONFIG. The provider message, e.g. the Phase 1 `ollama pull <model>` hint, is
  kept and bounded to 500 characters.
- INVALID gets ≤ `plan_repair_attempts` repairs. The repair prompt is system + objective + **validator codes
  only**. The rejected model output is never echoed.
- UNSAFE stops immediately, including when a repair turns unsafe.
- Unexpected (non-provider) exceptions propagate. They never become a plan.
- **Deferred:** the deterministic `MockMissionPlanner` moves to M2b, where mock-mode wiring needs it. M1
  tests use the existing `MockModelProvider` with scripted responses.

### 3.5 Result passing (`context.py`)
- Only the subtask's **declared** dependencies are passed. A missing result fails closed.
- Results are labeled **untrusted data, not instructions**.
- **Bounding never corrupts structure.** A result that fits the per-dependency budget is passed whole.
  Otherwise every non-string scalar and every string ≤256 characters is kept whole, so `source_sha256`,
  `size_bytes`, paths and ids survive. Only long strings become
  `{"excerpt", "omitted_chars", "truncated": true}`.
- If the result still does not fit, or the total budget is exceeded, `DependencyBudgetExceededError` is
  raised. The dependent subtask never runs on partial data. Over-deep nesting is rejected.
- Redaction reuses `events.SENSITIVE_KEY_RE`. The **only** exemption is the opaque browser
  `session_id`/`session_ids` handle; `secret_token_id`, `api_key`, `Authorization` and similar keys are
  redacted.
- `MissionAwarePlanner` composes over the **unchanged** `Planner` protocol. It appends the dependency block
  after any existing context, so `ModelPlanner`'s "UNTRUSTED RETRIEVED DATA" framing is kept.
- `MissionAwarePlanner` refuses a planner that cannot accept `context`, so results are never dropped silently.

## 4. Acceptance tests mapped (M1 level)

| Design ID | M1 test(s) |
| --- | --- |
| D-1 simple → single subtask | `test_d1_simple_request_is_single_subtask` |
| D-2 transient | `test_d2_transient_failure_is_retryable_without_extra_calls` |
| D-9 generic provider error (M1 review) | `test_generic_provider_error_is_provider_failure_not_transient[3]`, `test_generic_provider_error_is_not_retried_through_the_gateway`, `test_unexpected_exception_wrapped_by_gateway_is_provider_failure`, `test_provider_failure_message_is_bounded`, `test_transient_must_be_retryable_and_provider_failure_never_is` |
| D-3 one repair then fail | `test_d3_invalid_plan_one_repair_then_fail`, `test_repair_budget_is_bounded[0/1/2]` |
| D-4 repair without echo | `test_d4_repair_succeeds_without_echoing_model_output` |
| D-5 unsafe, no repair | `test_d5_unsafe_plan_rejected_without_repair[4 cases]`, `test_security_violations_are_unsafe[13]`, `test_repair_that_turns_unsafe_stops_immediately` |
| D-6 cycle / unknown dep → INVALID | `test_d6_cycle_and_unknown_dependency_are_invalid_never_unsafe`, `test_d6_cycle_is_repairable` |
| D-7 config hint | `test_d7_config_error_preserves_pull_hint`, `test_config_message_is_bounded` |
| D-8 no failure reaches execution | `test_d8_no_failure_class_yields_a_plan[5]`, `test_failure_outcomes_never_carry_a_plan[5]` |
| P-series / D15 ceiling never grants | `test_high_ceiling_never_grants_auto_approval`, `test_ceiling_never_rewrites_tool_levels`, `test_denied_tools_still_win_inside_a_subset`, `test_auto_allow_policy_is_refused_for_missions[3]` |
| Profile fail-closed | `test_allowlisted_tool_above_ceiling_fails_closed`, `test_every_allowlisted_tool_exists_in_the_real_registry` |
| O3 / R5 result passing | `test_large_result_keeps_hashes_and_paths_whole_and_marks_excerpts`, `test_result_that_cannot_fit_raises_instead_of_partial_data`, `test_only_declared_dependencies_are_passed`, `test_dependency_block_is_labeled_untrusted` |

End-to-end variants (lineage children = 0, `MISSION_PLAN_REJECTED` events, factory spy) need the orchestrator
and are scheduled for M2b, as in §9.3.

## 5. What did NOT change (explicit)

- No edits to `executor.py`, `agent.py`, `TaskManager`, `TaskStore`, `tasks.py`, `permissions.py`,
  `planner.py`, providers, `api.py` or any existing test.
- **D17(a)** (the recovery classifier for all tasks) is **approved but not implemented**; it is scheduled for
  M2a. The doc now states it is the **only** approved Phase 0 change.
- **D18** (`cancel_requested` denial attribution) is not implemented (M2a).
- No new dependencies, no network code, no model downloads. The new files pass the static security scan in
  `test_security_boundaries.py`: no subprocess, socket or HTTP clients, and no dynamic code execution.

## 6. Gate results

| Gate | Before (`293050e`) | M1 (`75d43e2`) | After the M1 review fix |
| --- | --- | --- | --- |
| `ruff format --check .` | 228 files formatted | 239 files formatted | **240 files formatted** |
| `ruff check .` | clean | All checks passed | **All checks passed** |
| `mypy` (strict) | 0 issues / 203 files | 0 issues / 214 files | **0 issues / 214 files** |
| `pytest` | 1009 passed / 5 skipped | 1154 passed / 5 skipped | **1162 passed / 5 skipped** (+153 over baseline) |
| `data/*.sqlite3` | — | byte-identical (`git diff --quiet -- data`) |
| Existing files changed | — | `PHASE2_ARCHITECTURE.md` only |

## 7. M1 review correction: generic `ProviderError`

**Finding (review of `75d43e2`):** a generic `ProviderError` was classified as TRANSIENT with
`retryable=false`. That mixed a real temporary outage with a provider failure of unknown nature.

**Verified hierarchy** (`errors.py`): `ProviderError` → {`TransientProviderError`, `ProviderConfigurationError`}.
There are no other subclasses; the browser, coding, vision, voice, media and computer `*ProviderError` classes
belong to separate hierarchies. The gateway retries only `TransientProviderError`, and it fails fast on any
other `ProviderError`, wrapping unexpected exceptions as a plain `ProviderError`. Adapters raise a plain
`ProviderError` for malformed or non-JSON responses, missing content, other 4xx statuses and Ollama error
bodies.

**Fix (this point only):**
- New `DecompositionClass.PROVIDER_FAILURE` with `error_code="provider_failure"`, never retryable.
- `TRANSIENT` now covers `TransientProviderError` only.
- The `DecompositionOutcome` invariant was tightened from "only TRANSIENT may be retryable" to **`retryable` ⇔
  TRANSIENT**.
- Fail-closed is unchanged: no plan for any failure class, so nothing can reach the specialist factory.
- Provider adapters, the gateway and every file outside `orchestration/` are unchanged.

**Tests (D-9):**
- `test_generic_provider_error_is_provider_failure_not_transient[malformed|rejected_4xx|wrapped_unexpected]`:
  `provider_failure`, `retryable=false`, exactly one provider call even with a repair budget of 2.
- `test_generic_provider_error_is_not_retried_through_the_gateway`: through `ModelGateway(max_retries=3)`, a
  generic error makes 1 call with 0 backoff sleeps, while a transient error makes 4 calls with 3 sleeps and is
  reported as TRANSIENT/retryable.
- `test_unexpected_exception_wrapped_by_gateway_is_provider_failure`
- `test_provider_failure_message_is_bounded`
- `test_transient_must_be_retryable_and_provider_failure_never_is`
- D-8 and the contract tests now also cover PROVIDER_FAILURE.
- The previous `test_plain_provider_error_fails_closed_non_retryable` (an M1 test asserting the old behavior)
  was replaced by these stronger tests. No pre-M1 test was touched.

## 8. Next (awaiting review)

**M2a: Control plane.** `cancellation.py`, executor/agent hooks, store lineage tables + `create_subtask`,
TaskManager pools, tokens and lineage-aware cancel, **D17(a)** for all tasks (RA1–RA5, RA8) and **D18**.
Not started; waiting for ChatGPT review of M1.
