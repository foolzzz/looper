"""Chat message persistence."""

from __future__ import annotations

import uuid
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import asyncpg

from .connection import _connection, get_pool


async def last_user_message_at(chat_session: str) -> datetime | None:
    """Last user message in a bot/chat, across its routed Manager identities.

    Channel thread ids append ``#manager-<key>`` when routed; the bot/chat before ``#`` remains the same.
    """
    return await get_pool().fetchval(
        "SELECT max(created_at) FROM chat_messages WHERE split_part(session_id, '#', 1) = $1 AND role = 'user'",
        chat_session)


async def _lock_session_write_order(conn: Any, session_id: str) -> None:
    """Acquire a per-session transaction-scoped advisory lock before allocating ``chat_messages.id``.

    Serializing inserts per session ensures BIGSERIAL id order matches commit visibility order,
    preventing incremental ``after`` cursor reads from skipping a lower-id row committed late.
    """
    if not isinstance(conn, (asyncpg.Connection, asyncpg.pool.PoolConnectionProxy)):
        return
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext('chat_messages_order'), hashtext($1))",
        session_id,
    )


async def _insert_message(
    db: asyncpg.Pool | asyncpg.Connection,
    *,
    session_id: str,
    message_id: str,
    role: str,
    content: str,
    channel: str,
    delivery_failure: str | None,
    delivery_error: str | None,
    provenance: tuple[str | None, str | None, str | None],
    entry_kind: str | None,
) -> None:
    if entry_kind is None:
        await db.execute(
            """
            INSERT INTO chat_messages (session_id, message_id, role, content, channel, created_at, delivery_failure,
                                       delivery_error, manager_session, sender_kind, sender_name)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
            ON CONFLICT (session_id, message_id) DO UPDATE
            SET content = EXCLUDED.content, delivery_failure = EXCLUDED.delivery_failure,
                delivery_error = EXCLUDED.delivery_error
            """,
            session_id, message_id, role, content, channel,
            datetime.now(timezone.utc), delivery_failure, delivery_error, *provenance,
        )
        return
    await db.execute(
        """
        INSERT INTO chat_messages (session_id, message_id, role, content, channel, created_at, delivery_failure,
                                   delivery_error, manager_session, sender_kind, sender_name, entry_kind)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
        ON CONFLICT (session_id, message_id) DO UPDATE
        SET content = EXCLUDED.content, delivery_failure = EXCLUDED.delivery_failure,
            delivery_error = EXCLUDED.delivery_error,
            entry_kind = EXCLUDED.entry_kind
        """,
        session_id, message_id, role, content, channel,
        datetime.now(timezone.utc), delivery_failure, delivery_error, *provenance, entry_kind,
    )


