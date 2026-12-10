"""Process-local native ingress routing; only these service writes activate live changes.

A service registry activates the committed snapshot. Without one, helpers persist
choices for the next startup only. Direct SQL and sharing a live bot across servers
are not invalidation APIs. No egress caller should resolve a chat again.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

from ...db import chat_bindings as storage
from ...db.chat_bindings import PoolAccessScope, SenderPolicy
from ...db.channel_configs import BUILTIN_CHANNEL_IDS
from ...db.connection import get_pool
from ..chat_router_role import RouterCandidate
from ..message import channel_thread_id
from . import allowlist

if TYPE_CHECKING:
    from .registry import ChannelRegistry

logger = logging.getLogger(__name__)

_TAG_HASH_RE = re.compile(r"^\s*#([A-Za-z0-9_\u4e00-\u9fff-]+)(?:\s+([\s\S]*)|$)")
_TAG_AS_RE = re.compile(r"^\s*/as\s+#?([A-Za-z0-9_\u4e00-\u9fff-]+)(?:\s+([\s\S]*)|$)", re.IGNORECASE)


def boundary_log(log: logging.Logger, event: str, **fields: Any) -> None:
    """Keep observability outside the decision, even if a logging handler fails."""
    try:
        log.info(event + " %s", " ".join(f"{key}={value}" for key, value in fields.items()), extra=fields)
    except Exception:
        pass


def log_route(log: logging.Logger, channel_id: str, chat_id: str, route: RouteDecision,
              *, reason: str | None = None, outcome: str = "admitted", via_chat_senders: bool = False,
              route_layer: RouteLayer | None = None, pool_size: int | None = None,
              router_latency_ms: float | None = None) -> None:
    silent = route.action is RouteAction.SILENT
    layer = route_layer or route.route_layer
    boundary_log(log, "chat_route", channel_id=channel_id, chat_id=chat_id,
                 manager_id=None if silent else route.manager_id, action=route.action.value,
                 reason=reason or ("only_bound_chats" if silent else "explicit_binding" if route.explicit else "bot_manager"),
                 outcome="silenced" if silent else outcome,
                 **({"sender_list": "chat_binding"} if via_chat_senders else {}),
                 **({"sender_policy": "chat"} if route.sender_policy is SenderPolicy.CHAT else {}),
                 **({"route_layer": layer.value} if layer is not None else {}),
                 **({"pool_size": pool_size} if pool_size is not None else {}),
                 **({"router_latency_ms": router_latency_ms} if router_latency_ms is not None else {}))


def log_refusal(log: logging.Logger, operation: Any, principal: Any, reason: str) -> None:
    if operation is not None and operation.operation_id in (
            "manager_chat_bindings.put", "manager_chat_bindings.delete", "channel_chats.set_policy"):
        boundary_log(log, "chat_routing_write", action=operation.operation_id,
                     principal_kind=principal.kind, outcome="refused", reason=reason)


class RouteAction(StrEnum):
    ADMIT = "admit"
    SILENT = "silent"


class RouteLayer(StrEnum):
    BOT_MANAGER = "bot_manager"
    EXPLICIT_TAG = "explicit_tag"
    THREAD_AFFINITY = "thread_affinity"
    STOP_ACTIVE = "stop_active"
    SINGLE_POOL = "single_pool"
    INTENT_ROUTER = "intent_router"
    FALLBACK_DEFAULT = "fallback_default"
    SILENT = "silent"


@dataclass(frozen=True)
class PoolMember:
    manager_id: str
    access_scope: PoolAccessScope = PoolAccessScope.ALL_ADMITTED
    priority: int = 100
    is_default: bool = False


@dataclass(frozen=True)
class ManagerRouteInfo:
    id: str
    name: str
    description: str = ""
    routing_aliases: tuple[str, ...] = ()
    routing_hint: str = ""
    enabled: bool = True
    deleted: bool = False


@dataclass(frozen=True)
class ResolvedRoute:
    manager_id: str
    route_layer: RouteLayer
    text: str
    pool_size: int = 1
    router_latency_ms: float | None = None


@dataclass(frozen=True)
class RouteDecision:
    action: RouteAction
    manager_id: str
    explicit: bool = False
    senders: frozenset[str] = frozenset()
    sender_policy: SenderPolicy = SenderPolicy.LISTED
    pool: tuple[PoolMember, ...] = ()
    route_layer: RouteLayer | None = None


ChatResolver = Callable[[str, str], RouteDecision]
ChatStop = Callable[..., Awaitable[Any]]


def _pool_tuple(primary_manager_id: str, pool_managers: Sequence[Mapping[str, Any]]) -> tuple[PoolMember, ...]:
    members: list[PoolMember] = [
        PoolMember(primary_manager_id, PoolAccessScope.ALL_ADMITTED, 0, is_default=True)
    ]
    seen = {primary_manager_id}
    for pm in pool_managers:
        mid = str(pm["manager_id"])
        if mid in seen:
            continue
        seen.add(mid)
        members.append(
            PoolMember(
                manager_id=mid,
                access_scope=PoolAccessScope(pm.get("access_scope", PoolAccessScope.ALL_ADMITTED.value)),
                priority=int(pm.get("priority", 100)),
                is_default=False,
            )
        )
    return tuple(members)


@dataclass(frozen=True)
class RoutingSnapshot:
    channel_id: str
    bot_manager_id: str
    bound_only: bool
    bindings: Mapping[str, str]
    senders: Mapping[str, frozenset[str]] = field(default_factory=dict)
    sender_policies: Mapping[str, SenderPolicy] = field(default_factory=dict)
    pools: Mapping[str, tuple[PoolMember, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.bound_only, bool):
            raise ValueError("bound_only must be a boolean")
        channel_thread_id(self.channel_id, "1", self.bot_manager_id, self.bot_manager_id)
        bindings = dict(self.bindings)
        for chat_id, manager_id in bindings.items():
            channel_thread_id(self.channel_id, chat_id, manager_id, self.bot_manager_id)
        senders = {}
        for chat_id, ids in self.senders.items():
            if chat_id not in bindings:
                raise ValueError("extra senders require an explicit chat binding")
            if frozen := frozenset(ids):
                senders[chat_id] = frozen
        policies = {}
        for chat_id, policy in self.sender_policies.items():
            if chat_id not in bindings:
                raise ValueError("sender policies require an explicit chat binding")
            policy = SenderPolicy(policy)
            if policy is SenderPolicy.CHAT:
                if storage._kind(self.channel_id) == "telegram":
                    raise ValueError("chat sender policy is only supported for Lark")
                policies[chat_id] = policy
        pools: dict[str, tuple[PoolMember, ...]] = {}
        for chat_id, members in self.pools.items():
            if chat_id not in bindings:
                raise ValueError("manager pools require an explicit chat binding")
            primary = bindings[chat_id]
            ordered: list[PoolMember] = [
                PoolMember(primary, PoolAccessScope.ALL_ADMITTED, 0, is_default=True)
            ]
            seen = {primary}
            for member in members:
                channel_thread_id(self.channel_id, chat_id, member.manager_id, self.bot_manager_id)
                if member.manager_id in seen:
                    continue
                seen.add(member.manager_id)
                ordered.append(
                    PoolMember(
                        manager_id=member.manager_id,
                        access_scope=PoolAccessScope(member.access_scope),
                        priority=member.priority,
                        is_default=False,
                    )
                )
            if len(ordered) > 1:
                pools[chat_id] = tuple(ordered)
        object.__setattr__(self, "sender_policies", MappingProxyType(policies))
        object.__setattr__(self, "bindings", MappingProxyType(bindings))
        object.__setattr__(self, "senders", MappingProxyType(senders))
        object.__setattr__(self, "pools", MappingProxyType(pools))

    @classmethod
    def from_storage(cls, row: storage.RoutingSnapshot) -> RoutingSnapshot:
        return cls(
            row["channel_id"],
            row["manager_id"],
            row["bound_chats_only"],
            {item["chat_id"]: item["manager_id"] for item in row["bindings"]},
            {item["chat_id"]: frozenset(item["allowed_senders"]) for item in row["bindings"]},
            {item["chat_id"]: SenderPolicy(item.get("sender_policy", "listed")) for item in row["bindings"]},
            {item["chat_id"]: _pool_tuple(item["manager_id"], item.get("pool_managers") or ()) for item in row["bindings"]},
        )

    def resolve(self, chat_id: str) -> RouteDecision:
        target = self.bindings.get(chat_id)
        pool = self.pools.get(chat_id, ()) if target is not None else ()
        return RouteDecision(
            RouteAction.SILENT if target is None and self.bound_only else RouteAction.ADMIT,
            target if target is not None else self.bot_manager_id,
            target is not None,
            senders=self.senders.get(chat_id, frozenset()),
            sender_policy=self.sender_policies.get(chat_id, SenderPolicy.LISTED),
            pool=pool,
        )


async def load_snapshot(channel_id: str, *, pool: Any = None) -> RoutingSnapshot:
    async with (pool or get_pool()).acquire() as conn, conn.transaction():
        return RoutingSnapshot.from_storage(await storage.routing_snapshot(channel_id, conn=conn))


async def observe_chat(channel_id: str, chat_id: str, *, suppressed: bool, name: str | None = None) -> None:
    try:
        await storage.record_seen(channel_id, chat_id, name, suppressed=suppressed)
    except Exception:
        # Observation can neither expose suppressed input nor lose accepted input.
        logger.warning("could not observe chat metadata for bot %s", channel_id, exc_info=True)


async def _commit_publish(transaction: Any, registry: ChannelRegistry | None,
                          snapshot: RoutingSnapshot, committed: Callable[[], None] | None = None) -> None:
    """Shield only commit + reference swap; drain even repeated caller cancellation."""
    async def finish() -> None:
        await transaction.commit()
        if registry is not None:
            registry.bindings_changed(snapshot.channel_id, snapshot)
        if committed is not None:
            committed()

    task = asyncio.create_task(finish())
    cancelled = False
    while True:
        try:
            await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            cancelled = True
            if task.done():
                task.result()
                break
    if cancelled:
        raise asyncio.CancelledError


# Server-less helpers serialize with each other but do not claim live activation.
_offline_locks: dict[str, asyncio.Lock] = {}


async def _mutate(channel_id: str, change: Callable[..., Awaitable[Any]],
                  update: Callable[[RoutingSnapshot], RoutingSnapshot], *,
                  registry: ChannelRegistry | None, pool: Any, action: str, principal_kind: Literal["client", "operator"],
                  chat_id: str | None = None) -> tuple[RoutingSnapshot, Any]:
    lock = registry.mutation_lock(channel_id) if registry is not None else _offline_locks.setdefault(channel_id, asyncio.Lock())
    async with lock, (pool or get_pool()).acquire() as conn:
        transaction = conn.transaction()
        await transaction.start()
        before: RoutingSnapshot

        async def capture() -> None:
            nonlocal before
            # Move the existing snapshot read before the write, after its normal locks.
            before = RoutingSnapshot.from_storage(await storage.routing_snapshot(channel_id, conn=conn))

        try:
            result = await change(conn, capture)
            snapshot = update(before)
        except BaseException:
            await transaction.rollback()
            raise

        def committed() -> None:
            values = ({"old_manager_id": before.bindings.get(chat_id), "new_manager_id": snapshot.bindings.get(chat_id)}
                      if chat_id is not None else
                      {"old_bound_chats_only": before.bound_only, "new_bound_chats_only": snapshot.bound_only})
            if chat_id is not None:
                old_policy = before.sender_policies.get(chat_id, SenderPolicy.LISTED)
                new_policy = snapshot.sender_policies.get(chat_id, SenderPolicy.LISTED)
                if old_policy != new_policy:
                    values.update(old_sender_policy=old_policy.value, new_sender_policy=new_policy.value)
            if action == "manager_chat_bindings.put":
                old_count, new_count = len(before.senders.get(chat_id, ())), len(snapshot.senders.get(chat_id, ()))
                if old_count or new_count:
                    values.update(old_sender_count=old_count, new_sender_count=new_count)
            boundary_log(logger, "chat_routing_write", channel_id=channel_id, chat_id=chat_id,
                         action=action, principal_kind=principal_kind, outcome="committed", **values)

        await _commit_publish(transaction, registry, snapshot, committed)
        return snapshot, result


async def bind_chat(channel_id: str, chat_id: str, manager_id: str, *,
                    registry: ChannelRegistry | None = None, pool: Any = None, principal_kind: Literal["client", "operator"] = "operator",
                    readback: Callable[[Any], Awaitable[None]] | None = None,
                    allowed_senders: Sequence[str] | None = None,
                    sender_policy: SenderPolicy | str | None = None,
                    default_scope: object | None | str = storage._KEEP,
                    pool_managers: Sequence[Mapping[str, Any]] | object = storage._KEEP,
                    expected_manager_revision: int | None = None,
                    expected_manager_revisions: Mapping[str, int] | None = None) -> RoutingSnapshot:
    """Capture any response under the same lock as the write, before commit/publication."""
    ids = (list(allowlist.sender_ids(storage._kind(channel_id), list(allowed_senders)))
           if allowed_senders is not None else None)
    stored: storage.ChatBinding

    async def change(conn: Any, capture: Any) -> None:
        nonlocal stored
        stored = await storage.put_binding(channel_id, chat_id, manager_id, conn=conn, before_write=capture,
                                           allowed_senders=ids, sender_policy=sender_policy,
                                           default_scope=default_scope, pool_managers=pool_managers,
                                           expected_manager_revision=expected_manager_revision,
                                           expected_manager_revisions=expected_manager_revisions)
        if readback is not None:
            await readback(conn)

    snapshot, _ = await _mutate(channel_id, change,
        lambda old: replace(old, bindings={**old.bindings, chat_id: manager_id},
            senders={**{k: v for k, v in old.senders.items() if k != chat_id},
                     chat_id: frozenset(stored["allowed_senders"])},
            sender_policies={**{k: v for k, v in old.sender_policies.items() if k != chat_id},
                             chat_id: SenderPolicy(stored["sender_policy"])},
            pools={**{k: v for k, v in old.pools.items() if k != chat_id},
                   chat_id: _pool_tuple(manager_id, stored.get("pool_managers") or ())}), registry=registry, pool=pool,
        action="manager_chat_bindings.put", principal_kind=principal_kind, chat_id=chat_id)
    return snapshot


async def unbind_chat(channel_id: str, chat_id: str, *,
                      registry: ChannelRegistry | None = None, pool: Any = None, principal_kind: Literal["client", "operator"] = "operator") -> bool:
    _, deleted = await _mutate(channel_id,
        lambda conn, capture: storage.delete_binding(channel_id, chat_id, conn=conn, before_write=capture),
        lambda old: replace(old, bindings={key: value for key, value in old.bindings.items() if key != chat_id},
                            senders={key: value for key, value in old.senders.items() if key != chat_id},
                            sender_policies={key: value for key, value in old.sender_policies.items() if key != chat_id},
                            pools={key: value for key, value in old.pools.items() if key != chat_id}),
        registry=registry, pool=pool, action="manager_chat_bindings.delete", principal_kind=principal_kind, chat_id=chat_id)
    return deleted


async def set_chat_policy(channel_id: str, bound_only: bool, *,
                           registry: ChannelRegistry | None = None, pool: Any = None, principal_kind: Literal["client", "operator"] = "operator") -> RoutingSnapshot:
    snapshot, _ = await _mutate(channel_id,
        lambda conn, capture: storage.set_bound_chats_only(channel_id, bound_only, conn=conn, before_write=capture),
        lambda old: replace(old, bound_only=bound_only), registry=registry, pool=pool,
        action="channel_chats.set_policy", principal_kind=principal_kind)
    return snapshot


async def remove_bot_with_routing(channel_id: str, *, principal_kind: Literal["client", "operator"] = "operator",
                                   refuse_if_routed: bool = False,
                                   registry: ChannelRegistry | None = None, pool: Any = None,
                                   ) -> Literal["deleted", "missing", "builtin", "has_bindings"]:
    """Delete under the mutation lock, preserving the running adapter's owner/policy.

    The optional client guard and cascade delete share the locked bot transaction.
    Correlations and old task delivery remain usable until the adapter restarts.
    """
    if principal_kind not in ("client", "operator"):
        raise ValueError("unknown principal kind")
    refuse_if_routed = refuse_if_routed or principal_kind == "client"
    if channel_id in BUILTIN_CHANNEL_IDS:
        return "builtin"
    lock = registry.mutation_lock(channel_id) if registry is not None else _offline_locks.setdefault(channel_id, asyncio.Lock())
    async with lock, (pool or get_pool()).acquire() as conn:
        transaction = conn.transaction()
        await transaction.start()
        try:
            row = await conn.fetchrow("SELECT manager_id, bound_chats_only FROM channel_configs "
                                      "WHERE channel_id = $1 FOR UPDATE", channel_id)
            if row is None:
                await transaction.rollback()
                return "missing"
            if refuse_if_routed and (row["bound_chats_only"] or await conn.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM manager_chat_bindings WHERE channel_id = $1)", channel_id)):
                await transaction.rollback()
                return "has_bindings"
            snapshot = RoutingSnapshot(channel_id, row["manager_id"], row["bound_chats_only"], {})
            await conn.execute("DELETE FROM channel_configs WHERE channel_id = $1", channel_id)
            await conn.execute("DELETE FROM channel_rejected_senders WHERE channel_id = $1", channel_id)
        except BaseException:
            await transaction.rollback()
            raise
        await _commit_publish(transaction, registry, snapshot)
    return "deleted"


def parse_explicit_tag(
    text: str,
    candidates: Sequence[ManagerRouteInfo],
) -> tuple[ManagerRouteInfo, str] | None:
    """Match a leading ``#alias`` or ``/as <alias>`` directive against eligible candidate Managers."""
    if not text or not candidates:
        return None
    match = _TAG_AS_RE.match(text) or _TAG_HASH_RE.match(text)
    if match is None:
        return None
    token = match.group(1).strip().lower()
    remainder = (match.group(2) or "").strip()
    # 1. Exact routing alias match (case-insensitive)
    for item in candidates:
        if any(alias.lower() == token for alias in item.routing_aliases):
            return item, remainder
    # 2. Exact Manager ID or short key (without "manager-")
    for item in candidates:
        short_key = item.id.removeprefix("manager-")
        if item.id.lower() == token or short_key.lower() == token:
            return item, remainder
    # 3. Unique exact display name match (case-insensitive)
    name_matches = [item for item in candidates if " ".join(item.name.split()).lower() == token]
    if len(name_matches) == 1:
        return name_matches[0], remainder
    return None


