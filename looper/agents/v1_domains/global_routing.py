"""Operator-only Global Message Routing operations: chat admissions, deterministic routing rules, and dry-run simulation."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from typing import Any

from ...db import chat_admissions as admissions_storage
from ...db import chat_bindings as bindings_storage
from ...db import routing_rules as rules_storage
from ...db.chat_admissions import (
    AdmissionSenderPolicy,
    AdmitMode,
    ChannelRoutingMode,
)
from ...db.connection import get_pool
from ...db.routing_rules import RoutingRuleAction
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _array, _object, _BOOL, _INT, _NULL_STR, _STR
from ..channels import chat_routing
from ..channels.allowlist import AllowlistError
from ..chat_router_role import TriggerKind
from ..ops import ErrorCode, OpError
from .chat_scopes import STOP_NOW

_ID = {"type": "string", "minLength": 1}
_TIME = {"type": "string", "format": "date-time"}
_ADMIT_MODE = {"type": "string", "enum": [m.value for m in AdmitMode]}
_SENDER_POLICY = {"type": "string", "enum": [p.value for p in AdmissionSenderPolicy]}
_CONFIDENCE = {"type": "number", "minimum": 0.0, "maximum": 1.0}
_NULL_NUMBER = {"type": ["number", "null"]}
_RATE_LIMIT = {"type": "integer", "minimum": 1, "maximum": 600}
_RULE_ACTION = {"type": "string", "enum": [a.value for a in RoutingRuleAction]}
_NULL_CHANNEL_TYPE = {"type": ["string", "null"], "enum": ["lark", "lark_bot", "telegram", None]}
_NULL_CHAT_KIND = {"type": ["string", "null"], "enum": ["direct", "group", None]}
_NULL_TRIGGER_KIND = {"type": ["string", "null"], "enum": ["mention", "ambient", "direct", None]}
_NULL_SENDER_KIND = {"type": ["string", "null"], "enum": ["operator", "person", "bot", None]}
_RULE_PRIORITY = {"type": "integer", "minimum": 0, "maximum": 10000}

CHAT_ADMISSION = _object(
    {
        "channel_id": _ID,
        "chat_id": _ID,
        "admit_mode": _ADMIT_MODE,
        "sender_policy": _SENDER_POLICY,
        "allowed_senders": _array(_STR),
        "scope_cap_id": _NULL_STR,
        "ambient_min_conf": _CONFIDENCE,
        "ambient_rate_limit": _RATE_LIMIT,
        "updated_at": _TIME,
    },
    closed=True,
)

ROUTING_RULE = _object(
    {
        "id": _ID,
        "name": _ID,
        "enabled": _BOOL,
        "priority": _RULE_PRIORITY,
        "channel_id": _NULL_STR,
        "channel_type": _NULL_CHANNEL_TYPE,
        "chat_id": _NULL_STR,
        "chat_kind": _NULL_CHAT_KIND,
        "trigger_kind": _NULL_TRIGGER_KIND,
        "sender_kind": _NULL_SENDER_KIND,
        "text_regex": _NULL_STR,
        "action": _RULE_ACTION,
        "target_manager_id": _NULL_STR,
        "pool_manager_ids": _array(_STR),
        "created_at": _TIME,
        "updated_at": _TIME,
    },
    closed=True,
)

_RULE_MUTABLE_FIELDS = {
    "name": {"type": "string", "minLength": 1, "maxLength": 120},
    "enabled": _BOOL,
    "priority": _RULE_PRIORITY,
    "channel_id": _NULL_STR,
    "channel_type": _NULL_CHANNEL_TYPE,
    "chat_id": _NULL_STR,
    "chat_kind": _NULL_CHAT_KIND,
    "trigger_kind": _NULL_TRIGGER_KIND,
    "sender_kind": _NULL_SENDER_KIND,
    "text_regex": {"type": ["string", "null"], "maxLength": 256},
    "action": _RULE_ACTION,
    "target_manager_id": _NULL_STR,
    "pool_manager_ids": {"type": "array", "items": _ID, "maxItems": 20},
}

SIMULATE_RESULT = _object(
    {
        "action": {"type": "string", "enum": ["route", "ignore"]},
        "manager_id": _NULL_STR,
        "route_layer": _STR,
        "matched_rule_id": _NULL_STR,
        "matched_rule_name": _NULL_STR,
        "confidence": _NULL_NUMBER,
        "reason": _STR,
        "r0_eligible_ids": _array(_STR),
        "auto_pool_ids": _array(_STR),
        "effective_scope_id": _NULL_STR,
        "latency_ms": {"type": "number", "minimum": 0.0},
    },
    closed=True,
)

SCHEMAS = {
    "ChatAdmission": CHAT_ADMISSION,
    "RoutingRule": ROUTING_RULE,
    "RoutingSimulateResult": SIMULATE_RESULT,
}


def _op(name: str, summary: str, request: dict[str, Any], result: dict[str, Any], *, risk: str = "read") -> Operation:
    is_put = name == "channel_chat_admissions.put"
    return Operation(
        name,
        "POST",
        "/api/v1/" + name.replace(".", "/"),
        summary,
        summary,
        request,
        result,
        risk=risk,
        operator_only=True,
        confirms=is_put,
        level=ActionLevel.EXTERNAL if is_put else ActionLevel.INSIDE,
    )


OPERATIONS = (
    _op(
        "channel_chat_admissions.list",
        "List per-chat admission policies (decoupled from Manager bindings).",
        _object({"channel_id": _ID}, [], closed=True),
        _object({"admissions": _array(CHAT_ADMISSION)}, closed=True),
    ),
    _op(
        "channel_chat_admissions.put",
        "Create or update a chat's admission policy (admit_mode, sender_policy, scope_cap_id, ambient thresholds).",
        _object(
            {
                "channel_id": _ID,
                "chat_id": _ID,
                "admit_mode": _ADMIT_MODE,
                "sender_policy": _SENDER_POLICY,
                "allowed_senders": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "maxItems": 100,
                },
                "scope_cap_id": _NULL_STR,
                "ambient_min_conf": _CONFIDENCE,
                "ambient_rate_limit": _RATE_LIMIT,
                "stop_now": STOP_NOW,
            },
            ["channel_id", "chat_id"],
            closed=True,
        ),
        _object({"admission": CHAT_ADMISSION}, closed=True),
        risk="write",
    ),
    _op(
        "channel_chat_admissions.delete",
        "Remove a chat's explicit admission policy (reverts to channel default_admit_mode).",
        _object({"channel_id": _ID, "chat_id": _ID}, closed=True),
        _object({"channel_id": _ID, "chat_id": _ID, "deleted": _BOOL}, closed=True),
        risk="write",
    ),
    _op(
        "routing.simulate",
        "Dry-run the Global Message Router without writing to the database or starting any session.",
        _object(
            {
                "channel_id": _ID,
                "chat_id": _ID,
                "chat_kind": {"type": "string", "enum": ["direct", "group"]},
                "trigger_kind": {"type": "string", "enum": [k.value for k in TriggerKind]},
                "sender_id": _NULL_STR,
                "is_operator": _BOOL,
                "person": _BOOL,
                "text": _STR,
                "reply_refs": _array(_STR),
                "thread_id": _NULL_STR,
                "use_llm": _BOOL,
            },
            ["channel_id", "chat_id", "chat_kind", "trigger_kind", "text"],
            closed=True,
        ),
        SIMULATE_RESULT,
    ),
    _op(
        "routing_rules.list",
        "List deterministic R2 global routing rules ordered by (priority ASC, id ASC).",
        _object({"enabled_only": _BOOL, "channel_id": _ID}, [], closed=True),
        _object({"rules": _array(ROUTING_RULE)}, closed=True),
    ),
    _op(
        "routing_rules.create",
        "Create a deterministic R2 global routing rule (route_to, narrow_pool, or ignore).",
        _object({**_RULE_MUTABLE_FIELDS}, ["name", "action"], closed=True),
        _object({"rule": ROUTING_RULE}, closed=True),
        risk="write",
    ),
    _op(
        "routing_rules.update",
        "Update a deterministic R2 global routing rule.",
        _object({"rule_id": _ID, "fields": _object({**_RULE_MUTABLE_FIELDS}, [], closed=True)}, closed=True),
        _object({"rule": ROUTING_RULE}, closed=True),
        risk="write",
    ),
    _op(
        "routing_rules.delete",
        "Delete a deterministic R2 global routing rule.",
        _object({"rule_id": _ID}, closed=True),
        _object({"rule_id": _ID, "deleted": _BOOL}, closed=True),
        risk="write",
    ),
)
RESULTS: dict[str, Any] = {}


def _rule_view(row: rules_storage.RoutingRule) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "enabled": row["enabled"],
        "priority": row["priority"],
        "channel_id": row["channel_id"],
        "channel_type": row["channel_type"],
        "chat_id": row["chat_id"],
        "chat_kind": row["chat_kind"],
        "trigger_kind": row["trigger_kind"],
        "sender_kind": row["sender_kind"],
        "text_regex": row["text_regex"],
        "action": row["action"].value,
        "target_manager_id": row["target_manager_id"],
        "pool_manager_ids": list(row["pool_manager_ids"]),
        "created_at": row["created_at"].isoformat(),
        "updated_at": row["updated_at"].isoformat(),
    }


def _admission_view(row: admissions_storage.ChatAdmission) -> dict[str, Any]:
    return {
        "channel_id": row["channel_id"],
        "chat_id": row["chat_id"],
        "admit_mode": row["admit_mode"].value,
        "sender_policy": row["sender_policy"].value,
        "allowed_senders": list(row["allowed_senders"]),
        "scope_cap_id": row["scope_cap_id"],
        "ambient_min_conf": row["ambient_min_conf"],
        "ambient_rate_limit": row["ambient_rate_limit"],
        "updated_at": row["updated_at"].isoformat(),
    }


def _effective_scope_label(
    *,
    is_operator: bool,
    manager_scope_id: str | None,
    chat_scope_id: str | None,
    person: bool,
) -> str:
    if is_operator:
        return "full"
    if not person:
        return "chat_only"
    m_scope = manager_scope_id or "chat_only"
    c_scope = chat_scope_id or "chat_only"
    if m_scope == c_scope:
        return m_scope
    if "chat_only" in (m_scope, c_scope):
        return "chat_only"
    return f"{m_scope}&{c_scope}"


async def impact(
    server: Any,
    operation: Operation,
    arguments: dict[str, Any],
    principal: Any,
    headers: Any,
) -> str | None:
    if operation.operation_id != "channel_chat_admissions.put":
        return None
    if server._channels is None:
        raise OpError(ErrorCode.UNAVAILABLE, "live channel routing is not available")
    channel_id = arguments["channel_id"]
    chat_id = arguments["chat_id"]
    kind = bindings_storage._kind(channel_id)
    bindings_storage._chat_id(channel_id, chat_id)
    if kind == "telegram" and arguments.get("sender_policy") == AdmissionSenderPolicy.CHAT.value:
        raise OpError(ErrorCode.INVALID, "sender_policy: chat is only supported for Lark")
    async with get_pool().acquire() as conn:
        await bindings_storage._channel(channel_id, conn)
        previous = await admissions_storage.get_admission(channel_id, chat_id, pool=conn)
    prev_mode = previous["admit_mode"].value if previous is not None else AdmitMode.MENTION_ONLY.value
    prev_policy = previous["sender_policy"].value if previous is not None else AdmissionSenderPolicy.LISTED.value
    new_mode = arguments.get("admit_mode", prev_mode)
    new_policy = arguments.get("sender_policy", prev_policy)

    warnings: list[str] = []
    if new_mode == AdmitMode.AMBIENT.value and prev_mode != AdmitMode.AMBIENT.value:
        warnings.append(
            f"Enable ambient mode on chat {chat_id} ({channel_id})? "
            "Non-@mentioned group messages will be evaluated by the Global Router."
        )
    if new_policy == AdmissionSenderPolicy.CHAT.value and prev_policy != AdmissionSenderPolicy.CHAT.value:
        warnings.append(
            f"Open chat {chat_id} ({channel_id}) sender_policy to 'chat'? "
            "Anyone posting in this group will be admitted into Global Routing within its scope cap."
        )
    return " ".join(warnings) if warnings else None


def _snapshot_decision(snapshot: chat_routing.RoutingSnapshot, chat_id: str) -> chat_routing.RouteDecision:
    return snapshot.resolve(chat_id)


async def _simulate(server: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    started = time.monotonic()
    channel_id = arguments["channel_id"]
    chat_id = arguments["chat_id"]
    group = arguments["chat_kind"] == "group"
    trigger_kind = TriggerKind(arguments["trigger_kind"])
    sender_id = arguments.get("sender_id")
    is_operator = bool(arguments.get("is_operator", False))
    person = bool(arguments.get("person", True))
    text = arguments["text"]
    reply_refs = tuple(arguments.get("reply_refs") or ())
    thread_id = arguments.get("thread_id")
    use_llm = bool(arguments.get("use_llm", True))

    kind = bindings_storage._kind(channel_id)
    bindings_storage._chat_id(channel_id, chat_id)

    async with get_pool().acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        row = await bindings_storage._channel(channel_id, conn)
        channel_routing_mode = ChannelRoutingMode(row["routing_mode"])
        default_admit_mode = AdmitMode(row["default_admit_mode"])
        bound_only = bool(row["bound_chats_only"])
        bot_manager_id = str(row["manager_id"])
        binding = await conn.fetchrow(
            "SELECT manager_id, default_scope FROM manager_chat_bindings WHERE channel_id = $1 AND chat_id = $2",
            channel_id,
            chat_id,
        )
        admission = await admissions_storage.get_admission(channel_id, chat_id, pool=conn)
        all_managers = await chat_routing.load_all_manager_route_infos(pool=conn)
        active_rules = await chat_routing.load_active_routing_rules(pool=conn)

    # 1. Explicit legacy binding takes precedence (D9) unless unbound.
    if binding is not None:
        pool_ids = await bindings_storage.binding_pool_manager_ids(channel_id, chat_id)
        decision = _snapshot_decision(await chat_routing.load_snapshot(channel_id), chat_id)
        if group and trigger_kind is TriggerKind.AMBIENT and not chat_routing.admits_ambient_sender(
            decision, sender_id, bot=not person
        ):
            return {
                "action": "ignore",
                "manager_id": None,
                "route_layer": chat_routing.RouteLayer.SILENT.value,
                "matched_rule_id": None,
                "matched_rule_name": None,
                "confidence": None,
                "reason": (
                    "ambient_not_admitted"
                    if decision.admit_mode is not AdmitMode.AMBIENT
                    else "bot_sender_ambient_ignored"
                ),
                "r0_eligible_ids": list(pool_ids),
                "auto_pool_ids": list(pool_ids),
                "effective_scope_id": None,
                "latency_ms": round((time.monotonic() - started) * 1000.0, 1),
            }
        verdict_runner = getattr(server._channels, "route_with_verdict", None) if use_llm else None
        all_manager_map = {m.id: m for m in all_managers}

        async def _bound_managers(ids: Sequence[str]) -> Mapping[str, chat_routing.ManagerRouteInfo]:
            return {mid: all_manager_map[mid] for mid in ids if mid in all_manager_map}

        bound_outcome = await chat_routing.resolve_bound_route(
            channel_id=channel_id,
            channel_type=kind,
            chat_id=chat_id,
            decision=decision,
            text=text,
            sender_id=sender_id,
            group=group,
            trigger_kind=trigger_kind,
            person=person,
            reply_refs=reply_refs,
            thread_id=thread_id,
            is_operator_override=is_operator,
            managers_loader=_bound_managers,
            rules=active_rules,
            verdict_runner=verdict_runner,
            ambient_rate_limiter=None,
            event_recorder=None,
            emit_log=False,
        )
        if bound_outcome is not None:
            eff_scope = (
                ("full" if is_operator else (binding["default_scope"] or "chat_only"))
                if bound_outcome.action is chat_routing.RouteOutcomeAction.ROUTE
                else None
            )
            return {
                "action": bound_outcome.action.value,
                "manager_id": bound_outcome.manager_id,
                "route_layer": bound_outcome.route_layer.value,
                "matched_rule_id": bound_outcome.matched_rule_id,
                "matched_rule_name": bound_outcome.matched_rule_name,
                "confidence": bound_outcome.confidence,
                "reason": bound_outcome.reason,
                "r0_eligible_ids": list(bound_outcome.r0_eligible_ids),
                "auto_pool_ids": list(bound_outcome.auto_pool_ids),
                "effective_scope_id": eff_scope,
                "latency_ms": round((time.monotonic() - started) * 1000.0, 1),
            }
        if len(decision.pool) > 1:
            llm_runner = server._channels.route_with_llm if (use_llm and server._channels is not None) else None
            resolved = await chat_routing.resolve_message_route(
                channel_id=channel_id,
                channel_type=kind,
                chat_id=chat_id,
                decision=decision,
                text=text,
                sender_id=sender_id,
                group=group,
                person=person,
                reply_refs=reply_refs,
                thread_id=thread_id,
                operator_id=sender_id if is_operator else None,
                router_runner=llm_runner,
            )
            chosen_id = resolved.manager_id
            layer = resolved.route_layer.value
            eff_scope = "full" if is_operator else (binding["default_scope"] or "chat_only")
        else:
            chosen_id = str(binding["manager_id"])
            layer = chat_routing.RouteLayer.SINGLE_POOL.value
            eff_scope = "full" if is_operator else (binding["default_scope"] or "chat_only")
        return {
            "action": "route",
            "manager_id": chosen_id,
            "route_layer": layer,
            "matched_rule_id": None,
            "matched_rule_name": None,
            "confidence": None,
            "reason": "explicit_binding",
            "r0_eligible_ids": list(pool_ids),
            "auto_pool_ids": list(pool_ids),
            "effective_scope_id": eff_scope,
            "latency_ms": round((time.monotonic() - started) * 1000.0, 1),
        }

    # 2. Legacy bot channel without explicit binding.
    if channel_routing_mode is ChannelRoutingMode.LEGACY_BOT:
        if bound_only:
            return {
                "action": "ignore",
                "manager_id": None,
                "route_layer": chat_routing.RouteLayer.SILENT.value,
                "matched_rule_id": None,
                "matched_rule_name": None,
                "confidence": None,
                "reason": "only_bound_chats",
                "r0_eligible_ids": [],
                "auto_pool_ids": [],
                "effective_scope_id": None,
                "latency_ms": round((time.monotonic() - started) * 1000.0, 1),
            }
        return {
            "action": "route",
            "manager_id": bot_manager_id,
            "route_layer": chat_routing.RouteLayer.BOT_MANAGER.value,
            "matched_rule_id": None,
            "matched_rule_name": None,
            "confidence": None,
            "reason": "legacy_bot",
            "r0_eligible_ids": [bot_manager_id],
            "auto_pool_ids": [bot_manager_id],
            "effective_scope_id": "full" if is_operator else "chat_only",
            "latency_ms": round((time.monotonic() - started) * 1000.0, 1),
        }

    # 3. Global Router channel: check admission gate first, then run R0-R4 dry-run.
    eff_admit = admission["admit_mode"] if admission is not None else (
        AdmitMode.OFF if bound_only else default_admit_mode
    )
    if eff_admit is AdmitMode.OFF:
        return {
            "action": "ignore",
            "manager_id": None,
            "route_layer": chat_routing.RouteLayer.SILENT.value,
            "matched_rule_id": None,
            "matched_rule_name": None,
            "confidence": None,
            "reason": "admit_mode_off",
            "r0_eligible_ids": [],
            "auto_pool_ids": [],
            "effective_scope_id": None,
            "latency_ms": round((time.monotonic() - started) * 1000.0, 1),
        }
    eff_senders = frozenset(admission["allowed_senders"]) if admission is not None else frozenset()
    sim_decision = chat_routing.RouteDecision(
        chat_routing.RouteAction.ADMIT,
        bot_manager_id,
        senders=eff_senders,
        admit_mode=eff_admit,
    )
    if group and trigger_kind is TriggerKind.AMBIENT and not chat_routing.admits_ambient_sender(
        sim_decision, sender_id, bot=not person
    ):
        return {
            "action": "ignore",
            "manager_id": None,
            "route_layer": chat_routing.RouteLayer.SILENT.value,
            "matched_rule_id": None,
            "matched_rule_name": None,
            "confidence": None,
            "reason": "ambient_not_admitted" if eff_admit is not AdmitMode.AMBIENT else "bot_sender_ambient_ignored",
            "r0_eligible_ids": [],
            "auto_pool_ids": [],
            "effective_scope_id": None,
            "latency_ms": round((time.monotonic() - started) * 1000.0, 1),
        }

    verdict_runner = getattr(server._channels, "route_with_verdict", None) if use_llm else None

    async def _managers() -> list[chat_routing.ManagerRouteInfo]:
        return all_managers

    outcome = await chat_routing.resolve_global_route(
        channel_id=channel_id,
        channel_type=kind,
        chat_id=chat_id,
        text=text,
        sender_id=sender_id,
        group=group,
        trigger_kind=trigger_kind,
        person=person,
        reply_refs=reply_refs,
        thread_id=thread_id,
        is_operator_override=is_operator,
        default_manager_id=bot_manager_id,
        ambient_min_conf=(
            admission["ambient_min_conf"] if admission is not None else admissions_storage.DEFAULT_AMBIENT_MIN_CONF
        ),
        ambient_rate_limit=(
            admission["ambient_rate_limit"]
            if admission is not None
            else admissions_storage.DEFAULT_AMBIENT_RATE_LIMIT
        ),
        all_managers_loader=_managers,
        rules=active_rules,
        verdict_runner=verdict_runner,
        ambient_rate_limiter=None,  # Dry-run never consumes live rate-limit tokens.
        event_recorder=None,  # Dry-run NEVER writes to chat_routing_events.
        emit_log=False,
    )
    info_by_id = {m.id: m for m in all_managers}
    effective_scope_id: str | None = None
    if outcome.action is chat_routing.RouteOutcomeAction.ROUTE and outcome.manager_id is not None:
        chosen_info = info_by_id.get(outcome.manager_id)
        effective_scope_id = _effective_scope_label(
            is_operator=is_operator,
            manager_scope_id=chosen_info.default_scope_id if chosen_info is not None else None,
            chat_scope_id=admission["scope_cap_id"] if admission is not None else None,
            person=person,
        )
    return {
        "action": outcome.action.value,
        "manager_id": outcome.manager_id,
        "route_layer": outcome.route_layer.value,
        "matched_rule_id": outcome.matched_rule_id,
        "matched_rule_name": outcome.matched_rule_name,
        "confidence": outcome.confidence,
        "reason": outcome.reason,
        "r0_eligible_ids": list(outcome.r0_eligible_ids),
        "auto_pool_ids": list(outcome.auto_pool_ids),
        "effective_scope_id": effective_scope_id,
        "latency_ms": round((time.monotonic() - started) * 1000.0, 1),
    }


async def run(
    server: Any,
    operation: Operation,
    arguments: dict[str, Any],
    principal: Any,
    headers: Any,
) -> dict[str, Any]:
    name = operation.operation_id
    if name in ("channel_chat_admissions.put", "channel_chat_admissions.delete") and server._channels is None:
        raise OpError(ErrorCode.UNAVAILABLE, "live channel routing is not available")
    try:
        if name.startswith("channel_chat_admissions.") or name == "routing.simulate":
            if "channel_id" in arguments:
                bindings_storage._kind(arguments["channel_id"])
            if "chat_id" in arguments:
                bindings_storage._chat_id(arguments["channel_id"], arguments["chat_id"])
        if name == "channel_chat_admissions.list":
            rows = await admissions_storage.list_admissions(arguments.get("channel_id"))
            return {"admissions": [_admission_view(row) for row in rows]}
        if name == "channel_chat_admissions.put":
            kwargs: dict[str, Any] = {
                key: value
                for key, value in arguments.items()
                if key not in ("channel_id", "chat_id", "stop_now")
            }
            _, stored = await chat_routing.put_chat_admission(
                arguments["channel_id"],
                arguments["chat_id"],
                registry=server._channels,
                principal_kind=principal.kind,
                **kwargs,
            )
            return {"admission": _admission_view(stored)}
        if name == "channel_chat_admissions.delete":
            deleted = await chat_routing.delete_chat_admission(
                arguments["channel_id"],
                arguments["chat_id"],
                registry=server._channels,
                principal_kind=principal.kind,
            )
            return {"channel_id": arguments["channel_id"], "chat_id": arguments["chat_id"], "deleted": deleted}
        if name == "routing.simulate":
            return await _simulate(server, arguments)
        if name == "routing_rules.list":
            rows = await rules_storage.list_rules(
                enabled_only=bool(arguments.get("enabled_only", False)),
                channel_id=arguments.get("channel_id"),
            )
            return {"rules": [_rule_view(row) for row in rows]}
        if name == "routing_rules.create":
            created = await rules_storage.create_rule(**arguments)
            invalidate = getattr(server._channels, "invalidate_routing_rules", None)
            if callable(invalidate):
                invalidate()
            return {"rule": _rule_view(created)}
        if name == "routing_rules.update":
            updated = await rules_storage.update_rule(arguments["rule_id"], arguments["fields"])
            if updated is None:
                raise OpError(ErrorCode.NOT_FOUND, "routing rule not found")
            invalidate = getattr(server._channels, "invalidate_routing_rules", None)
            if callable(invalidate):
                invalidate()
            return {"rule": _rule_view(updated)}
        if name == "routing_rules.delete":
            deleted = await rules_storage.delete_rule(arguments["rule_id"])
            if deleted:
                invalidate = getattr(server._channels, "invalidate_routing_rules", None)
                if callable(invalidate):
                    invalidate()
            return {"rule_id": arguments["rule_id"], "deleted": deleted}
        raise OpError(ErrorCode.NOT_FOUND, f"unknown operation {name!r}")
    except OpError:
        raise
    except LookupError as exc:
        raise OpError(ErrorCode.NOT_FOUND, str(exc) or "resource not found") from None
    except AllowlistError as exc:
        raise OpError(ErrorCode.INVALID, f"allowed_senders: {exc}") from None
    except ValueError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None
