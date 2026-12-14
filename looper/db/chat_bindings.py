"""Durable bot/chat routing choices and metadata, without enabling message routing.

Routing mutations belong to a caller transaction: lock the target Manager first
when binding, then the bot. Observation has its own per-bot advisory lock and
never changes routing, thread ownership or history. Only call ``record_seen``
for eligible messages already admitted by the sender allowlist.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime
from enum import StrEnum
from typing import Any, TypedDict

import asyncpg

from looper.agents import chat_scopes

from .connection import get_pool

logger = logging.getLogger(__name__)

_CHANNEL_ID = re.compile(r"channel-(telegram|lark|lark_bot)(?:-[1-9][0-9]*)?")
_MANAGER_ID = re.compile(r"manager(?:-[a-z][a-z0-9-]{1,30})?")
_CHAT_IDS = {
    "telegram": re.compile(r"-?[1-9][0-9]{0,19}"),
    "lark": re.compile(r"oc_[A-Za-z0-9]{1,125}"),
    "lark_bot": re.compile(r"oc_[A-Za-z0-9]{1,125}"),
}
_OBSERVATION_LOCK = 0x63686174  # Two-key namespace, separate from routing/schema locks.
UNBOUND_KEPT = 20
_Reader = asyncpg.Pool | asyncpg.Connection
_KEEP = object()


class SenderPolicy(StrEnum):
    LISTED = "listed"
    CHAT = "chat"


class PoolAccessScope(StrEnum):
    ALL_ADMITTED = "all_admitted"
    OPERATOR_ONLY = "operator_only"


MAX_POOL_MANAGERS = 7
_ROUTE_PRUNE_EVERY = 50
_route_write_counter = 0


class ManagerPermissionsChanged(ValueError):
    """A binding's permission snapshot no longer matches its destination."""


class PoolManager(TypedDict):
    manager_id: str
    access_scope: PoolAccessScope
    priority: int
    created_at: datetime


class ChatBinding(TypedDict):
    channel_id: str
    chat_id: str
    manager_id: str
    created_at: datetime
    allowed_senders: list[str]
    sender_policy: SenderPolicy
    default_scope: str | None
    effective_default_scope: str
    legacy_allowed: bool
    suggested_scope: str | None
    pool_managers: list[PoolManager]


class RoutingSnapshot(TypedDict):
    channel_id: str
    manager_id: str
    bound_chats_only: bool
    bindings: list[ChatBinding]
    routing_mode: str
    default_admit_mode: str
    reply_attribution: str
    handoff_context_turns: int
    admissions: list[Any]


class ChannelChat(TypedDict):
    channel_id: str
    chat_id: str
    name: str | None
    count: int | None
    last_at: datetime | None
    manager_id: str | None
    binding_created_at: datetime | None
    unbound_count: int | None
    unbound_last_at: datetime | None


async def scope_config(channel_id: str, chat_id: str, manager_id: str, *,
                       pool: _Reader | None = None) -> chat_scopes.ScopeConfig:
    """Read one binding and its overrides from the same authority snapshot."""
    rows = await (pool or get_pool()).fetch(
        "SELECT b.default_scope, b.legacy_allowed, p.sender_id, p.principal_id, p.principal_kind, p.scope_id "
        "FROM manager_chat_bindings b LEFT JOIN binding_principal_scopes p "
        "ON p.channel_id = b.channel_id AND p.chat_id = b.chat_id "
        "WHERE b.channel_id = $1 AND b.chat_id = $2 "
        "AND (b.manager_id = $3 OR EXISTS ("
        "SELECT 1 FROM chat_binding_managers bm "
        "WHERE bm.channel_id = b.channel_id AND bm.chat_id = b.chat_id AND bm.manager_id = $3))",
        channel_id, chat_id, manager_id)
    if not rows:
        return chat_scopes.ScopeConfig(False, None, False, {})
    overrides = {row["sender_id"]: chat_scopes.Override(
        row["principal_id"], chat_scopes.PrincipalKind(row["principal_kind"]), row["scope_id"])
        for row in rows if row["sender_id"] is not None}
    return chat_scopes.ScopeConfig(True, rows[0]["default_scope"], rows[0]["legacy_allowed"], overrides)


