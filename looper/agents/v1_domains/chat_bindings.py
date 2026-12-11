"""Operator-owned native chat routing and metadata, without transcript access."""

from ...db import chat_bindings as storage
from ...db.connection import get_pool
from .. import api_v1
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _array, _object, _BOOL, _NULL_STR, _STR
from ..channels import chat_routing
from ..channels.allowlist import AllowlistError
from ..ops import ErrorCode, OpError
from .chat_scopes import STOP_NOW, reconcile, scope_impact

_ID = {"type": "string", "minLength": 1}
_TIME = {"type": "string", "format": "date-time"}
_COUNT = {"type": "integer", "minimum": 1}
_SENDER_POLICY = {"type": "string", "enum": [policy.value for policy in storage.SenderPolicy]}
_POOL_ACCESS_SCOPE = {"type": "string", "enum": [scope.value for scope in storage.PoolAccessScope]}
POOL_MANAGER = _object({
    "manager_id": _ID, "manager_name": _STR, "manager_enabled": _BOOL, "manager_deleted": _BOOL,
    "access_scope": _POOL_ACCESS_SCOPE,
    "priority": {"type": "integer", "minimum": 0, "maximum": 1000},
    "created_at": _TIME,
}, closed=True)
POOL_MANAGER_INPUT = _object({
    "manager_id": _ID,
    "access_scope": _POOL_ACCESS_SCOPE,
    "priority": {"type": "integer", "minimum": 0, "maximum": 1000},
}, ["manager_id"], closed=True)
BINDING = _object({
    "channel_id": _ID, "chat_id": _ID, "manager_id": _ID, "created_at": _TIME,
    "channel_type": {"type": "string", "enum": ["telegram", "lark", "lark_bot"]},
    "bot_name": _STR, "chat_name": _NULL_STR, "manager_name": _STR,
    "manager_enabled": _BOOL, "manager_deleted": _BOOL, "allowed_senders": _array(_STR), "sender_policy": _SENDER_POLICY,
    "default_scope": _NULL_STR, "effective_default_scope": _STR, "legacy_allowed": _BOOL, "suggested_scope": _NULL_STR,
    "pool_managers": _array(POOL_MANAGER),
}, closed=True)
UNBOUND_CHAT = _object({"chat_id": _ID, "name": _NULL_STR, "count": _COUNT, "last_at": _TIME}, closed=True)
SEEN_CHAT = _object({
    "chat_id": _ID, "name": _NULL_STR, "count": {**_COUNT, "type": ["integer", "null"]},
    "last_at": {**_TIME, "type": ["string", "null"]},
    "binding": {"anyOf": [BINDING, {"type": "null"}]},
    "effective_manager_id": _ID, "effective_manager_name": _STR,
    "effective_manager_enabled": _BOOL, "effective_manager_deleted": _BOOL,
}, closed=True)
SCHEMAS = {"Binding": BINDING, "PoolManager": POOL_MANAGER, "SeenChat": SEEN_CHAT, "UnboundChat": UNBOUND_CHAT}


def _op(name, summary, request, result, *, risk="read"):
    return Operation(name, "POST", "/api/v1/" + name.replace(".", "/"), summary, summary,
                     request, result, risk=risk, operator_only=True, confirms=name == "manager_chat_bindings.put",
                     # a bound chat's people talk to a Manager, which answers them there
                     level=ActionLevel.EXTERNAL if name == "manager_chat_bindings.put" else ActionLevel.INSIDE)


