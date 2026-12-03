"""Phase 2 / M1: orchestration contract invariants (pure data, no execution)."""

from __future__ import annotations

import pytest
from agent_core.orchestration import (
    FAILURE_ERROR_CODES,
    HARD_MAX_SUBTASKS,
    SUCCESS_CLASSES,
    UNSAFE_CODES,
    Capability,
    DecompositionClass,
    DecompositionOutcome,
    DependencyBudgetExceededError,
    MissionLimits,
    MissionPlan,
    OrchestrationConfigError,
    OrchestrationError,
    PlanRejectionCode,
    ProfileConfigurationError,
    SpecialistProfile,
    SubTaskSpec,
    mission_json_schema,
    topological_order,
)
from agent_core.permissions import PermissionLevel
from pydantic import ValidationError


def _spec(sid: str, cap: Capability = Capability.CODING, deps: tuple[str, ...] = ()) -> SubTaskSpec:
    return SubTaskSpec(id=sid, capability=cap, objective=f"do {sid}", depends_on=deps)


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #


def test_error_hierarchy() -> None:
    assert issubclass(OrchestrationConfigError, OrchestrationError)
    assert issubclass(OrchestrationConfigError, ValueError)
    assert issubclass(ProfileConfigurationError, OrchestrationConfigError)
    assert issubclass(DependencyBudgetExceededError, OrchestrationError)


# --------------------------------------------------------------------------- #
# SpecialistProfile
# --------------------------------------------------------------------------- #


def test_general_profile_must_use_full_registry() -> None:
    with pytest.raises(ValidationError, match="allowlist must be empty"):
        SpecialistProfile(
            capability=Capability.GENERAL,
            description="x",
            tool_allowlist=frozenset({"calculator"}),
            permission_ceiling=PermissionLevel.HIGH,
        )


def test_non_general_profile_needs_allowlist() -> None:
    with pytest.raises(ValidationError, match="explicit tool allowlist"):
        SpecialistProfile(
            capability=Capability.CODING,
            description="x",
            permission_ceiling=PermissionLevel.LOW,
        )


def test_profile_rejects_bad_tool_names_and_route_keys() -> None:
    with pytest.raises(ValidationError, match="invalid tool names"):
        SpecialistProfile(
            capability=Capability.FILES,
            description="x",
            tool_allowlist=frozenset({"Bad Name"}),
            permission_ceiling=PermissionLevel.LOW,
        )
    with pytest.raises(ValidationError):
        SpecialistProfile(
            capability=Capability.FILES,
            description="x",
            tool_allowlist=frozenset({"read_text_file"}),
            permission_ceiling=PermissionLevel.LOW,
            model_route_key="lower-case",
        )


def test_profile_is_frozen_and_forbids_extra_fields() -> None:
    profile = SpecialistProfile(
        capability=Capability.FILES,
        description="x",
        tool_allowlist=frozenset({"read_text_file"}),
        permission_ceiling=PermissionLevel.LOW,
    )
    with pytest.raises(ValidationError):
        profile.permission_ceiling = PermissionLevel.HIGH
    with pytest.raises(ValidationError):
        SpecialistProfile.model_validate(
            {
                "capability": "files",
                "description": "x",
                "tool_allowlist": ["read_text_file"],
                "permission_ceiling": 1,
                "auto_approve": True,
            }
        )


# --------------------------------------------------------------------------- #
# SubTaskSpec / MissionPlan
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "kwargs",
    [
        {"id": "Bad-Upper"},
        {"id": ""},
        {"id": "a" * 33},
        {"objective": "   "},
        {"objective": "x" * 2001},
        {"depends_on": ("a",)},  # self dependency (id is "a")
        {"depends_on": ("b", "b")},
        {"depends_on": ("NOT VALID",)},
        {"resource_keys": tuple(f"workspace:f{i}" for i in range(17))},
    ],
)
def test_subtask_spec_rejects_bad_fields(kwargs: dict[str, object]) -> None:
    base: dict[str, object] = {"id": "a", "capability": "coding", "objective": "do a"}
    base.update(kwargs)
    with pytest.raises(ValidationError):
        SubTaskSpec.model_validate(base)