def _kind(channel_id: str) -> str:
    match = _CHANNEL_ID.fullmatch(channel_id) if isinstance(channel_id, str) else None
    if match is None:
        raise ValueError("channel_id must name a native Telegram or Lark bot")
    return match[1]


def _chat_id(channel_id: str, chat_id: str) -> None:
    if not isinstance(chat_id, str) or not _CHAT_IDS[_kind(channel_id)].fullmatch(chat_id):
        raise ValueError("chat_id must be a native chat id for this bot type")


def _manager_id(manager_id: str) -> None:
    if not isinstance(manager_id, str) or not _MANAGER_ID.fullmatch(manager_id):
        raise ValueError("manager_id must name a Manager")


def _transaction(conn: asyncpg.Connection) -> None:
    if not conn.is_in_transaction():
        raise ValueError("a caller transaction is required")


async def _channel(channel_id: str, reader: _Reader, *, lock: bool = False) -> asyncpg.Record:
    kind = _kind(channel_id)
    row = await reader.fetchrow(
        "SELECT channel_id, channel_type, manager_id, bound_chats_only, routing_mode, default_admit_mode, "
        "reply_attribution, handoff_context_turns "
        "FROM channel_configs WHERE channel_id = $1" + (" FOR UPDATE" if lock else ""), channel_id)
    if row is None:
        raise LookupError("channel not found")
    if row["channel_type"] != kind:
        raise ValueError("channel must be a native Telegram or Lark bot")
    return row


