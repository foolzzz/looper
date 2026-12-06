"""Write the global Agent Profile of a model use: ``model_uses.set`` and ``model_uses.clear``.

The write is ``agent_settings.update_role`` on the use's role layer, the same call Settings → Roles makes, so
there is one write path and one place that checks the profile exists and can run the role. This module adds what
a use point knows beyond the role: whether the use can be set at all (a derived use follows another one), the
typed reasons a profile cannot run it, and what the change does to confirmed subscriptions.

Processor's four uses share one role layer. Setting or clearing any of them changes that layer, so a profile has
to run all four.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from . import agent_settings, processor_provider_notice
from .agent_settings import EMPTY_LAYER, AgentType, Layer, index_layers, resolve
from .model_uses import (
    REGISTRY, Incompatibility, ModelUse, SideEffect, WriteScope, _parse_profile, incompatibilities, list_uses,
)
from .ops import ErrorCode, OpError

logger = logging.getLogger(__name__)

APPLIED = "applied"
NEEDS_ACKNOWLEDGEMENT = "needs_acknowledgement"

_BY_ID = {use.id: use for use in REGISTRY}
# The layers whose profile is the global one: a schedule, project or task that picked its own is not affected.
_GLOBAL = (Layer.BUILTIN, Layer.SYSTEM, Layer.ROLE)


def operator_only(use_id: str) -> bool:
    """Whether ``use_id`` names a use point that only the operator may change."""
    use = _BY_ID.get(use_id)
    return use is not None and SideEffect.OPERATOR_ONLY in use.side_effects


def _settable(use_id: str) -> ModelUse:
    use = _BY_ID.get(use_id)
    if use is None:
        raise OpError(ErrorCode.NOT_FOUND, f"no model use {use_id!r}; model_uses.list names them",
                      details={"reason": "unknown_use"})
    if use.write_scope is WriteScope.NONE:
        reason = use.uneditable_reason or "follows_other_use"
        target = use.follows.value if use.follows is not None else "another use"
        raise OpError(
            ErrorCode.INVALID,
            f"{use.id} has no setting of its own: it follows {target}",
            details={"reason": reason})
    return use


def _role_uses(use: ModelUse) -> tuple[ModelUse, ...]:
    """The role-layer uses that share ``use``'s role layer (a processor's four purposes)."""
    return tuple(item for item in REGISTRY if item.role is use.role and item.write_scope is WriteScope.ROLE_LAYER)


def _checked_uses(use: ModelUse) -> tuple[ModelUse, ...]:
    """The uses checked for profile compatibility: this use alone for per-use overrides, else its role group."""
    if use.write_scope is WriteScope.USE_OVERRIDE:
        return (use,)
    return _role_uses(use)


async def _role_profile_id(role: AgentType) -> str | None:
    from ..db import agent_setting_layers

    layers = index_layers(await agent_setting_layers.list_layers(None), None)
    profile = layers.get((Layer.ROLE, role), EMPTY_LAYER).profile
    return profile.id if profile is not None else None


async def _check_compatible(use: ModelUse, profile_id: str) -> Any:
    from ..db import profile_registry as db

    row = await db.get_profile(profile_id)
    if row is None:
        raise OpError(ErrorCode.NOT_FOUND, f"no Agent Profile {profile_id!r}",
                      details={"reason": "unknown_profile"})
    profile = _parse_profile(row)
    if profile is None:
        raise OpError(ErrorCode.INVALID, f"Agent Profile {profile_id!r} is not a valid binding",
                      details={"reason": "incompatible_profile", "reasons": [Incompatibility.BINDING_INVALID.value]})
    present = await db.api_keys_set()
    reasons: dict[Incompatibility, None] = {}
    for item in _checked_uses(use):
        for reason in incompatibilities(item, profile, present=present):
            reasons[reason] = None
    if reasons:
        codes = [reason.value for reason in reasons]
        raise OpError(
            ErrorCode.INVALID,
            f"Agent Profile {profile.name!r} cannot run {use.id}: {', '.join(codes)}",
            details={"reason": "incompatible_profile", "reasons": codes})
    if use.write_scope is WriteScope.USE_OVERRIDE:
        if problem := agent_settings.profile_problem(profile, use.role):
            raise OpError(
                ErrorCode.INVALID, problem,
                details={"reason": "incompatible_profile", "reasons": [Incompatibility.BINDING_INVALID.value]})
    return profile


async def affected_subscriptions(role: AgentType, new: Any | None) -> int:
    """How many confirmed subscriptions a change of ``role``'s global profile to ``new`` (None: cleared) invalidates.

    A confirmation binds the processor's profile id (``subscriptions.config_version``), and an extraction with
    ``check_items`` binds the leads check's. A subscription whose schedule or project picked its own profile keeps
    its version and is not counted. Only the roles a confirmation binds can count.
    """
    from ..db import agent_setting_layers
    from ..db.connection import get_pool

    if role is AgentType.PROCESSOR:
        extra = ""
    elif role is AgentType.LEADS_CHECK:
        extra = " AND s.check_items"
    else:
        return 0
    rows = await get_pool().fetch(
        "SELECT s.schedule_id, sch.project_id FROM subscriptions s JOIN schedules sch ON sch.id = s.schedule_id "
        "WHERE s.target_confirmed_at IS NOT NULL AND s.target_confirmed_version IS NOT NULL" + extra)
    count = 0
    for row in rows:
        project_id = row["project_id"]
        schedule_id = row["schedule_id"] if role is AgentType.PROCESSOR else None
        layers = index_layers(
            await agent_setting_layers.list_layers(project_id, schedule_id=schedule_id), project_id)
        before = resolve(role, layers, project_id)
        if before.profile_source not in _GLOBAL:
            continue
        after_layers = {**layers, (Layer.ROLE, role): replace(layers.get((Layer.ROLE, role), EMPTY_LAYER),
                                                              profile=new)}
        if resolve(role, after_layers, project_id).profile.id != before.profile.id:
            count += 1
    return count


async def _result(use: ModelUse, status: str, count: int, notices: Mapping[str, Any] | None = None,
                  ) -> dict[str, Any]:
    row = next(item for item in (await list_uses())["uses"] if item["id"] == use.id)
    return {"use_id": use.id, "status": status, "affected_subscriptions": count, "use": row, **(notices or {})}


async def _write_override(use: ModelUse, new: Any | None, *, principal: str) -> dict[str, Any]:
    """Write or clear a per-use override without touching role layers or subscription confirmations."""
    import asyncpg

    from ..db import model_use_overrides as db_overrides

    before = await db_overrides.get_override(use.id)
    if new is not None:
        try:
            await db_overrides.set_override(use.id, new.id)
        except asyncpg.ForeignKeyViolationError:
            raise OpError(ErrorCode.NOT_FOUND, f"no Agent Profile {new.id!r}",
                          details={"reason": "unknown_profile"}) from None
    else:
        await db_overrides.clear_override(use.id)
    logger.info("model use %s: use override %s -> %s, by %s",
                use.id, before, new.id if new is not None else None, principal)
    return await _result(use, APPLIED, 0)


async def _write(use: ModelUse, new: Any | None, *, acknowledge: bool, principal: str,
                 operator: bool) -> dict[str, Any]:
    if use.write_scope is WriteScope.USE_OVERRIDE:
        return await _write_override(use, new, principal=principal)
    count = 0
    if SideEffect.INVALIDATES_SUBSCRIPTIONS in use.side_effects:
        count = await affected_subscriptions(use.role, new)
    if count and not acknowledge:
        return await _result(use, NEEDS_ACKNOWLEDGEMENT, count)
    before = await _role_profile_id(use.role)
    try:
        saved = await agent_settings.update_role(
            use.role.value, {"profile_id": new.id if new is not None else None}, operator=operator)
    except agent_settings.SettingsError as exc:  # the profile changed or went away since the check above
        raise OpError(ErrorCode.INVALID, str(exc), details={"reason": "incompatible_profile"}) from None
    logger.info("model use %s: role profile %s -> %s, %d subscription confirmations invalidated, by %s",
                use.id, before, new.id if new is not None else None, count, principal)
    result = await _result(use, APPLIED, count, processor_provider_notice.carried(saved))
    if use.role is AgentType.MANAGER:
        # Same write path as agent_settings.update_role: the manager use row warns about the restricted
        # sessions the chosen runtime cannot start. The write is never refused on this advisory check.
        from .model_uses import manager_restricted_session_warning

        if warning := await manager_restricted_session_warning():
            result["warnings"] = [warning]
    if use.role is AgentType.TASK_MANAGER and new is not None:
        from . import task_manager_runtime

        if found := task_manager_runtime.notice(new.runtime.type):
            result["warnings"] = [found]
    return result


async def set_use(use_id: str, profile_id: str, *, acknowledge: bool = False, principal: str = "operator",
                  operator: bool = False) -> dict[str, Any]:
    """Choose the global profile of ``use_id``; refuse a use that follows another and a profile that cannot run it.

    ``operator`` says the operator is choosing: only then may the task Manager's use move to a runtime without a
    shell sandbox (``agent_settings.update_role`` decides)."""
    use = _settable(use_id)
    if use.role is AgentType.TASK_MANAGER and not operator:
        # A non-operator's choice of a runtime without a shell sandbox is forbidden whatever else is wrong with it.
        try:
            await agent_settings.check_task_manager_choice(profile_id, operator=False)
        except agent_settings.SettingsError:
            pass  # not this check's refusal: ``_check_compatible`` names it
    profile = await _check_compatible(use, profile_id)
    return await _write(use, profile, acknowledge=acknowledge, principal=principal, operator=operator)


async def clear_use(use_id: str, *, acknowledge: bool = False, principal: str = "operator",
                    operator: bool = False) -> dict[str, Any]:
    """Remove the role layer's choice for ``use_id``: it inherits again, or falls back to its built-in profile."""
    use = _settable(use_id)
    return await _write(use, None, acknowledge=acknowledge, principal=principal, operator=operator)