OPERATIONS = (
    _op("manager_chat_bindings.list", "List explicit native chat bindings.",
        _object({"channel_id": _ID, "manager_id": _ID}, [], closed=True),
        _object({"bindings": _array(BINDING)}, closed=True)),
    _op("manager_chat_bindings.put", "Bind or rebind a native chat to a Manager.",
        _object({"channel_id": _ID, "chat_id": _ID, "manager_id": _ID,
                 "sender_policy": {**_SENDER_POLICY, "description": "Lark only: listed admits the channel and chat sender lists; "
                     "chat admits everyone posting in this bound chat. Omit to keep it, or reset to listed when rebinding."},
                 "default_scope": {**_NULL_STR, "description": "Group default scope id; null is the system default chat_only. "
                     "Omit to keep it (reset when the chat moves to another Manager)."},
                 "stop_now": STOP_NOW,
                 "allowed_senders": {"type": "array", "items": {"type": "string", "minLength": 1}, "maxItems": 100,
                     "description": "Senders admitted only in this chat besides the bot's allowlist: Lark open_ids or bot app ids, "
                         "or Telegram user IDs. Omit to keep them (cleared when the chat moves to another Manager); [] clears."},
                 "pool_managers": {"type": "array", "items": POOL_MANAGER_INPUT, "maxItems": storage.MAX_POOL_MANAGERS,
                     "description": "Additional Managers forming this chat's capability pool alongside the primary Manager. "
                         "Omit to keep (cleared when the primary Manager changes); [] clears."}},
                ["channel_id", "chat_id", "manager_id"], closed=True),
        _object({"binding": BINDING}, closed=True), risk="write"),
    _op("manager_chat_bindings.delete", "Remove an explicit native chat binding.",
        _object({"channel_id": _ID, "chat_id": _ID}, closed=True),
        _object({"channel_id": _ID, "chat_id": _ID, "deleted": _BOOL}, closed=True), risk="write"),
    _op("channel_chats.list", "List observed and explicitly bound native chats.",
        _object({"channel_id": _ID, "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 100},
                 "after": _ID}, ["channel_id"], closed=True),
        _object({"channel_id": _ID, "bot_manager_id": _ID, "bound_chats_only": _BOOL,
                 "chats": _array(SEEN_CHAT), "unbound_chats": {**_array(UNBOUND_CHAT), "maxItems": 20},
                 "next_cursor": _NULL_STR, "has_more": _BOOL}, closed=True)),
    _op("channel_chats.set_policy", "Set whether this bot admits only explicitly bound chats.",
        _object({"channel_id": _ID, "bound_chats_only": _BOOL}, closed=True),
        _object({"channel_id": _ID, "bound_chats_only": _BOOL}, closed=True), risk="write"),
)
RESULTS = {}

_BINDINGS = """
    SELECT b.channel_id, b.chat_id, b.manager_id, b.created_at, b.allowed_senders, b.sender_policy, c.channel_type,
           b.default_scope, coalesce(b.default_scope, 'chat_only') AS effective_default_scope, b.legacy_allowed, b.suggested_scope,
           c.display_name AS bot_name, s.name AS chat_name, m.name AS manager_name,
           (m.enabled AND m.deleted_at IS NULL) AS manager_enabled,
           (m.deleted_at IS NOT NULL) AS manager_deleted
    FROM manager_chat_bindings b JOIN channel_configs c ON c.channel_id = b.channel_id
    JOIN managers m ON m.id = b.manager_id
    LEFT JOIN channel_seen_chats s ON s.channel_id = b.channel_id AND s.chat_id = b.chat_id
"""


async def _bindings(conn, channel_id=None, manager_id=None, chat_ids=None):
    rows = await conn.fetch(_BINDINGS + """
        WHERE ($1::text IS NULL OR b.channel_id = $1)
          AND ($2::text IS NULL OR b.manager_id = $2 OR EXISTS (
              SELECT 1 FROM chat_binding_managers bm
              WHERE bm.channel_id = b.channel_id AND bm.chat_id = b.chat_id AND bm.manager_id = $2))
          AND ($3::text[] IS NULL OR b.chat_id = ANY($3)) ORDER BY b.channel_id, b.chat_id
        """, channel_id, manager_id, chat_ids)
    if not rows:
        return []
    channel_keys = [row["channel_id"] for row in rows]
    chat_keys = [row["chat_id"] for row in rows]
    pool_rows = await conn.fetch("""
        SELECT bm.channel_id, bm.chat_id, bm.manager_id, bm.access_scope, bm.priority, bm.created_at,
               m.name AS manager_name,
               (m.enabled AND m.deleted_at IS NULL) AS manager_enabled,
               (m.deleted_at IS NOT NULL) AS manager_deleted
        FROM chat_binding_managers bm
        JOIN managers m ON m.id = bm.manager_id
        JOIN unnest($1::text[], $2::text[]) AS k(channel_id, chat_id)
          ON bm.channel_id = k.channel_id AND bm.chat_id = k.chat_id
        ORDER BY bm.priority ASC, bm.created_at ASC, bm.manager_id ASC
        """, channel_keys, chat_keys)
    pool_map: dict[tuple[str, str], list[dict]] = {}
    for prow in pool_rows:
        pool_map.setdefault((prow["channel_id"], prow["chat_id"]), []).append({
            "manager_id": prow["manager_id"],
            "manager_name": prow["manager_name"],
            "manager_enabled": bool(prow["manager_enabled"]),
            "manager_deleted": bool(prow["manager_deleted"]),
            "access_scope": prow["access_scope"],
            "priority": int(prow["priority"]),
            "created_at": prow["created_at"].isoformat(),
        })
    return [{
        **dict(row),
        "created_at": row["created_at"].isoformat(),
        "pool_managers": pool_map.get((row["channel_id"], row["chat_id"]), []),
    } for row in rows]


