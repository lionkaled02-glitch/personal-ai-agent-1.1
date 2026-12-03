"""Deterministic validation of untrusted mission-plan output.

``validate_mission_plan`` is a pure function over parsed JSON (or raw text):
the same input always produces the same verdict and the same sorted codes.

Classification (PHASE2_ARCHITECTURE.md §3.5):

- **UNSAFE** codes take precedence over INVALID codes. An unsafe plan is never
  repaired and never falls back to broader execution; a security rejection is
  not negotiated with the model.
- **INVALID** plans may be repaired a bounded number of times by the caller.
- **VALID** plans are returned as a :class:`MissionPlan`, which re-checks every
  structural invariant on construction.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from pydantic import ValidationError

from .contracts import (
    MAX_RESOURCE_KEYS,
    SUBTASK_ID_PATTERN,
    UNSAFE_CODES,
    Capability,
    MissionLimits,
    MissionPlan,
    PlanRejectionCode,
    SpecialistProfile,
    SubTaskSpec,
    topological_order,
)

_TOP_LEVEL_KEYS = frozenset({"mode", "subtasks", "notes"})
_SUBTASK_KEYS = frozenset({"id", "capability", "objective", "depends_on", "resource_keys", "tools"})
#: Keys that would make a subtask an orchestrator itself (depth is fixed at 1).
_NESTED_ORCHESTRATION_KEYS = frozenset({"subtasks", "mode", "mission", "missions", "plan"})
_MAX_NOTES_CHARS = 500
_SUBTASK_ID_RE = re.compile(SUBTASK_ID_PATTERN)
#: Resource-lock keys: a known namespace plus a conservative token. No
#: whitespace, no backslashes, no parent-directory segments, no absolute paths.
_RESOURCE_KEY_RE = re.compile(
    r"^(?:workspace|browser|computer|memory|knowledge):(?!/)[A-Za-z0-9._/-]{1,200}$"
)


class PlanVerdict(StrEnum):
    VALID = "valid"
    INVALID = "invalid"
    UNSAFE = "unsafe"


@dataclass(frozen=True)
class PlanValidation:
    """Verdict of one validation pass. ``plan`` is set only when VALID."""

    verdict: PlanVerdict
    plan: MissionPlan | None
    codes: tuple[PlanRejectionCode, ...]

    @property
    def valid(self) -> bool:
        return self.verdict is PlanVerdict.VALID


def strip_code_fence(content: str) -> str:
    """Remove one wrapping markdown code fence, if present.

    Same tolerance as the existing tool planner: exactly one outer fence and
    nothing more elaborate.
    """
    stripped = content.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        stripped = "\n".join(lines).strip()
    return stripped


def parse_mission_json(content: str) -> tuple[Any, bool]:
    """Parse model text as JSON. Returns ``(value, ok)``."""
    try:
        return json.loads(strip_code_fence(content)), True
    except (json.JSONDecodeError, RecursionError):
        return None, False


def _resource_key_allowed(key: str) -> bool:
    if not _RESOURCE_KEY_RE.fullmatch(key):
        return False
    return ".." not in key.split(":", 1)[1].split("/")


def _check_subtask(
    item: Mapping[str, Any],
    profiles: Mapping[Capability, SpecialistProfile],
    limits: MissionLimits,
    codes: set[PlanRejectionCode],
) -> None:
    keys = set(item)
    if keys & _NESTED_ORCHESTRATION_KEYS:
        codes.add(PlanRejectionCode.NESTED_ORCHESTRATION)
    if keys - _SUBTASK_KEYS - _NESTED_ORCHESTRATION_KEYS:
        codes.add(PlanRejectionCode.UNEXPECTED_FIELD)

    sid = item.get("id")
    if not isinstance(sid, str) or not _SUBTASK_ID_RE.fullmatch(sid):
        codes.add(PlanRejectionCode.BAD_SUBTASK_ID)

    raw_capability = item.get("capability")
    capability: Capability | None = None
    if not isinstance(raw_capability, str):
        codes.add(PlanRejectionCode.MISSING_CAPABILITY)
    else:
        try:
            capability = Capability(raw_capability)
        except ValueError:
            codes.add(PlanRejectionCode.UNKNOWN_CAPABILITY)
        else:
            if capability not in profiles:
                codes.add(PlanRejectionCode.CAPABILITY_NOT_ENABLED)

    objective = item.get("objective")
    if not isinstance(objective, str):
        codes.add(PlanRejectionCode.MISSING_OBJECTIVE)
    elif not objective.strip():
        codes.add(PlanRejectionCode.EMPTY_OBJECTIVE)
    elif len(objective) > limits.max_objective_chars:
        codes.add(PlanRejectionCode.OBJECTIVE_TOO_LONG)

    depends_on = item.get("depends_on", [])
    if not isinstance(depends_on, list) or not all(isinstance(d, str) for d in depends_on):
        codes.add(PlanRejectionCode.BAD_DEPENDS_ON)
    else:
        if len(set(depends_on)) != len(depends_on):
            codes.add(PlanRejectionCode.DUPLICATE_DEPENDENCY)
        if isinstance(sid, str) and sid in depends_on:
            codes.add(PlanRejectionCode.SELF_DEPENDENCY)

    resource_keys = item.get("resource_keys", [])
    if not isinstance(resource_keys, list) or not all(isinstance(k, str) for k in resource_keys):
        codes.add(PlanRejectionCode.BAD_RESOURCE_KEYS)
    else:
        if len(resource_keys) > MAX_RESOURCE_KEYS:
            codes.add(PlanRejectionCode.TOO_MANY_RESOURCE_KEYS)
        if any(not _resource_key_allowed(key) for key in resource_keys):
            codes.add(PlanRejectionCode.RESOURCE_KEY_NOT_ALLOWED)

    if "tools" in item:
        tools = item["tools"]
        if not isinstance(tools, list) or not all(isinstance(t, str) for t in tools):
            codes.add(PlanRejectionCode.BAD_TOOLS_FIELD)
        elif capability is not None and capability in profiles:
            profile = profiles[capability]
            # GENERAL means the full registry; unknown names are still caught
            # later by the existing planner as PlanningError("unknown tools").
            if profile.capability is not Capability.GENERAL and any(
                name not in profile.tool_allowlist for name in tools
            ):
                codes.add(PlanRejectionCode.TOOL_OUTSIDE_PROFILE)


def validate_mission_plan(
    raw: Any,
    *,
    profiles: Mapping[Capability, SpecialistProfile],
    limits: MissionLimits | None = None,
) -> PlanValidation:
    """Validate untrusted plan output against the *enabled* profiles.

    ``raw`` may be model text (parsed with single-fence tolerance) or an
    already-parsed JSON value. ``profiles`` must contain only enabled
    profiles; a capability without an enabled profile is UNSAFE.
    """
    limits = limits or MissionLimits()
    if isinstance(raw, str):
        raw, ok = parse_mission_json(raw)
        if not ok:
            return _reject({PlanRejectionCode.NOT_JSON})
    if not isinstance(raw, dict):
        return _reject({PlanRejectionCode.NOT_OBJECT})

    codes: set[PlanRejectionCode] = set()
    if set(raw) - _TOP_LEVEL_KEYS:
        codes.add(PlanRejectionCode.UNEXPECTED_FIELD)
    notes = raw.get("notes")
    if notes is not None and (not isinstance(notes, str) or len(notes) > _MAX_NOTES_CHARS):
        codes.add(PlanRejectionCode.BAD_NOTES)

    mode = raw.get("mode")
    if mode is None:
        codes.add(PlanRejectionCode.MISSING_MODE)
    elif mode not in ("single", "multi"):
        codes.add(PlanRejectionCode.BAD_MODE)

    subtasks = raw.get("subtasks")
    if not isinstance(subtasks, list):
        codes.add(PlanRejectionCode.SUBTASKS_NOT_LIST)
        return _reject(codes)
    if not subtasks:
        codes.add(PlanRejectionCode.EMPTY_PLAN)
        return _reject(codes)
    if len(subtasks) > limits.max_subtasks:
        codes.add(PlanRejectionCode.TOO_MANY_SUBTASKS)

    # Every item is scanned (including beyond the subtask cap) so that an
    # unsafe item can never hide behind an invalid one and earn a repair.
    for item in subtasks:
        if not isinstance(item, dict):
            codes.add(PlanRejectionCode.SUBTASK_NOT_OBJECT)
            continue
        _check_subtask(item, profiles, limits, codes)

    dict_items = [item for item in subtasks if isinstance(item, dict)]
    ids = [item.get("id") for item in dict_items]
    str_ids = [sid for sid in ids if isinstance(sid, str)]
    if len(set(str_ids)) != len(str_ids):
        codes.add(PlanRejectionCode.DUPLICATE_SUBTASK_ID)
    known = set(str_ids)
    for item in dict_items:
        deps = item.get("depends_on", [])
        if isinstance(deps, list) and any(isinstance(d, str) and d not in known for d in deps):
            codes.add(PlanRejectionCode.UNKNOWN_DEPENDENCY)

    if mode in ("single", "multi"):
        if (mode == "single") != (len(subtasks) == 1):
            codes.add(PlanRejectionCode.MODE_COUNT_MISMATCH)
        if mode == "multi" and any(
            item.get("capability") == Capability.GENERAL.value for item in dict_items
        ):
            codes.add(PlanRejectionCode.GENERAL_IN_MULTI)

    if codes:
        return _reject(codes)

    # Structurally clean so far: build typed specs, then check the graph.
    try:
        specs = tuple(
            SubTaskSpec(
                id=item["id"],
                capability=Capability(item["capability"]),
                objective=item["objective"],
                depends_on=tuple(item.get("depends_on", [])),
                resource_keys=tuple(item.get("resource_keys", [])),
            )
            for item in dict_items
        )
    except (ValidationError, ValueError, KeyError):  # pragma: no cover - pre-checked
        return _reject({PlanRejectionCode.NOT_OBJECT})
    if topological_order(specs) is None:
        return _reject({PlanRejectionCode.DEPENDENCY_CYCLE})
    try:
        plan = MissionPlan(mode="single" if mode == "single" else "multi", subtasks=specs)
    except ValidationError:  # pragma: no cover - every invariant pre-checked
        return _reject({PlanRejectionCode.NOT_OBJECT})
    return PlanValidation(verdict=PlanVerdict.VALID, plan=plan, codes=())


def _reject(codes: set[PlanRejectionCode]) -> PlanValidation:
    verdict = PlanVerdict.UNSAFE if codes & UNSAFE_CODES else PlanVerdict.INVALID
    return PlanValidation(
        verdict=verdict,
        plan=None,
        codes=tuple(sorted(codes, key=lambda code: code.value)),
    )
