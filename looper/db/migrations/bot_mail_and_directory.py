"""Add Async Bot Mail threads, messages, durable wake outbox, and Work Items link kinds (migration 2940)."""

from __future__ import annotations

import asyncpg

name = "bot_mail_and_directory"
order = pending_order = 2940

_TABLES = (
    "bot_mail_threads",
    "bot_mail_messages",
    "bot_mail_wake_outbox",
)

fresh_ddl = """\
CREATE TABLE IF NOT EXISTS bot_mail_threads (
    thread_id                   TEXT PRIMARY KEY,
    subject                     TEXT NOT NULL
                                CHECK (char_length(btrim(subject)) BETWEEN 1 AND 200),
    kind                        TEXT NOT NULL
                                CHECK (kind IN ('question', 'handoff')),
    status                      TEXT NOT NULL DEFAULT 'open'
                                CHECK (status IN ('open', 'answered', 'accepted', 'closed', 'circuit_broken')),
    initiator_bot_id            TEXT NOT NULL REFERENCES managers(id) ON DELETE RESTRICT,
    current_owner_bot_id        TEXT NOT NULL REFERENCES managers(id) ON DELETE RESTRICT,
    work_item_id                TEXT NULL REFERENCES work_items(item_id) ON DELETE SET NULL,
    target_host_id              TEXT NULL REFERENCES execution_hosts(host_id) ON DELETE SET NULL,
    hop_count                   INTEGER NOT NULL DEFAULT 1 CHECK (hop_count >= 0),
    max_hops                    INTEGER NOT NULL DEFAULT 3 CHECK (max_hops BETWEEN 1 AND 10),
    effective_capabilities_json JSONB NOT NULL DEFAULT '[]'::jsonb
                                CHECK (jsonb_typeof(effective_capabilities_json) = 'array'),
    circuit_break_reason        TEXT NULL,
    created_at                  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at                  TIMESTAMPTZ NOT NULL DEFAULT now(),
    closed_at                   TIMESTAMPTZ NULL
);

CREATE INDEX IF NOT EXISTS idx_bot_mail_threads_owner_status
    ON bot_mail_threads (current_owner_bot_id, status, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_bot_mail_threads_work_item
    ON bot_mail_threads (work_item_id, updated_at DESC)
    WHERE work_item_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS bot_mail_messages (
    message_id              TEXT PRIMARY KEY,
    thread_id               TEXT NOT NULL REFERENCES bot_mail_threads(thread_id) ON DELETE CASCADE,
    parent_message_id       TEXT NULL REFERENCES bot_mail_messages(message_id) ON DELETE SET NULL,
    from_bot_id             TEXT NOT NULL REFERENCES managers(id) ON DELETE RESTRICT,
    to_bot_id               TEXT NOT NULL REFERENCES managers(id) ON DELETE RESTRICT,
    message_kind            TEXT NOT NULL
                            CHECK (message_kind IN ('question', 'handoff', 'reply')),
    caller_tier             TEXT NOT NULL DEFAULT 'manager'
                            CHECK (caller_tier IN ('operator', 'manager', 'planner', 'worker')),
    body                    TEXT NOT NULL
                            CHECK (char_length(btrim(body)) BETWEEN 1 AND 16000),
    hop_no                  INTEGER NOT NULL DEFAULT 1 CHECK (hop_no >= 1),
    target_host_id          TEXT NULL REFERENCES execution_hosts(host_id) ON DELETE SET NULL,
    idempotency_key         TEXT NULL
                            CHECK (idempotency_key IS NULL OR char_length(btrim(idempotency_key)) BETWEEN 1 AND 128),
    wakes_target            BOOLEAN NOT NULL DEFAULT true,
    wake_suppressed_reason  TEXT NULL
                            CHECK (wake_suppressed_reason IS NULL OR wake_suppressed_reason IN (
                                'polite_ack_echo', 'hop_limit_reached', 'thread_closed', 'handoff_terminal'
                            )),
    read_at                 TIMESTAMPTZ NULL,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT bot_mail_no_self_send CHECK (from_bot_id <> to_bot_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_bot_mail_messages_idempotency
    ON bot_mail_messages (from_bot_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_bot_mail_messages_inbox
    ON bot_mail_messages (to_bot_id, read_at NULLS FIRST, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_bot_mail_messages_thread
    ON bot_mail_messages (thread_id, created_at ASC);

CREATE TABLE IF NOT EXISTS bot_mail_wake_outbox (
    outbox_id               BIGSERIAL PRIMARY KEY,
    message_id              TEXT NOT NULL UNIQUE REFERENCES bot_mail_messages(message_id) ON DELETE CASCADE,
    thread_id               TEXT NOT NULL REFERENCES bot_mail_threads(thread_id) ON DELETE CASCADE,
    target_bot_id           TEXT NOT NULL REFERENCES managers(id) ON DELETE CASCADE,
    target_host_id          TEXT NULL REFERENCES execution_hosts(host_id) ON DELETE SET NULL,
    status                  TEXT NOT NULL DEFAULT 'pending'
                            CHECK (status IN ('pending', 'dispatched', 'dead_letter')),
    attempts                INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error              TEXT NOT NULL DEFAULT '',
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    dispatched_at           TIMESTAMPTZ NULL
);

CREATE INDEX IF NOT EXISTS idx_bot_mail_wake_outbox_pending
    ON bot_mail_wake_outbox (status, created_at ASC)
    WHERE status = 'pending';

ALTER TABLE work_item_links DROP CONSTRAINT IF EXISTS work_item_links_target_kind_check;
ALTER TABLE work_item_links ADD CONSTRAINT work_item_links_target_kind_check
    CHECK (target_kind IN (
        'task', 'session', 'worker_dispatch', 'user_gate',
        'ledger', 'pr', 'automation', 'watch', 'change_package', 'url',
        'bot_mail_thread', 'bot_group_room'
    ));
"""