def format_multi_manager_reply(text: str, manager_name: str, *, multi_manager: bool) -> str:
    """Attribute outbound replies with ``【Manager Name】`` only in multi-manager chats."""
    if not multi_manager or not manager_name or not text:
        return text
    prefix = f"【{manager_name}】"
    if text.startswith(prefix):
        return text
    if "\n" not in text and len(text) < 80:
        return f"{prefix} {text}"
    return f"{prefix}\n{text}"


async def load_manager_route_infos(
    manager_ids: Sequence[str],
    *,
    pool: Any = None,
) -> dict[str, ManagerRouteInfo]:
    """Load Manager routing metadata for the requested IDs from PostgreSQL."""
    if not manager_ids:
        return {}
    rows = await (pool or get_pool()).fetch(
        "SELECT id, name, description, routing_aliases, routing_hint, enabled, deleted_at "
        "FROM managers WHERE id = ANY($1::text[])",
        list(dict.fromkeys(manager_ids)),
    )
    return {
        row["id"]: ManagerRouteInfo(
            id=row["id"],
            name=row["name"],
            description=row["description"] or "",
            routing_aliases=tuple(row["routing_aliases"] or ()),
            routing_hint=row["routing_hint"] or "",
            enabled=bool(row["enabled"]),
            deleted=row["deleted_at"] is not None,
        )
        for row in rows
    }


