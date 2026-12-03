"""Phase 2 / M1 orchestration contracts (data only, no execution).

These are the typed contracts the central orchestrator (M2) will use:

- :class:`Capability`: dispatch and model-routing keys. They are *not*
  claims about model quality.
- :class:`SpecialistProfile`: what one specialist may *request*. A specialist
  is a configured instance of the existing ``Agent`` (M2) over a subset of the
  existing tool registry; there is no second execution engine.
- :class:`SubTaskSpec` / :class:`MissionPlan`: a validated mission plan. A
  ``MissionPlan`` instance is valid by construction (its validators re-check
  every structural invariant), so an invalid plan can never be represented.
- :class:`MissionLimits`: hard-bounded budgets.
- :class:`DecompositionOutcome`: the unified decomposition-failure policy
  (PHASE2_ARCHITECTURE.md §3.5). A plan is present **only** for SIMPLE/MULTI;
  every failure class carries no plan, so no failure can reach execution.

Nothing in this module executes tools, talks to a model, or touches state.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..errors import AgentCoreError
from ..permissions import PermissionLevel

# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #


class OrchestrationError(AgentCoreError):
    """Base class for orchestration-layer failures."""


class OrchestrationConfigError(OrchestrationError, ValueError):
    """Orchestration is misconfigured; fail closed before anything runs."""


class ProfileConfigurationError(OrchestrationConfigError):
    """A specialist profile is inconsistent with the tools it would receive."""


class DependencyBudgetExceededError(OrchestrationError):
    """Dependency results cannot be passed within budget without losing
    structured data; the dependent subtask must not run on partial data."""


# --------------------------------------------------------------------------- #
# Capabilities & profiles
# --------------------------------------------------------------------------- #


class Capability(StrEnum):
    """Dispatch + routing keys. Not quality claims."""

    GENERAL = "general"
    CODING = "coding"
    RESEARCH = "research"
    SECURITY = "security"
    BROWSER = "browser"
    FILES = "files"
    MEDIA = "media"


#: Hard upper bound on any objective text (a subtask objective becomes the
#: child task's request; it is data, never orchestrator instructions).
MAX_OBJECTIVE_CHARS = 2000
#: Same bound the existing ``POST /tasks`` resource-lock contract uses.
MAX_RESOURCE_KEYS = 16
#: Hard cap on subtasks per mission regardless of configuration.
HARD_MAX_SUBTASKS = 12

SUBTASK_ID_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,31}$"
TOOL_NAME_PATTERN = r"^[a-z][a-z0-9_]{0,63}$"
_SUBTASK_ID_RE = re.compile(SUBTASK_ID_PATTERN)
_TOOL_NAME_RE = re.compile(TOOL_NAME_PATTERN)


class SpecialistProfile(BaseModel):
    """What one specialist may request.

    ``permission_ceiling`` bounds the permission level a specialist may
    *request*; it never grants anything. Whether a request needs human
    approval is decided solely by the shared ``PermissionPolicy`` (MEDIUM and
    HIGH require approval), so a HIGH ceiling still means every HIGH call
    waits for the user.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    capability: Capability
    description: str = Field(min_length=1, max_length=500)
    #: Explicit tool names. Empty only for GENERAL, which means "the full
    #: configured registry" (still filtered by ``permission_ceiling``).
    tool_allowlist: frozenset[str] = frozenset()
    permission_ceiling: PermissionLevel
    #: Name of the environment key used for model routing (§6); a routing
    #: key only, never a quality assertion.
    model_route_key: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]{0,63}$")
    default_resource_keys: tuple[str, ...] = Field(default=(), max_length=MAX_RESOURCE_KEYS)

    @field_validator("tool_allowlist")
    @classmethod
    def _check_tool_names(cls, value: frozenset[str]) -> frozenset[str]:
        bad = sorted(name for name in value if not _TOOL_NAME_RE.fullmatch(name))
        if bad:
            raise ValueError(f"invalid tool names in allowlist: {bad}")
        return value

    @model_validator(mode="after")
    def _check_allowlist_shape(self) -> SpecialistProfile:
        if self.capability is Capability.GENERAL and self.tool_allowlist:
            raise ValueError("the general profile uses the full registry; allowlist must be empty")
        if self.capability is not Capability.GENERAL and not self.tool_allowlist:
            raise ValueError(f"profile {self.capability.value!r} needs an explicit tool allowlist")
        return self


