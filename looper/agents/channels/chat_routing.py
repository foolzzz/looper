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
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

from ...db import chat_admissions as admissions_storage
from ...db import chat_bindings as storage
from ...db.chat_admissions import (
    DEFAULT_AMBIENT_MIN_CONF,
    DEFAULT_AMBIENT_RATE_LIMIT,
    AdmissionSenderPolicy,
    AdmitMode,
    ChannelRoutingMode,
)
from ...db.chat_bindings import PoolAccessScope, SenderPolicy
from ...db.channel_configs import BUILTIN_CHANNEL_IDS
from ...db.connection import get_pool
from ..chat_router_role import RouterAction, RouterCandidate, RouterVerdict, TriggerKind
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
            "manager_chat_bindings.put", "manager_chat_bindings.delete", "channel_chats.set_policy",
            "channel_chat_admissions.put", "channel_chat_admissions.delete", "routing.simulate"):
        boundary_log(log, "chat_routing_write", action=operation.operation_id,
                     principal_kind=principal.kind, outcome="refused", reason=reason)


class RouteAction(StrEnum):
    ADMIT = "admit"
    SILENT = "silent"


class RouteOutcomeAction(StrEnum):
    ROUTE = "route"
    IGNORE = "ignore"


class RouteLayer(StrEnum):
    BOT_MANAGER = "bot_manager"
    EXPLICIT_TAG = "explicit_tag"
    RULE_ROUTE = "rule_route"
    RULE_IGNORE = "rule_ignore"
    THREAD_AFFINITY = "thread_affinity"
    STOP_ACTIVE = "stop_active"
    SINGLE_POOL = "single_pool"
    INTENT_ROUTER = "intent_router"
    INTENT_IGNORE = "intent_ignore"
    FALLBACK_DEFAULT = "fallback_default"
    AMBIENT_FALLBACK_IGNORE = "ambient_fallback_ignore"
    AMBIENT_RATE_LIMITED = "ambient_rate_limited"
    SILENT = "silent"


@dataclass(frozen=True)
class PoolMember:
    manager_id: str
    access_scope: PoolAccessScope = PoolAccessScope.ALL_ADMITTED
    priority: int = 100
    is_default: bool = False


@dataclass(frozen=True)
class ChatAdmissionSnapshot:
    admit_mode: AdmitMode = AdmitMode.MENTION_ONLY
    sender_policy: AdmissionSenderPolicy = AdmissionSenderPolicy.LISTED
    allowed_senders: frozenset[str] = frozenset()
    scope_cap_id: str | None = None
    ambient_min_conf: float = DEFAULT_AMBIENT_MIN_CONF
    ambient_rate_limit: int = DEFAULT_AMBIENT_RATE_LIMIT

    @classmethod
    def from_storage(cls, row: Mapping[str, Any]) -> ChatAdmissionSnapshot:
        return cls(
            admit_mode=AdmitMode(row.get("admit_mode", AdmitMode.MENTION_ONLY.value)),
            sender_policy=AdmissionSenderPolicy(row.get("sender_policy", AdmissionSenderPolicy.LISTED.value)),
            allowed_senders=frozenset(row.get("allowed_senders") or ()),
            scope_cap_id=row.get("scope_cap_id"),
            ambient_min_conf=float(row.get("ambient_min_conf", DEFAULT_AMBIENT_MIN_CONF)),
            ambient_rate_limit=int(row.get("ambient_rate_limit", DEFAULT_AMBIENT_RATE_LIMIT)),
        )


@dataclass(frozen=True)
class ManagerRouteInfo:
    id: str
    name: str
    description: str = ""
    routing_aliases: tuple[str, ...] = ()
    routing_hint: str = ""
    enabled: bool = True
    deleted: bool = False
    routing_mode: str = "explicit_only"
    access_scope: str = "operator_only"
    default_scope_id: str | None = None
    routing_priority: int = 100


@dataclass(frozen=True)
class ResolvedRoute:
    manager_id: str
    route_layer: RouteLayer
    text: str
    pool_size: int = 1
    router_latency_ms: float | None = None