async def _default_gate_manager_lookup(
    channel_id: str,
    channel_type: str,
    chat_id: str,
    reply_refs: Sequence[str],
) -> str | None:
    if not reply_refs:
        return None
    from ...db import user_gates

    try:
        gate = await user_gates.find_reference(channel_type, chat_id, reply_refs, channel_id=channel_id)
        if gate is None or not gate.get("task_id"):
            return None
        return await get_pool().fetchval("SELECT manager_id FROM tasks WHERE id = $1", gate["task_id"])
    except Exception:
        logger.debug("could not resolve gate manager ownership for %s/%s", channel_id, chat_id, exc_info=True)
        return None


async def record_message_route_safe(
    channel_id: str,
    message_id: str,
    chat_id: str,
    manager_id: str,
    *,
    direction: str,
    route_layer: str,
    thread_id: str | None = None,
    pool: Any = None,
) -> None:
    """Best-effort write to ``chat_message_routes``; never fails message ingress or egress."""
    if not message_id or not chat_id:
        return
    try:
        await storage.record_message_route(
            channel_id,
            message_id,
            chat_id,
            manager_id,
            direction=direction,
            route_layer=route_layer,
            thread_id=thread_id,
            pool=pool,
        )
    except Exception:
        logger.warning("could not persist chat_message_routes for %s/%s", channel_id, message_id, exc_info=True)


