"""Specialist profiles over the existing tool registry (M1: no wiring).

A specialist is **not** a new engine. In M2 it becomes the existing ``Agent``
constructed over a *subset* of the configured ``ToolRegistry`` and the shared
``PermissionManager``. This module only computes that subset and enforces the
profile/permission invariants:

- ``effective_tools``: allowlist ∩ registered ∩ ``level <= ceiling``. Fails
  closed (``ProfileConfigurationError``) if a registered allowlisted tool is
  above the profile ceiling, so a misconfigured profile can never silently
  drop or gain a tool.
- The ceiling bounds what may be *requested*; it never grants. Tool specs are
  passed through unchanged, so the shared ``PermissionPolicy`` still requires
  human approval for MEDIUM and HIGH (``coding_apply_patch`` stays HIGH).
- ``assert_mission_policy``: subtask agents refuse any policy that would
  auto-allow MEDIUM or HIGH (layer 2 of §5.2).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from ..browser.tools import BROWSER_TOOL_NAMES
from ..coding.tools import (
    ANALYZE,
    APPLY_PATCH,
    DEFINITIONS,
    SEARCH_FILES,
    SEARCH_SYMBOLS,
    SEARCH_TEXT,
)
from ..permissions import PermissionDecision, PermissionLevel, PermissionManager, PermissionPolicy
from ..tools import ToolRegistry, ToolSpec
from .contracts import (
    Capability,
    OrchestrationConfigError,
    ProfileConfigurationError,
    SpecialistProfile,
)

_WORKSPACE_READ = frozenset({"list_directory", "read_text_file", "file_info", "search_files"})
_WORKSPACE_WRITE = frozenset({"write_text_file", "create_directory", "copy_file", "move_file"})
_CODING_READ = frozenset({ANALYZE, SEARCH_TEXT, SEARCH_SYMBOLS, SEARCH_FILES, DEFINITIONS})
_RESEARCH_BROWSER = frozenset(
    {
        "browser_open_session",
        "browser_create_page",
        "browser_navigate",
        "browser_observe",
        "browser_get_page",
        "browser_get_url",
        "browser_get_title",
        "browser_find_elements",
        "browser_wait_for_state",
        "browser_list_sessions",
        "browser_close_page",
        "browser_close_session",
    }
)

#: Built-in profiles, composed only from existing tools (§4.2). MEDIA has no
#: tools until M4 (D5), so it is intentionally absent and therefore never
#: enabled: a plan requesting it is rejected as ``capability_not_enabled``.
BUILTIN_PROFILES: Mapping[Capability, SpecialistProfile] = {
    profile.capability: profile
    for profile in (
        SpecialistProfile(
            capability=Capability.GENERAL,
            description=(
                "Generalist over the full configured tool set; only for simple "
                "single-subtask requests. Same approvals as a plain task."
            ),
            permission_ceiling=PermissionLevel.HIGH,
            model_route_key=None,
        ),
        SpecialistProfile(
            capability=Capability.FILES,
            description="Workspace file and directory operations (no deletion).",
            tool_allowlist=_WORKSPACE_READ | _WORKSPACE_WRITE,
            permission_ceiling=PermissionLevel.MEDIUM,
            model_route_key="NOVA_MODEL_FILES",
        ),
        SpecialistProfile(
            capability=Capability.RESEARCH,
            description=(
                "Read and search workspace documents and memories; browse only "
                "when a browser provider is configured. No memory writes."
            ),
            tool_allowlist=frozenset(
                {
                    "extract_document",
                    "inspect_document",
                    "index_document",
                    "search_documents",
                    "recall",
                    "list_memories",
                    "search_files",
                    "read_text_file",
                    "list_directory",
                }
            )
            | _RESEARCH_BROWSER,
            permission_ceiling=PermissionLevel.MEDIUM,
            model_route_key="NOVA_MODEL_RESEARCH",
        ),
        SpecialistProfile(
            capability=Capability.CODING,
            description=(
                "Analyze and search code, then edit files with hash-checked "
                "patches. Inspect first (sha256/size), edit in a dependent "
                "subtask. Every edit requires explicit user approval."
            ),
            tool_allowlist=_CODING_READ
            | {APPLY_PATCH}
            | _WORKSPACE_READ
            | {"create_directory", "write_text_file"},
            permission_ceiling=PermissionLevel.HIGH,
            model_route_key="NOVA_MODEL_CODING",
        ),
        SpecialistProfile(
            capability=Capability.SECURITY,
            description="Read-only security audit of workspace code, documents and memories.",
            tool_allowlist=_WORKSPACE_READ | _CODING_READ | {"inspect_document", "list_memories"},
            permission_ceiling=PermissionLevel.LOW,
            model_route_key="NOVA_MODEL_SECURITY",
        ),
        SpecialistProfile(
            capability=Capability.BROWSER,
            description="Bounded browser automation with fixed named operations.",
            tool_allowlist=frozenset(BROWSER_TOOL_NAMES),
            # Every browser tool is LOW or MEDIUM today; MEDIUM is the least
            # privilege that keeps them all. A future HIGH browser tool would
            # fail closed in ``effective_tools`` until reviewed.
            permission_ceiling=PermissionLevel.MEDIUM,
            model_route_key="NOVA_MODEL_BROWSER",
        ),
    )
}


def effective_tools(profile: SpecialistProfile, registry: ToolRegistry) -> tuple[ToolSpec, ...]:
    """Tool specs a specialist may plan with, sorted by name.

    Raises :class:`ProfileConfigurationError` if any registered tool in the
    allowlist exceeds the profile ceiling (fail closed). For GENERAL, tools
    above the ceiling are simply excluded (its ceiling is HIGH, so none are).
    Specs are returned unchanged: the ceiling never lowers a tool's level.
    """
    specs = registry.list_tools()
    if profile.capability is Capability.GENERAL:
        selected = [spec for spec in specs if spec.permission_level <= profile.permission_ceiling]
    else:
        allowed = [spec for spec in specs if spec.name in profile.tool_allowlist]
        above = sorted(
            spec.name for spec in allowed if spec.permission_level > profile.permission_ceiling
        )
        if above:
            raise ProfileConfigurationError(
                f"profile {profile.capability.value!r} allowlists tools above its "
                f"{profile.permission_ceiling.name} ceiling: {above}"
            )
        selected = allowed
    return tuple(sorted(selected, key=lambda spec: spec.name))


def build_subset_registry(profile: SpecialistProfile, registry: ToolRegistry) -> ToolRegistry:
    """A new registry containing only the profile's effective tools.

    The same tool objects are registered (no wrapping, no re-implementation),
    so execution in M2 still goes through the unchanged ``ToolRuntime`` and
    permission path.
    """
    subset = ToolRegistry()
    for spec in effective_tools(profile, registry):
        subset.register(registry.require(spec.name))
    return subset


def assert_mission_policy(policy: PermissionPolicy) -> None:
    """Refuse any policy that auto-allows MEDIUM or HIGH for subtask agents."""
    auto = [
        level.name
        for level in (PermissionLevel.MEDIUM, PermissionLevel.HIGH)
        if policy.decision_for(level) is PermissionDecision.ALLOWED
    ]
    if auto:
        raise OrchestrationConfigError(
            f"mission subtasks require human approval for MEDIUM/HIGH; policy auto-allows {auto}"
        )


def assert_mission_permissions(manager: PermissionManager) -> None:
    """``assert_mission_policy`` for a configured ``PermissionManager``."""
    assert_mission_policy(manager.policy)


class SpecialistRegistry:
    """Registration point for specialist profiles (one per capability)."""

    def __init__(self, profiles: Iterable[SpecialistProfile] | None = None) -> None:
        self._profiles: dict[Capability, SpecialistProfile] = {}
        for profile in BUILTIN_PROFILES.values() if profiles is None else profiles:
            self.register(profile)

    def register(self, profile: SpecialistProfile) -> None:
        if profile.capability in self._profiles:
            raise OrchestrationConfigError(
                f"a profile for capability {profile.capability.value!r} is already registered"
            )
        self._profiles[profile.capability] = profile

    def get(self, capability: Capability) -> SpecialistProfile | None:
        return self._profiles.get(capability)

    def profiles(self) -> tuple[SpecialistProfile, ...]:
        order = list(Capability)
        return tuple(sorted(self._profiles.values(), key=lambda p: order.index(p.capability)))

    def enabled(self, registry: ToolRegistry) -> dict[Capability, SpecialistProfile]:
        """Profiles with at least one effective tool in ``registry``.

        Validates every profile against the registry first, so a
        misconfigured profile fails closed even if it would be disabled.
        """
        enabled: dict[Capability, SpecialistProfile] = {}
        for profile in self.profiles():
            if effective_tools(profile, registry):
                enabled[profile.capability] = profile
        return enabled