def normalize_pool_managers(raw: Any, primary_manager_id: str) -> list[tuple[str, PoolAccessScope, int]]:
    """Validate and deduplicate secondary pool Managers, omitting the primary Manager."""
    if not isinstance(raw, (list, tuple)) or len(raw) > MAX_POOL_MANAGERS:
        raise ValueError(f"pool_managers must be a list of at most {MAX_POOL_MANAGERS} entries")
    seen: set[str] = set()
    entries: list[tuple[str, PoolAccessScope, int]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise ValueError("pool_managers entries must be objects")
        unknown = sorted(set(item) - {"manager_id", "access_scope", "priority"})
        if unknown:
            raise ValueError(f"pool_managers entry has unknown field {unknown[0]!r}")
        mid = item.get("manager_id")
        _manager_id(mid)
        raw_scope = item.get("access_scope", PoolAccessScope.ALL_ADMITTED.value)
        try:
            scope = PoolAccessScope(raw_scope)
        except (TypeError, ValueError):
            raise ValueError("access_scope must be 'all_admitted' or 'operator_only'") from None
        priority = item.get("priority", 100)
        if isinstance(priority, bool) or not isinstance(priority, int) or not 0 <= priority <= 1000:
            raise ValueError("priority must be an integer between 0 and 1000")
        if mid == primary_manager_id or mid in seen:
            continue
        seen.add(mid)
        entries.append((mid, scope, priority))
    return entries


async def _load_pool_map(
    reader: _Reader,
    keys: Sequence[tuple[str, str]],
) -> dict[tuple[str, str], list[PoolManager]]:
    if not keys:
        return {}
    channel_ids = [ch for ch, _ in keys]
    chat_ids = [chat for _, chat in keys]
    rows = await reader.fetch(
        "SELECT bm.channel_id, bm.chat_id, bm.manager_id, bm.access_scope, bm.priority, bm.created_at "
        "FROM chat_binding_managers bm "
        "JOIN unnest($1::text[], $2::text[]) AS k(channel_id, chat_id) "
        "ON bm.channel_id = k.channel_id AND bm.chat_id = k.chat_id "
        "ORDER BY bm.priority ASC, bm.created_at ASC, bm.manager_id ASC",
        channel_ids,
        chat_ids,
    )
    grouped: dict[tuple[str, str], list[PoolManager]] = {}
    for row in rows:
        grouped.setdefault((row["channel_id"], row["chat_id"]), []).append(
            PoolManager(
                manager_id=row["manager_id"],
                access_scope=PoolAccessScope(row["access_scope"]),
                priority=int(row["priority"]),
                created_at=row["created_at"],
            )
        )
    return grouped


async def list_bindings(channel_id: str | None = None, manager_id: str | None = None, *,
                        pool: _Reader | None = None) -> list[ChatBinding]:
    """Explicit rows only, ordered by bot then native chat id; datetimes stay raw."""
    reader = pool or get_pool()
    if channel_id is not None:
        await _channel(channel_id, reader)
    if manager_id is not None:
        _manager_id(manager_id)
        if not await reader.fetchval("SELECT deleted_at IS NULL FROM managers WHERE id = $1", manager_id):
            raise LookupError("Manager not found")
    rows = await reader.fetch(
        "SELECT b.channel_id, b.chat_id, b.manager_id, b.created_at, b.allowed_senders, b.sender_policy, "
        "b.default_scope, coalesce(b.default_scope, 'chat_only') AS effective_default_scope, b.legacy_allowed, b.suggested_scope "
        "FROM manager_chat_bindings b "
        "WHERE ($1::text IS NULL OR b.channel_id = $1) "
        "AND ($2::text IS NULL OR b.manager_id = $2 OR EXISTS ("
        "SELECT 1 FROM chat_binding_managers bm "
        "WHERE bm.channel_id = b.channel_id AND bm.chat_id = b.chat_id AND bm.manager_id = $2)) "
        "ORDER BY b.channel_id, b.chat_id", channel_id, manager_id)
    pool_map = await _load_pool_map(reader, [(row["channel_id"], row["chat_id"]) for row in rows])
    return [
        ChatBinding(**dict(row), pool_managers=pool_map.get((row["channel_id"], row["chat_id"]), []))
        for row in rows
    ]


async def binding_manager(channel_id: str, chat_id: str, *, conn: asyncpg.Connection,
                          lock: bool = False) -> str | None:
    """The manager bound to this one chat, or None. Read on ``conn`` inside the caller's transaction.

    With ``lock=True``, an update or delete of the binding waits for the caller's transaction to finish.
    """
    _transaction(conn)
    if not isinstance(channel_id, str) or not channel_id or not isinstance(chat_id, str) or not chat_id:
        return None
    query = "SELECT manager_id FROM manager_chat_bindings WHERE channel_id = $1 AND chat_id = $2"
    if lock:
        query += " FOR SHARE"
    return await conn.fetchval(query, channel_id, chat_id)


async def notification_targets(*, pool: _Reader | None = None) -> list[dict[str, Any]]:
    """Explicit bindings of built-in bots, with observed chat and Manager names."""
    from .channel_configs import BUILTIN_CHANNEL_IDS

    rows = await (pool or get_pool()).fetch(
        "SELECT b.channel_id, b.chat_id, b.manager_id, m.name AS manager_name, s.name AS chat_name, "
        "c.channel_type, c.enabled FROM manager_chat_bindings b "
        "JOIN channel_configs c ON c.channel_id = b.channel_id "
        "JOIN managers m ON m.id = b.manager_id "
        "LEFT JOIN channel_seen_chats s ON s.channel_id = b.channel_id AND s.chat_id = b.chat_id "
        "WHERE b.channel_id = ANY($1::text[]) AND m.deleted_at IS NULL ORDER BY b.channel_id, b.chat_id",
        list(BUILTIN_CHANNEL_IDS))
    return [dict(row) for row in rows]


async def put_binding(channel_id: str, chat_id: str, manager_id: str, *,
                      conn: asyncpg.Connection, before_write: Callable[[], Awaitable[None]] | None = None,
                      allowed_senders: Sequence[str] | None = None,
                      sender_policy: SenderPolicy | str | None = None,
                      default_scope: object | None | str = _KEEP,
                      pool_managers: Sequence[Mapping[str, Any]] | object = _KEEP,
                      expected_manager_revision: int | None = None,
                      expected_manager_revisions: Mapping[str, int] | None = None) -> ChatBinding:
    """Bind even to the bot's own Manager; rebinding keeps the original creation time.

    KEY SHARE conflicts with Manager deletion's FOR UPDATE. Recheck deleted_at
    under that lock before taking the channel lock, including after a waiter wakes.
    Disabled Managers are valid targets.
    """
    if allowed_senders is not None and (
            not isinstance(allowed_senders, list) or len(allowed_senders) > 100
            or any(not isinstance(sender, str) or not sender.strip() for sender in allowed_senders)):
        raise ValueError("allowed_senders must be a list of non-empty strings, at most 100")
    policy = SenderPolicy(sender_policy) if sender_policy is not None else None
    if policy is SenderPolicy.CHAT and _kind(channel_id) == "telegram":
        raise ValueError("chat sender policy is only supported for Lark")
    _chat_id(channel_id, chat_id)
    _manager_id(manager_id)
    parsed_pool = None if pool_managers is _KEEP else normalize_pool_managers(pool_managers, manager_id)
    _transaction(conn)
    revisions: dict[str, int] = dict(expected_manager_revisions or {})
    if expected_manager_revision is not None:
        revisions.setdefault(manager_id, expected_manager_revision)
    all_manager_ids = sorted({manager_id, *(mid for mid, _, _ in (parsed_pool or ())), *revisions.keys()})
    for mid in all_manager_ids:
        if mid in revisions:
            manager = await conn.fetchrow("SELECT revision, deleted_at FROM managers WHERE id = $1 FOR SHARE", mid)
            if manager is None or manager["deleted_at"] is not None:
                raise LookupError("Manager not found")
            if manager["revision"] != revisions[mid]:
                raise ManagerPermissionsChanged("Manager permissions changed; submit the binding again")
        else:
            live = await conn.fetchval("SELECT deleted_at IS NULL FROM managers WHERE id = $1 FOR KEY SHARE", mid)
            if not live:
                raise LookupError("Manager not found")
    await _channel(channel_id, conn, lock=True)
    if before_write is not None:
        await before_write()
    previous = await conn.fetchrow(
        "SELECT manager_id, legacy_allowed FROM manager_chat_bindings WHERE channel_id = $1 AND chat_id = $2 FOR UPDATE",
        channel_id, chat_id)
    if default_scope is not _KEEP:
        await validate_default_scope(conn, default_scope, bool(previous and previous["legacy_allowed"]
                                    and previous["manager_id"] == manager_id))
    row = await conn.fetchrow(
        "INSERT INTO manager_chat_bindings (channel_id, chat_id, manager_id, allowed_senders, sender_policy, default_scope, legacy_allowed) "
        "VALUES ($1, $2, $3, coalesce($4::text[], '{}'), coalesce($5::text, 'listed'), $6, $8) "
        "ON CONFLICT (channel_id, chat_id) DO UPDATE SET manager_id = EXCLUDED.manager_id, "
        "allowed_senders = CASE WHEN $4::text[] IS NOT NULL THEN $4::text[] "
        "WHEN manager_chat_bindings.manager_id = EXCLUDED.manager_id THEN manager_chat_bindings.allowed_senders "
        "ELSE '{}' END, sender_policy = CASE WHEN $5::text IS NOT NULL THEN $5::text "
        "WHEN manager_chat_bindings.manager_id = EXCLUDED.manager_id THEN manager_chat_bindings.sender_policy "
        "ELSE 'listed' END, "
        "default_scope = CASE WHEN $7 THEN $6 WHEN manager_chat_bindings.manager_id = EXCLUDED.manager_id "
        "THEN manager_chat_bindings.default_scope ELSE NULL END, "
        "legacy_allowed = manager_chat_bindings.legacy_allowed AND manager_chat_bindings.manager_id = EXCLUDED.manager_id, "
        "suggested_scope = CASE WHEN manager_chat_bindings.manager_id = EXCLUDED.manager_id "
        "THEN manager_chat_bindings.suggested_scope ELSE NULL END "
        "RETURNING channel_id, chat_id, manager_id, created_at, allowed_senders, sender_policy, "
        "default_scope, coalesce(default_scope, 'chat_only') AS effective_default_scope, legacy_allowed, suggested_scope",
        channel_id, chat_id, manager_id, allowed_senders, policy,
        None if default_scope is _KEEP else default_scope, default_scope is not _KEEP,
        bool(previous and previous["legacy_allowed"] and previous["manager_id"] == manager_id))
    if previous is not None and previous["manager_id"] != manager_id:
        await conn.execute("DELETE FROM binding_principal_scopes WHERE channel_id = $1 AND chat_id = $2",
                           channel_id, chat_id)
    if parsed_pool is not None:
        await conn.execute("DELETE FROM chat_binding_managers WHERE channel_id = $1 AND chat_id = $2",
                           channel_id, chat_id)
        if parsed_pool:
            await conn.executemany(
                "INSERT INTO chat_binding_managers (channel_id, chat_id, manager_id, access_scope, priority) "
                "VALUES ($1, $2, $3, $4, $5)",
                [(channel_id, chat_id, mid, scope.value, priority) for mid, scope, priority in parsed_pool],
            )
    elif previous is not None and previous["manager_id"] != manager_id:
        await conn.execute("DELETE FROM chat_binding_managers WHERE channel_id = $1 AND chat_id = $2",
                           channel_id, chat_id)
    else:
        await conn.execute(
            "DELETE FROM chat_binding_managers WHERE channel_id = $1 AND chat_id = $2 AND manager_id = $3",
            channel_id, chat_id, manager_id,
        )
    pool_map = await _load_pool_map(conn, [(channel_id, chat_id)])
    return ChatBinding(**dict(row), pool_managers=pool_map.get((channel_id, chat_id), []))


async def binding_pool_manager_ids(channel_id: str, chat_id: str, *, pool: _Reader | None = None) -> list[str]:
    """Primary Manager id followed by secondary pool Manager ids ordered by priority."""
    reader = pool or get_pool()
    primary = await reader.fetchval(
        "SELECT manager_id FROM manager_chat_bindings WHERE channel_id = $1 AND chat_id = $2",
        channel_id, chat_id,
    )
    if primary is None:
        return []
    rows = await reader.fetch(
        "SELECT manager_id FROM chat_binding_managers WHERE channel_id = $1 AND chat_id = $2 "
        "ORDER BY priority ASC, created_at ASC, manager_id ASC",
        channel_id, chat_id,
    )
    return [primary, *(row["manager_id"] for row in rows if row["manager_id"] != primary)]


async def record_message_route(
    channel_id: str,
    message_id: str,
    chat_id: str,
    manager_id: str,
    *,
    direction: str,
    route_layer: str,
    thread_id: str | None = None,
    pool: _Reader | None = None,
) -> None:
    """Persist one inbound or outbound message's routed Manager for restart-safe L1 thread affinity."""
    global _route_write_counter
    if not message_id or not message_id.strip() or not chat_id or not chat_id.strip():
        return
    reader = pool or get_pool()
    await reader.execute(
        "INSERT INTO chat_message_routes (channel_id, message_id, chat_id, manager_id, direction, route_layer, thread_id) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7) ON CONFLICT (channel_id, message_id) DO NOTHING",
        channel_id,
        message_id.strip(),
        chat_id.strip(),
        manager_id,
        direction,
        route_layer,
        thread_id.strip() if isinstance(thread_id, str) and thread_id.strip() else None,
    )
    _route_write_counter += 1
    if _route_write_counter % _ROUTE_PRUNE_EVERY == 0:
        try:
            await prune_message_routes(days=30, pool=reader)
        except Exception:
            logger.debug("could not prune old chat_message_routes", exc_info=True)


async def prune_message_routes(*, days: int = 30, pool: _Reader | None = None) -> int:
    """Delete route ledger entries older than ``days`` days."""
    reader = pool or get_pool()
    result = await reader.execute(
        "DELETE FROM chat_message_routes WHERE created_at < now() - make_interval(days => $1)",
        int(days),
    )
    try:
        return int(result.split()[-1])
    except (IndexError, ValueError):
        return 0


async def lookup_message_route(
    channel_id: str,
    chat_id: str,
    *,
    message_ids: Sequence[str] = (),
    thread_id: str | None = None,
    pool: _Reader | None = None,
) -> str | None:
    """Resolve the Manager owning a replied message (in priority order) or thread."""
    reader = pool or get_pool()
    cleaned_ids = [mid.strip() for mid in message_ids if isinstance(mid, str) and mid.strip()]
    if cleaned_ids:
        rows = await reader.fetch(
            "SELECT message_id, manager_id FROM chat_message_routes "
            "WHERE channel_id = $1 AND chat_id = $2 AND message_id = ANY($3::text[])",
            channel_id,
            chat_id,
            cleaned_ids,
        )
        by_id = {row["message_id"]: row["manager_id"] for row in rows}
        for mid in cleaned_ids:
            if mid in by_id:
                return by_id[mid]
    if isinstance(thread_id, str) and thread_id.strip():
        return await reader.fetchval(
            "SELECT manager_id FROM chat_message_routes "
            "WHERE channel_id = $1 AND chat_id = $2 AND thread_id = $3 "
            "ORDER BY created_at DESC LIMIT 1",
            channel_id,
            chat_id,
            thread_id.strip(),
        )
    return None


async def latest_chat_route_manager(
    channel_id: str,
    chat_id: str,
    *,
    pool: _Reader | None = None,
) -> str | None:
    """Most recently routed Manager for ``(channel_id, chat_id)``, or None if no route exists."""
    if not channel_id or not chat_id:
        return None
    reader = pool or get_pool()
    return await reader.fetchval(
        "SELECT manager_id FROM chat_message_routes "
        "WHERE channel_id = $1 AND chat_id = $2 "
        "ORDER BY created_at DESC LIMIT 1",
        channel_id,
        chat_id,
    )


async def load_handoff_messages(
    session_id: str,
    previous_manager_id: str,
    *,
    is_operator: bool,
    limit: int,
    pool: _Reader | None = None,
) -> list[dict[str, Any]]:
    """Read recent messages from ``previous_manager_id`` within the exact same trust boundary.

    - Non-operator callers (``is_operator=False``) ONLY ever read rows whose ``manager_session``
      belongs to a ``manager_sessions`` row with ``audience = 'shared'`` (fail-closed: never reads
      operator turns, ``main``, or NULL-session rows).
    - Operator callers (``is_operator=True``) ONLY read operator-boundary rows (``audience = 'operator'``,
      ``audience IS NULL``, ``manager_session = 'main'``, or legacy NULL ``manager_session``).
    """
    if not session_id or not previous_manager_id or limit <= 0:
        return []
    reader = pool or get_pool()
    if is_operator:
        rows = await reader.fetch(
            "SELECT role, content, created_at, sender_kind, sender_name FROM ("
            "  SELECT m.id, m.role, m.content, m.created_at, m.sender_kind, m.sender_name "
            "  FROM chat_messages m "
            "  WHERE m.session_id = $1 "
            "    AND ("
            "      m.manager_session IS NULL "
            "      OR m.manager_session = 'main' "
            "      OR EXISTS ("
            "        SELECT 1 FROM manager_sessions ms "
            "        WHERE ms.manager_id = $2 AND ms.session_key = m.manager_session "
            "          AND (ms.audience IS NULL OR ms.audience = 'operator')"
            "      )"
            "    ) "
            "  ORDER BY m.id DESC LIMIT $3"
            ") recent ORDER BY id ASC",
            session_id,
            previous_manager_id,
            int(limit),
        )
    else:
        rows = await reader.fetch(
            "SELECT role, content, created_at, sender_kind, sender_name FROM ("
            "  SELECT m.id, m.role, m.content, m.created_at, m.sender_kind, m.sender_name "
            "  FROM chat_messages m "
            "  WHERE m.session_id = $1 "
            "    AND m.manager_session IS NOT NULL "
            "    AND EXISTS ("
            "      SELECT 1 FROM manager_sessions ms "
            "      WHERE ms.manager_id = $2 AND ms.session_key = m.manager_session "
            "        AND ms.audience = 'shared'"
            "    ) "
            "  ORDER BY m.id DESC LIMIT $3"
            ") recent ORDER BY id ASC",
            session_id,
            previous_manager_id,
            int(limit),
        )
    return [dict(row) for row in rows]


async def validate_default_scope(conn: _Reader, scope: object, legacy_allowed: bool = False) -> None:
    """Validate the operator's choice before writing; CHECKs remain the final guard."""
    if scope == "full":
        raise ValueError("full is only for the operator's own session")
    if scope == "legacy" and not legacy_allowed:
        raise ValueError("legacy is kept only on bindings that existed before scopes; choose another scope")
    if scope is not None and not await conn.fetchval(
            "SELECT true FROM capability_sets WHERE id = $1 AND deleted_at IS NULL", scope):
        raise ValueError("unknown or deleted capability set")


async def delete_binding(channel_id: str, chat_id: str, *, conn: asyncpg.Connection,
                         before_write: Callable[[], Awaitable[None]] | None = None) -> bool:
    """Unbind idempotently. Suppression history and all chat/task ownership stay."""
    _chat_id(channel_id, chat_id)
    _transaction(conn)
    await _channel(channel_id, conn, lock=True)
    if before_write is not None:
        await before_write()
    return await conn.fetchval(
        "DELETE FROM manager_chat_bindings WHERE channel_id = $1 AND chat_id = $2 RETURNING true",
        channel_id, chat_id) is True


async def routing_snapshot(channel_id: str, *, conn: asyncpg.Connection) -> RoutingSnapshot:
    """A consistent bot policy, explicit rows and chat admissions, held stable until the caller commits."""
    from . import chat_admissions

    _transaction(conn)
    row = await _channel(channel_id, conn, lock=True)
    return RoutingSnapshot(channel_id=channel_id, manager_id=row["manager_id"],
                           bound_chats_only=row["bound_chats_only"],
                           bindings=await list_bindings(channel_id, pool=conn),
                           routing_mode=row["routing_mode"],
                           default_admit_mode=row["default_admit_mode"],
                           reply_attribution=row["reply_attribution"],
                           handoff_context_turns=int(row["handoff_context_turns"]),
                           admissions=await chat_admissions.list_admissions(channel_id, pool=conn))


async def set_bound_chats_only(channel_id: str, enabled: bool, *, conn: asyncpg.Connection,
                              before_write: Callable[[], Awaitable[None]] | None = None) -> RoutingSnapshot:
    """Dedicated policy write; ordinary bot config saves must never set this column."""
    if not isinstance(enabled, bool):
        raise ValueError("bound_chats_only must be a boolean")
    _transaction(conn)
    await _channel(channel_id, conn, lock=True)
    if before_write is not None:
        await before_write()
    await conn.execute("UPDATE channel_configs SET bound_chats_only = $2, updated_at = now() WHERE channel_id = $1",
                       channel_id, enabled)
    return await routing_snapshot(channel_id, conn=conn)


async def record_seen(channel_id: str, chat_id: str, name: str | None = None, *, suppressed: bool,
                      pool: asyncpg.Pool | None = None) -> None:
    """Observe metadata only; ``suppressed`` means bound-only refused this message.

    Keep every observed identity until bot removal, but only the newest 20
    suppressed identities. Binding never clears a historical suppressed row.
    Missing bots and recording failures cannot affect message delivery or silence.
    """
    _chat_id(channel_id, chat_id)
    if name is not None and not isinstance(name, str):
        raise ValueError("name must be a string or null")
    if not isinstance(suppressed, bool):
        raise ValueError("suppressed must be a boolean")
    name = (name.strip()[:200] or None) if name is not None else None
    try:
        pool = pool or get_pool()
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1::integer, hashtext($2))", _OBSERVATION_LOCK, channel_id)
            # The FK's KEY SHARE protects against removal until both upserts commit.
            row = await conn.fetchrow(
                "SELECT channel_type FROM channel_configs WHERE channel_id = $1 FOR KEY SHARE", channel_id)
            if row is None:
                return
            if row["channel_type"] != _kind(channel_id):
                raise ValueError("channel must be a native Telegram or Lark bot")
            for table in ("channel_seen_chats", "channel_unbound_chats") if suppressed else ("channel_seen_chats",):
                await conn.execute(
                    f"INSERT INTO {table} (channel_id, chat_id, name, last_at) VALUES ($1, $2, $3, clock_timestamp()) "
                    f"ON CONFLICT (channel_id, chat_id) DO UPDATE SET count = {table}.count + 1, "
                    f"name = coalesce(EXCLUDED.name, {table}.name), last_at = EXCLUDED.last_at", channel_id, chat_id, name)
            if suppressed:
                await conn.execute(
                    "DELETE FROM channel_unbound_chats WHERE channel_id = $1 AND chat_id NOT IN ("
                    "SELECT chat_id FROM channel_unbound_chats WHERE channel_id = $1 "
                    "ORDER BY last_at DESC, chat_id ASC LIMIT $2)", channel_id, UNBOUND_KEPT)
    except ValueError:
        raise
    except Exception:
        logger.exception("could not record chat metadata for bot %s", channel_id)


