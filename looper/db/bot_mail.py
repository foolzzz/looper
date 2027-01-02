"""PostgreSQL persistence for Async Bot Mail threads, messages, and crash-safe wake outbox (Migration 2940)."""

from __future__ import annotations

import base64
import json
import secrets
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import asyncpg

from .connection import get_pool


@asynccontextmanager
async def _tx_conn(
    *,
    conn: asyncpg.Connection | None = None,
    pool: asyncpg.Pool | None = None,
) -> AsyncIterator[asyncpg.Connection]:
    """Reuse a caller-managed transaction connection, or acquire a connection and transaction."""
    if conn is not None:
        yield conn
        return
    db = pool or get_pool()
    async with db.acquire() as acquired, acquired.transaction():
        yield acquired


class BotMailNotFound(LookupError):
    """Raised when a Bot Mail thread or message does not exist."""

    def __init__(self, message: str, *, reason: str = "thread_not_found") -> None:
        super().__init__(message)
        self.reason = reason


class BotMailConflict(RuntimeError):
    """Raised when a thread state forbids further replies or transitions."""

    def __init__(self, message: str, *, reason: str = "thread_closed") -> None:
        super().__init__(message)
        self.reason = reason


def new_thread_id() -> str:
    return f"bmt_{secrets.token_hex(6)}"


def new_message_id() -> str:
    return f"bmm_{secrets.token_hex(6)}"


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


def _thread_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "thread_id": str(row["thread_id"]),
        "subject": str(row["subject"]),
        "kind": str(row["kind"]),
        "status": str(row["status"]),
        "initiator_bot_id": str(row["initiator_bot_id"]),
        "current_owner_bot_id": str(row["current_owner_bot_id"]),
        "work_item_id": row["work_item_id"],
        "target_host_id": row["target_host_id"],
        "hop_count": int(row["hop_count"]),
        "max_hops": int(row["max_hops"]),
        "effective_capabilities": list(_json_loads(row["effective_capabilities_json"], [])),
        "circuit_break_reason": row["circuit_break_reason"],
        "created_at": _iso(row["created_at"]),
        "updated_at": _iso(row["updated_at"]),
        "closed_at": _iso(row["closed_at"]),
    }


def _message_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "message_id": str(row["message_id"]),
        "thread_id": str(row["thread_id"]),
        "parent_message_id": row["parent_message_id"],
        "from_bot_id": str(row["from_bot_id"]),
        "to_bot_id": str(row["to_bot_id"]),
        "message_kind": str(row["message_kind"]),
        "caller_tier": str(row["caller_tier"]),
        "body": str(row["body"]),
        "hop_no": int(row["hop_no"]),
        "target_host_id": row["target_host_id"],
        "idempotency_key": row["idempotency_key"],
        "wakes_target": bool(row["wakes_target"]),
        "wake_suppressed_reason": row["wake_suppressed_reason"],
        "read_at": _iso(row["read_at"]),
        "created_at": _iso(row["created_at"]),
    }


def _outbox_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "outbox_id": int(row["outbox_id"]),
        "message_id": str(row["message_id"]),
        "thread_id": str(row["thread_id"]),
        "target_bot_id": str(row["target_bot_id"]),
        "target_host_id": row["target_host_id"],
        "status": str(row["status"]),
        "attempts": int(row["attempts"]),
        "last_error": str(row["last_error"] or ""),
        "created_at": _iso(row["created_at"]),
        "dispatched_at": _iso(row["dispatched_at"]),
    }


def _encode_cursor(updated_at: datetime, thread_id: str) -> str:
    raw = json.dumps({"u": updated_at.isoformat(), "t": thread_id}).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_cursor(cursor: str) -> tuple[datetime, str]:
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8"))
        updated_at = datetime.fromisoformat(str(data["u"]))
        thread_id = str(data["t"])
        if not thread_id:
            raise ValueError("empty thread_id")
        return updated_at, thread_id
    except Exception as exc:
        raise ValueError(f"invalid cursor: {exc}") from None


