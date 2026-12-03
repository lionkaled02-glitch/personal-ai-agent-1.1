"""Mission decomposition: objective → validated plan or classified failure.

Implements the unified decomposition-failure policy (PHASE2_ARCHITECTURE.md
§3.5) over the existing ``ModelProvider`` interface. M1 only: nothing here
creates tasks or runs tools.

- **SIMPLE / MULTI**: a valid plan (``DecompositionOutcome.plan`` is set).
- **TRANSIENT**: ``TransientProviderError`` after the gateway's own bounded
  retries → ``decomposition_unavailable``, ``retryable=True``.
- **CONFIG**: ``ProviderConfigurationError`` → ``provider_configuration``.
  The provider's own message (e.g. the Phase 1 ``ollama pull <model>`` hint)
  is preserved, bounded.
- **PROVIDER_FAILURE**: any other ``ProviderError`` (malformed response,
  rejected request, wrapped unexpected error) → ``provider_failure``,
  ``retryable=False``. It is not treated as a temporary outage and is not
  retried here; the gateway does not retry it either.
- **INVALID**: at most ``MissionLimits.plan_repair_attempts`` repairs. The
  repair prompt carries validator codes only and never echoes model output.
- **UNSAFE**: rejected immediately. Never repaired.

No failure class carries a plan, so no failure can reach execution, and there
is no generalist fallback anywhere in this module.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Protocol

from ..errors import ProviderConfigurationError, ProviderError, TransientProviderError
from ..providers.base import ChatMessage, ModelProvider, ModelRequest
from .contracts import (
    FAILURE_ERROR_CODES,
    Capability,
    DecompositionClass,
    DecompositionOutcome,
    MissionLimits,
    OrchestrationConfigError,
    PlanRejectionCode,
    SpecialistProfile,
    mission_json_schema,
)
from .validation import PlanVerdict, validate_mission_plan

_MESSAGE_LIMIT = 500

MISSION_PLAN_INSTRUCTIONS = """\
You are the mission planner of a local agent. Split the user's objective into \
subtasks for the specialists listed below, or keep it as one subtask.

Specialists (capability: description):
{capabilities}