@dataclass(frozen=True)
class RouteOutcome:
    action: RouteOutcomeAction
    manager_id: str | None
    route_layer: RouteLayer
    text: str
    reason: str = ""
    confidence: float | None = None
    pool_size: int = 0
    router_latency_ms: float | None = None
    r0_eligible_ids: tuple[str, ...] = ()
    auto_pool_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class RouteDecision:
    action: RouteAction
    manager_id: str
    explicit: bool = False
    senders: frozenset[str] = frozenset()
    sender_policy: SenderPolicy = SenderPolicy.LISTED
    pool: tuple[PoolMember, ...] = ()
    route_layer: RouteLayer | None = None
    global_router: bool = False
    admit_mode: AdmitMode = AdmitMode.MENTION_ONLY
    admission_sender_policy: AdmissionSenderPolicy = AdmissionSenderPolicy.LISTED
    scope_cap_id: str | None = None
    ambient_min_conf: float = DEFAULT_AMBIENT_MIN_CONF
    ambient_rate_limit: int = DEFAULT_AMBIENT_RATE_LIMIT


class AmbientRateLimiter:
    """In-memory per-(channel_id, chat_id) sliding-window limiter protecting R4 in ambient mode."""

    def __init__(self, *, window_seconds: float = 60.0, clock: Callable[[], float] | None = None) -> None:
        self._window = window_seconds
        self._clock = clock or time.monotonic
        self._hits: dict[tuple[str, str], deque[float]] = {}

    def allow(self, channel_id: str, chat_id: str, limit: int) -> bool:
        now = self._clock()
        key = (channel_id, chat_id)
        bucket = self._hits.setdefault(key, deque())
        cutoff = now - self._window
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            return False
        bucket.append(now)
        return True


