"""Phase 2 orchestration contracts (M1).

Pure, side-effect-free building blocks for the single central orchestrator:
contracts, plan validation, specialist profiles over the existing tool
registry, mission decomposition, and bounded dependency context. Nothing here
is wired into the agent, task manager or API yet (that is M2 and later), and
nothing here executes tools.
"""

from __future__ import annotations

from .context import (
    DEPENDENCY_BLOCK_HEADER,
    DependencyResult,
    MissionAwarePlanner,
    MissionContext,
    bound_dependency_result,
    build_mission_context,
    format_dependency_block,
)
from .contracts import (
    FAILURE_ERROR_CODES,
    HARD_MAX_SUBTASKS,
    MAX_OBJECTIVE_CHARS,
    MAX_RESOURCE_KEYS,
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
from .mission_planner import MissionPlanner, ModelMissionPlanner
from .specialists import (
    BUILTIN_PROFILES,
    SpecialistRegistry,
    assert_mission_permissions,
    assert_mission_policy,
    build_subset_registry,
    effective_tools,
)
from .validation import (
    PlanValidation,
    PlanVerdict,
    parse_mission_json,
    strip_code_fence,
    validate_mission_plan,
)

__all__ = [
    "BUILTIN_PROFILES",
    "DEPENDENCY_BLOCK_HEADER",
    "FAILURE_ERROR_CODES",
    "HARD_MAX_SUBTASKS",
    "MAX_OBJECTIVE_CHARS",
    "MAX_RESOURCE_KEYS",
    "SUCCESS_CLASSES",
    "UNSAFE_CODES",
    "Capability",
    "DecompositionClass",
    "DecompositionOutcome",
    "DependencyBudgetExceededError",
    "DependencyResult",
    "MissionAwarePlanner",
    "MissionContext",
    "MissionLimits",
    "MissionPlan",
    "MissionPlanner",
    "ModelMissionPlanner",
    "OrchestrationConfigError",
    "OrchestrationError",
    "PlanRejectionCode",
    "PlanValidation",
    "PlanVerdict",
    "ProfileConfigurationError",
    "SpecialistProfile",
    "SpecialistRegistry",
    "SubTaskSpec",
    "assert_mission_permissions",
    "assert_mission_policy",
    "bound_dependency_result",
    "build_mission_context",
    "build_subset_registry",
    "effective_tools",
    "format_dependency_block",
    "mission_json_schema",
    "parse_mission_json",
    "strip_code_fence",
    "topological_order",
    "validate_mission_plan",
]