async def catchup_chats(channel_id: str, limit: int, *, pool: _Reader | None = None) -> list[str]:
    """Bound and admitted chats first, then the default Manager's chats observed in the last day."""
    rows = await (pool or get_pool()).fetch(
        "SELECT chat_id FROM ("
        "SELECT chat_id, 0 AS priority FROM ("
        "SELECT chat_id FROM manager_chat_bindings WHERE channel_id = $1 UNION "
        "SELECT chat_id FROM channel_chat_admissions WHERE channel_id = $1 AND admit_mode <> 'off'"
        ") configured UNION ALL "
        "SELECT s.chat_id, 1 AS priority FROM channel_seen_chats s "
        "JOIN channel_configs c ON c.channel_id = s.channel_id "
        "WHERE s.channel_id = $1 AND NOT c.bound_chats_only "
        "AND s.last_at >= clock_timestamp() - interval '24 hours' "
        "AND NOT EXISTS (SELECT 1 FROM manager_chat_bindings b WHERE b.channel_id = $1 AND b.chat_id = s.chat_id) "
        "AND NOT EXISTS (SELECT 1 FROM channel_chat_admissions a WHERE a.channel_id = $1 AND a.chat_id = s.chat_id AND a.admit_mode <> 'off')"
        ") candidates ORDER BY priority, chat_id LIMIT $2", channel_id, limit)
    return [row["chat_id"] for row in rows]