_DEFAULT_AMBIENT_LIMITER = AmbientRateLimiter()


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
    routing_mode: ChannelRoutingMode = ChannelRoutingMode.LEGACY_BOT
    default_admit_mode: AdmitMode = AdmitMode.MENTION_ONLY
    admissions: Mapping[str, ChatAdmissionSnapshot] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.bound_only, bool):
            raise ValueError("bound_only must be a boolean")
        mode = ChannelRoutingMode(self.routing_mode)
        default_admit = AdmitMode(self.default_admit_mode)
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
        admissions: dict[str, ChatAdmissionSnapshot] = {}
        is_telegram = storage._kind(self.channel_id) == "telegram"
        for chat_id, admission in self.admissions.items():
            snap = admission if isinstance(admission, ChatAdmissionSnapshot) else ChatAdmissionSnapshot.from_storage(admission)
            if is_telegram and snap.sender_policy is AdmissionSenderPolicy.CHAT:
                raise ValueError("chat sender policy is only supported for Lark")
            admissions[chat_id] = snap
        object.__setattr__(self, "routing_mode", mode)
        object.__setattr__(self, "default_admit_mode", default_admit)
        object.__setattr__(self, "admissions", MappingProxyType(admissions))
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
            routing_mode=ChannelRoutingMode(row.get("routing_mode", ChannelRoutingMode.LEGACY_BOT.value)),
            default_admit_mode=AdmitMode(row.get("default_admit_mode", AdmitMode.MENTION_ONLY.value)),
            admissions={
                item["chat_id"]: ChatAdmissionSnapshot.from_storage(item)
                for item in (row.get("admissions") or ())
            },
        )

    def resolve(self, chat_id: str) -> RouteDecision:
        target = self.bindings.get(chat_id)
        admission = self.admissions.get(chat_id)
        if target is not None:
            pool = self.pools.get(chat_id, ())
            return RouteDecision(
                RouteAction.ADMIT,
                target,
                True,
                senders=self.senders.get(chat_id, frozenset()),
                sender_policy=self.sender_policies.get(chat_id, SenderPolicy.LISTED),
                pool=pool,
                global_router=False,
                admit_mode=admission.admit_mode if admission is not None else AdmitMode.MENTION_ONLY,
                ambient_min_conf=admission.ambient_min_conf if admission is not None else DEFAULT_AMBIENT_MIN_CONF,
                ambient_rate_limit=admission.ambient_rate_limit if admission is not None else DEFAULT_AMBIENT_RATE_LIMIT,
            )
        if self.routing_mode is ChannelRoutingMode.GLOBAL_ROUTER:
            if admission is not None:
                eff_admit = admission.admit_mode
                eff_policy = admission.sender_policy
                eff_senders = admission.allowed_senders
                eff_scope = admission.scope_cap_id
                eff_min_conf = admission.ambient_min_conf
                eff_rate_limit = admission.ambient_rate_limit
            else:
                eff_admit = AdmitMode.OFF if self.bound_only else self.default_admit_mode
                eff_policy = AdmissionSenderPolicy.LISTED
                eff_senders = frozenset()
                eff_scope = None
                eff_min_conf = DEFAULT_AMBIENT_MIN_CONF
                eff_rate_limit = DEFAULT_AMBIENT_RATE_LIMIT
            return RouteDecision(
                RouteAction.SILENT if eff_admit is AdmitMode.OFF else RouteAction.ADMIT,
                self.bot_manager_id,
                False,
                senders=eff_senders,
                sender_policy=SenderPolicy.CHAT if eff_policy is AdmissionSenderPolicy.CHAT else SenderPolicy.LISTED,
                pool=(),
                global_router=True,
                admit_mode=eff_admit,
                admission_sender_policy=eff_policy,
                scope_cap_id=eff_scope,
                ambient_min_conf=eff_min_conf,
                ambient_rate_limit=eff_rate_limit,
            )
        return RouteDecision(
            RouteAction.SILENT if self.bound_only else RouteAction.ADMIT,
            self.bot_manager_id,
            False,
            senders=frozenset(),
            sender_policy=SenderPolicy.LISTED,
            pool=(),
            global_router=False,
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


async def put_chat_admission(
    channel_id: str,
    chat_id: str,
    *,
    registry: ChannelRegistry | None = None,
    pool: Any = None,
    principal_kind: Literal["client", "operator"] = "operator",
    admit_mode: AdmitMode | str | None = None,
    sender_policy: AdmissionSenderPolicy | str | None = None,
    allowed_senders: Sequence[str] | None = None,
    scope_cap_id: object = admissions_storage._KEEP,
    ambient_min_conf: float | None = None,
    ambient_rate_limit: int | None = None,
) -> tuple[RoutingSnapshot, admissions_storage.ChatAdmission]:
    ids = (
        list(allowlist.sender_ids(storage._kind(channel_id), list(allowed_senders)))
        if allowed_senders is not None
        else None
    )
    stored: admissions_storage.ChatAdmission

    async def change(conn: Any, capture: Any) -> admissions_storage.ChatAdmission:
        nonlocal stored
        stored = await admissions_storage.put_admission(
            channel_id,
            chat_id,
            conn=conn,
            before_write=capture,
            admit_mode=admit_mode,
            sender_policy=sender_policy,
            allowed_senders=ids,
            scope_cap_id=scope_cap_id,
            ambient_min_conf=ambient_min_conf,
            ambient_rate_limit=ambient_rate_limit,
        )
        return stored

    return await _mutate(
        channel_id,
        change,
        lambda old: replace(
            old,
            admissions={
                **old.admissions,
                chat_id: ChatAdmissionSnapshot.from_storage(stored),
            },
        ),
        registry=registry,
        pool=pool,
        action="channel_chat_admissions.put",
        principal_kind=principal_kind,
        chat_id=chat_id,
    )


async def delete_chat_admission(
    channel_id: str,
    chat_id: str,
    *,
    registry: ChannelRegistry | None = None,
    pool: Any = None,
    principal_kind: Literal["client", "operator"] = "operator",
) -> bool:
    _, deleted = await _mutate(
        channel_id,
        lambda conn, capture: admissions_storage.delete_admission(channel_id, chat_id, conn=conn, before_write=capture),
        lambda old: replace(
            old,
            admissions={k: v for k, v in old.admissions.items() if k != chat_id},
        ),
        registry=registry,
        pool=pool,
        action="channel_chat_admissions.delete",
        principal_kind=principal_kind,
        chat_id=chat_id,
    )
    return bool(deleted)


async def refresh_channel_snapshot(
    channel_id: str,
    *,
    registry: ChannelRegistry | None,
    pool: Any = None,
) -> RoutingSnapshot | None:
    """Reload and publish a channel's committed RoutingSnapshot (e.g. after routing_mode change)."""
    if registry is None:
        return None
    async with registry.mutation_lock(channel_id):
        snapshot = await load_snapshot(channel_id, pool=pool)
        registry.bindings_changed(channel_id, snapshot)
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
                    "SELECT EXISTS (SELECT 1 FROM manager_chat_bindings WHERE channel_id = $1) "
                    "OR EXISTS (SELECT 1 FROM channel_chat_admissions WHERE channel_id = $1)", channel_id)):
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