def test_topological_order_is_deterministic_and_detects_cycles() -> None:
    specs = (_spec("c", deps=("a", "b")), _spec("a"), _spec("b", deps=("a",)))
    assert topological_order(specs) == ("a", "b", "c")
    assert topological_order((_spec("a", deps=("b",)), _spec("b", deps=("a",)))) is None
    assert topological_order((_spec("a", deps=("ghost",)),)) is None


def test_mission_plan_valid_single_and_multi() -> None:
    single = MissionPlan(mode="single", subtasks=(_spec("only", Capability.GENERAL),))
    assert single.topological_order() == ("only",)
    multi = MissionPlan(mode="multi", subtasks=(_spec("inspect"), _spec("edit", deps=("inspect",))))
    assert multi.topological_order() == ("inspect", "edit")
    assert multi.subtask("edit").depends_on == ("inspect",)
    with pytest.raises(KeyError):
        multi.subtask("missing")


@pytest.mark.parametrize(
    ("mode", "subtasks", "match"),
    [
        ("single", (_spec("a"), _spec("b")), "exactly one"),
        ("multi", (_spec("a"),), "at least two"),
        ("multi", (_spec("a"), _spec("a")), "unique"),
        ("multi", (_spec("a", Capability.GENERAL), _spec("b")), "general"),
        ("multi", (_spec("a", deps=("b",)), _spec("b", deps=("a",))), "cycle"),
        ("multi", (_spec("a", deps=("zz",)), _spec("b")), "unknown"),
    ],
)
def test_mission_plan_invalid_is_unrepresentable(
    mode: str, subtasks: tuple[SubTaskSpec, ...], match: str
) -> None:
    with pytest.raises(ValidationError, match=match):
        MissionPlan.model_validate({"mode": mode, "subtasks": subtasks})


def test_mission_plan_hard_cap() -> None:
    specs = tuple(_spec(f"s{i}") for i in range(HARD_MAX_SUBTASKS + 1))
    with pytest.raises(ValidationError):
        MissionPlan(mode="multi", subtasks=specs)


# --------------------------------------------------------------------------- #
# Limits / schema / codes
# --------------------------------------------------------------------------- #


