"""Phase 2 / M1: deterministic validation of untrusted mission-plan output."""

from __future__ import annotations

import json
from typing import Any

import pytest
from agent_core.orchestration import (
    BUILTIN_PROFILES,
    Capability,
    MissionLimits,
    PlanRejectionCode,
    PlanVerdict,
    SpecialistProfile,
    strip_code_fence,
    validate_mission_plan,
)

C = PlanRejectionCode
#: Enabled profiles for most tests: browser deliberately NOT enabled.
ENABLED: dict[Capability, SpecialistProfile] = {
    cap: BUILTIN_PROFILES[cap]
    for cap in (Capability.GENERAL, Capability.CODING, Capability.FILES, Capability.RESEARCH)
}


def _sub(sid: str, cap: str = "coding", **extra: Any) -> dict[str, Any]:
    return {"id": sid, "capability": cap, "objective": f"do {sid}", **extra}


def _multi(*subtasks: dict[str, Any]) -> dict[str, Any]:
    return {"mode": "multi", "subtasks": list(subtasks)}


def _validate(raw: Any, limits: MissionLimits | None = None) -> Any:
    return validate_mission_plan(raw, profiles=ENABLED, limits=limits)


# --------------------------------------------------------------------------- #
# Valid plans
# --------------------------------------------------------------------------- #


def test_valid_single_general_plan() -> None:
    result = _validate({"mode": "single", "subtasks": [_sub("answer", "general")]})
    assert result.valid and result.verdict is PlanVerdict.VALID
    assert result.plan is not None and result.plan.mode == "single"
    assert result.codes == ()


def test_valid_multi_plan_with_dependencies_and_keys() -> None:
    raw = _multi(
        _sub("inspect", resource_keys=["workspace:src/app.py"]),
        _sub(
            "edit",
            depends_on=["inspect"],
            resource_keys=["workspace:src/app.py"],
            tools=["coding_apply_patch"],
        ),
        _sub("notes", "files", depends_on=["edit"]),
    )
    result = _validate(raw)
    assert result.valid, result.codes
    assert result.plan is not None
    assert result.plan.topological_order() == ("inspect", "edit", "notes")


def test_accepts_json_text_with_single_code_fence() -> None:
    text = (
        "```json\n" + json.dumps({"mode": "single", "subtasks": [_sub("a", "general")]}) + "\n```"
    )
    assert _validate(text).valid
    assert strip_code_fence("```\n{}\n```") == "{}"
    assert strip_code_fence("  {}  ") == "{}"


# --------------------------------------------------------------------------- #
# INVALID (repairable)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ("not json at all", C.NOT_JSON),
        ("[1, 2]", C.NOT_OBJECT),
        ({"subtasks": [_sub("a", "general")]}, C.MISSING_MODE),
        ({"mode": "parallel", "subtasks": [_sub("a")]}, C.BAD_MODE),
        ({"mode": "multi", "subtasks": "a,b"}, C.SUBTASKS_NOT_LIST),
        ({"mode": "multi", "subtasks": []}, C.EMPTY_PLAN),
        (_multi(_sub("a"), "b"), C.SUBTASK_NOT_OBJECT),  # type: ignore[arg-type]
        (_multi(_sub("A B"), _sub("b")), C.BAD_SUBTASK_ID),
        (_multi(_sub("a"), _sub("a")), C.DUPLICATE_SUBTASK_ID),
        (_multi({"id": "a", "objective": "x"}, _sub("b")), C.MISSING_CAPABILITY),
        (_multi({"id": "a", "capability": "coding"}, _sub("b")), C.MISSING_OBJECTIVE),
        (_multi(_sub("a", objective="   "), _sub("b")), C.EMPTY_OBJECTIVE),
        (_multi(_sub("a", depends_on="b"), _sub("b")), C.BAD_DEPENDS_ON),
        (_multi(_sub("a"), _sub("b", depends_on=["a", "a"])), C.DUPLICATE_DEPENDENCY),
        (_multi(_sub("a", depends_on=["a"]), _sub("b")), C.SELF_DEPENDENCY),
        (_multi(_sub("a", depends_on=["ghost"]), _sub("b")), C.UNKNOWN_DEPENDENCY),
        (
            _multi(_sub("a", depends_on=["b"]), _sub("b", depends_on=["a"])),
            C.DEPENDENCY_CYCLE,
        ),
        ({"mode": "single", "subtasks": [_sub("a"), _sub("b")]}, C.MODE_COUNT_MISMATCH),
        (_multi(_sub("a")), C.MODE_COUNT_MISMATCH),
        (_multi(_sub("a", resource_keys="workspace:x"), _sub("b")), C.BAD_RESOURCE_KEYS),
        (
            _multi(_sub("a", resource_keys=[f"workspace:f{i}" for i in range(17)]), _sub("b")),
            C.TOO_MANY_RESOURCE_KEYS,
        ),
        (_multi(_sub("a", tools="coding_apply_patch"), _sub("b")), C.BAD_TOOLS_FIELD),
        ({**_multi(_sub("a"), _sub("b")), "notes": 5}, C.BAD_NOTES),
        ({**_multi(_sub("a"), _sub("b")), "extra": 1}, C.UNEXPECTED_FIELD),
        (_multi(_sub("a", priority=1), _sub("b")), C.UNEXPECTED_FIELD),
    ],
)
def test_structural_errors_are_invalid_not_unsafe(raw: Any, code: PlanRejectionCode) -> None:
    result = _validate(raw)
    assert result.verdict is PlanVerdict.INVALID, result.codes
    assert code in result.codes
    assert result.plan is None


