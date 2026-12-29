"""PostgreSQL persistence for Multi-Bot Group Rooms, members, messages, and wake outbox (Migration 2950)."""

from __future__ import annotations

import json
import secrets
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

import asyncpg

from .connection import get_pool


class BotRoomNotFound(LookupError):
    """Raised when a Bot Group Room or message does not exist."""

    def __init__(self, message: str, *, reason: str = "room_not_found") -> None:
        super().__init__(message)
        self.reason = reason


class BotRoomConflict(RuntimeError):
    """Raised when a room state forbids posting or updating members."""

    def __init__(self, message: str, *, reason: str = "room_archived") -> None:
        super().__init__(message)
        self.reason = reason


def new_room_id() -> str:
    return f"bgr_{secrets.token_hex(6)}"


def new_message_id() -> str:
    return f"bgrm_{secrets.token_hex(6)}"


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _json_loads(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, str):
        try:
            return json.loads(value)
        except Exception:
            return default
    return value


def _iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value) if value is not None else None


def _room_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "room_id": str(row["room_id"]),
        "name": str(row["name"]),
        "topic": str(row["topic"] or ""),
        "status": str(row["status"]),
        "work_item_id": row["work_item_id"],
        "target_host_id": row["target_host_id"],
        "max_wakes_per_message": int(row["max_wakes_per_message"]),
        "max_auto_rounds": int(row["max_auto_rounds"]),
        "auto_round_count": int(row["auto_round_count"]),
        "created_by": str(row["created_by"] or "operator"),
        "created_at": _iso(row["created_at"]),
        "updated_at": _iso(row["updated_at"]),
        "archived_at": _iso(row["archived_at"]),
    }


def _member_row(row: Mapping[str, Any]) -> dict[str, Any]:
    bot_id = str(row["bot_id"])
    name = row.get("name") if isinstance(row, Mapping) else row["name"]
    enabled = row.get("enabled") if isinstance(row, Mapping) else row["enabled"]
    return {
        "room_id": str(row["room_id"]),
        "bot_id": bot_id,
        "name": str(name) if name else bot_id,
        "role": str(row["role"]),
        "muted": bool(row["muted"]),
        "enabled": bool(enabled) if enabled is not None else True,
        "joined_at": _iso(row["joined_at"]),
    }


def _message_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "message_id": str(row["message_id"]),
        "room_id": str(row["room_id"]),
        "sender_kind": str(row["sender_kind"]),
        "sender_id": str(row["sender_id"]),
        "body": str(row["body"]),
        "mentions": list(_json_loads(row["mentions_json"], [])),
        "woken_bots": list(_json_loads(row["woken_bots_json"], [])),
        "suppressed_bots": list(_json_loads(row["suppressed_bots_json"], [])),
        "wake_suppressed_reason": row["wake_suppressed_reason"],
        "reply_to_message_id": row["reply_to_message_id"],
        "idempotency_key": row["idempotency_key"],
        "round_no": int(row["round_no"]),
        "created_at": _iso(row["created_at"]),
    }


def _outbox_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "outbox_id": int(row["outbox_id"]),
        "message_id": str(row["message_id"]),
        "room_id": str(row["room_id"]),
        "target_bot_id": str(row["target_bot_id"]),
        "target_host_id": row["target_host_id"],
        "status": str(row["status"]),
        "attempts": int(row["attempts"]),
        "last_error": str(row["last_error"] or ""),
        "created_at": _iso(row["created_at"]),
        "dispatched_at": _iso(row["dispatched_at"]),
    }


async def _fetch_members(conn: Any, room_id: str) -> list[dict[str, Any]]:
    rows = await conn.fetch(
        """
        SELECT rm.room_id, rm.bot_id, rm.role, rm.muted, rm.joined_at,
               m.name, m.enabled, m.routing_aliases
        FROM bot_group_room_members rm
        JOIN managers m ON m.id = rm.bot_id
        WHERE rm.room_id = $1
        ORDER BY
            CASE rm.role WHEN 'coordinator' THEN 0 WHEN 'member' THEN 1 ELSE 2 END,
            rm.joined_at ASC,
            rm.bot_id ASC
        """,
        room_id,
    )
    results: list[dict[str, Any]] = []
    for row in rows:
        item = _member_row(row)
        raw_aliases = _json_loads(row["routing_aliases"], []) if "routing_aliases" in row else []
        if isinstance(raw_aliases, (list, tuple)):
            item["_aliases"] = [str(a).strip() for a in raw_aliases if str(a).strip()]
        else:
            item["_aliases"] = []
        results.append(item)
    return results


