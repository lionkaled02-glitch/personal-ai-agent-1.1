"""Phase 2 / M1: specialist profiles over the existing registry and permissions.

Key invariant (D15 / §5.2): a profile ceiling bounds what may be *requested*
and never grants anything. HIGH tools still require human approval through
the unchanged shared ``PermissionPolicy``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from agent_core import (
    BrowserRuntime,
    EventBus,
    MockBrowserProvider,
    PermissionManager,
    ToolRegistry,
    register_browser_tools,
    register_coding_tools,
    register_default_tools,
    register_document_tools,
    register_memory_tools,
    register_workspace_tools,
)
from agent_core.browser.tools import BROWSER_TOOL_NAMES
from agent_core.documents.retrieval import KnowledgeStore
from agent_core.memory.store import InMemoryMemoryStore
from agent_core.orchestration import (
    BUILTIN_PROFILES,
    Capability,
    OrchestrationConfigError,
    ProfileConfigurationError,
    SpecialistProfile,
    SpecialistRegistry,
    assert_mission_permissions,
    assert_mission_policy,
    build_subset_registry,
    effective_tools,
)
from agent_core.permissions import PermissionDecision, PermissionLevel, PermissionPolicy
from agent_core.tools import ToolResult, ToolSpec
from agent_core.workspace import Workspace

FIXED_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _core_registry(root: Path) -> ToolRegistry:
    workspace = Workspace(root)
    registry = ToolRegistry()
    register_default_tools(registry)
    register_workspace_tools(registry, workspace)
    register_document_tools(registry, workspace, KnowledgeStore())
    register_memory_tools(registry, InMemoryMemoryStore())
    register_coding_tools(registry, workspace)
    return registry


def _with_browser(registry: ToolRegistry) -> ToolRegistry:
    runtime = BrowserRuntime(
        MockBrowserProvider(),
        PermissionManager(),
        events=EventBus(clock=lambda: FIXED_NOW),
        clock=lambda: FIXED_NOW,
    )
    register_browser_tools(registry, runtime)
    return registry


@pytest.fixture
def core_registry(tmp_path: Path) -> ToolRegistry:
    return _core_registry(tmp_path)


@pytest.fixture
def full_registry(tmp_path: Path) -> ToolRegistry:
    return _with_browser(_core_registry(tmp_path))


class _FakeTool:
    def __init__(self, name: str, level: PermissionLevel) -> None:
        self.spec = ToolSpec(
            name=name,
            description="fake",
            input_schema={"type": "object"},
            output_schema={"type": "object"},
            permission_level=level,
        )

    def run(self, input: dict[str, Any]) -> ToolResult:  # pragma: no cover - never executed
        return ToolResult(ok=True, output={})


# --------------------------------------------------------------------------- #
# Built-in profiles: composed only from existing tools
# --------------------------------------------------------------------------- #


def test_every_allowlisted_tool_exists_in_the_real_registry(full_registry: ToolRegistry) -> None:
    known = set(full_registry.names())
    for profile in BUILTIN_PROFILES.values():
        missing = profile.tool_allowlist - known
        assert not missing, f"{profile.capability}: {sorted(missing)}"


def test_builtin_profiles_resolve_without_configuration_errors(
    full_registry: ToolRegistry,
) -> None:
    for profile in BUILTIN_PROFILES.values():
        specs = effective_tools(profile, full_registry)
        assert specs, profile.capability
        assert all(spec.permission_level <= profile.permission_ceiling for spec in specs)
        assert [spec.name for spec in specs] == sorted(spec.name for spec in specs)


def test_media_has_no_profile_until_m4() -> None:
    assert Capability.MEDIA not in BUILTIN_PROFILES


def test_builtin_ceilings() -> None:
    ceilings = {cap: p.permission_ceiling for cap, p in BUILTIN_PROFILES.items()}
    assert ceilings == {
        Capability.GENERAL: PermissionLevel.HIGH,
        Capability.FILES: PermissionLevel.MEDIUM,
        Capability.RESEARCH: PermissionLevel.MEDIUM,
        Capability.CODING: PermissionLevel.HIGH,
        Capability.SECURITY: PermissionLevel.LOW,
        Capability.BROWSER: PermissionLevel.MEDIUM,
    }


def test_security_profile_is_read_only(full_registry: ToolRegistry) -> None:
    specs = effective_tools(BUILTIN_PROFILES[Capability.SECURITY], full_registry)
    assert {spec.permission_level for spec in specs} == {PermissionLevel.LOW}
    assert "coding_apply_patch" not in {spec.name for spec in specs}


def test_no_specialist_can_delete_or_forget(full_registry: ToolRegistry) -> None:
    for cap, profile in BUILTIN_PROFILES.items():
        if cap is Capability.GENERAL:
            continue  # GENERAL = same tools/approvals as a plain task today
        names = {spec.name for spec in effective_tools(profile, full_registry)}
        assert not names & {"delete_file", "forget", "remember", "update_memory"}, cap


def test_browser_profile_contains_all_browser_tools_at_most_medium(
    full_registry: ToolRegistry,
) -> None:
    specs = effective_tools(BUILTIN_PROFILES[Capability.BROWSER], full_registry)
    assert {spec.name for spec in specs} == set(BROWSER_TOOL_NAMES)
    assert max(spec.permission_level for spec in specs) == PermissionLevel.MEDIUM


# --------------------------------------------------------------------------- #
# D15: coding HIGH ceiling may request apply_patch, never auto-approves it
# --------------------------------------------------------------------------- #


def test_coding_profile_can_request_apply_patch(core_registry: ToolRegistry) -> None:
    specs = {s.name: s for s in effective_tools(BUILTIN_PROFILES[Capability.CODING], core_registry)}
    assert specs["coding_apply_patch"].permission_level is PermissionLevel.HIGH
    assert "write_text_file" in specs


def test_high_ceiling_never_grants_auto_approval(core_registry: ToolRegistry) -> None:
    subset = build_subset_registry(BUILTIN_PROFILES[Capability.CODING], core_registry)
    permissions = PermissionManager()  # the unchanged default policy
    patch = subset.require("coding_apply_patch")
    assert permissions.check(patch.spec) is PermissionDecision.REQUIRES_APPROVAL
    write = subset.require("write_text_file")
    assert permissions.check(write.spec) is PermissionDecision.REQUIRES_APPROVAL
    read = subset.require("read_text_file")
    assert permissions.check(read.spec) is PermissionDecision.ALLOWED


def test_ceiling_never_rewrites_tool_levels(full_registry: ToolRegistry) -> None:
    for profile in BUILTIN_PROFILES.values():
        for spec in effective_tools(profile, full_registry):
            assert spec == full_registry.require(spec.name).spec


def test_denied_tools_still_win_inside_a_subset(core_registry: ToolRegistry) -> None:
    subset = build_subset_registry(BUILTIN_PROFILES[Capability.CODING], core_registry)
    permissions = PermissionManager(
        PermissionPolicy(denied_tools=frozenset({"coding_apply_patch"}))
    )
    assert permissions.check(subset.require("coding_apply_patch").spec) is PermissionDecision.DENIED


# --------------------------------------------------------------------------- #
# effective_tools / subset registry
# --------------------------------------------------------------------------- #


def test_subset_registry_reuses_the_same_tool_objects(core_registry: ToolRegistry) -> None:
    profile = BUILTIN_PROFILES[Capability.FILES]
    subset = build_subset_registry(profile, core_registry)
    assert set(subset.names()) == {s.name for s in effective_tools(profile, core_registry)}
    for name in subset.names():
        assert subset.require(name) is core_registry.require(name)
    assert "delete_file" not in subset.names()


def test_allowlisted_tool_above_ceiling_fails_closed() -> None:
    registry = ToolRegistry()
    registry.register(_FakeTool("scan_tool", PermissionLevel.LOW))
    registry.register(_FakeTool("nuke_tool", PermissionLevel.HIGH))
    profile = SpecialistProfile(
        capability=Capability.SECURITY,
        description="misconfigured",
        tool_allowlist=frozenset({"scan_tool", "nuke_tool"}),
        permission_ceiling=PermissionLevel.LOW,
    )
    with pytest.raises(ProfileConfigurationError, match="nuke_tool"):
        effective_tools(profile, registry)
    with pytest.raises(ProfileConfigurationError):
        build_subset_registry(profile, registry)
    with pytest.raises(ProfileConfigurationError):
        SpecialistRegistry([profile]).enabled(registry)


def test_general_profile_filters_by_ceiling() -> None:
    registry = ToolRegistry()
    registry.register(_FakeTool("low_tool", PermissionLevel.LOW))
    registry.register(_FakeTool("high_tool", PermissionLevel.HIGH))
    capped = SpecialistProfile(
        capability=Capability.GENERAL, description="g", permission_ceiling=PermissionLevel.MEDIUM
    )
    assert [s.name for s in effective_tools(capped, registry)] == ["low_tool"]
    full = BUILTIN_PROFILES[Capability.GENERAL]
    assert [s.name for s in effective_tools(full, registry)] == ["high_tool", "low_tool"]


def test_unregistered_allowlist_entries_are_ignored(tmp_path: Path) -> None:
    registry = ToolRegistry()
    register_workspace_tools(registry, Workspace(tmp_path))
    coding = effective_tools(BUILTIN_PROFILES[Capability.CODING], registry)
    assert "coding_apply_patch" not in {s.name for s in coding}
    assert "read_text_file" in {s.name for s in coding}


# --------------------------------------------------------------------------- #
# SpecialistRegistry
# --------------------------------------------------------------------------- #


def test_browser_disabled_without_browser_provider(core_registry: ToolRegistry) -> None:
    enabled = SpecialistRegistry().enabled(core_registry)
    assert Capability.BROWSER not in enabled
    assert Capability.MEDIA not in enabled
    assert set(enabled) == {
        Capability.GENERAL,
        Capability.FILES,
        Capability.RESEARCH,
        Capability.CODING,
        Capability.SECURITY,
    }


def test_browser_enabled_with_browser_provider(full_registry: ToolRegistry) -> None:
    assert Capability.BROWSER in SpecialistRegistry().enabled(full_registry)


def test_registry_rejects_duplicate_capability() -> None:
    registry = SpecialistRegistry()
    with pytest.raises(OrchestrationConfigError, match="already registered"):
        registry.register(BUILTIN_PROFILES[Capability.CODING])
    assert registry.get(Capability.MEDIA) is None
    assert registry.profiles()[0].capability is Capability.GENERAL


# --------------------------------------------------------------------------- #
# Mission policy guard (§5.2 layer 2)
# --------------------------------------------------------------------------- #


def test_default_policy_is_accepted_for_missions() -> None:
    assert_mission_policy(PermissionPolicy())
    assert_mission_permissions(PermissionManager())


@pytest.mark.parametrize(
    "policy",
    [
        PermissionPolicy(medium=PermissionDecision.ALLOWED),
        PermissionPolicy(high=PermissionDecision.ALLOWED),
        PermissionPolicy(medium=PermissionDecision.ALLOWED, high=PermissionDecision.ALLOWED),
    ],
)
def test_auto_allow_policy_is_refused_for_missions(policy: PermissionPolicy) -> None:
    with pytest.raises(OrchestrationConfigError, match="human approval"):
        assert_mission_policy(policy)
    with pytest.raises(OrchestrationConfigError):
        assert_mission_permissions(PermissionManager(policy))


def test_stricter_policies_are_accepted_for_missions() -> None:
    assert_mission_policy(
        PermissionPolicy(medium=PermissionDecision.DENIED, high=PermissionDecision.DENIED)
    )