async def _catalog(conn, arguments):
    channel_id = arguments["channel_id"]
    channel = await storage._channel(channel_id, conn)
    owner = await conn.fetchrow("SELECT name, enabled, deleted_at FROM managers WHERE id = $1", channel["manager_id"])
    limit = arguments.get("limit", 100)
    rows = await conn.fetch("""
        WITH identities AS (
            SELECT chat_id FROM channel_seen_chats WHERE channel_id = $1 UNION
            SELECT chat_id FROM manager_chat_bindings WHERE channel_id = $1)
        SELECT i.chat_id, s.name, s.count, s.last_at FROM identities i
        LEFT JOIN channel_seen_chats s ON s.channel_id = $1 AND s.chat_id = i.chat_id
        WHERE ($2::text IS NULL OR i.chat_id > $2) ORDER BY i.chat_id ASC LIMIT $3
        """, channel_id, arguments.get("after"), limit + 1)
    bindings = {row["chat_id"]: row for row in await _bindings(conn, channel_id, chat_ids=[r["chat_id"] for r in rows[:limit]])}
    chats = []
    for row in rows[:limit]:
        binding = bindings.get(row["chat_id"])
        chats.append({**dict(row), "last_at": row["last_at"].isoformat() if row["last_at"] else None,
            "binding": binding,
            "effective_manager_id": binding["manager_id"] if binding else channel["manager_id"],
            "effective_manager_name": binding["manager_name"] if binding else owner["name"],
            "effective_manager_enabled": binding["manager_enabled"] if binding else owner["enabled"] and owner["deleted_at"] is None,
            "effective_manager_deleted": binding["manager_deleted"] if binding else owner["deleted_at"] is not None})
    unbound = await conn.fetch("SELECT chat_id, name, count, last_at FROM channel_unbound_chats "
                               "WHERE channel_id = $1 ORDER BY last_at DESC, chat_id ASC LIMIT 20", channel_id)
    return {"channel_id": channel_id, "bot_manager_id": channel["manager_id"],
            "bound_chats_only": channel["bound_chats_only"], "chats": chats,
            "unbound_chats": [{**dict(row), "last_at": row["last_at"].isoformat()} for row in unbound],
            "has_more": len(rows) > limit, "next_cursor": chats[-1]["chat_id"] if len(rows) > limit else None}


def validate_arguments(schema, arguments):
    # Keep the field identifiable even when its shape fails before id validation.
    if "allowed_senders" in schema.get("properties", {}) and isinstance(arguments, dict):
        if "allowed_senders" in arguments:
            senders = arguments["allowed_senders"]
            if (not isinstance(senders, list) or len(senders) > 100
                    or any(not isinstance(sender, str) or not sender for sender in senders)):
                raise OpError(ErrorCode.INVALID, "allowed_senders: expected at most 100 non-empty sender ids")
    return api_v1.validate_arguments(schema, arguments)


async def impact(server, operation, arguments, principal, headers, confirmation=None):
    if operation.operation_id != "manager_chat_bindings.put":
        return None
    if server._channels is None:
        raise OpError(ErrorCode.UNAVAILABLE, "live channel routing is not available")
    telegram = storage._kind(arguments["channel_id"]) == "telegram"
    if telegram:
        if arguments.get("sender_policy") == "chat":
            raise OpError(ErrorCode.INVALID, "sender_policy: chat is only supported for Lark")
    storage._chat_id(arguments["channel_id"], arguments["chat_id"])
    storage._manager_id(arguments["manager_id"])
    parsed_pool = None
    if "pool_managers" in arguments:
        try:
            parsed_pool = storage.normalize_pool_managers(arguments["pool_managers"], arguments["manager_id"])
        except ValueError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None
    async with get_pool().acquire() as conn:
        manager = await conn.fetchrow("SELECT tools, revision FROM managers WHERE id = $1 AND deleted_at IS NULL",
                                    arguments["manager_id"])
        if manager is None:
            raise OpError(ErrorCode.NOT_FOUND, "Manager not found")
        previous = await conn.fetchrow("SELECT default_scope, legacy_allowed, manager_id FROM manager_chat_bindings "
            "WHERE channel_id = $1 AND chat_id = $2", arguments["channel_id"], arguments["chat_id"])
        if parsed_pool is not None:
            effective_pool = [(mid, scope) for mid, scope, _ in parsed_pool]
        elif previous is not None and previous["manager_id"] == arguments["manager_id"]:
            existing_pool = await conn.fetch(
                "SELECT manager_id, access_scope FROM chat_binding_managers WHERE channel_id = $1 AND chat_id = $2",
                arguments["channel_id"], arguments["chat_id"],
            )
            effective_pool = [(row["manager_id"], storage.PoolAccessScope(row["access_scope"])) for row in existing_pool]
        else:
            effective_pool = []
        pool_revisions: dict[str, int] = {arguments["manager_id"]: manager["revision"]}
        any_all_tools = manager["tools"] == "all"
        for mid, scope in effective_pool:
            prow = await conn.fetchrow("SELECT tools, revision FROM managers WHERE id = $1 AND deleted_at IS NULL", mid)
            if prow is None:
                raise OpError(ErrorCode.NOT_FOUND, "Manager not found")
            pool_revisions[mid] = prow["revision"]
            if scope is storage.PoolAccessScope.ALL_ADMITTED and prow["tools"] == "all":
                any_all_tools = True
        if confirmation is not None:
            confirmation["manager_revision"] = manager["revision"]
            confirmation["manager_revisions"] = pool_revisions
        policy = arguments.get("sender_policy")
        if policy is None:
            policy = await conn.fetchval("SELECT sender_policy FROM manager_chat_bindings "
                "WHERE channel_id = $1 AND chat_id = $2 AND manager_id = $3",
                arguments["channel_id"], arguments["chat_id"], arguments["manager_id"])
    value = arguments.get("default_scope", previous["default_scope"] if previous and
                          previous["manager_id"] == arguments["manager_id"] else None)
    previous_scope = (previous["default_scope"] if previous else None) or "chat_only"
    text = None
    if (value or "chat_only") != previous_scope:
        text = scope_impact(arguments["chat_id"], value or "chat_only", arguments.get("stop_now", False),
                            legacy=previous_scope == "legacy")
    if not telegram and policy == "chat" and any_all_tools:
        warning = ("Anyone in this chat, including bots, can then reach a Manager with all tools. "
                   "This Manager can run commands on this machine. Open this chat to everyone?")
        text = f"{text} {warning}" if text else warning
    return text