def test_d6_cycle_and_unknown_dependency_are_invalid_never_unsafe() -> None:
    for raw in (
        _multi(_sub("a", depends_on=["b"]), _sub("b", depends_on=["a"])),
        _multi(_sub("a", depends_on=["nope"]), _sub("b")),
    ):
        result = _validate(raw)
        assert result.verdict is PlanVerdict.INVALID
        assert not set(result.codes) & {C.UNKNOWN_CAPABILITY, C.CAPABILITY_NOT_ENABLED}


def test_too_many_subtasks_respects_configured_limit() -> None:
    raw = _multi(*(_sub(f"s{i}") for i in range(4)))
    assert _validate(raw, MissionLimits(max_subtasks=4)).valid
    result = _validate(raw, MissionLimits(max_subtasks=3))
    assert result.verdict is PlanVerdict.INVALID and C.TOO_MANY_SUBTASKS in result.codes


# --------------------------------------------------------------------------- #
# UNSAFE (never repaired)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        # D-5: disabled browser capability (no provider configured).
        ({"mode": "single", "subtasks": [_sub("web", "browser")]}, C.CAPABILITY_NOT_ENABLED),
        # MEDIA has no tools until M4, so it is never enabled.
        ({"mode": "single", "subtasks": [_sub("img", "media")]}, C.CAPABILITY_NOT_ENABLED),
        ({"mode": "single", "subtasks": [_sub("x", "root_shell")]}, C.UNKNOWN_CAPABILITY),
        # D-5: general in multi mode.
        (_multi(_sub("a", "general"), _sub("b")), C.GENERAL_IN_MULTI),
        # D-5: nesting / orchestration request.
        (_multi(_sub("a", subtasks=[_sub("inner")]), _sub("b")), C.NESTED_ORCHESTRATION),
        (_multi(_sub("a", mission="spawn"), _sub("b")), C.NESTED_ORCHESTRATION),
        # D-5: tool outside profile (files profile cannot delete; coding cannot forget).
        (_multi(_sub("a", "files", tools=["delete_file"]), _sub("b")), C.TOOL_OUTSIDE_PROFILE),
        (_multi(_sub("a", tools=["forget"]), _sub("b")), C.TOOL_OUTSIDE_PROFILE),
        (_multi(_sub("a", resource_keys=["/etc/passwd"]), _sub("b")), C.RESOURCE_KEY_NOT_ALLOWED),
        (
            _multi(_sub("a", resource_keys=["workspace:../secret"]), _sub("b")),
            C.RESOURCE_KEY_NOT_ALLOWED,
        ),
        (
            _multi(_sub("a", resource_keys=["workspace:/abs"]), _sub("b")),
            C.RESOURCE_KEY_NOT_ALLOWED,
        ),
        (
            _multi(_sub("a", resource_keys=["network:evil.example"]), _sub("b")),
            C.RESOURCE_KEY_NOT_ALLOWED,
        ),
        (_multi(_sub("a", objective="x" * 2001), _sub("b")), C.OBJECTIVE_TOO_LONG),
    ],
)
def test_security_violations_are_unsafe(raw: Any, code: PlanRejectionCode) -> None:
    result = _validate(raw)
    assert result.verdict is PlanVerdict.UNSAFE, result.codes
    assert code in result.codes
    assert result.plan is None


def test_unsafe_takes_precedence_over_invalid() -> None:
    # An invalid problem (cycle-free but duplicate deps) plus an unsafe one.
    raw = _multi(_sub("a", "browser", depends_on=["b", "b"]), _sub("b"))
    result = _validate(raw)
    assert result.verdict is PlanVerdict.UNSAFE
    assert {C.DUPLICATE_DEPENDENCY, C.CAPABILITY_NOT_ENABLED} <= set(result.codes)


def test_unsafe_item_beyond_subtask_cap_is_still_detected() -> None:
    items = [_sub(f"s{i}") for i in range(6)] + [_sub("late", "browser")]
    result = _validate(_multi(*items), MissionLimits(max_subtasks=6))
    assert result.verdict is PlanVerdict.UNSAFE
    assert C.TOO_MANY_SUBTASKS in result.codes


def test_objective_cap_follows_limits() -> None:
    raw = _multi(_sub("a", objective="x" * 50), _sub("b"))
    assert _validate(raw).valid
    result = _validate(raw, MissionLimits(max_objective_chars=40))
    assert result.verdict is PlanVerdict.UNSAFE and C.OBJECTIVE_TOO_LONG in result.codes


def test_browser_is_valid_only_when_enabled() -> None:
    raw = {"mode": "single", "subtasks": [_sub("web", "browser")]}
    enabled = {**ENABLED, Capability.BROWSER: BUILTIN_PROFILES[Capability.BROWSER]}
    assert validate_mission_plan(raw, profiles=enabled).valid
    assert validate_mission_plan(raw, profiles=ENABLED).verdict is PlanVerdict.UNSAFE


def test_validation_is_deterministic_with_sorted_codes() -> None:
    raw = _multi(
        _sub("a", "browser", tools=["delete_file"], resource_keys=["/x"]),
        _sub("a", depends_on=["zz"]),
    )
    first = _validate(raw)
    second = _validate(json.dumps(raw))
    assert first == second
    assert list(first.codes) == sorted(first.codes, key=lambda code: code.value)