async def resolve_message_route(
    *,
    channel_id: str,
    channel_type: str,
    chat_id: str,
    decision: RouteDecision,
    text: str,
    sender_id: str | None,
    group: bool,
    person: bool = True,
    reply_refs: Sequence[str] = (),
    thread_id: str | None = None,
    operator_id: str | None = None,
    managers_loader: Callable[[Sequence[str]], Awaitable[Mapping[str, ManagerRouteInfo]]] | None = None,
    route_lookup: Callable[..., Awaitable[str | None]] | None = None,
    gate_lookup: Callable[..., Awaitable[str | None]] | None = None,
    manager_running: Callable[[str], bool] | None = None,
    router_runner: Callable[[Sequence[RouterCandidate], str], Awaitable[str | None]] | None = None,
) -> ResolvedRoute:
    """Resolve the target Manager for one admitted message using the L1-L4 hybrid routing pipeline.

    Hard ``operator_only`` filtering runs BEFORE all 4 layers so non-operator senders can never reach
    an ``operator_only`` pool Manager via L1 thread affinity, L2 explicit tags, or L4 LLM routing.
    """
    from .. import operator_identity
    from ..tiers.manager import is_stop_command

    raw_pool = decision.pool or (
        PoolMember(decision.manager_id, PoolAccessScope.ALL_ADMITTED, 0, is_default=True),
    )
    default_manager_id = decision.manager_id
    if len(raw_pool) <= 1:
        return ResolvedRoute(default_manager_id, RouteLayer.SINGLE_POOL, text, pool_size=len(raw_pool))

    if group:
        sender_is_op = (
            operator_identity.group_sender(
                channel=channel_type,
                sender=sender_id,
                operator_id=operator_id,
                person=person,
            )
            is operator_identity.GroupSender.OPERATOR
        )
    else:
        sender_is_op = operator_identity.is_operator(
            channel=channel_type,
            group=False,
            sender=sender_id,
            client_id=None,
            operator_id=operator_id,
        )

    allowed_members = tuple(
        member
        for member in raw_pool
        if member.is_default or member.access_scope is PoolAccessScope.ALL_ADMITTED or sender_is_op
    )
    loader = managers_loader or load_manager_route_infos
    try:
        info_map = await loader([member.manager_id for member in allowed_members])
    except Exception:
        logger.warning("could not load manager route metadata for %s/%s; falling back to default", channel_id, chat_id,
                       exc_info=True)
        return ResolvedRoute(default_manager_id, RouteLayer.FALLBACK_DEFAULT, text, pool_size=len(allowed_members))

    eligible_members = tuple(
        member
        for member in allowed_members
        if member.is_default
        or (
            member.manager_id in info_map
            and info_map[member.manager_id].enabled
            and not info_map[member.manager_id].deleted
        )
    )
    eligible_ids = {member.manager_id for member in eligible_members}
    eligible_infos = tuple(
        info_map.get(member.manager_id, ManagerRouteInfo(id=member.manager_id, name=member.manager_id))
        for member in eligible_members
    )
    pool_size = len(eligible_members)

    # L2: Explicit #alias or /as <alias> directive (explicitly overrides L1 thread affinity).
    if matched := parse_explicit_tag(text, eligible_infos):
        target_info, remainder = matched
        routed_text = remainder if remainder else text
        boundary_log(logger, "chat_route_pool", channel_id=channel_id, chat_id=chat_id,
                     manager_id=target_info.id, route_layer=RouteLayer.EXPLICIT_TAG.value, pool_size=pool_size)
        return ResolvedRoute(target_info.id, RouteLayer.EXPLICIT_TAG, routed_text, pool_size=pool_size)

    # L1: Thread & reply affinity via chat_message_routes, then user_gates ownership.
    cleaned_refs = tuple(ref for ref in reply_refs if isinstance(ref, str) and ref.strip())
    if cleaned_refs or (isinstance(thread_id, str) and thread_id.strip()):
        lookup = route_lookup or storage.lookup_message_route
        try:
            owner = await lookup(channel_id, chat_id, message_ids=cleaned_refs, thread_id=thread_id)
        except Exception:
            logger.warning("chat_message_routes lookup failed for %s/%s", channel_id, chat_id, exc_info=True)
            owner = None
        if owner in eligible_ids:
            boundary_log(logger, "chat_route_pool", channel_id=channel_id, chat_id=chat_id,
                         manager_id=owner, route_layer=RouteLayer.THREAD_AFFINITY.value, pool_size=pool_size)
            return ResolvedRoute(owner, RouteLayer.THREAD_AFFINITY, text, pool_size=pool_size)
        if cleaned_refs:
            g_lookup = gate_lookup or _default_gate_manager_lookup
            gate_owner = await g_lookup(channel_id, channel_type, chat_id, cleaned_refs)
            if gate_owner in eligible_ids:
                boundary_log(logger, "chat_route_pool", channel_id=channel_id, chat_id=chat_id,
                             manager_id=gate_owner, route_layer=RouteLayer.THREAD_AFFINITY.value, pool_size=pool_size)
                return ResolvedRoute(gate_owner, RouteLayer.THREAD_AFFINITY, text, pool_size=pool_size)

    # /stop fast-path: never invoke L4 LLM router for a stop command.
    if is_stop_command(text):
        target_id = default_manager_id
        if manager_running is not None:
            for member in eligible_members:
                if manager_running(member.manager_id):
                    target_id = member.manager_id
                    break
        boundary_log(logger, "chat_route_pool", channel_id=channel_id, chat_id=chat_id,
                     manager_id=target_id, route_layer=RouteLayer.STOP_ACTIVE.value, pool_size=pool_size)
        return ResolvedRoute(target_id, RouteLayer.STOP_ACTIVE, text, pool_size=pool_size)

    # L3: Single eligible Manager fast-path (0ms).
    if pool_size <= 1:
        boundary_log(logger, "chat_route_pool", channel_id=channel_id, chat_id=chat_id,
                     manager_id=default_manager_id, route_layer=RouteLayer.SINGLE_POOL.value, pool_size=pool_size)
        return ResolvedRoute(default_manager_id, RouteLayer.SINGLE_POOL, text, pool_size=pool_size)

    # L4: Tool-less intent router (fail-open to primary/default Manager).
    if router_runner is None:
        boundary_log(logger, "chat_route_pool", channel_id=channel_id, chat_id=chat_id,
                     manager_id=default_manager_id, route_layer=RouteLayer.FALLBACK_DEFAULT.value, pool_size=pool_size)
        return ResolvedRoute(default_manager_id, RouteLayer.FALLBACK_DEFAULT, text, pool_size=pool_size)

    candidates = tuple(
        RouterCandidate(
            id=info.id,
            name=info.name,
            aliases=info.routing_aliases,
            hint=info.routing_hint or info.description,
            is_default=(info.id == default_manager_id),
        )
        for info in eligible_infos
    )
    started = time.monotonic()
    chosen_id: str | None = None
    try:
        chosen_id = await router_runner(candidates, text)
    except Exception:
        logger.warning("chat_router failed for %s/%s; falling back to default %s", channel_id, chat_id,
                       default_manager_id, exc_info=True)
    latency_ms = round((time.monotonic() - started) * 1000.0, 1)
    if isinstance(chosen_id, str) and chosen_id in eligible_ids:
        boundary_log(logger, "chat_route_pool", channel_id=channel_id, chat_id=chat_id,
                     manager_id=chosen_id, route_layer=RouteLayer.INTENT_ROUTER.value,
                     pool_size=pool_size, router_latency_ms=latency_ms)
        return ResolvedRoute(chosen_id, RouteLayer.INTENT_ROUTER, text, pool_size=pool_size,
                             router_latency_ms=latency_ms)
    boundary_log(logger, "chat_route_pool", channel_id=channel_id, chat_id=chat_id,
                 manager_id=default_manager_id, route_layer=RouteLayer.FALLBACK_DEFAULT.value,
                 pool_size=pool_size, router_latency_ms=latency_ms)
    return ResolvedRoute(default_manager_id, RouteLayer.FALLBACK_DEFAULT, text, pool_size=pool_size,
                         router_latency_ms=latency_ms)