async def find_by_idempotency_key(
    from_bot_id: str,
    idempotency_key: str,
    *,
    conn: asyncpg.Connection | None = None,
    pool: asyncpg.Pool | None = None,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Return ``(thread, message)`` if ``(from_bot_id, idempotency_key)`` already exists."""
    db = conn or pool or get_pool()
    msg_row = await db.fetchrow(
        """
        SELECT * FROM bot_mail_messages
        WHERE from_bot_id = $1 AND idempotency_key = $2
        """,
        from_bot_id,
        idempotency_key,
    )
    if msg_row is None:
        return None
    thread_row = await db.fetchrow(
        "SELECT * FROM bot_mail_threads WHERE thread_id = $1",
        msg_row["thread_id"],
    )
    if thread_row is None:
        return None
    return _thread_row(thread_row), _message_row(msg_row)


async def create_thread_with_message(
    *,
    subject: str,
    kind: str,
    from_bot_id: str,
    to_bot_id: str,
    current_owner_bot_id: str,
    body: str,
    caller_tier: str = "manager",
    work_item_id: str | None = None,
    target_host_id: str | None = None,
    max_hops: int = 3,
    effective_capabilities: Sequence[str] = (),
    idempotency_key: str | None = None,
    wakes_target: bool = True,
    wake_suppressed_reason: str | None = None,
    conn: asyncpg.Connection | None = None,
    pool: asyncpg.Pool | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None, bool]:
    """Create a thread, its opening message, and (when ``wakes_target``) a durable outbox row in one transaction.

    Returns ``(thread, message, outbox_row_or_none, deduplicated)``.
    """
    async with _tx_conn(conn=conn, pool=pool) as active_conn:
        if idempotency_key:
            existing = await find_by_idempotency_key(from_bot_id, idempotency_key, conn=active_conn)
            if existing is not None:
                return existing[0], existing[1], None, True

        thread_id = new_thread_id()
        message_id = new_message_id()
        try:
            async with active_conn.transaction():
                thread_row = await active_conn.fetchrow(
                    """
                    INSERT INTO bot_mail_threads (
                        thread_id, subject, kind, status,
                        initiator_bot_id, current_owner_bot_id,
                        work_item_id, target_host_id,
                        hop_count, max_hops, effective_capabilities_json
                    )
                    VALUES ($1, $2, $3, 'open', $4, $5, $6, $7, 1, $8, $9::jsonb)
                    RETURNING *
                    """,
                    thread_id,
                    subject,
                    kind,
                    from_bot_id,
                    current_owner_bot_id,
                    work_item_id,
                    target_host_id,
                    int(max_hops),
                    _json_dumps(list(effective_capabilities)),
                )
                msg_row = await active_conn.fetchrow(
                    """
                    INSERT INTO bot_mail_messages (
                        message_id, thread_id, parent_message_id,
                        from_bot_id, to_bot_id, message_kind, caller_tier,
                        body, hop_no, target_host_id, idempotency_key,
                        wakes_target, wake_suppressed_reason
                    )
                    VALUES ($1, $2, NULL, $3, $4, $5, $6, $7, 1, $8, $9, $10, $11)
                    RETURNING *
                    """,
                    message_id,
                    thread_id,
                    from_bot_id,
                    to_bot_id,
                    kind,
                    caller_tier,
                    body,
                    target_host_id,
                    idempotency_key,
                    bool(wakes_target),
                    wake_suppressed_reason,
                )
        except asyncpg.UniqueViolationError:
            if idempotency_key:
                existing = await find_by_idempotency_key(from_bot_id, idempotency_key, conn=active_conn)
                if existing is not None:
                    return existing[0], existing[1], None, True
            raise

        outbox: dict[str, Any] | None = None
        if wakes_target:
            outbox_row = await active_conn.fetchrow(
                """
                INSERT INTO bot_mail_wake_outbox (
                    message_id, thread_id, target_bot_id, target_host_id, status
                )
                VALUES ($1, $2, $3, $4, 'pending')
                RETURNING *
                """,
                message_id,
                thread_id,
                to_bot_id,
                target_host_id,
            )
            outbox = _outbox_row(outbox_row)

        return _thread_row(thread_row), _message_row(msg_row), outbox, False


async def append_reply_message(
    *,
    thread_id: str,
    parent_message_id: str,
    from_bot_id: str,
    to_bot_id: str,
    body: str,
    caller_tier: str = "manager",
    hop_no: int = 1,
    new_thread_status: str = "answered",
    circuit_break_reason: str | None = None,
    target_host_id: str | None = None,
    idempotency_key: str | None = None,
    wakes_target: bool = True,
    wake_suppressed_reason: str | None = None,
    increment_hop: bool = True,
    decision_fn: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    pool: asyncpg.Pool | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None, bool]:
    """Append a reply to an existing thread under a row lock, enforcing terminal states and hop limits."""
    db = pool or get_pool()
    async with db.acquire() as conn:
        async with conn.transaction():
            locked_row = await conn.fetchrow(
                "SELECT * FROM bot_mail_threads WHERE thread_id = $1 FOR UPDATE",
                thread_id,
            )
            if locked_row is None:
                raise BotMailNotFound(f"bot mail thread {thread_id!r} not found", reason="thread_not_found")

            if idempotency_key:
                existing = await find_by_idempotency_key(from_bot_id, idempotency_key, conn=conn)
                if existing is not None:
                    return existing[0], existing[1], None, True

            locked_thread = _thread_row(locked_row)
            if locked_thread["status"] == "closed":
                raise BotMailConflict(
                    f"bot mail thread {thread_id!r} is closed",
                    reason="thread_closed",
                )
            if locked_thread["status"] == "circuit_broken":
                raise BotMailConflict(
                    f"bot mail thread {thread_id!r} is circuit_broken (hop limit reached)",
                    reason="thread_circuit_broken",
                )

            if decision_fn is not None:
                decision = decision_fn(locked_thread)
                hop_no = int(decision["hop_no"])
                new_thread_status = str(decision["new_thread_status"])
                circuit_break_reason = decision.get("circuit_break_reason")
                wakes_target = bool(decision["wakes_target"])
                wake_suppressed_reason = decision.get("wake_suppressed_reason")
                increment_hop = bool(decision["increment_hop"])
                if target_host_id is None:
                    target_host_id = locked_thread.get("target_host_id")

            message_id = new_message_id()
            try:
                async with conn.transaction():
                    msg_row = await conn.fetchrow(
                        """
                        INSERT INTO bot_mail_messages (
                            message_id, thread_id, parent_message_id,
                            from_bot_id, to_bot_id, message_kind, caller_tier,
                            body, hop_no, target_host_id, idempotency_key,
                            wakes_target, wake_suppressed_reason
                        )
                        VALUES ($1, $2, $3, $4, $5, 'reply', $6, $7, $8, $9, $10, $11, $12)
                        RETURNING *
                        """,
                        message_id,
                        thread_id,
                        parent_message_id,
                        from_bot_id,
                        to_bot_id,
                        caller_tier,
                        body,
                        int(hop_no),
                        target_host_id,
                        idempotency_key,
                        bool(wakes_target),
                        wake_suppressed_reason,
                    )
            except asyncpg.UniqueViolationError:
                if idempotency_key:
                    existing = await find_by_idempotency_key(from_bot_id, idempotency_key, conn=conn)
                    if existing is not None:
                        return existing[0], existing[1], None, True
                raise

            if increment_hop:
                thread_row = await conn.fetchrow(
                    """
                    UPDATE bot_mail_threads
                    SET status = $2,
                        hop_count = $3,
                        circuit_break_reason = COALESCE($4, circuit_break_reason),
                        updated_at = now()
                    WHERE thread_id = $1
                      AND status NOT IN ('closed', 'circuit_broken')
                    RETURNING *
                    """,
                    thread_id,
                    new_thread_status,
                    int(hop_no),
                    circuit_break_reason,
                )
            else:
                thread_row = await conn.fetchrow(
                    """
                    UPDATE bot_mail_threads
                    SET status = $2,
                        circuit_break_reason = COALESCE($3, circuit_break_reason),
                        updated_at = now()
                    WHERE thread_id = $1
                      AND status NOT IN ('closed', 'circuit_broken')
                    RETURNING *
                    """,
                    thread_id,
                    new_thread_status,
                    circuit_break_reason,
                )

            if thread_row is None:
                raise BotMailConflict(
                    f"bot mail thread {thread_id!r} transitioned to a terminal state",
                    reason="thread_closed",
                )

            outbox: dict[str, Any] | None = None
            if wakes_target:
                outbox_row = await conn.fetchrow(
                    """
                    INSERT INTO bot_mail_wake_outbox (
                        message_id, thread_id, target_bot_id, target_host_id, status
                    )
                    VALUES ($1, $2, $3, $4, 'pending')
                    RETURNING *
                    """,
                    message_id,
                    thread_id,
                    to_bot_id,
                    target_host_id,
                )
                outbox = _outbox_row(outbox_row)

            return _thread_row(thread_row), _message_row(msg_row), outbox, False


async def get_message(message_id: str, *, pool: asyncpg.Pool | None = None) -> dict[str, Any] | None:
    db = pool or get_pool()
    row = await db.fetchrow("SELECT * FROM bot_mail_messages WHERE message_id = $1", message_id)
    return _message_row(row) if row is not None else None


async def get_thread(
    thread_id: str,
    *,
    include_messages: bool = True,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any]:
    db = pool or get_pool()
    row = await db.fetchrow("SELECT * FROM bot_mail_threads WHERE thread_id = $1", thread_id)
    if row is None:
        raise BotMailNotFound(f"bot mail thread {thread_id!r} not found", reason="thread_not_found")
    result: dict[str, Any] = {"thread": _thread_row(row)}
    if include_messages:
        msg_rows = await db.fetch(
            "SELECT * FROM bot_mail_messages WHERE thread_id = $1 ORDER BY created_at ASC, message_id ASC",
            thread_id,
        )
        result["messages"] = [_message_row(m) for m in msg_rows]
    return result


async def list_threads(
    *,
    bot_id: str | None = None,
    status: str | None = None,
    work_item_id: str | None = None,
    limit: int = 50,
    cursor: str | None = None,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any]:
    db = pool or get_pool()
    clamped_limit = max(1, min(int(limit), 100))
    clauses: list[str] = []
    params: list[Any] = []

    if bot_id:
        params.append(bot_id)
        idx = len(params)
        clauses.append(
            f"(initiator_bot_id = ${idx} OR current_owner_bot_id = ${idx} "
            f"OR EXISTS (SELECT 1 FROM bot_mail_messages m WHERE m.thread_id = bot_mail_threads.thread_id "
            f"AND (m.from_bot_id = ${idx} OR m.to_bot_id = ${idx})))"
        )
    if status:
        params.append(status)
        clauses.append(f"status = ${len(params)}")
    if work_item_id:
        params.append(work_item_id)
        clauses.append(f"work_item_id = ${len(params)}")
    if cursor:
        cursor_updated, cursor_id = _decode_cursor(cursor)
        params.append(cursor_updated)
        u_idx = len(params)
        params.append(cursor_id)
        id_idx = len(params)
        clauses.append(f"(updated_at, thread_id) < (${u_idx}, ${id_idx})")

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(clamped_limit + 1)
    rows = await db.fetch(
        f"""
        SELECT * FROM bot_mail_threads
        {where}
        ORDER BY updated_at DESC, thread_id DESC
        LIMIT ${len(params)}
        """,
        *params,
    )
    has_more = len(rows) > clamped_limit
    page = rows[:clamped_limit]
    next_cursor = _encode_cursor(page[-1]["updated_at"], str(page[-1]["thread_id"])) if has_more and page else None
    return {
        "threads": [_thread_row(r) for r in page],
        "next_cursor": next_cursor,
    }


async def close_thread(
    thread_id: str,
    *,
    reason: str | None = None,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any]:
    db = pool or get_pool()
    async with db.acquire() as conn:
        async with conn.transaction():
            existing = await conn.fetchrow(
                "SELECT thread_id FROM bot_mail_threads WHERE thread_id = $1 FOR UPDATE",
                thread_id,
            )
            if existing is None:
                raise BotMailNotFound(f"bot mail thread {thread_id!r} not found", reason="thread_not_found")
            row = await conn.fetchrow(
                """
                UPDATE bot_mail_threads
                SET status = 'closed',
                    circuit_break_reason = COALESCE($2, circuit_break_reason),
                    closed_at = COALESCE(closed_at, now()),
                    updated_at = now()
                WHERE thread_id = $1
                RETURNING *
                """,
                thread_id,
                (reason.strip() if reason and reason.strip() else None),
            )
            return _thread_row(row)


async def claim_pending_outbox(
    *,
    max_attempts: int = 5,
    limit: int = 100,
    lease_seconds: float = 30.0,
    pool: asyncpg.Pool | None = None,
) -> list[dict[str, Any]]:
    """Atomically claim a batch of due pending outbox rows with ``FOR UPDATE SKIP LOCKED`` and a lease token."""
    db = pool or get_pool()
    claim_token = f"claim:{secrets.token_hex(8)}"
    bounded_limit = max(1, min(int(limit), 500))
    bounded_lease = max(1.0, float(lease_seconds))
    async with db.acquire() as conn:
        async with conn.transaction():
            rows = await conn.fetch(
                """
                WITH candidates AS (
                    SELECT outbox_id
                    FROM bot_mail_wake_outbox
                    WHERE status = 'pending'
                      AND attempts < $1
                      AND (dispatched_at IS NULL OR dispatched_at <= now())
                    ORDER BY created_at ASC, outbox_id ASC
                    LIMIT $2
                    FOR UPDATE SKIP LOCKED
                ),
                claimed AS (
                    UPDATE bot_mail_wake_outbox o
                    SET dispatched_at = now() + make_interval(secs => $3::double precision),
                        last_error = $4
                    FROM candidates c
                    WHERE o.outbox_id = c.outbox_id
                    RETURNING o.*
                )
                SELECT o.*, m.from_bot_id, m.message_kind, m.body, m.hop_no,
                       t.subject, t.work_item_id, t.kind AS thread_kind
                FROM claimed o
                JOIN bot_mail_messages m ON m.message_id = o.message_id
                JOIN bot_mail_threads t ON t.thread_id = o.thread_id
                ORDER BY o.created_at ASC, o.outbox_id ASC
                """,
                int(max_attempts),
                bounded_limit,
                bounded_lease,
                claim_token,
            )
    results: list[dict[str, Any]] = []
    for row in rows:
        item = _outbox_row(row)
        item["claim_token"] = claim_token
        item["from_bot_id"] = str(row["from_bot_id"])
        item["message_kind"] = str(row["message_kind"])
        item["body"] = str(row["body"])
        item["hop_no"] = int(row["hop_no"])
        item["subject"] = str(row["subject"])
        item["work_item_id"] = row["work_item_id"]
        item["thread_kind"] = str(row["thread_kind"])
        results.append(item)
    return results


async def list_pending_outbox(
    *,
    max_attempts: int = 5,
    limit: int = 100,
    pool: asyncpg.Pool | None = None,
) -> list[dict[str, Any]]:
    db = pool or get_pool()
    rows = await db.fetch(
        """
        SELECT o.*, m.from_bot_id, m.message_kind, m.body, m.hop_no,
               t.subject, t.work_item_id, t.kind AS thread_kind
        FROM bot_mail_wake_outbox o
        JOIN bot_mail_messages m ON m.message_id = o.message_id
        JOIN bot_mail_threads t ON t.thread_id = o.thread_id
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
        item["from_bot_id"] = str(row["from_bot_id"])
        item["message_kind"] = str(row["message_kind"])
        item["body"] = str(row["body"])
        item["hop_no"] = int(row["hop_no"])
        item["subject"] = str(row["subject"])
        item["work_item_id"] = row["work_item_id"]
        item["thread_kind"] = str(row["thread_kind"])
        results.append(item)
    return results


async def mark_outbox_dispatched(
    outbox_id: int,
    *,
    claim_token: str | None = None,
    pool: asyncpg.Pool | None = None,
) -> bool:
    """Conditionally transition a claimed pending outbox row to ``dispatched``."""
    db = pool or get_pool()
    row = await db.fetchrow(
        """
        UPDATE bot_mail_wake_outbox
        SET status = 'dispatched',
            attempts = attempts + 1,
            dispatched_at = now(),
            last_error = ''
        WHERE outbox_id = $1
          AND status = 'pending'
          AND ($2::text IS NULL OR last_error = $2)
        RETURNING outbox_id
        """,
        int(outbox_id),
        claim_token,
    )
    return row is not None


async def record_outbox_failure(
    outbox_id: int,
    error: str,
    *,
    max_attempts: int = 5,
    claim_token: str | None = None,
    backoff_seconds: float = 0.0,
    pool: asyncpg.Pool | None = None,
) -> str:
    """Conditionally increment outbox attempts without overwriting ``dispatched`` rows."""
    db = pool or get_pool()
    bounded_backoff = max(0.0, float(backoff_seconds))
    row = await db.fetchrow(
        """
        UPDATE bot_mail_wake_outbox
        SET attempts = attempts + 1,
            last_error = $2,
            status = CASE WHEN attempts + 1 >= $3 THEN 'dead_letter' ELSE 'pending' END,
            dispatched_at = CASE
                WHEN attempts + 1 >= $3 THEN NULL
                WHEN $5::double precision > 0 THEN now() + make_interval(secs => $5::double precision)
                ELSE NULL
            END
        WHERE outbox_id = $1
          AND status = 'pending'
          AND ($4::text IS NULL OR last_error = $4)
        RETURNING status
        """,
        int(outbox_id),
        str(error or "")[:500],
        int(max_attempts),
        claim_token,
        bounded_backoff,
    )
    if row is not None:
        return str(row["status"])
    current = await db.fetchval(
        "SELECT status FROM bot_mail_wake_outbox WHERE outbox_id = $1",
        int(outbox_id),
    )
    return str(current) if current is not None else "dead_letter"
