"""Write per-use pins or shared role-layer choices through model_uses.set and model_uses.clear."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from asyncpg import ForeignKeyViolationError

from ..db import model_use_profiles
from . import agent_settings, processor_provider_notice
from .agent_settings import EMPTY_LAYER, AgentType, Layer, index_layers, resolve
from .model_uses import (
    REGISTRY, EditReason, Incompatibility, ModelUse, SettingScope, SideEffect, _parse_profile, list_uses,
    selection_incompatibilities,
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
    if (reason := use.edit_reason) is not None:
        if reason is EditReason.FOLLOWS_OTHER_USE:
            message = f"{use.id} follows {use.follows.value}"
        elif reason is EditReason.CATALOG_BOUND:
            message = (f"{use.id} is bound to the active profile's CatalogModel.background_model; "
                       "change it on the model's catalog entry in Settings → Providers / Models")
        else:
            message = "The previous Manager session holds the history and must author its handoff"
        raise OpError(
            ErrorCode.INVALID, message, details={"reason": reason.value})
    return use


def require_operator(use_id: str, *, operator: bool) -> None:
    if operator_only(use_id) and not operator:
        raise OpError(ErrorCode.FORBIDDEN, f"{use_id} settings require operator identity",
                      details={"reason": "operator_only"})


def _role_uses(use: ModelUse) -> tuple[ModelUse, ...]:
    """The settable uses that share ``use``'s role layer (a processor's four purposes)."""
    return tuple(item for item in REGISTRY if item.role is use.role and item.setting_scope is SettingScope.ROLE)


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
    candidates = (use,) if use.independent else _role_uses(use)
    for item in candidates:
        for reason in selection_incompatibilities(item, profile, present=present):
            reasons[reason] = None
    if reasons:
        codes = [reason.value for reason in reasons]
        raise OpError(
            ErrorCode.INVALID,
            f"Agent Profile {profile.name!r} cannot run {use.id}: {', '.join(codes)}",
            details={"reason": "incompatible_profile", "reasons": codes})
    return profile


async def affected_subscriptions(
    role: AgentType, new: Any | None, *, pool=None, use_id: str | None = None,
) -> int:
    """How many confirmed subscriptions a change of ``role``'s global profile (or a per-use processor pin) to ``new``
    (None: cleared) invalidates.

    A confirmation binds the subscription's processor profile id (``subscriptions.config_version``:
    ``processor.subscription`` for push subscriptions and ``processor.extraction`` for extractions), and an extraction
    with ``check_items`` binds the leads check's. A subscription whose schedule or project picked its own profile keeps
    its version and is not counted. Only the roles/uses a confirmation binds can count.
    """
    from ..db import agent_setting_layers
    from ..db.connection import get_pool

    if role is AgentType.PROCESSOR:
        if use_id == "processor.subscription":
            extra = " AND s.output_kind = 'push'"
        elif use_id == "processor.extraction":
            extra = " AND s.output_kind <> 'push'"
        elif use_id is not None:
            return 0
        else:
            extra = ""
    elif role is AgentType.LEADS_CHECK:
        extra = " AND s.check_items"
    else:
        return 0
    conn = pool or get_pool()
    rows = await conn.fetch(
        "SELECT s.schedule_id, sch.project_id, s.output_kind "
        "FROM subscriptions s JOIN schedules sch ON sch.id = s.schedule_id "
        "WHERE s.target_confirmed_at IS NOT NULL AND s.target_confirmed_version IS NOT NULL" + extra)
    if not rows:
        return 0
    pins = await model_use_profiles.selections(conn=conn) if role is AgentType.PROCESSOR else {}
    count = 0
    for row in rows:
        project_id = row["project_id"]
        schedule_id = row["schedule_id"] if role is AgentType.PROCESSOR else None
        layers = index_layers(
            await agent_setting_layers.list_layers(project_id, schedule_id=schedule_id, pool=conn), project_id)
        before = resolve(role, layers, project_id)
        if before.profile_source not in _GLOBAL:
            continue
        if role is AgentType.PROCESSOR and use_id is not None:
            before_id = pins.get(use_id) or before.profile.id
            after_id = new.id if new is not None else before.profile.id
            if after_id != before_id:
                count += 1
            continue
        if role is AgentType.PROCESSOR:
            sub_use = "processor.subscription" if row["output_kind"] == "push" else "processor.extraction"
            if sub_use in pins:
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


async def _write(use: ModelUse, new: Any | None, *, acknowledge: bool, principal: str,
                 operator: bool) -> dict[str, Any]:
    if use.independent:
        count = 0
        if SideEffect.INVALIDATES_SUBSCRIPTIONS in use.side_effects:
            count = await affected_subscriptions(use.role, new, use_id=use.id)
        if count and not acknowledge:
            return await _result(use, NEEDS_ACKNOWLEDGEMENT, count)
        before_notice = await processor_provider_notice.snapshot() if use.role is AgentType.PROCESSOR else None
        if new is None:
            await model_use_profiles.clear_profile(use.id)
        else:
            try:
                await model_use_profiles.set_profile(use.id, new.id)
            except ForeignKeyViolationError:
                raise OpError(ErrorCode.NOT_FOUND, f"Agent Profile {new.id!r} no longer exists",
                              details={"reason": "unknown_profile"}) from None
        logger.info("model use %s: profile pin %s, %d subscription confirmations invalidated, by %s",
                    use.id, new.id if new is not None else None, count, principal)
        notices = await processor_provider_notice.notices(before_notice) if before_notice is not None else None
        return await _result(use, APPLIED, count, notices)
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
    """Choose the global Profile of an editable use after checking compatibility.

    ``operator`` says the operator is choosing: only then may the task Manager's use move to a runtime without a
    shell sandbox (``agent_settings.update_role`` decides)."""
    use = _settable(use_id)
    if use.independent:
        require_operator(use_id, operator=operator)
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
    """Remove the per-use pin or role layer choice so the use inherits again."""
    use = _settable(use_id)
    if use.independent:
        require_operator(use_id, operator=operator)
    return await _write(use, None, acknowledge=acknowledge, principal=principal, operator=operator)