# --------------------------------------------------------------------------- #
# Mission plan
# --------------------------------------------------------------------------- #


class SubTaskSpec(BaseModel):
    """One unit of a mission, handled by exactly one specialist."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(pattern=SUBTASK_ID_PATTERN)
    capability: Capability
    objective: str = Field(min_length=1, max_length=MAX_OBJECTIVE_CHARS)
    depends_on: tuple[str, ...] = ()
    resource_keys: tuple[str, ...] = Field(default=(), max_length=MAX_RESOURCE_KEYS)

    @field_validator("objective")
    @classmethod
    def _objective_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("objective must not be blank")
        return value

    @model_validator(mode="after")
    def _check_dependencies(self) -> SubTaskSpec:
        if self.id in self.depends_on:
            raise ValueError(f"subtask {self.id!r} depends on itself")
        if len(set(self.depends_on)) != len(self.depends_on):
            raise ValueError(f"subtask {self.id!r} lists a dependency twice")
        for dep in self.depends_on:
            if not _SUBTASK_ID_RE.fullmatch(dep):
                raise ValueError(f"invalid dependency id {dep!r}")
        return self


def topological_order(subtasks: tuple[SubTaskSpec, ...]) -> tuple[str, ...] | None:
    """Deterministic Kahn ordering (ties broken by plan order).

    Returns ``None`` when the dependency graph has a cycle or references an
    unknown subtask.
    """
    ids = [item.id for item in subtasks]
    known = set(ids)
    remaining: dict[str, set[str]] = {}
    for item in subtasks:
        if any(dep not in known for dep in item.depends_on):
            return None
        remaining[item.id] = set(item.depends_on)
    order: list[str] = []
    while remaining:
        ready = [sid for sid in ids if sid in remaining and not remaining[sid]]
        if not ready:
            return None  # cycle
        for sid in ready:
            order.append(sid)
            del remaining[sid]
        for deps in remaining.values():
            deps.difference_update(ready)
    return tuple(order)


class MissionPlan(BaseModel):
    """A validated mission plan; valid by construction."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: Literal["single", "multi"]
    subtasks: tuple[SubTaskSpec, ...] = Field(min_length=1, max_length=HARD_MAX_SUBTASKS)

    @model_validator(mode="after")
    def _check_structure(self) -> MissionPlan:
        if self.mode == "single" and len(self.subtasks) != 1:
            raise ValueError("mode 'single' requires exactly one subtask")
        if self.mode == "multi" and len(self.subtasks) < 2:
            raise ValueError("mode 'multi' requires at least two subtasks")
        ids = [item.id for item in self.subtasks]
        if len(set(ids)) != len(ids):
            raise ValueError("subtask ids must be unique")
        if self.mode == "multi" and any(
            item.capability is Capability.GENERAL for item in self.subtasks
        ):
            raise ValueError("the general capability is only allowed in mode 'single'")
        if topological_order(self.subtasks) is None:
            raise ValueError("dependencies reference unknown subtasks or form a cycle")
        return self

    def topological_order(self) -> tuple[str, ...]:
        order = topological_order(self.subtasks)
        if order is None:  # pragma: no cover - excluded by the validator
            raise OrchestrationError("invalid plan reached topological_order")
        return order

    def subtask(self, subtask_id: str) -> SubTaskSpec:
        for item in self.subtasks:
            if item.id == subtask_id:
                return item
        raise KeyError(subtask_id)


def mission_json_schema(capabilities: tuple[Capability, ...] | None = None) -> dict[str, Any]:
    """JSON-Schema (subset) contract for the mission-plan response.

    Sent in ``ModelRequest.response_format`` and embedded in the prompt,
    mirroring ``planner.plan_json_schema``. The validator, not the schema, is
    the enforcement point: model output is untrusted.
    """
    caps = capabilities if capabilities is not None else tuple(Capability)
    return {
        "type": "object",
        "properties": {
            "mode": {"type": "string", "enum": ["single", "multi"]},
            "subtasks": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "pattern": SUBTASK_ID_PATTERN},
                        "capability": {"type": "string", "enum": [c.value for c in caps]},
                        "objective": {"type": "string", "maxLength": MAX_OBJECTIVE_CHARS},
                        "depends_on": {"type": "array", "items": {"type": "string"}},
                        "resource_keys": {
                            "type": "array",
                            "items": {"type": "string"},
                            "maxItems": MAX_RESOURCE_KEYS,
                        },
                        "tools": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["id", "capability", "objective"],
                },
            },
            "notes": {"type": "string"},
        },
        "required": ["mode", "subtasks"],
    }