async def portable(conn: Any, profile_names: Mapping[str, str]) -> dict[str, str]:
    """Export stored per-use overrides as ``{use_id: profile_name}``; empty when none are set."""
    from ..db import model_use_overrides as db_overrides

    if not await conn.fetchval("SELECT to_regclass('model_use_overrides') IS NOT NULL"):
        return {}
    stored = await db_overrides.list_overrides(pool=conn)
    return {
        use_id: profile_names[profile_id]
        for use_id, profile_id in sorted(stored.items())
        if profile_id in profile_names
    }


async def import_into(importer: Any, entry: Any) -> None:
    """Validate and apply sparse per-use overrides within the configuration importer's transaction."""
    from ..db import model_use_overrides as db_overrides
    from .config_transfer import Action, _Skip

    if not isinstance(entry, Mapping):
        importer.record("settings.model_use_overrides", "*", Action.SKIPPED,
                        reason="model_use_overrides must be a JSON object")
        return
    current = (await db_overrides.list_overrides(pool=importer.conn)
               if await importer.conn.fetchval("SELECT to_regclass('model_use_overrides') IS NOT NULL") else {})
    for use_id, profile_name in sorted(entry.items()):
        try:
            use = _BY_ID.get(use_id)
            if use is None:
                raise _Skip(f"unknown model use {use_id!r}")
            if use.write_scope is not WriteScope.USE_OVERRIDE:
                raise _Skip(f"model use {use_id!r} does not take a per-use override")
            if importer.client and operator_only(use_id):
                raise _Skip(f"{use_id} settings require operator identity")
            if not isinstance(profile_name, str) or not profile_name.strip():
                raise _Skip("profile must be a non-empty profile name")
            importer._check_acp_reference(profile_name)
            if profile_name in importer.blocked_profiles or profile_name not in importer.profiles:
                raise _Skip(f"no valid Agent Profile {profile_name!r} here or in the file")
            profile_id, spec = importer.profiles[profile_name]
            reasons = incompatibilities(use, spec)
            if reasons:
                raise _Skip(f"Agent Profile {profile_name!r} cannot run {use_id}: "
                            + ", ".join(reason.value for reason in reasons))
            from .profile_registry import RegistryError, check_roles

            try:
                check_roles(spec, (use.role.value,))
            except RegistryError as exc:
                raise _Skip(str(exc)) from None
        except _Skip as exc:
            importer.record("settings.model_use_overrides", str(use_id), Action.SKIPPED, reason=str(exc))
            continue
        existing = current.get(use_id)
        action = importer.outcome("settings.model_use_overrides", use_id, existing,
                                  ("profile",) if existing != profile_id else ())
        if importer.apply and action in (Action.ADDED, Action.CHANGED):
            await db_overrides.set_override(use_id, profile_id, pool=importer.conn)