def _row_to_manager_route_info(row: Mapping[str, Any]) -> ManagerRouteInfo:
    return ManagerRouteInfo(
        id=row["id"],
        name=row["name"],
        description=row["description"] or "",
        routing_aliases=tuple(row["routing_aliases"] or ()),
        routing_hint=row["routing_hint"] or "",
        enabled=bool(row["enabled"]),
        deleted=row["deleted_at"] is not None,
        routing_mode=str(row.get("routing_mode") or "explicit_only"),
        access_scope=str(row.get("access_scope") or "operator_only"),
        default_scope_id=row.get("default_scope_id"),
        routing_priority=int(row["routing_priority"]) if row.get("routing_priority") is not None else 100,
    )


async def load_manager_route_infos(
    manager_ids: Sequence[str],
    *,
    pool: Any = None,
) -> dict[str, ManagerRouteInfo]:
    """Load Manager routing metadata for the requested IDs from PostgreSQL."""
    if not manager_ids:
        return {}
    rows = await (pool or get_pool()).fetch(
        "SELECT id, name, description, routing_aliases, routing_hint, enabled, deleted_at, "
        "routing_mode, access_scope, default_scope_id, routing_priority "
        "FROM managers WHERE id = ANY($1::text[])",
        list(dict.fromkeys(manager_ids)),
    )
    return {row["id"]: _row_to_manager_route_info(row) for row in rows}


async def load_all_manager_route_infos(*, pool: Any = None) -> list[ManagerRouteInfo]:
    """Load all non-deleted Managers ordered deterministically for R0-R4 Global Routing."""
    rows = await (pool or get_pool()).fetch(
        "SELECT id, name, description, routing_aliases, routing_hint, enabled, deleted_at, "
        "routing_mode, access_scope, default_scope_id, routing_priority "
        "FROM managers WHERE deleted_at IS NULL "
        "ORDER BY routing_priority ASC, (id <> 'manager'), lower(name), id"
    )
    return [_row_to_manager_route_info(row) for row in rows]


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


def log_global_route(
    log: logging.Logger,
    *,
    channel_id: str,
    chat_id: str,
    chat_kind: str,
    trigger_kind: TriggerKind,
    principal_kind: str,
    outcome: RouteOutcome,
) -> None:
    """Emit one structured ``chat_route_global`` boundary log without message text, names or credentials."""
    boundary_log(
        log,
        "chat_route_global",
        channel_id=channel_id,
        chat_id=chat_id,
        chat_kind=chat_kind,
        trigger_kind=trigger_kind.value,
        principal_kind=principal_kind,
        action=outcome.action.value,
        route_layer=outcome.route_layer.value,
        manager_id=outcome.manager_id,
        pool_size=outcome.pool_size,
        confidence=outcome.confidence,
        router_latency_ms=outcome.router_latency_ms,
        reason=outcome.reason or outcome.route_layer.value,
    )