async def run(server, operation, arguments, principal, headers, confirmation=None):
    if operation.risk in ("write", "high") and server._channels is None:
        raise OpError(ErrorCode.UNAVAILABLE, "live channel routing is not available")
    try:
        # Reuse native identity validation at the service boundary, before any write.
        if "channel_id" in arguments:
            storage._kind(arguments["channel_id"])
        if "manager_id" in arguments:
            storage._manager_id(arguments["manager_id"])
        for field in ("chat_id", "after"):
            if field in arguments:
                storage._chat_id(arguments["channel_id"], arguments[field])
        name = operation.operation_id
        if name == "manager_chat_bindings.put":
            async with get_pool().acquire() as conn:
                previous_pool = await storage.binding_pool_manager_ids(
                    arguments["channel_id"], arguments["chat_id"], pool=conn
                )
                if "default_scope" in arguments:
                    legacy = await conn.fetchval("SELECT legacy_allowed FROM manager_chat_bindings "
                        "WHERE channel_id = $1 AND chat_id = $2 AND manager_id = $3",
                        arguments["channel_id"], arguments["chat_id"], arguments["manager_id"])
                    await storage.validate_default_scope(conn, arguments["default_scope"], bool(legacy))
            bindings = []
            async def readback(conn):
                bindings.extend(await _bindings(conn, arguments["channel_id"], chat_ids=[arguments["chat_id"]]))
            await chat_routing.bind_chat(**{key: value for key, value in arguments.items() if key != "stop_now"},
                registry=server._channels, principal_kind=principal.kind, readback=readback,
                expected_manager_revision=(confirmation or {}).get("manager_revision"),
                expected_manager_revisions=(confirmation or {}).get("manager_revisions"))
            new_pool = [bindings[0]["manager_id"], *(m["manager_id"] for m in bindings[0].get("pool_managers", ()))]
            for affected_manager_id in dict.fromkeys((*previous_pool, *new_pool)):
                await reconcile(server, affected_manager_id, arguments)
            return {"binding": bindings[0]}
        if name == "manager_chat_bindings.delete":
            deleted = await chat_routing.unbind_chat(**arguments, registry=server._channels, principal_kind=principal.kind)
            return {**arguments, "deleted": deleted}
        if name == "channel_chats.set_policy":
            await chat_routing.set_chat_policy(arguments["channel_id"], arguments["bound_chats_only"], registry=server._channels, principal_kind=principal.kind)
            return dict(arguments)
        async with get_pool().acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            if name == "channel_chats.list":
                return await _catalog(conn, arguments)
            if "channel_id" in arguments:
                await storage._channel(arguments["channel_id"], conn)
            if "manager_id" in arguments and not await conn.fetchval(
                    "SELECT deleted_at IS NULL FROM managers WHERE id = $1", arguments["manager_id"]):
                raise LookupError("Manager not found")
            return {"bindings": await _bindings(conn, **arguments)}
    except LookupError:
        raise OpError(ErrorCode.NOT_FOUND, "channel or Manager not found") from None
    except AllowlistError as exc:
        raise OpError(ErrorCode.INVALID, f"allowed_senders: {exc}") from None
    except storage.ManagerPermissionsChanged as exc:
        raise OpError(ErrorCode.CONFLICT, str(exc)) from None
    except ValueError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None