async def has_message(
    session_id: str,
    message_id: str,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> bool:
    """Return True if ``(session_id, message_id)`` already exists in ``chat_messages``."""
    db = pool or get_pool()
    row = await db.fetchval(
        "SELECT 1 FROM chat_messages WHERE session_id = $1 AND message_id = $2 LIMIT 1",
        session_id,
        message_id,
    )
    return row is not None


async def claim_user_message_once(
    *,
    session_id: str,
    message_id: str,
    content: str,
    channel: str = "web",
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> bool:
    """Atomically insert a user message if absent; returns True when newly claimed, False on duplicate."""
    async with _connection(pool) as (conn, _):
        async with conn.transaction():
            await _lock_session_write_order(conn, session_id)
            inserted = await conn.fetchval(
                """
                INSERT INTO chat_messages (session_id, message_id, role, content, channel, created_at)
                VALUES ($1, $2, 'user', $3, $4, $5)
                ON CONFLICT (session_id, message_id) DO NOTHING
                RETURNING id
                """,
                session_id,
                message_id,
                content,
                channel,
                datetime.now(timezone.utc),
            )
            return inserted is not None


async def save_message(
    *,
    session_id: str,
    message_id: str,
    role: str,
    content: str,
    channel: str = "web",
    delivery_failure: str | None = None,
    delivery_error: str | None = None,
    manager_session: str | None = None,
    sender_kind: str | None = None,
    sender_name: str | None = None,
    entry_kind: str | None = None,
    task_run: tuple[str, int] | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> None:
    """Store a message; a Telegram or Lark answer its channel could not send with why (``delivery_failure``, a
    ``channels.base.DeliveryFailure``) and the channel's error.

    ``entry_kind`` is ``message``, ``command`` or ``command_reply`` when the writer classified the row. A later
    save that omits it keeps the kind already stored. The column stays out of that statement, so a database that
    has not added it yet can still store the message.

    When ``task_run`` is given (``(task_id, run_no)``), ``authorize_send`` checks the task run in the same
    transaction before inserting, raising ``SupersededDelivery`` without writing when the run no longer matches.
    """
    pool = pool or get_pool()
    provenance = (manager_session, sender_kind, sender_name)
    async with _connection(pool) as conn:
        own = hasattr(conn, "is_in_transaction") and not conn.is_in_transaction()
        async with conn.transaction() if own else nullcontext():
            if task_run is not None:
                from ..agents.channels.outbound import authorize_send

                await authorize_send(owner=task_run, conn=conn)
            await _lock_session_write_order(conn, session_id)
            await _insert_message(
                conn, session_id=session_id, message_id=message_id, role=role, content=content,
                channel=channel, delivery_failure=delivery_failure, delivery_error=delivery_error,
                provenance=provenance, entry_kind=entry_kind,
            )


async def save_channel_message(
    *,
    session_id: str,
    message_id: str,
    role: str,
    content: str,
    manager_id: str,
    channel: str,
    delivery_failure: str | None = None,
    delivery_error: str | None = None,
    manager_session: str | None = None,
    sender_kind: str | None = None,
    sender_name: str | None = None,
    pool: asyncpg.Pool | None = None,
) -> None:
    """Claim/check a channel thread and write together; a different owner rejects the entire write.

    Histories predating chat_threads belong to the default Manager. A new thread is claimed by its intended
    Manager, independently of the spelling of its session id. The unique thread row serializes competing claims.
    """
    pool = pool or get_pool()
    async with pool.acquire() as conn, conn.transaction():
        owner = "manager" if await has_messages(session_id, pool=conn) else manager_id
        owner = await claim_thread(session_id, owner, pool=conn)
        if owner != manager_id:
            raise ValueError(f"chat thread belongs to {owner}")
        await save_message(session_id=session_id, message_id=message_id, role=role, content=content,
                           channel=channel, delivery_failure=delivery_failure, delivery_error=delivery_error,
                           manager_session=manager_session, sender_kind=sender_kind, sender_name=sender_name,
                           pool=conn)


async def list_messages(
    session_id: str,
    *,
    limit: int = 200,
    pool: asyncpg.Pool | None = None,
) -> list[dict[str, Any]]:
    """The session's newest ``limit`` messages, oldest first: a long conversation shows how it stands now. An
    answer its channel could not send has its ``delivery_failure`` and ``delivery_error``."""
    pool = pool or get_pool()
    rows = await pool.fetch(
        """
        SELECT message_id, role, content, channel, created_at, delivery_failure, delivery_error FROM (
            SELECT id, message_id, role, content, channel, created_at, delivery_failure, delivery_error
            FROM chat_messages
            WHERE session_id = $1
            ORDER BY id DESC
            LIMIT $2
        ) newest
        ORDER BY id ASC
        """,
        session_id, limit,
    )
    return [dict(r) for r in rows]


async def older_messages(session_id: str, *, before: int | None = None, limit: int = 200,
                         pool: asyncpg.Pool | None = None) -> tuple[list[dict[str, Any]], bool, int | None]:
    """Backward storage-order page, with the internal row id used only for the next cursor.

    Storage order preserves the legacy newest-200 read, including timestamp ties. Fetching one extra row
    determines whether the next page exists without a separate count or a racy existence check.
    """
    rows = await (pool or get_pool()).fetch(
        "SELECT id, message_id, role, content, channel, created_at, delivery_failure, delivery_error "
        "FROM chat_messages WHERE session_id = $1 AND ($2::bigint IS NULL OR id < $2) "
        "ORDER BY id DESC LIMIT $3", session_id, before, limit + 1)
    has_more = len(rows) > limit
    page = [dict(row) for row in reversed(rows[:limit])]
    next_id = page[0]["id"] if page and has_more else None
    for row in page:
        row.pop("id")
    return page, has_more, next_id


async def get_message(
    session_id: str,
    message_id: str,
    *,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any] | None:
    """Read one full chat message by ``(session_id, message_id)``."""
    row = await (pool or get_pool()).fetchrow(
        "SELECT message_id, role, content, channel, created_at, delivery_failure, delivery_error "
        "FROM chat_messages WHERE session_id = $1 AND message_id = $2",
        session_id,
        message_id,
    )
    return dict(row) if row is not None else None


# The web chat keeps each task's Planner thread under that Planner's agent id, ``planner-<task_id>``
# (web/src/pages/chat.tsx ``sessionFor``); every other chat session is a conversation with the Manager.
PLANNER_THREAD_PREFIX = "planner-"
# One task conversation, ``task-chat:<task_id>``. It is not a Manager conversation.
TASK_THREAD_PREFIX = "task-chat:"
# One direct workbench worker/specialist chat thread, ``worker-chat:<dispatch_id>``. It is not a Manager conversation.
WORKER_CHAT_PREFIX = "worker-chat:"
# What a session's listing keeps of its last message.
LAST_MESSAGE_MAX_CHARS = 200


def task_thread(task_id: str) -> str:
    return f"{TASK_THREAD_PREFIX}{task_id}"


def worker_chat_thread(dispatch_id: str) -> str:
    return f"{WORKER_CHAT_PREFIX}{dispatch_id}"


async def list_sessions(
    *,
    limit: int = 50,
    session_id: str | None = None,
    manager_id: str = "manager",
    pool: asyncpg.Pool | None = None,
) -> list[dict[str, Any]]:
    """Manager ``manager_id``'s (default: the default Manager's) conversations on every channel, the most recently active first: each session's channel,
    message count, first and last message times, and its last message's role and start (``last_role``,
    ``last_content``, up to ``LAST_MESSAGE_MAX_CHARS``). Planner threads and task conversations (``task-chat:``)
    are left out. With ``session_id``, only that session, however long ago it was active (none when it has no
    messages). A session without a
    ``chat_threads`` row is the default Manager's; a deleted Manager's threads keep their row, so they are in no list."""
    pool = pool or get_pool()
    rows = await pool.fetch(
        """
        SELECT s.session_id, s.channel, s.message_count, s.first_message_at, s.last_message_at,
               s.client_id, s.client_name,
               last.role AS last_role, left(last.content, $3) AS last_content
        FROM (
            SELECT session_id, t.client_id, coalesce(c.name, t.client_id) AS client_name,
                   min(m.channel) AS channel, count(*) AS message_count,
                   min(m.created_at) AS first_message_at, max(m.created_at) AS last_message_at, max(m.id) AS last_id
            FROM chat_messages m
            LEFT JOIN chat_threads t USING (session_id)
            LEFT JOIN api_clients c ON c.id = t.client_id
            WHERE NOT starts_with(session_id, $2) AND NOT starts_with(session_id, $6)
              AND NOT starts_with(session_id, $7)
              AND ($4::text IS NULL OR session_id = $4)
              AND coalesce(t.manager_id, 'manager') = $5
            GROUP BY session_id, t.client_id, c.name
            ORDER BY max(m.created_at) DESC, max(m.id) DESC
            LIMIT $1
        ) s
        JOIN chat_messages last ON last.id = s.last_id
        ORDER BY s.last_message_at DESC, s.last_id DESC
        """,
        limit, PLANNER_THREAD_PREFIX, LAST_MESSAGE_MAX_CHARS, session_id, manager_id, TASK_THREAD_PREFIX,
        WORKER_CHAT_PREFIX,
    )
    return [dict(r) for r in rows]


async def has_messages(session_id: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None) -> bool:
    pool = pool or get_pool()
    return bool(await pool.fetchval("SELECT EXISTS (SELECT 1 FROM chat_messages WHERE session_id = $1)", session_id))


async def recent_messages(session_id: str, limit: int, *, pool: asyncpg.Pool | None = None) -> list[dict[str, Any]]:
    """The last ``limit`` stored messages of chat ``session_id``, oldest first:
    ``[{"role", "content", "created_at", "delivery_failure"}]``."""
    rows = await (pool or get_pool()).fetch(
        "SELECT role, content, created_at, delivery_failure FROM ("
        "SELECT id, role, content, created_at, delivery_failure FROM chat_messages WHERE session_id = $1 "
        "ORDER BY id DESC LIMIT $2) m ORDER BY id ASC", session_id, limit)
    return [dict(row) for row in rows]


@dataclass(frozen=True)
class Activity:
    """Another session's recent rows, oldest first, omitted count and the thread's new cursor."""

    rows: list[dict[str, Any]]
    hidden: int
    last_id: int | None


async def latest_id(session_id: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None) -> int | None:
    """The highest stored id of a thread, or None before its first message."""
    return await (pool or get_pool()).fetchval(
        "SELECT max(id) FROM chat_messages WHERE session_id = $1", session_id)


async def activity_since(session_id: str, *, after_id: int, exclude_session: str,
                         exclude_message_id: str | None, limit: int, pool: asyncpg.Pool | None = None) -> Activity:
    """Read other sessions' activity and the thread's cursor in one read-only snapshot.

    BIGSERIAL ids can commit out of order: a row committed after a higher id was read can be skipped once.
    Group activity is a convenience, not a ledger. NULL manager_session belongs to another session too.
    """
    pool = pool or get_pool()
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        last_id = await latest_id(session_id, pool=conn)
        where = ("session_id = $1 AND id > $2 AND id <= $3 "
                 "AND manager_session IS DISTINCT FROM $4 AND message_id IS DISTINCT FROM $5")
        args = (session_id, after_id, last_id, exclude_session, exclude_message_id)
        rows = await conn.fetch(
            "SELECT id, role, content, created_at, sender_kind, sender_name FROM chat_messages WHERE "
            + where + " ORDER BY id DESC LIMIT $6", *args, limit)
        count = await conn.fetchval("SELECT count(*) FROM chat_messages WHERE " + where, *args)
        return Activity(rows=[dict(row) for row in reversed(rows)], hidden=count - len(rows), last_id=last_id)


async def recent_conversations(
    *,
    sessions: int,
    messages: int,
    manager_id: str = "manager",
    client_id: str | None = None,
    pool: asyncpg.Pool | None = None,
) -> list[dict[str, Any]]:
    """Manager ``manager_id``'s (default: the default Manager's; a thread without a ``chat_threads`` row is the
    default's) most recently active chat sessions, newest first, each with its last ``messages``
    messages, oldest first: ``[{"session_id", "messages": [{"role", "content", "created_at", "delivery_failure"}]}]``
    (``delivery_failure`` set for an answer its channel could not send). Planner threads and task conversations
    and named operator threads are left out, as are the threads of API clients unless ``client_id`` names one."""
    pool = pool or get_pool()
    rows = await pool.fetch(
        """
        SELECT r.session_id, m.role, m.content, m.created_at, m.delivery_failure
        FROM (
            SELECT c.session_id, max(c.id) AS last_id FROM chat_messages c
            LEFT JOIN chat_threads t ON t.session_id = c.session_id
            WHERE NOT starts_with(c.session_id, $3) AND NOT starts_with(c.session_id, $5)
              AND NOT starts_with(c.session_id, $7)
              AND coalesce(t.manager_id, 'manager') = $4
              AND t.client_id IS NOT DISTINCT FROM $6::text
              AND NOT EXISTS (
                  SELECT 1 FROM operator_sessions s WHERE s.manager_id = $4 AND s.thread_id = c.session_id
              )
            GROUP BY c.session_id ORDER BY max(c.id) DESC LIMIT $1
        ) r
        CROSS JOIN LATERAL (
            SELECT c.id, c.role, c.content, c.created_at, c.delivery_failure FROM chat_messages c
            WHERE c.session_id = r.session_id ORDER BY c.id DESC LIMIT $2
        ) m
        ORDER BY r.last_id DESC, m.id ASC
        """,
        sessions, messages, PLANNER_THREAD_PREFIX, manager_id, TASK_THREAD_PREFIX, client_id, WORKER_CHAT_PREFIX,
    )
    conversations: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        conversations.setdefault(row["session_id"], []).append(
            {"role": row["role"], "content": row["content"], "created_at": row["created_at"],
             "delivery_failure": row["delivery_failure"]})
    return [{"session_id": session_id, "messages": items} for session_id, items in conversations.items()]


async def latest_main_web_thread(pool: asyncpg.Pool | asyncpg.Connection) -> str | None:
    """The newest dashboard thread in the default Manager's main session."""
    return await pool.fetchval(
        "SELECT m.session_id FROM chat_messages m LEFT JOIN chat_threads t USING (session_id) "
        "WHERE m.channel = 'web' AND NOT starts_with(m.session_id, $1) "
        "AND NOT starts_with(m.session_id, $2) AND NOT starts_with(m.session_id, $3) "
        "AND NOT starts_with(m.session_id, 'op-') "
        "AND t.client_id IS NULL AND coalesce(t.manager_id, 'manager') = 'manager' "
        "GROUP BY m.session_id ORDER BY max(m.created_at) DESC, max(m.id) DESC LIMIT 1",
        PLANNER_THREAD_PREFIX, TASK_THREAD_PREFIX, WORKER_CHAT_PREFIX)


async def thread_owner(session_id: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None) -> str | None:
    """The Manager a chat thread belongs to; None for a thread without a row (the default Manager's)."""
    pool = pool or get_pool()
    return await pool.fetchval("SELECT manager_id FROM chat_threads WHERE session_id = $1", session_id)


async def claim_thread(session_id: str, manager_id: str, *, client_id: str | None = None,
                       pool: asyncpg.Pool | asyncpg.Connection | None = None) -> str:
    """Make ``manager_id`` the owner of the thread unless it has one, and note the API client it came through
    (``client_id``); the stored owner (the first claim wins)."""
    pool = pool or get_pool()
    await pool.execute("INSERT INTO chat_threads (session_id, manager_id, client_id) VALUES ($1, $2, $3) "
                       "ON CONFLICT (session_id) DO NOTHING", session_id, manager_id, client_id)
    return await pool.fetchval("SELECT manager_id FROM chat_threads WHERE session_id = $1", session_id)


async def thread_client(session_id: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None) -> str | None:
    """The API client a chat thread came through; None for a thread without one."""
    pool = pool or get_pool()
    return await pool.fetchval("SELECT client_id FROM chat_threads WHERE session_id = $1", session_id)


async def client_threads(client_id: str, *, limit: int = 50,
                         pool: asyncpg.Pool | asyncpg.Connection | None = None) -> list[dict[str, Any]]:
    """The API client's threads, the most recently active first: ``session_id``, ``manager_id``, ``created_at``,
    and the time (``last_message_at``) and start (``last_content``, up to ``LAST_MESSAGE_MAX_CHARS``) of the last
    message, both None for a thread without one yet."""
    pool = pool or get_pool()
    rows = await pool.fetch(
        """
        SELECT t.session_id, t.manager_id, t.created_at, last.created_at AS last_message_at,
               left(last.content, $3) AS last_content
        FROM chat_threads t
        LEFT JOIN LATERAL (
            SELECT m.created_at, m.content FROM chat_messages m WHERE m.session_id = t.session_id
            ORDER BY m.id DESC LIMIT 1
        ) last ON true
        WHERE t.client_id = $1
        ORDER BY last.created_at DESC NULLS LAST, t.created_at DESC
        LIMIT $2
        """,
        client_id, limit, LAST_MESSAGE_MAX_CHARS,
    )
    return [dict(r) for r in rows]


class UnknownCursor(LookupError):
    """``messages_page`` was given an ``after`` that is not a message of the session."""


async def messages_page(session_id: str, *, after: str | None = None, limit: int = 100,
                        pool: asyncpg.Pool | asyncpg.Connection | None = None) -> tuple[list[dict[str, Any]], bool]:
    """Up to ``limit`` (1–200, the caller clamps) messages of the session after message ``after`` (from the
    start without it), in commit-ordered storage order: ``message_id``, ``role``, ``content``, ``created_at``;
    and whether more follow. An ``after`` that is not one of the session's messages raises ``UnknownCursor``."""
    assert 1 <= limit <= 200, limit
    pool = pool or get_pool()
    async with _connection(pool) as conn:
        own = hasattr(conn, "is_in_transaction") and not conn.is_in_transaction()
        tx = conn.transaction(isolation="repeatable_read", readonly=True) if own else nullcontext()
        async with tx:
            after_id = 0
            if after is not None:
                after_id = await conn.fetchval(
                    "SELECT id FROM chat_messages WHERE session_id = $1 AND message_id = $2", session_id, after)
                if after_id is None:
                    raise UnknownCursor(after)
            rows = await conn.fetch(
                "SELECT message_id, role, content, created_at FROM chat_messages WHERE session_id = $1 AND id > $2 "
                "ORDER BY id LIMIT $3", session_id, after_id, limit + 1)
    return [dict(r) for r in rows[:limit]], len(rows) > limit


async def resolve_message_row_id(
    session_id: str,
    up_to_message_id: int | str,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> int:
    """Resolve an integer row id or string ``message_id`` within ``session_id``."""
    if type(up_to_message_id) is int:
        if up_to_message_id <= 0:
            raise ValueError("up_to_message_id must be positive")
        return up_to_message_id
    if not isinstance(up_to_message_id, str) or not up_to_message_id.strip():
        raise ValueError("up_to_message_id must be a positive integer or non-empty message_id")
    row_id = await (pool or get_pool()).fetchval(
        "SELECT id FROM chat_messages WHERE session_id = $1 AND message_id = $2",
        session_id,
        up_to_message_id,
    )
    if row_id is None:
        raise UnknownCursor(up_to_message_id)
    return int(row_id)


async def copy_session_messages(
    source_session_id: str,
    target_session_id: str,
    *,
    up_to_message_id: int | str | None = None,
    limit: int = 200,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> int:
    """Copy up to ``limit`` (capped at 200) messages from ``source_session_id`` into ``target_session_id``
    in chronological storage order, stopping at ``up_to_message_id`` when provided."""
    effective_limit = max(1, min(int(limit), 200))
    pool = pool or get_pool()
    cutoff_id = (
        await resolve_message_row_id(source_session_id, up_to_message_id, pool=pool)
        if up_to_message_id is not None
        else None
    )
    rows = await pool.fetch(
        """
        SELECT message_id, role, content, channel, created_at, delivery_failure, delivery_error FROM (
            SELECT id, message_id, role, content, channel, created_at, delivery_failure, delivery_error
            FROM chat_messages
            WHERE session_id = $1 AND ($2::bigint IS NULL OR id <= $2)
            ORDER BY id DESC
            LIMIT $3
        ) sub
        ORDER BY id ASC
        """,
        source_session_id,
        cutoff_id,
        effective_limit,
    )
    if not rows:
        return 0
    prefix = uuid.uuid4().hex[:8]
    async with _connection(pool) as conn:
        own = hasattr(conn, "is_in_transaction") and not conn.is_in_transaction()
        async with conn.transaction() if own else nullcontext():
            await _lock_session_write_order(conn, target_session_id)
            for idx, row in enumerate(rows):
                copied_msg_id = f"fork-{prefix}-{idx}"
                await conn.execute(
                    """
                    INSERT INTO chat_messages (
                        session_id, message_id, role, content, channel, created_at,
                        delivery_failure, delivery_error
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                    ON CONFLICT (session_id, message_id) DO NOTHING
                    """,
                    target_session_id,
                    copied_msg_id,
                    row["role"],
                    row["content"],
                    row["channel"] or "web",
                    row["created_at"],
                    row["delivery_failure"],
                    row["delivery_error"],
                )
    return len(rows)


async def insert_imported_messages(
    target_session_id: str,
    messages: list[dict[str, Any]],
    *,
    channel: str = "web",
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> int:
    """Persist up to 200 chronologically ordered imported CLI transcript messages into ``chat_messages``."""
    trimmed = messages[-200:]
    if not trimmed:
        return 0
    pool = pool or get_pool()
    prefix = uuid.uuid4().hex[:8]
    now = datetime.now(timezone.utc)
    async with _connection(pool) as conn:
        own = hasattr(conn, "is_in_transaction") and not conn.is_in_transaction()
        async with conn.transaction() if own else nullcontext():
            await _lock_session_write_order(conn, target_session_id)
            for idx, msg in enumerate(trimmed):
                role = msg.get("role")
                if role not in ("user", "assistant"):
                    continue
                content = str(msg.get("content") or "")
                if not content.strip():
                    continue
                created_at = msg.get("created_at")
                if not isinstance(created_at, datetime):
                    created_at = now
                msg_id = f"imp-{prefix}-{idx}"
                await conn.execute(
                    """
                    INSERT INTO chat_messages (
                        session_id, message_id, role, content, channel, created_at
                    )
                    VALUES ($1, $2, $3, $4, $5, $6)
                    ON CONFLICT (session_id, message_id) DO NOTHING
                    """,
                    target_session_id,
                    msg_id,
                    role,
                    content,
                    channel,
                    created_at,
                )
    return len(trimmed)