async def resolve_global_route(
    *,
    channel_id: str,
    channel_type: str,
    chat_id: str,
    text: str,
    sender_id: str | None,
    group: bool,
    trigger_kind: TriggerKind | str,
    person: bool = True,
    reply_refs: Sequence[str] = (),
    thread_id: str | None = None,
    operator_id: str | None = None,
    is_operator_override: bool | None = None,
    default_manager_id: str = "manager",
    ambient_min_conf: float = DEFAULT_AMBIENT_MIN_CONF,
    ambient_rate_limit: int = DEFAULT_AMBIENT_RATE_LIMIT,
    all_managers_loader: Callable[[], Awaitable[Sequence[ManagerRouteInfo]]] | None = None,
    route_lookup: Callable[..., Awaitable[str | None]] | None = None,
    gate_lookup: Callable[..., Awaitable[str | None]] | None = None,
    manager_running: Callable[[str], bool] | None = None,
    verdict_runner: Callable[[Sequence[RouterCandidate], str, TriggerKind], Awaitable[RouterVerdict | None]] | None = None,
    ambient_rate_limiter: AmbientRateLimiter | None = _DEFAULT_AMBIENT_LIMITER,
    emit_log: bool = True,
) -> RouteOutcome:
    """Run the R0-R4 Global Message Router pipeline for an admitted message in ``global_router`` mode.

    - R0 hard-prunes disabled, deleted, ``routing_mode='off'`` and (for non-operators) ``access_scope='operator_only'``
      Managers BEFORE R1-R4 can inspect or target them.
    - R1 matches ``#alias`` / ``/as <alias>`` across ``all_eligible`` (including ``explicit_only`` Managers).
    - R3 checks thread/reply/gate affinity against ``all_eligible`` (never bypassing R0).
    - ``/stop`` fast-path runs for non-ambient turns only.
    - R4 invokes tool-less ``chat_router`` with ambient rate limiting and confidence gating, plus D4 differentiated
      fallback (``direct``/``mention`` fail-open to eligible default Manager; ``ambient`` fail-closed to ``IGNORE``).
    """
    from .. import operator_identity
    from ..tiers.manager import is_stop_command

    kind = TriggerKind(trigger_kind)
    chat_kind = "group" if group else "direct"
    if is_operator_override is not None:
        sender_is_op = bool(is_operator_override)
    elif group:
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
    principal_kind = "operator" if sender_is_op else ("person" if person else "bot")

    def finish(outcome: RouteOutcome) -> RouteOutcome:
        if emit_log:
            log_global_route(
                logger,
                channel_id=channel_id,
                chat_id=chat_id,
                chat_kind=chat_kind,
                trigger_kind=kind,
                principal_kind=principal_kind,
                outcome=outcome,
            )
        return outcome

    # R0: Load & hard-prune candidates by access_scope and routing_mode != 'off'.
    loader = all_managers_loader or load_all_manager_route_infos
    try:
        all_infos = list(await loader())
    except Exception:
        logger.warning("global router could not load managers for %s/%s", channel_id, chat_id, exc_info=True)
        return finish(
            RouteOutcome(
                RouteOutcomeAction.IGNORE,
                None,
                RouteLayer.AMBIENT_FALLBACK_IGNORE if kind is TriggerKind.AMBIENT else RouteLayer.SILENT,
                text,
                reason="manager_load_failed",
            )
        )

    all_eligible = tuple(
        sorted(
            (
                info
                for info in all_infos
                if info.enabled
                and not info.deleted
                and info.routing_mode != "off"
                and (info.access_scope == "all_admitted" or sender_is_op)
            ),
            key=lambda info: (info.routing_priority, info.id != default_manager_id, info.name.lower(), info.id),
        )
    )
    eligible_ids = frozenset(info.id for info in all_eligible)
    r0_ids = tuple(info.id for info in all_eligible)
    auto_pool = tuple(info for info in all_eligible if info.routing_mode == "global")
    auto_ids = tuple(info.id for info in auto_pool)
    auto_id_set = frozenset(auto_ids)

    if not all_eligible:
        return finish(
            RouteOutcome(
                RouteOutcomeAction.IGNORE,
                None,
                RouteLayer.SILENT,
                text,
                reason="no_eligible_manager",
                pool_size=0,
                r0_eligible_ids=(),
                auto_pool_ids=(),
            )
        )

    # R1: Explicit #alias or /as <alias> (matches across all_eligible, including explicit_only).
    if matched := parse_explicit_tag(text, all_eligible):
        target_info, remainder = matched
        routed_text = remainder if remainder else text
        return finish(
            RouteOutcome(
                RouteOutcomeAction.ROUTE,
                target_info.id,
                RouteLayer.EXPLICIT_TAG,
                routed_text,
                reason="explicit_tag",
                pool_size=len(all_eligible),
                r0_eligible_ids=r0_ids,
                auto_pool_ids=auto_ids,
            )
        )

    # R3: Thread / reply / gate affinity verified strictly against R0 eligible_ids.
    cleaned_refs = tuple(ref for ref in reply_refs if isinstance(ref, str) and ref.strip())
    if cleaned_refs or (isinstance(thread_id, str) and thread_id.strip()):
        lookup = route_lookup or storage.lookup_message_route
        try:
            owner = await lookup(channel_id, chat_id, message_ids=cleaned_refs, thread_id=thread_id)
        except Exception:
            logger.warning("chat_message_routes lookup failed for %s/%s", channel_id, chat_id, exc_info=True)
            owner = None
        if owner in eligible_ids:
            return finish(
                RouteOutcome(
                    RouteOutcomeAction.ROUTE,
                    owner,
                    RouteLayer.THREAD_AFFINITY,
                    text,
                    reason="thread_affinity",
                    pool_size=len(all_eligible),
                    r0_eligible_ids=r0_ids,
                    auto_pool_ids=auto_ids,
                )
            )
        if cleaned_refs:
            g_lookup = gate_lookup or _default_gate_manager_lookup
            gate_owner = await g_lookup(channel_id, channel_type, chat_id, cleaned_refs)
            if gate_owner in eligible_ids:
                return finish(
                    RouteOutcome(
                        RouteOutcomeAction.ROUTE,
                        gate_owner,
                        RouteLayer.THREAD_AFFINITY,
                        text,
                        reason="gate_affinity",
                        pool_size=len(all_eligible),
                        r0_eligible_ids=r0_ids,
                        auto_pool_ids=auto_ids,
                    )
                )

    # /stop fast-path (non-ambient only).
    if kind is not TriggerKind.AMBIENT and is_stop_command(text):
        target_id = default_manager_id if default_manager_id in eligible_ids else all_eligible[0].id
        if manager_running is not None:
            for info in all_eligible:
                if manager_running(info.id):
                    target_id = info.id
                    break
        return finish(
            RouteOutcome(
                RouteOutcomeAction.ROUTE,
                target_id,
                RouteLayer.STOP_ACTIVE,
                text,
                reason="stop_command",
                pool_size=len(all_eligible),
                r0_eligible_ids=r0_ids,
                auto_pool_ids=auto_ids,
            )
        )

    def _fallback(reason: str, *, latency_ms: float | None = None, confidence: float | None = None) -> RouteOutcome:
        if kind in (TriggerKind.DIRECT, TriggerKind.MENTION):
            if default_manager_id in eligible_ids:
                return finish(
                    RouteOutcome(
                        RouteOutcomeAction.ROUTE,
                        default_manager_id,
                        RouteLayer.FALLBACK_DEFAULT,
                        text,
                        reason=reason,
                        confidence=confidence,
                        pool_size=len(auto_pool),
                        router_latency_ms=latency_ms,
                        r0_eligible_ids=r0_ids,
                        auto_pool_ids=auto_ids,
                    )
                )
            if auto_pool:
                return finish(
                    RouteOutcome(
                        RouteOutcomeAction.ROUTE,
                        auto_pool[0].id,
                        RouteLayer.FALLBACK_DEFAULT,
                        text,
                        reason=reason,
                        confidence=confidence,
                        pool_size=len(auto_pool),
                        router_latency_ms=latency_ms,
                        r0_eligible_ids=r0_ids,
                        auto_pool_ids=auto_ids,
                    )
                )
            return finish(
                RouteOutcome(
                    RouteOutcomeAction.IGNORE,
                    None,
                    RouteLayer.SILENT,
                    text,
                    reason="no_fallback_manager",
                    confidence=confidence,
                    pool_size=0,
                    router_latency_ms=latency_ms,
                    r0_eligible_ids=r0_ids,
                    auto_pool_ids=auto_ids,
                )
            )
        return finish(
            RouteOutcome(
                RouteOutcomeAction.IGNORE,
                None,
                RouteLayer.AMBIENT_FALLBACK_IGNORE,
                text,
                reason=reason,
                confidence=confidence,
                pool_size=len(auto_pool),
                router_latency_ms=latency_ms,
                r0_eligible_ids=r0_ids,
                auto_pool_ids=auto_ids,
            )
        )

    # R4: Candidate count, ambient rate limiting, tool-less chat_router, D4 fallback.
    if not auto_pool:
        return _fallback("empty_auto_pool")

    if len(auto_pool) == 1 and kind in (TriggerKind.DIRECT, TriggerKind.MENTION):
        return finish(
            RouteOutcome(
                RouteOutcomeAction.ROUTE,
                auto_pool[0].id,
                RouteLayer.SINGLE_POOL,
                text,
                reason="single_pool",
                pool_size=1,
                r0_eligible_ids=r0_ids,
                auto_pool_ids=auto_ids,
            )
        )

    if kind is TriggerKind.AMBIENT and ambient_rate_limiter is not None:
        if not ambient_rate_limiter.allow(channel_id, chat_id, ambient_rate_limit):
            return finish(
                RouteOutcome(
                    RouteOutcomeAction.IGNORE,
                    None,
                    RouteLayer.AMBIENT_RATE_LIMITED,
                    text,
                    reason="ambient_rate_limited",
                    pool_size=len(auto_pool),
                    r0_eligible_ids=r0_ids,
                    auto_pool_ids=auto_ids,
                )
            )

    if verdict_runner is None:
        return _fallback("router_unavailable")

    candidates = tuple(
        RouterCandidate(
            id=info.id,
            name=info.name,
            aliases=info.routing_aliases,
            hint=info.routing_hint or info.description,
            is_default=(info.id == default_manager_id),
        )
        for info in auto_pool
    )
    started = time.monotonic()
    verdict: RouterVerdict | None = None
    try:
        verdict = await verdict_runner(candidates, text, kind)
    except Exception:
        logger.warning("global chat_router failed for %s/%s", channel_id, chat_id, exc_info=True)
    latency_ms = round((time.monotonic() - started) * 1000.0, 1)

    if verdict is None:
        return _fallback("router_failed", latency_ms=latency_ms)
    if verdict.action is RouterAction.IGNORE:
        return finish(
            RouteOutcome(
                RouteOutcomeAction.IGNORE,
                None,
                RouteLayer.INTENT_IGNORE,
                text,
                reason=verdict.reason or "intent_ignore",
                confidence=verdict.confidence,
                pool_size=len(auto_pool),
                router_latency_ms=latency_ms,
                r0_eligible_ids=r0_ids,
                auto_pool_ids=auto_ids,
            )
        )
    if not isinstance(verdict.manager_id, str) or verdict.manager_id not in auto_id_set:
        return _fallback("invalid_manager_id", latency_ms=latency_ms, confidence=verdict.confidence)
    if kind is TriggerKind.AMBIENT and verdict.confidence < ambient_min_conf:
        return _fallback("below_confidence_threshold", latency_ms=latency_ms, confidence=verdict.confidence)
    return finish(
        RouteOutcome(
            RouteOutcomeAction.ROUTE,
            verdict.manager_id,
            RouteLayer.INTENT_ROUTER,
            text,
            reason=verdict.reason or "intent_router",
            confidence=verdict.confidence,
            pool_size=len(auto_pool),
            router_latency_ms=latency_ms,
            r0_eligible_ids=r0_ids,
            auto_pool_ids=auto_ids,
        )
    )
