"""Evaluate and audit explicit profile choices against the active model mode."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
from typing import TypedDict

from ..db.connection import PoolNotInitializedError, get_pool
from .agent_settings import AgentProfile, AgentSettings, AgentType, Launch, Layer
from .model_modes import CLAUDE, DEEPSEEK, DEEPSEEK_ARK, GEMINI
from .model_uses import REGISTRY, Follows
from .profile_registry import ResolvedAgentProfile
from .ops import ErrorCode, OpError, Turn
from .ops.service import API_CHANNEL

_USES_BY_ID = {use.id: use for use in REGISTRY}


def _target_use_id(use_id: str, role: AgentType | str | None = None) -> str | None:
    """Resolve a registered use_id to the settable mode-assignment key, or None if exempt/unknown."""
    use = _USES_BY_ID.get(use_id)
    if use is None or use.follows in (Follows.PREVIOUS_SESSION, Follows.ACTIVE_PROFILE_CATALOG):
        return None
    if use.follows is Follows.SEAT:
        seat = role.value if isinstance(role, AgentType) else role
        return "reviewer" if seat == "reviewer" else "worker"
    if use.follows is Follows.PLANNER:
        return "planner"
    if use.follows is Follows.MANAGER:
        return "manager"
    return use.id


class ChoiceSource(StrEnum):
    PLANNER = "planner"
    ROLE = "role"
    OPERATOR = "operator"
    USER = "user"


class ModeSelection(TypedDict):
    outside_mode: bool
    mode_id: str
    use_id: str
    assigned_profile_id: str | None
    chosen_profile_id: str
    source: ChoiceSource
    runtime_differs: bool | None
    provider_differs: bool | None


@dataclass(frozen=True)
class Assignment:
    mode_id: str
    profile_id: str | None
    strict: bool


_record_choice: ContextVar[tuple[str, AgentProfile, ChoiceSource, AgentType | None] | None] = ContextVar(
    "model_mode_record_choice", default=None)


@contextmanager
def record_launch(launch: Launch | None, source: ChoiceSource | None) -> Iterator[None]:
    """Carry the launch's selection into the record writer without changing run metadata."""
    choice = None
    if launch is not None and (use_id := getattr(launch, "use_id", None)):
        choice = (use_id, launch.profile, source or source_for(launch.settings), getattr(launch, "role", None))
    token = _record_choice.set(choice)
    try:
        yield
    finally:
        _record_choice.reset(token)


async def selection_for_record(pool) -> ModeSelection | None:
    choice = _record_choice.get()
    if choice is None:
        return None
    use_id, profile, source, role = choice
    return await run_selection(use_id, profile, source, role=role, pool=pool)


class OutsideModelMode(OpError):
    """A strict mode refused an explicit agent choice."""


def source_for(settings: AgentSettings) -> ChoiceSource:
    if settings.profile_chosen_by:
        if settings.profile_chosen_by.startswith("smart_routing:"):
            return ChoiceSource.OPERATOR
        return ChoiceSource(settings.profile_chosen_by)
    layer = settings.profile_source
    if layer in (Layer.PLANNER_TASK, Layer.PLANNER_STEP):
        return ChoiceSource.PLANNER
    if layer is Layer.SESSION:
        return ChoiceSource.USER
    if layer is Layer.TASK_ROLE:
        return ChoiceSource.ROLE
    return ChoiceSource.OPERATOR


async def assignment_for(use_id: str, *, pool, role: AgentType | str | None = None) -> Assignment | None:
    target_id = _target_use_id(use_id, role)
    if target_id is None:
        return None
    row = await pool.fetchrow(
        """SELECT state.active_key, assignment.profile_id, policy.mode_id IS NOT NULL AS strict,
                  (SELECT id FROM agent_profiles WHERE name = $2) AS deepseek_id,
                  (SELECT id FROM agent_profiles WHERE name = $3) AS deepseek_ark_id,
                  (SELECT id FROM agent_profiles WHERE name = $4) AS gemini_id
           FROM model_mode_state state
           LEFT JOIN model_mode_assignments assignment
             ON assignment.mode_id = state.active_key AND assignment.use_id = $1
           LEFT JOIN model_mode_strict policy ON policy.mode_id = state.active_key
           WHERE state.singleton AND state.active_key IS NOT NULL""",
        target_id, DEEPSEEK.get(target_id), DEEPSEEK_ARK.get(target_id), GEMINI.get(target_id),
    )
    if row is None:
        return None
    key = row["active_key"]
    profile_id = row["profile_id"]
    if key == "claude":
        profile_id = CLAUDE.get(target_id)
    elif key == "deepseek":
        profile_id = row["deepseek_id"]
    elif key == "deepseek-ark":
        profile_id = row["deepseek_ark_id"]
    elif key == "gemini":
        profile_id = row["gemini_id"]
    return Assignment(key, profile_id, row["strict"])


