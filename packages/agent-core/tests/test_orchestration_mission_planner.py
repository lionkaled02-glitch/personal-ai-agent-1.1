"""Phase 2 / M1: decomposition classes (§3.5), decomposer level of D-1..D-8.

M1 has no orchestrator, so "0 children / factory never called" is asserted at
the contract level: every failure outcome carries no plan. The end-to-end
versions of D-1..D-8 land with the orchestrator in M2.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import pytest
from agent_core.errors import ProviderConfigurationError, ProviderError, TransientProviderError
from agent_core.orchestration import (
    BUILTIN_PROFILES,
    Capability,
    DecompositionClass,
    MissionLimits,
    ModelMissionPlanner,
    OrchestrationConfigError,
    PlanRejectionCode,
    SpecialistProfile,
)
from agent_core.providers.base import ModelProvider, ModelRequest, ModelResponse
from agent_core.providers.gateway import ModelGateway
from agent_core.providers.mock import MockModelProvider

ENABLED: dict[Capability, SpecialistProfile] = {
    cap: BUILTIN_PROFILES[cap]
    for cap in (Capability.GENERAL, Capability.CODING, Capability.FILES, Capability.RESEARCH)
}

SIMPLE = json.dumps(
    {"mode": "single", "subtasks": [{"id": "answer", "capability": "general", "objective": "x"}]}
)
MULTI = json.dumps(
    {
        "mode": "multi",
        "subtasks": [
            {"id": "inspect", "capability": "coding", "objective": "inspect app.py"},
            {
                "id": "edit",
                "capability": "coding",
                "objective": "patch app.py",
                "depends_on": ["inspect"],
            },
        ],
    }
)
#: Distinctive malformed output; D-4 asserts it is never echoed back.
MALFORMED = '{"mode": "multi", "subtasks": [{"id": "SECRET-MARKER-7f3a" BROKEN'
CYCLE = json.dumps(
    {
        "mode": "multi",
        "subtasks": [
            {"id": "a", "capability": "coding", "objective": "a", "depends_on": ["b"]},
            {"id": "b", "capability": "coding", "objective": "b", "depends_on": ["a"]},
        ],
    }
)
UNSAFE_PLANS = {
    "disabled_browser": json.dumps(
        {"mode": "single", "subtasks": [{"id": "w", "capability": "browser", "objective": "x"}]}
    ),
    "general_in_multi": json.dumps(
        {
            "mode": "multi",
            "subtasks": [
                {"id": "a", "capability": "general", "objective": "x"},
                {"id": "b", "capability": "coding", "objective": "y"},
            ],
        }
    ),
    "nesting": json.dumps(
        {
            "mode": "multi",
            "subtasks": [
                {"id": "a", "capability": "coding", "objective": "x", "mode": "multi"},
                {"id": "b", "capability": "coding", "objective": "y"},
            ],
        }
    ),
    "out_of_profile_tool": json.dumps(
        {
            "mode": "multi",
            "subtasks": [
                {"id": "a", "capability": "files", "objective": "x", "tools": ["delete_file"]},
                {"id": "b", "capability": "coding", "objective": "y"},
            ],
        }
    ),
}


class RaisingProvider(ModelProvider):
    name = "raising"

    def __init__(self, exc: Exception) -> None:
        self._exc = exc
        self.calls = 0

    def complete(self, request: ModelRequest) -> ModelResponse:
        self.calls += 1
        raise self._exc


def _planner(responses: Sequence[str], **limits: Any) -> tuple[ModelMissionPlanner, Any]:
    provider = MockModelProvider(responses=list(responses))
    return ModelMissionPlanner(provider, limits=MissionLimits(**limits)), provider


# --------------------------------------------------------------------------- #
# Success classes
# --------------------------------------------------------------------------- #


def test_d1_simple_request_is_single_subtask() -> None:
    planner, provider = _planner([SIMPLE])
    outcome = planner.plan("what time is it?", ENABLED)
    assert outcome.classification is DecompositionClass.SIMPLE
    assert outcome.ok and outcome.plan is not None
    assert [s.id for s in outcome.plan.subtasks] == ["answer"]
    assert outcome.model_calls == 1 and len(provider.requests) == 1
    assert outcome.error_code is None and outcome.codes == ()


def test_multi_plan_success() -> None:
    planner, _ = _planner([MULTI])
    outcome = planner.plan("fix the bug in app.py", ENABLED)
    assert outcome.classification is DecompositionClass.MULTI
    assert outcome.plan is not None
    assert outcome.plan.topological_order() == ("inspect", "edit")


def test_request_uses_structured_output_with_enabled_capabilities_only() -> None:
    planner, provider = _planner([SIMPLE])
    planner.plan("objective text", ENABLED)
    request: ModelRequest = provider.requests[0]
    assert request.response_format is not None
    assert request.response_format["type"] == "json_object"
    schema = request.response_format["schema"]
    enum = schema["properties"]["subtasks"]["items"]["properties"]["capability"]["enum"]
    assert enum == ["general", "coding", "research", "files"]
    capability_lines = request.messages[0].content.split("Rules:")[0]
    assert "- browser:" not in capability_lines
    assert "- coding:" in capability_lines
    assert request.messages[-1].content == "objective text"


# --------------------------------------------------------------------------- #
# TRANSIENT / CONFIG / PROVIDER_FAILURE
# --------------------------------------------------------------------------- #


def test_d2_transient_failure_is_retryable_without_extra_calls() -> None:
    provider = RaisingProvider(TransientProviderError("timed out"))
    outcome = ModelMissionPlanner(provider).plan("do it", ENABLED)
    assert outcome.classification is DecompositionClass.TRANSIENT
    assert outcome.error_code == "decomposition_unavailable"
    assert outcome.retryable is True and outcome.plan is None
    # The gateway owns transient retries; the decomposer adds none.
    assert provider.calls == 1 and outcome.model_calls == 1


@pytest.mark.parametrize(
    "exc",
    [
        ProviderError("Ollama response missing 'message' (malformed response)"),
        ProviderError("Ollama rejected the request (status 400): bad option"),
        ProviderError("provider 'x' failed: RuntimeError: boom"),
    ],
    ids=["malformed", "rejected_4xx", "wrapped_unexpected"],
)
def test_generic_provider_error_is_provider_failure_not_transient(exc: ProviderError) -> None:
    provider = RaisingProvider(exc)
    planner = ModelMissionPlanner(provider, limits=MissionLimits(plan_repair_attempts=2))
    outcome = planner.plan("do it", ENABLED)
    assert outcome.classification is DecompositionClass.PROVIDER_FAILURE
    assert outcome.error_code == "provider_failure"
    assert outcome.error_code != "decomposition_unavailable"
    assert outcome.retryable is False
    assert outcome.plan is None and not outcome.ok
    # Not retried by the decomposer, even with a repair budget available.
    assert provider.calls == 1 and outcome.model_calls == 1
    assert outcome.message is not None and str(exc) in outcome.message


def test_generic_provider_error_is_not_retried_through_the_gateway() -> None:
    """Through the real gateway: generic errors fail fast, transient ones retry."""
    sleeps: list[float] = []
    generic = RaisingProvider(ProviderError("Ollama error: unsupported request"))
    gateway = ModelGateway(generic, max_retries=3, sleep=sleeps.append)
    outcome = ModelMissionPlanner(gateway).plan("do it", ENABLED)
    assert outcome.classification is DecompositionClass.PROVIDER_FAILURE
    assert outcome.retryable is False
    assert generic.calls == 1 and sleeps == []

    transient = RaisingProvider(TransientProviderError("connection refused"))
    gateway = ModelGateway(transient, max_retries=3, sleep=sleeps.append)
    outcome = ModelMissionPlanner(gateway).plan("do it", ENABLED)
    assert outcome.classification is DecompositionClass.TRANSIENT
    assert outcome.retryable is True
    assert transient.calls == 4 and len(sleeps) == 3


def test_unexpected_exception_wrapped_by_gateway_is_provider_failure() -> None:
    provider = RaisingProvider(RuntimeError("socket closed unexpectedly"))
    gateway = ModelGateway(provider, max_retries=2, sleep=lambda _s: None)
    outcome = ModelMissionPlanner(gateway).plan("do it", ENABLED)
    assert outcome.classification is DecompositionClass.PROVIDER_FAILURE
    assert outcome.retryable is False and provider.calls == 1


def test_provider_failure_message_is_bounded() -> None:
    provider = RaisingProvider(ProviderError("y" * 5000))
    outcome = ModelMissionPlanner(provider).plan("do it", ENABLED)
    assert outcome.message is not None and len(outcome.message) <= 500


def test_d7_config_error_preserves_pull_hint() -> None:
    hint = "Ollama model 'qwen2.5:7b' is not available. Run: ollama pull qwen2.5:7b"
    provider = RaisingProvider(ProviderConfigurationError(hint))
    outcome = ModelMissionPlanner(provider).plan("do it", ENABLED)
    assert outcome.classification is DecompositionClass.CONFIG
    assert outcome.error_code == "provider_configuration"
    assert outcome.message is not None and "ollama pull qwen2.5:7b" in outcome.message
    assert outcome.retryable is False and provider.calls == 1


def test_config_message_is_bounded() -> None:
    provider = RaisingProvider(ProviderConfigurationError("x" * 5000))
    outcome = ModelMissionPlanner(provider).plan("do it", ENABLED)
    assert outcome.message is not None and len(outcome.message) <= 500


def test_unexpected_exceptions_propagate_and_never_yield_a_plan() -> None:
    provider = RaisingProvider(RuntimeError("bug"))
    with pytest.raises(RuntimeError):
        ModelMissionPlanner(provider).plan("do it", ENABLED)


# --------------------------------------------------------------------------- #
# INVALID: bounded repair, codes only
# --------------------------------------------------------------------------- #


def test_d3_invalid_plan_one_repair_then_fail() -> None:
    planner, provider = _planner([MALFORMED, MALFORMED])
    outcome = planner.plan("do it", ENABLED)
    assert outcome.classification is DecompositionClass.INVALID
    assert outcome.error_code == "invalid_mission_plan"
    assert outcome.codes == (PlanRejectionCode.NOT_JSON,)
    assert len(provider.requests) == 2 and outcome.model_calls == 2
    assert outcome.plan is None and outcome.retryable is False


def test_d4_repair_succeeds_without_echoing_model_output() -> None:
    planner, provider = _planner([MALFORMED, MULTI])
    outcome = planner.plan("fix the bug", ENABLED)
    assert outcome.classification is DecompositionClass.MULTI
    assert outcome.model_calls == 2
    repair: ModelRequest = provider.requests[1]
    joined = "\n".join(message.content for message in repair.messages)
    assert "not_json" in joined
    assert "SECRET-MARKER-7f3a" not in joined
    assert MALFORMED not in joined
    assert [m.role for m in repair.messages] == ["system", "user", "user"]


def test_d6_cycle_is_repairable() -> None:
    planner, provider = _planner([CYCLE, SIMPLE])
    outcome = planner.plan("do it", ENABLED)
    assert outcome.classification is DecompositionClass.SIMPLE
    assert "dependency_cycle" in provider.requests[1].messages[-1].content


@pytest.mark.parametrize(("attempts", "calls"), [(0, 1), (1, 2), (2, 3)])
def test_repair_budget_is_bounded(attempts: int, calls: int) -> None:
    planner, provider = _planner([MALFORMED], plan_repair_attempts=attempts)
    outcome = planner.plan("do it", ENABLED)
    assert outcome.classification is DecompositionClass.INVALID
    assert len(provider.requests) == calls == outcome.model_calls


# --------------------------------------------------------------------------- #
# UNSAFE: never repaired
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", sorted(UNSAFE_PLANS))
def test_d5_unsafe_plan_rejected_without_repair(name: str) -> None:
    planner, provider = _planner([UNSAFE_PLANS[name], SIMPLE], plan_repair_attempts=2)
    outcome = planner.plan("do it", ENABLED)
    assert outcome.classification is DecompositionClass.UNSAFE
    assert outcome.error_code == "unsafe_mission_plan"
    assert len(provider.requests) == 1 and outcome.model_calls == 1
    assert outcome.codes and outcome.plan is None


def test_repair_that_turns_unsafe_stops_immediately() -> None:
    planner, provider = _planner([MALFORMED, UNSAFE_PLANS["disabled_browser"], SIMPLE])
    outcome = planner.plan(
        "do it",
        ENABLED,
    )
    assert outcome.classification is DecompositionClass.UNSAFE
    assert len(provider.requests) == 2


# --------------------------------------------------------------------------- #
# D-8: no failure class can reach execution; no generalist fallback
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "make",
    [
        lambda: ModelMissionPlanner(RaisingProvider(TransientProviderError("t"))),
        lambda: ModelMissionPlanner(RaisingProvider(ProviderConfigurationError("c"))),
        lambda: ModelMissionPlanner(RaisingProvider(ProviderError("p"))),
        lambda: ModelMissionPlanner(MockModelProvider(responses=[MALFORMED])),
        lambda: ModelMissionPlanner(
            MockModelProvider(responses=[UNSAFE_PLANS["general_in_multi"]])
        ),
    ],
    ids=["transient", "config", "provider_failure", "invalid", "unsafe"],
)
def test_d8_no_failure_class_yields_a_plan(make: Any) -> None:
    outcome = make().plan("do it", ENABLED)
    assert outcome.classification not in (DecompositionClass.SIMPLE, DecompositionClass.MULTI)
    assert outcome.plan is None and not outcome.ok


def test_misconfiguration_raises_instead_of_planning() -> None:
    planner, provider = _planner([SIMPLE])
    with pytest.raises(OrchestrationConfigError):
        planner.plan("do it", {})
    with pytest.raises(OrchestrationConfigError):
        planner.plan("   ", ENABLED)
    assert provider.requests == []