Rules:
- Respond with a single JSON object only, matching this schema:
{schema}
- Use mode "single" with exactly one subtask when one specialist can do the \
whole objective. Use mode "multi" with 2 to {max_subtasks} subtasks otherwise.
- Capability "general" is allowed only in mode "single".
- Use only the capabilities listed above. Subtasks never plan further missions.
- "id": lowercase letters, digits, "_" or "-", at most 32 characters, unique.
- "depends_on": ids of earlier subtasks whose results this subtask needs. \
No cycles.
- "objective": at most {max_objective_chars} characters, self-contained.
- "resource_keys" (optional): items like "workspace:<relative path>" or \
"browser:<session>".
- Do not include tool calls or tool inputs; each specialist plans its own steps.
"""

REPAIR_INSTRUCTIONS = (
    "The previous plan was rejected by the validator with these codes: {codes}. "
    "Return a corrected plan for the same objective as a single JSON object that "
    "follows every rule."
)


class MissionPlanner(Protocol):
    """Anything that can classify and decompose a mission objective."""

    def plan(
        self, objective: str, enabled_profiles: Mapping[Capability, SpecialistProfile]
    ) -> DecompositionOutcome: ...


def _bounded_message(text: str) -> str:
    return text if len(text) <= _MESSAGE_LIMIT else text[: _MESSAGE_LIMIT - 3] + "..."


def _failure(
    classification: DecompositionClass,
    *,
    model_calls: int,
    codes: Sequence[PlanRejectionCode] = (),
    retryable: bool = False,
    message: str | None = None,
) -> DecompositionOutcome:
    return DecompositionOutcome(
        classification=classification,
        plan=None,
        codes=tuple(codes),
        error_code=FAILURE_ERROR_CODES[classification],
        retryable=retryable,
        model_calls=model_calls,
        message=_bounded_message(message) if message is not None else None,
    )


class ModelMissionPlanner:
    """Decomposes objectives with the configured model provider.

    The provider is the existing gateway-wrapped ``ModelProvider``; its own
    bounded retries run inside ``complete``. This class adds no retry loop for
    transient failures.
    """

    def __init__(
        self,
        provider: ModelProvider,
        *,
        limits: MissionLimits | None = None,
        system_prompt: str | None = None,
    ) -> None:
        self._provider = provider
        self._limits = limits or MissionLimits()
        self._system_prompt = system_prompt or MISSION_PLAN_INSTRUCTIONS

    @property
    def limits(self) -> MissionLimits:
        return self._limits

    def plan(
        self, objective: str, enabled_profiles: Mapping[Capability, SpecialistProfile]
    ) -> DecompositionOutcome:
        if not enabled_profiles:
            raise OrchestrationConfigError("no specialist profiles are enabled")
        if not objective.strip():
            raise OrchestrationConfigError("mission objective must not be blank")
        order = list(Capability)
        capabilities = tuple(sorted(enabled_profiles, key=order.index))
        schema = mission_json_schema(capabilities)
        system = self._system_prompt.format(
            capabilities="\n".join(
                f"- {cap.value}: {enabled_profiles[cap].description}" for cap in capabilities
            ),
            schema=json.dumps(schema, indent=2),
            max_subtasks=self._limits.max_subtasks,
            max_objective_chars=self._limits.max_objective_chars,
        )

        model_calls = 0
        repairs_left = self._limits.plan_repair_attempts
        repair_codes: tuple[PlanRejectionCode, ...] = ()
        while True:
            messages = [
                ChatMessage(role="system", content=system),
                ChatMessage(role="user", content=objective),
            ]
            if repair_codes:
                # Codes only: the rejected model output is never echoed back.
                messages.append(
                    ChatMessage(
                        role="user",
                        content=REPAIR_INSTRUCTIONS.format(
                            codes=", ".join(code.value for code in repair_codes)
                        ),
                    )
                )
            request = ModelRequest(
                messages=messages,
                response_format={"type": "json_object", "schema": schema},
            )
            model_calls += 1
            try:
                response = self._provider.complete(request)
            except TransientProviderError as exc:
                return _failure(
                    DecompositionClass.TRANSIENT,
                    model_calls=model_calls,
                    retryable=True,
                    message=f"model provider unavailable: {type(exc).__name__}",
                )
            except ProviderConfigurationError as exc:
                return _failure(
                    DecompositionClass.CONFIG, model_calls=model_calls, message=str(exc)
                )
            except ProviderError as exc:
                # Unknown nature: fail closed, never retryable, never transient.
                return _failure(
                    DecompositionClass.PROVIDER_FAILURE,
                    model_calls=model_calls,
                    message=f"model provider failed: {exc}",
                )

            verdict = validate_mission_plan(
                response.content, profiles=enabled_profiles, limits=self._limits
            )
            if verdict.verdict is PlanVerdict.VALID:
                assert verdict.plan is not None
                return DecompositionOutcome(
                    classification=(
                        DecompositionClass.SIMPLE
                        if verdict.plan.mode == "single"
                        else DecompositionClass.MULTI
                    ),
                    plan=verdict.plan,
                    model_calls=model_calls,
                )
            if verdict.verdict is PlanVerdict.UNSAFE:
                return _failure(
                    DecompositionClass.UNSAFE,
                    model_calls=model_calls,
                    codes=verdict.codes,
                    message="mission plan rejected by the safety validator",
                )
            if repairs_left <= 0:
                return _failure(
                    DecompositionClass.INVALID,
                    model_calls=model_calls,
                    codes=verdict.codes,
                    message="mission plan is still invalid after the repair budget",
                )
            repairs_left -= 1
            repair_codes = verdict.codes