def strip_member_internals(member: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in member.items() if not k.startswith("_")}


async def create_room(
    *,
    name: str,
    topic: str = "",
    members: Sequence[tuple[str, str, bool]],
    work_item_id: str | None = None,
    target_host_id: str | None = None,
    max_wakes_per_message: int = 2,
    max_auto_rounds: int = 6,
    created_by: str = "operator",
    pool: asyncpg.Pool | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Create a Bot Group Room and its initial membership rows in one transaction."""
    db = pool or get_pool()
    room_id = new_room_id()
    async with db.acquire() as conn:
        async with conn.transaction():
            room_row = await conn.fetchrow(
                """
                INSERT INTO bot_group_rooms (
                    room_id, name, topic, status,
                    work_item_id, target_host_id,
                    max_wakes_per_message, max_auto_rounds,
                    auto_round_count, created_by
                )
                VALUES ($1, $2, $3, 'active', $4, $5, $6, $7, 0, $8)
                RETURNING *
                """,
                room_id,
                name,
                topic,
                work_item_id,
                target_host_id,
                int(max_wakes_per_message),
                int(max_auto_rounds),
                created_by,
            )
            for bot_id, role, muted in members:
                await conn.execute(
                    """
                    INSERT INTO bot_group_room_members (room_id, bot_id, role, muted)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT (room_id, bot_id) DO UPDATE
                    SET role = EXCLUDED.role, muted = EXCLUDED.muted
                    """,
                    room_id,
                    bot_id,
                    role,
                    bool(muted),
                )
            member_rows = await _fetch_members(conn, room_id)
            return _room_row(room_row), [strip_member_internals(m) for m in member_rows]


async def get_room(
    room_id: str,
    *,
    include_members: bool = True,
    include_messages: bool = True,
    include_member_internals: bool = False,
    after_message_id: str | None = None,
    limit: int = 50,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any]:
    db = pool or get_pool()
    row = await db.fetchrow("SELECT * FROM bot_group_rooms WHERE room_id = $1", room_id)
    if row is None:
        raise BotRoomNotFound(f"bot group room {room_id!r} not found", reason="room_not_found")
    result: dict[str, Any] = {"room": _room_row(row)}
    if include_members:
        members = await _fetch_members(db, room_id)
        result["members"] = members if include_member_internals else [strip_member_internals(m) for m in members]
    if include_messages:
        clamped_limit = max(1, min(int(limit), 200))
        if after_message_id:
            anchor = await db.fetchrow(
                "SELECT created_at, message_id FROM bot_group_room_messages WHERE room_id = $1 AND message_id = $2",
                room_id,
                after_message_id,
            )
            if anchor is None:
                raise BotRoomNotFound(
                    f"message {after_message_id!r} not found in room {room_id!r}",
                    reason="message_not_found",
                )
            msg_rows = await db.fetch(
                """
                SELECT * FROM bot_group_room_messages
                WHERE room_id = $1
                  AND (created_at, message_id) > ($2, $3)
                ORDER BY created_at ASC, message_id ASC
                LIMIT $4
                """,
                room_id,
                anchor["created_at"],
                anchor["message_id"],
                clamped_limit,
            )
            result["messages"] = [_message_row(m) for m in msg_rows]
        else:
            # Fetch the latest `clamped_limit` messages and return in chronological order.
            msg_rows = await db.fetch(
                """
                SELECT * FROM (
                    SELECT * FROM bot_group_room_messages
                    WHERE room_id = $1
                    ORDER BY created_at DESC, message_id DESC
                    LIMIT $2
                ) sub
                ORDER BY created_at ASC, message_id ASC
                """,
                room_id,
                clamped_limit,
            )
            result["messages"] = [_message_row(m) for m in msg_rows]
    return result


async def list_rooms(
    *,
    status: str | None = None,
    bot_id: str | None = None,
    work_item_id: str | None = None,
    limit: int = 50,
    pool: asyncpg.Pool | None = None,
) -> list[dict[str, Any]]:
    db = pool or get_pool()
    clamped_limit = max(1, min(int(limit), 100))
    clauses: list[str] = []
    params: list[Any] = []

    if status:
        params.append(status)
        clauses.append(f"r.status = ${len(params)}")
    if bot_id:
        params.append(bot_id)
        clauses.append(
            f"EXISTS (SELECT 1 FROM bot_group_room_members rm "
            f"WHERE rm.room_id = r.room_id AND rm.bot_id = ${len(params)})"
        )
    if work_item_id:
        params.append(work_item_id)
        clauses.append(f"r.work_item_id = ${len(params)}")

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(clamped_limit)
    rows = await db.fetch(
        f"""
        SELECT r.* FROM bot_group_rooms r
        {where}
        ORDER BY r.updated_at DESC, r.room_id DESC
        LIMIT ${len(params)}
        """,
        *params,
    )
    return [_room_row(r) for r in rows]


async def list_members(
    room_id: str,
    *,
    include_internals: bool = False,
    pool: asyncpg.Pool | None = None,
) -> list[dict[str, Any]]:
    db = pool or get_pool()
    exists = await db.fetchval("SELECT 1 FROM bot_group_rooms WHERE room_id = $1", room_id)
    if not exists:
        raise BotRoomNotFound(f"bot group room {room_id!r} not found", reason="room_not_found")
    members = await _fetch_members(db, room_id)
    return members if include_internals else [strip_member_internals(m) for m in members]


async def update_members(
    room_id: str,
    *,
    add_bot_ids: Sequence[str] = (),
    remove_bot_ids: Sequence[str] = (),
    roles: Mapping[str, str] | None = None,
    muted: Mapping[str, bool] | None = None,
    pool: asyncpg.Pool | None = None,
) -> list[dict[str, Any]]:
    db = pool or get_pool()
    async with db.acquire() as conn:
        async with conn.transaction():
            room = await conn.fetchrow("SELECT status FROM bot_group_rooms WHERE room_id = $1", room_id)
            if room is None:
                raise BotRoomNotFound(f"bot group room {room_id!r} not found", reason="room_not_found")
            if room["status"] == "archived":
                raise BotRoomConflict(f"bot group room {room_id!r} is archived", reason="room_archived")

            for bot_id in add_bot_ids:
                role = (roles or {}).get(bot_id, "member")
                is_muted = bool((muted or {}).get(bot_id, False))
                await conn.execute(
                    """
                    INSERT INTO bot_group_room_members (room_id, bot_id, role, muted)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT (room_id, bot_id) DO NOTHING
                    """,
                    room_id,
                    bot_id,
                    role,
                    is_muted,
                )

            for bot_id in remove_bot_ids:
                await conn.execute(
                    "DELETE FROM bot_group_room_members WHERE room_id = $1 AND bot_id = $2",
                    room_id,
                    bot_id,
                )

            if roles:
                for bot_id, role in roles.items():
                    await conn.execute(
                        "UPDATE bot_group_room_members SET role = $3 WHERE room_id = $1 AND bot_id = $2",
                        room_id,
                        bot_id,
                        role,
                    )

            if muted:
                for bot_id, is_muted in muted.items():
                    await conn.execute(
                        "UPDATE bot_group_room_members SET muted = $3 WHERE room_id = $1 AND bot_id = $2",
                        room_id,
                        bot_id,
                        bool(is_muted),
                    )

            await conn.execute(
                "UPDATE bot_group_rooms SET updated_at = now() WHERE room_id = $1",
                room_id,
            )
            member_rows = await _fetch_members(conn, room_id)
            return [strip_member_internals(m) for m in member_rows]


async def archive_room(room_id: str, *, pool: asyncpg.Pool | None = None) -> dict[str, Any]:
    db = pool or get_pool()
    row = await db.fetchrow(
        """
        UPDATE bot_group_rooms
        SET status = 'archived',
            archived_at = COALESCE(archived_at, now()),
            updated_at = now()
        WHERE room_id = $1
        RETURNING *
        """,
        room_id,
    )
    if row is None:
        raise BotRoomNotFound(f"bot group room {room_id!r} not found", reason="room_not_found")
    return _room_row(row)


async def find_message_by_idempotency_key(
    room_id: str,
    sender_id: str,
    idempotency_key: str,
    *,
    conn: asyncpg.Connection | None = None,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any] | None:
    db = conn or pool or get_pool()
    row = await db.fetchrow(
        """
        SELECT * FROM bot_group_room_messages
        WHERE room_id = $1 AND sender_id = $2 AND idempotency_key = $3
        """,
        room_id,
        sender_id,
        idempotency_key,
    )
    return _message_row(row) if row is not None else None


async def get_message(message_id: str, *, pool: asyncpg.Pool | None = None) -> dict[str, Any] | None:
    db = pool or get_pool()
    row = await db.fetchrow("SELECT * FROM bot_group_room_messages WHERE message_id = $1", message_id)
    return _message_row(row) if row is not None else None


async def append_message_with_wakes(
    *,
    room_id: str,
    sender_kind: str,
    sender_id: str,
    body: str,
    mentions: Sequence[str],
    woken_bots: Sequence[str],
    suppressed_bots: Sequence[str],
    wake_suppressed_reason: str | None,
    reply_to_message_id: str | None = None,
    idempotency_key: str | None = None,
    round_no: int = 1,
    new_auto_round_count: int = 0,
    target_host_id: str | None = None,
    system_convergence_body: str | None = None,
    pool: asyncpg.Pool | None = None,
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], dict[str, Any] | None, bool]:
    """Persist a group room message, update room auto_round_count, and enqueue outbox rows atomically.

    Returns ``(updated_room, message, outbox_rows, system_message_or_none, deduplicated)``.
    """
    db = pool or get_pool()
    async with db.acquire() as conn:
        async with conn.transaction():
            if idempotency_key:
                existing = await find_message_by_idempotency_key(room_id, sender_id, idempotency_key, conn=conn)
                if existing is not None:
                    room_row = await conn.fetchrow("SELECT * FROM bot_group_rooms WHERE room_id = $1", room_id)
                    if room_row is None:
                        raise BotRoomNotFound(f"bot group room {room_id!r} not found", reason="room_not_found")
                    return _room_row(room_row), existing, [], None, True

            message_id = new_message_id()
            try:
                msg_row = await conn.fetchrow(
                    """
                    INSERT INTO bot_group_room_messages (
                        message_id, room_id, sender_kind, sender_id, body,
                        mentions_json, woken_bots_json, suppressed_bots_json,
                        wake_suppressed_reason, reply_to_message_id,
                        idempotency_key, round_no
                    )
                    VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7::jsonb, $8::jsonb, $9, $10, $11, $12)
                    RETURNING *
                    """,
                    message_id,
                    room_id,
                    sender_kind,
                    sender_id,
                    body,
                    _json_dumps(list(mentions)),
                    _json_dumps(list(woken_bots)),
                    _json_dumps(list(suppressed_bots)),
                    wake_suppressed_reason,
                    reply_to_message_id,
                    idempotency_key,
                    max(1, int(round_no)),
                )
            except asyncpg.UniqueViolationError:
                if idempotency_key:
                    existing = await find_message_by_idempotency_key(room_id, sender_id, idempotency_key, conn=conn)
                    if existing is not None:
                        room_row = await conn.fetchrow("SELECT * FROM bot_group_rooms WHERE room_id = $1", room_id)
                        if room_row is None:
                            raise BotRoomNotFound(f"bot group room {room_id!r} not found", reason="room_not_found")
                        return _room_row(room_row), existing, [], None, True
                raise

            room_row = await conn.fetchrow(
                """
                UPDATE bot_group_rooms
                SET auto_round_count = $2,
                    updated_at = now()
                WHERE room_id = $1
                RETURNING *
                """,
                room_id,
                max(0, int(new_auto_round_count)),
            )
            if room_row is None:
                raise BotRoomNotFound(f"bot group room {room_id!r} not found", reason="room_not_found")

            outbox_rows: list[dict[str, Any]] = []
            for bot_id in woken_bots:
                ob_row = await conn.fetchrow(
                    """
                    INSERT INTO bot_group_room_wake_outbox (
                        message_id, room_id, target_bot_id, target_host_id, status
                    )
                    VALUES ($1, $2, $3, $4, 'pending')
                    ON CONFLICT (message_id, target_bot_id) DO NOTHING
                    RETURNING *
                    """,
                    message_id,
                    room_id,
                    bot_id,
                    target_host_id,
                )
                if ob_row is not None:
                    outbox_rows.append(_outbox_row(ob_row))

            system_msg: dict[str, Any] | None = None
            if system_convergence_body:
                sys_id = new_message_id()
                sys_row = await conn.fetchrow(
                    """
                    INSERT INTO bot_group_room_messages (
                        message_id, room_id, sender_kind, sender_id, body,
                        mentions_json, woken_bots_json, suppressed_bots_json,
                        wake_suppressed_reason, reply_to_message_id,
                        idempotency_key, round_no
                    )
                    VALUES ($1, $2, 'system', 'bot_rooms', $3, '[]'::jsonb, '[]'::jsonb, '[]'::jsonb, NULL, $4, NULL, $5)
                    RETURNING *
                    """,
                    sys_id,
                    room_id,
                    system_convergence_body,
                    message_id,
                    max(1, int(round_no)),
                )
                if sys_row is not None:
                    system_msg = _message_row(sys_row)

            return _room_row(room_row), _message_row(msg_row), outbox_rows, system_msg, False


async def list_pending_outbox(
    *,
    max_attempts: int = 5,
    limit: int = 100,
    pool: asyncpg.Pool | None = None,
) -> list[dict[str, Any]]:
    db = pool or get_pool()
    rows = await db.fetch(
        """
        SELECT o.*, m.sender_kind, m.sender_id, m.body, m.round_no, m.mentions_json,
               r.name AS room_name, r.topic AS room_topic, r.work_item_id,
               r.auto_round_count, r.max_auto_rounds
        FROM bot_group_room_wake_outbox o
        JOIN bot_group_room_messages m ON m.message_id = o.message_id
        JOIN bot_group_rooms r ON r.room_id = o.room_id
        WHERE o.status = 'pending' AND o.attempts < $1
        ORDER BY o.created_at ASC, o.outbox_id ASC
        LIMIT $2
        """,
        int(max_attempts),
        max(1, min(int(limit), 500)),
    )
    results: list[dict[str, Any]] = []
    for row in rows:
        item = _outbox_row(row)
        item["sender_kind"] = str(row["sender_kind"])
        item["sender_id"] = str(row["sender_id"])
        item["body"] = str(row["body"])
        item["round_no"] = int(row["round_no"])
        item["mentions"] = list(_json_loads(row["mentions_json"], []))
        item["room_name"] = str(row["room_name"])
        item["room_topic"] = str(row["room_topic"] or "")
        item["work_item_id"] = row["work_item_id"]
        item["auto_round_count"] = int(row["auto_round_count"])
        item["max_auto_rounds"] = int(row["max_auto_rounds"])
        results.append(item)
    return results


async def mark_outbox_dispatched(outbox_id: int, *, pool: asyncpg.Pool | None = None) -> None:
    db = pool or get_pool()
    await db.execute(
        """
        UPDATE bot_group_room_wake_outbox
        SET status = 'dispatched',
            attempts = attempts + 1,
            dispatched_at = now(),
            last_error = ''
        WHERE outbox_id = $1
        """,
        int(outbox_id),
    )


async def record_outbox_failure(
    outbox_id: int,
    error: str,
    *,
    max_attempts: int = 5,
    pool: asyncpg.Pool | None = None,
) -> str:
    """Increment outbox attempts and transition to ``dead_letter`` once ``attempts >= max_attempts``."""
    db = pool or get_pool()
    row = await db.fetchrow(
        """
        UPDATE bot_group_room_wake_outbox
        SET attempts = attempts + 1,
            last_error = $2,
            status = CASE WHEN attempts + 1 >= $3 THEN 'dead_letter' ELSE 'pending' END
        WHERE outbox_id = $1
        RETURNING status
        """,
        int(outbox_id),
        str(error or "")[:500],
        int(max_attempts),
    )
    return str(row["status"]) if row is not None else "dead_letter"