rollback_ddl = """\
DROP TABLE IF EXISTS bot_mail_wake_outbox;
DROP TABLE IF EXISTS bot_mail_messages;
DROP TABLE IF EXISTS bot_mail_threads;
"""


async def _required_indexes():
    from ..connection import IndexSpec

    return (
        IndexSpec(
            name="idx_bot_mail_threads_owner_status",
            table="bot_mail_threads",
            columns="(current_owner_bot_id, status, updated_at desc)",
        ),
        IndexSpec(
            name="idx_bot_mail_threads_work_item",
            table="bot_mail_threads",
            columns="(work_item_id, updated_at desc)",
            predicate="work_item_id is not null",
        ),
        IndexSpec(
            name="uq_bot_mail_messages_idempotency",
            table="bot_mail_messages",
            columns="(from_bot_id, idempotency_key)",
            unique=True,
            predicate="idempotency_key is not null",
        ),
        IndexSpec(
            name="idx_bot_mail_messages_inbox",
            table="bot_mail_messages",
            columns="(to_bot_id, read_at nulls first, created_at desc)",
        ),
        IndexSpec(
            name="idx_bot_mail_messages_thread",
            table="bot_mail_messages",
            columns="(thread_id, created_at)",
        ),
        IndexSpec(
            name="idx_bot_mail_wake_outbox_pending",
            table="bot_mail_wake_outbox",
            columns="(status, created_at)",
            predicate="status = 'pending'",
        ),
    )


async def pending(conn: asyncpg.Connection) -> bool:
    from .. import connection as db_conn

    for table in _TABLES:
        exists = await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", table)
        if not exists:
            return True
    if not await db_conn.constraint_ready(
        conn,
        table="work_item_links",
        name="work_item_links_target_kind_check",
        expected_substrings=("'bot_mail_thread'", "'bot_group_room'"),
    ):
        return True
    if not await db_conn.constraint_ready(
        conn,
        table="bot_mail_messages",
        name="bot_mail_no_self_send",
        expected_substrings=("from_bot_id <> to_bot_id",),
    ):
        return True
    if await db_conn.missing_or_invalid_indexes(conn, await _required_indexes()):
        return True
    return False


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    from .. import connection as db_conn

    del sql, state
    if not await pending(conn):
        return False
    indexes = await _required_indexes()
    idempotency_spec = next(spec for spec in indexes if spec.name == "uq_bot_mail_messages_idempotency")
    if not await db_conn.index_ready(conn, idempotency_spec):
        await db_conn.assert_no_unique_duplicates(
            conn,
            table="bot_mail_messages",
            index_name="uq_bot_mail_messages_idempotency",
            columns=("from_bot_id", "idempotency_key"),
            where="idempotency_key IS NOT NULL",
        )
    if not await db_conn.constraint_ready(
        conn,
        table="bot_mail_messages",
        name="bot_mail_no_self_send",
        expected_substrings=("from_bot_id <> to_bot_id",),
    ):
        if await conn.fetchval("SELECT to_regclass('bot_mail_messages') IS NOT NULL"):
            await conn.execute("ALTER TABLE bot_mail_messages DROP CONSTRAINT IF EXISTS bot_mail_no_self_send")
            await conn.execute(
                "ALTER TABLE bot_mail_messages ADD CONSTRAINT bot_mail_no_self_send CHECK (from_bot_id <> to_bot_id)"
            )
    await db_conn.drop_mismatched_indexes(conn, indexes)
    await conn.execute(fresh_ddl)
    await conn.execute(
        "INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING",
        name,
    )
    return True