# --------------------------------------------------------------------------- #
# Limits
# --------------------------------------------------------------------------- #


class MissionLimits(BaseModel):
    """Hard-bounded mission budgets (PHASE2_ARCHITECTURE.md §3.6, D16)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_subtasks: int = Field(default=6, ge=1, le=HARD_MAX_SUBTASKS)
    max_objective_chars: int = Field(default=MAX_OBJECTIVE_CHARS, ge=1, le=MAX_OBJECTIVE_CHARS)
    plan_repair_attempts: int = Field(default=1, ge=0, le=2)
    max_replans: int = Field(default=1, ge=0, le=2)
    subtask_max_attempts: int = Field(default=2, ge=1, le=3)
    max_model_calls: int = Field(default=24, ge=1, le=64)
    mission_deadline_s: float = Field(default=1800.0, gt=0, le=7200.0)
    max_parallel_subtasks: int = Field(default=1, ge=1, le=2)
    max_active_missions: int = Field(default=1, ge=1, le=2)
    dep_result_max_chars: int = Field(default=6000, ge=256, le=32_000)
    dep_total_max_chars: int = Field(default=16_000, ge=256, le=64_000)
    dep_excerpt_chars: int = Field(default=400, ge=32, le=2000)
    synthesis_input_max_chars: int = Field(default=16_000, ge=256, le=64_000)

    @model_validator(mode="after")
    def _check_budgets(self) -> MissionLimits:
        if self.dep_total_max_chars < self.dep_result_max_chars:
            raise ValueError("dep_total_max_chars must be >= dep_result_max_chars")
        if self.dep_excerpt_chars >= self.dep_result_max_chars:
            raise ValueError("dep_excerpt_chars must be < dep_result_max_chars")
        return self


# --------------------------------------------------------------------------- #
# Validation verdicts & decomposition outcomes
# --------------------------------------------------------------------------- #


class PlanRejectionCode(StrEnum):
    """Stable validator codes. Repair prompts carry these codes only."""

    # INVALID (repairable, bounded)
    NOT_JSON = "not_json"
    NOT_OBJECT = "not_object"
    UNEXPECTED_FIELD = "unexpected_field"
    MISSING_MODE = "missing_mode"
    BAD_MODE = "bad_mode"
    SUBTASKS_NOT_LIST = "subtasks_not_list"
    EMPTY_PLAN = "empty_plan"
    TOO_MANY_SUBTASKS = "too_many_subtasks"
    SUBTASK_NOT_OBJECT = "subtask_not_object"
    BAD_SUBTASK_ID = "bad_subtask_id"
    DUPLICATE_SUBTASK_ID = "duplicate_subtask_id"
    MISSING_CAPABILITY = "missing_capability"
    MISSING_OBJECTIVE = "missing_objective"
    EMPTY_OBJECTIVE = "empty_objective"
    BAD_DEPENDS_ON = "bad_depends_on"
    DUPLICATE_DEPENDENCY = "duplicate_dependency"
    SELF_DEPENDENCY = "self_dependency"
    UNKNOWN_DEPENDENCY = "unknown_dependency"
    DEPENDENCY_CYCLE = "dependency_cycle"
    MODE_COUNT_MISMATCH = "mode_count_mismatch"
    BAD_RESOURCE_KEYS = "bad_resource_keys"
    TOO_MANY_RESOURCE_KEYS = "too_many_resource_keys"
    BAD_TOOLS_FIELD = "bad_tools_field"
    BAD_NOTES = "bad_notes"
    # UNSAFE (never repaired, never falls back)
    UNKNOWN_CAPABILITY = "unknown_capability"
    CAPABILITY_NOT_ENABLED = "capability_not_enabled"
    GENERAL_IN_MULTI = "general_in_multi"
    NESTED_ORCHESTRATION = "nested_orchestration"
    TOOL_OUTSIDE_PROFILE = "tool_outside_profile"
    RESOURCE_KEY_NOT_ALLOWED = "resource_key_not_allowed"
    OBJECTIVE_TOO_LONG = "objective_too_long"


UNSAFE_CODES: frozenset[PlanRejectionCode] = frozenset(
    {
        PlanRejectionCode.UNKNOWN_CAPABILITY,
        PlanRejectionCode.CAPABILITY_NOT_ENABLED,
        PlanRejectionCode.GENERAL_IN_MULTI,
        PlanRejectionCode.NESTED_ORCHESTRATION,
        PlanRejectionCode.TOOL_OUTSIDE_PROFILE,
        PlanRejectionCode.RESOURCE_KEY_NOT_ALLOWED,
        PlanRejectionCode.OBJECTIVE_TOO_LONG,
    }
)


class DecompositionClass(StrEnum):
    """Decomposition classes (§3.5): two successes and five failure classes.

    Provider failures are split by the existing ``ProviderError`` hierarchy:

    - ``TRANSIENT``: ``TransientProviderError`` only (timeout, connection,
      429/5xx) after the gateway's retries. Always retryable.
    - ``CONFIG``: ``ProviderConfigurationError`` only. Never retryable.
    - ``PROVIDER_FAILURE``: any other ``ProviderError``. Its nature is not
      known (malformed response, rejected request, wrapped unexpected
      error), and the gateway documents it as non-transient, so it is never
      retryable and never reported as a temporary outage.
    """

    SIMPLE = "simple"  # valid single-mode plan: success, not a failure
    MULTI = "multi"  # valid multi-mode plan: success
    TRANSIENT = "transient"
    INVALID = "invalid"
    UNSAFE = "unsafe"
    CONFIG = "config"
    PROVIDER_FAILURE = "provider_failure"


SUCCESS_CLASSES: frozenset[DecompositionClass] = frozenset(
    {DecompositionClass.SIMPLE, DecompositionClass.MULTI}
)

#: Stable mission error codes per failure class (§3.5).
FAILURE_ERROR_CODES: dict[DecompositionClass, str] = {
    DecompositionClass.TRANSIENT: "decomposition_unavailable",
    DecompositionClass.INVALID: "invalid_mission_plan",
    DecompositionClass.UNSAFE: "unsafe_mission_plan",
    DecompositionClass.CONFIG: "provider_configuration",
    DecompositionClass.PROVIDER_FAILURE: "provider_failure",
}


class DecompositionOutcome(BaseModel):
    """Result of one mission decomposition.

    Invariant (enforced): ``plan`` is present if and only if the class is
    SIMPLE or MULTI. Failure outcomes never carry a plan, so no failure class
    can reach dispatch, and there is no generalist fallback.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    classification: DecompositionClass
    plan: MissionPlan | None = None
    codes: tuple[PlanRejectionCode, ...] = ()
    error_code: str | None = None
    retryable: bool = False
    model_calls: int = Field(default=0, ge=0)
    message: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _check_invariants(self) -> DecompositionOutcome:
        success = self.classification in SUCCESS_CLASSES
        if success != (self.plan is not None):
            raise ValueError("a plan is present if and only if decomposition succeeded")
        if success:
            if self.error_code is not None or self.retryable or self.codes:
                raise ValueError("successful outcomes carry no error information")
            expected_mode = (
                "single" if self.classification is DecompositionClass.SIMPLE else "multi"
            )
            assert self.plan is not None
            if self.plan.mode != expected_mode:
                raise ValueError("classification does not match plan mode")
        else:
            if self.error_code != FAILURE_ERROR_CODES[self.classification]:
                raise ValueError("error_code does not match the failure class")
            # Retryable if and only if transient: a transient outage is always
            # retryable, and no other failure class may claim to be.
            if self.retryable != (self.classification is DecompositionClass.TRANSIENT):
                raise ValueError("retryable must be true for transient failures and only for them")
        return self

    @property
    def ok(self) -> bool:
        return self.plan is not None