async def _selection(use_id: str, chosen_id: str, source: ChoiceSource, assignment: Assignment, *,
                     pool, chosen: AgentProfile | None = None) -> ModeSelection:
    ids = [profile_id for profile_id in (assignment.profile_id, chosen_id if chosen is None else None)
           if profile_id is not None]
    rows = await pool.fetch(
        "SELECT a.id, a.runtime_id, m.provider_id FROM agent_profiles a "
        "JOIN llm_models m ON m.id = a.model_id WHERE a.id = ANY($1::text[])", ids) if ids else ()
    bindings = {row["id"]: row for row in rows}
    assigned = bindings.get(assignment.profile_id)
    if chosen is None:
        row = bindings.get(chosen_id)
        runtime_id = row["runtime_id"] if row else None
        provider_id = row["provider_id"] if row else None
    else:
        runtime_id = chosen.runtime.id
        provider_id = chosen.resolved_model.provider.id if isinstance(chosen, ResolvedAgentProfile) else None
    return ModeSelection(
        outside_mode=True, mode_id=assignment.mode_id, use_id=use_id,
        assigned_profile_id=assignment.profile_id, chosen_profile_id=chosen_id, source=source,
        runtime_differs=runtime_id != assigned["runtime_id"] if assigned and runtime_id is not None else None,
        provider_differs=provider_id != assigned["provider_id"] if assigned and provider_id is not None else None,
    )


async def run_selection(use_id: str, profile: AgentProfile, source: ChoiceSource, *,
                        role: AgentType | str | None = None, pool=None) -> ModeSelection | None:
    pool = pool or get_pool()
    assignment = await assignment_for(use_id, pool=pool, role=role)
    if assignment is None or assignment.profile_id == profile.id:
        return None
    return await _selection(use_id, profile.id, source, assignment, pool=pool, chosen=profile)


async def check_choice(use_id: str, chosen_id: str, source: ChoiceSource, *, task_id: str | None,
                       role: AgentType | str | None = None, pool=None) -> None:
    if pool is None:
        try:
            pool = get_pool()
        except PoolNotInitializedError:
            return
    assignment = await assignment_for(use_id, pool=pool, role=role)
    if (assignment is None or not assignment.strict or assignment.profile_id == chosen_id
            or source in (ChoiceSource.OPERATOR, ChoiceSource.USER)):
        return
    selection = await _selection(use_id, chosen_id, source, assignment, pool=pool)
    await pool.execute("INSERT INTO model_mode_refusals(task_id, selection) VALUES ($1, $2::jsonb)",
                       task_id, json.dumps(selection))
    allowed = [assignment.profile_id] if assignment.profile_id and selection["runtime_differs"] is not None else []
    raise OutsideModelMode(
        ErrorCode.FORBIDDEN,
        f"Profile {chosen_id!r} is outside the active model mode for {use_id}. "
        f"Allowed profiles: {', '.join(allowed) or 'none'}.",
        details={"reason": "outside_model_mode", "allowed_profile_ids": allowed},
    )


async def strict_active() -> bool:
    try:
        pool = get_pool()
    except PoolNotInitializedError:
        return False
    return bool(await pool.fetchval(
        "SELECT true FROM model_mode_state s JOIN model_mode_strict p ON p.mode_id = s.active_key WHERE s.singleton"))


def use_for_role(role: str) -> str:
    return "processor.subscription" if role == "processor" else role


async def check_manager_choices(turn: Turn, profiles: Mapping[str, str | None], *,
                                task_id: str | None = None) -> None:
    if turn.channel == API_CHANNEL:
        return
    for role, profile_id in profiles.items():
        if profile_id is not None:
            await check_choice(use_for_role(role), profile_id, ChoiceSource.ROLE, task_id=task_id)