async def chat_names(channel_id: str, chat_ids: Sequence[str], *, pool: _Reader | None = None) -> dict[str, str]:
    """The names observed for ``chat_ids`` on one bot; a chat never seen with a name is left out."""
    if not chat_ids:
        return {}
    rows = await (pool or get_pool()).fetch(
        "SELECT chat_id, name FROM channel_seen_chats WHERE channel_id = $1 AND chat_id = ANY($2::text[]) "
        "AND name IS NOT NULL", channel_id, list(dict.fromkeys(chat_ids)))
    return {row["chat_id"]: row["name"] for row in rows}


async def list_channel_chats(channel_id: str, limit: int = 100, after: str | None = None, *,
                             pool: _Reader | None = None) -> list[ChannelChat]:
    """Page the full observed catalog plus explicit bindings, by chat_id ASC.

    ``count``/``last_at`` describe observations; ``unbound_*`` describe only
    suppressed messages. A never-observed binding has null observation fields.
    The cursor is an exclusive native id, ordered as text, not as an integer.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        raise ValueError("limit must be between 1 and 200")
    if after is not None:
        _chat_id(channel_id, after)
    reader = pool or get_pool()
    await _channel(channel_id, reader)
    rows = await reader.fetch(
        "WITH identities AS ("
        "SELECT chat_id FROM channel_seen_chats WHERE channel_id = $1 UNION "
        "SELECT chat_id FROM manager_chat_bindings WHERE channel_id = $1) "
        "SELECT $1::text AS channel_id, i.chat_id, s.name, s.count, s.last_at, b.manager_id, "
        "b.created_at AS binding_created_at, u.count AS unbound_count, u.last_at AS unbound_last_at "
        "FROM identities i LEFT JOIN channel_seen_chats s ON s.channel_id = $1 AND s.chat_id = i.chat_id "
        "LEFT JOIN manager_chat_bindings b ON b.channel_id = $1 AND b.chat_id = i.chat_id "
        "LEFT JOIN channel_unbound_chats u ON u.channel_id = $1 AND u.chat_id = i.chat_id "
        "WHERE ($2::text IS NULL OR i.chat_id > $2) ORDER BY i.chat_id ASC LIMIT $3", channel_id, after, limit)
    return [ChannelChat(**dict(row)) for row in rows]