def test_mission_limits_defaults_match_d16() -> None:
    limits = MissionLimits()
    assert limits.max_subtasks == 6
    assert limits.plan_repair_attempts == 1
    assert limits.max_replans == 1
    assert limits.subtask_max_attempts == 2
    assert limits.max_model_calls == 24
    assert limits.mission_deadline_s == 1800.0
    assert limits.max_active_missions == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("max_subtasks", HARD_MAX_SUBTASKS + 1),
        ("plan_repair_attempts", 3),
        ("max_model_calls", 0),
        ("max_parallel_subtasks", 3),
        ("dep_result_max_chars", 10),
    ],
)
def test_mission_limits_are_hard_bounded(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        MissionLimits.model_validate({field: value})


def test_mission_json_schema_restricts_capabilities() -> None:
    schema = mission_json_schema((Capability.GENERAL, Capability.CODING))
    item = schema["properties"]["subtasks"]["items"]
    assert item["properties"]["capability"]["enum"] == ["general", "coding"]
    assert schema["required"] == ["mode", "subtasks"]
    assert set(mission_json_schema()["properties"]["subtasks"]["items"]["properties"]) == {
        "id",
        "capability",
        "objective",
        "depends_on",
        "resource_keys",
        "tools",
    }


def test_unsafe_codes_are_the_security_set() -> None:
    assert {
        PlanRejectionCode.UNKNOWN_CAPABILITY,
        PlanRejectionCode.CAPABILITY_NOT_ENABLED,
        PlanRejectionCode.GENERAL_IN_MULTI,
        PlanRejectionCode.NESTED_ORCHESTRATION,
        PlanRejectionCode.TOOL_OUTSIDE_PROFILE,
        PlanRejectionCode.RESOURCE_KEY_NOT_ALLOWED,
        PlanRejectionCode.OBJECTIVE_TOO_LONG,
    } == UNSAFE_CODES
    # Structural problems are repairable, never unsafe (D-6).
    assert PlanRejectionCode.DEPENDENCY_CYCLE not in UNSAFE_CODES
    assert PlanRejectionCode.UNKNOWN_DEPENDENCY not in UNSAFE_CODES


# --------------------------------------------------------------------------- #
# DecompositionOutcome (D-8: no failure class can carry a plan)
# --------------------------------------------------------------------------- #

_SINGLE = MissionPlan(mode="single", subtasks=(_spec("only", Capability.GENERAL),))


@pytest.mark.parametrize(
    "cls",
    [
        DecompositionClass.TRANSIENT,
        DecompositionClass.INVALID,
        DecompositionClass.UNSAFE,
        DecompositionClass.CONFIG,
        DecompositionClass.PROVIDER_FAILURE,
    ],
)
def test_failure_outcomes_never_carry_a_plan(cls: DecompositionClass) -> None:
    retryable = cls is DecompositionClass.TRANSIENT
    with pytest.raises(ValidationError, match="if and only if"):
        DecompositionOutcome(
            classification=cls,
            plan=_SINGLE,
            error_code=FAILURE_ERROR_CODES[cls],
            retryable=retryable,
        )
    outcome = DecompositionOutcome(
        classification=cls, error_code=FAILURE_ERROR_CODES[cls], retryable=retryable
    )
    assert not outcome.ok and outcome.plan is None


def test_success_outcomes_require_matching_plan() -> None:
    assert DecompositionOutcome(classification=DecompositionClass.SIMPLE, plan=_SINGLE).ok
    with pytest.raises(ValidationError):
        DecompositionOutcome(classification=DecompositionClass.SIMPLE)
    with pytest.raises(ValidationError, match="mode"):
        DecompositionOutcome(classification=DecompositionClass.MULTI, plan=_SINGLE)
    with pytest.raises(ValidationError, match="no error"):
        DecompositionOutcome(classification=DecompositionClass.SIMPLE, plan=_SINGLE, error_code="x")


def test_failure_error_codes_are_stable_and_only_transient_retries() -> None:
    assert FAILURE_ERROR_CODES == {
        DecompositionClass.TRANSIENT: "decomposition_unavailable",
        DecompositionClass.INVALID: "invalid_mission_plan",
        DecompositionClass.UNSAFE: "unsafe_mission_plan",
        DecompositionClass.CONFIG: "provider_configuration",
        DecompositionClass.PROVIDER_FAILURE: "provider_failure",
    }
    # Every failure class has a code; success classes have none.
    assert set(FAILURE_ERROR_CODES) == set(DecompositionClass) - SUCCESS_CLASSES
    with pytest.raises(ValidationError, match="error_code"):
        DecompositionOutcome(classification=DecompositionClass.UNSAFE, error_code="other")
    for cls in (
        DecompositionClass.INVALID,
        DecompositionClass.UNSAFE,
        DecompositionClass.CONFIG,
        DecompositionClass.PROVIDER_FAILURE,
    ):
        with pytest.raises(ValidationError, match="retryable"):
            DecompositionOutcome(
                classification=cls, error_code=FAILURE_ERROR_CODES[cls], retryable=True
            )
    DecompositionOutcome(
        classification=DecompositionClass.TRANSIENT,
        error_code="decomposition_unavailable",
        retryable=True,
    )


def test_transient_must_be_retryable_and_provider_failure_never_is() -> None:
    with pytest.raises(ValidationError, match="retryable"):
        DecompositionOutcome(
            classification=DecompositionClass.TRANSIENT,
            error_code="decomposition_unavailable",
            retryable=False,
        )
    failure = DecompositionOutcome(
        classification=DecompositionClass.PROVIDER_FAILURE, error_code="provider_failure"
    )
    assert failure.retryable is False
    assert failure.classification is not DecompositionClass.TRANSIENT
    with pytest.raises(ValidationError, match="error_code"):
        DecompositionOutcome(
            classification=DecompositionClass.PROVIDER_FAILURE,
            error_code="decomposition_unavailable",
        )
