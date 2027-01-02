"""Add Multi-Bot Group Rooms, members, messages, and durable wake outbox (migration 2950)."""

from __future__ import annotations

import asyncpg

name = "bot_group_rooms"
order = pending_order = 2950

_TABLES = (
    "bot_group_rooms",
    "bot_group_room_members",
    "bot_group_room_messages",
    "bot_group_room_wake_outbox",
)

fresh_ddl = """\
CREATE TABLE IF NOT EXISTS bot_group_rooms (
    room_id                 TEXT PRIMARY KEY,
    name                    TEXT NOT NULL
                            CHECK (char_length(btrim(name)) BETWEEN 1 AND 120),
    topic                   TEXT NOT NULL DEFAULT '',
    status                  TEXT NOT NULL DEFAULT 'active'
                            CHECK (status IN ('active', 'archived')),
    work_item_id            TEXT NULL REFERENCES work_items(item_id) ON DELETE SET NULL,
    target_host_id          TEXT NULL REFERENCES execution_hosts(host_id) ON DELETE SET NULL,
    max_wakes_per_message   INTEGER NOT NULL DEFAULT 2 CHECK (max_wakes_per_message BETWEEN 1 AND 4),
    max_auto_rounds         INTEGER NOT NULL DEFAULT 6 CHECK (max_auto_rounds BETWEEN 2 AND 20),
    auto_round_count        INTEGER NOT NULL DEFAULT 0 CHECK (auto_round_count >= 0),
    created_by              TEXT NOT NULL DEFAULT 'operator',
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    archived_at             TIMESTAMPTZ NULL
);

CREATE INDEX IF NOT EXISTS idx_bot_group_rooms_status_updated
    ON bot_group_rooms (status, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_bot_group_rooms_work_item
    ON bot_group_rooms (work_item_id)
    WHERE work_item_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS bot_group_room_members (
    room_id                 TEXT NOT NULL REFERENCES bot_group_rooms(room_id) ON DELETE CASCADE,
    bot_id                  TEXT NOT NULL REFERENCES managers(id) ON DELETE CASCADE,
    role                    TEXT NOT NULL DEFAULT 'member'
                            CHECK (role IN ('coordinator', 'member', 'observer')),
    muted                   BOOLEAN NOT NULL DEFAULT false,
    joined_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (room_id, bot_id)
);

CREATE TABLE IF NOT EXISTS bot_group_room_messages (
    message_id              TEXT PRIMARY KEY,
    room_id                 TEXT NOT NULL REFERENCES bot_group_rooms(room_id) ON DELETE CASCADE,
    sender_kind             TEXT NOT NULL CHECK (sender_kind IN ('operator', 'bot', 'system')),
    sender_id               TEXT NOT NULL CHECK (char_length(btrim(sender_id)) BETWEEN 1 AND 128),
    body                    TEXT NOT NULL CHECK (char_length(btrim(body)) BETWEEN 1 AND 16000),
    mentions_json           JSONB NOT NULL DEFAULT '[]'::jsonb
                            CHECK (jsonb_typeof(mentions_json) = 'array'),
    woken_bots_json         JSONB NOT NULL DEFAULT '[]'::jsonb
                            CHECK (jsonb_typeof(woken_bots_json) = 'array'),
    suppressed_bots_json    JSONB NOT NULL DEFAULT '[]'::jsonb
                            CHECK (jsonb_typeof(suppressed_bots_json) = 'array'),
    wake_suppressed_reason  TEXT NULL
                            CHECK (wake_suppressed_reason IS NULL OR wake_suppressed_reason IN (
                                'polite_ack_echo', 'no_explicit_mention', 'fanout_capped',
                                'auto_round_limit', 'observer_or_muted'
                            )),
    reply_to_message_id     TEXT NULL REFERENCES bot_group_room_messages(message_id) ON DELETE SET NULL,
    idempotency_key         TEXT NULL
                            CHECK (idempotency_key IS NULL OR char_length(btrim(idempotency_key)) BETWEEN 1 AND 128),
    round_no                INTEGER NOT NULL DEFAULT 1 CHECK (round_no >= 1),
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_bot_group_room_messages_idempotency
    ON bot_group_room_messages (room_id, sender_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_bot_group_room_messages_room_time
    ON bot_group_room_messages (room_id, created_at ASC);

CREATE TABLE IF NOT EXISTS bot_group_room_wake_outbox (
    outbox_id               BIGSERIAL PRIMARY KEY,
    message_id              TEXT NOT NULL REFERENCES bot_group_room_messages(message_id) ON DELETE CASCADE,
    room_id                 TEXT NOT NULL REFERENCES bot_group_rooms(room_id) ON DELETE CASCADE,
    target_bot_id           TEXT NOT NULL REFERENCES managers(id) ON DELETE CASCADE,
    target_host_id          TEXT NULL REFERENCES execution_hosts(host_id) ON DELETE SET NULL,
    status                  TEXT NOT NULL DEFAULT 'pending'
                            CHECK (status IN ('pending', 'dispatched', 'dead_letter')),
    attempts                INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error              TEXT NOT NULL DEFAULT '',
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    dispatched_at           TIMESTAMPTZ NULL,
    UNIQUE (message_id, target_bot_id)
);

CREATE INDEX IF NOT EXISTS idx_bot_group_room_wake_outbox_pending
    ON bot_group_room_wake_outbox (status, created_at ASC)
    WHERE status = 'pending';
"""

rollback_ddl = """\
DROP TABLE IF EXISTS bot_group_room_wake_outbox;
DROP TABLE IF EXISTS bot_group_room_messages;
DROP TABLE IF EXISTS bot_group_room_members;
DROP TABLE IF EXISTS bot_group_rooms;
"""


async def _required_indexes():
    from ..connection import IndexSpec

    return (
        IndexSpec(
            name="idx_bot_group_rooms_status_updated",
            table="bot_group_rooms",
            columns="(status, updated_at desc)",
        ),
        IndexSpec(
            name="idx_bot_group_rooms_work_item",
            table="bot_group_rooms",
            columns="(work_item_id)",
            predicate="work_item_id is not null",
        ),
        IndexSpec(
            name="uq_bot_group_room_messages_idempotency",
            table="bot_group_room_messages",
            columns="(room_id, sender_id, idempotency_key)",
            unique=True,
            predicate="idempotency_key is not null",
        ),
        IndexSpec(
            name="idx_bot_group_room_messages_room_time",
            table="bot_group_room_messages",
            columns="(room_id, created_at)",
        ),
        IndexSpec(
            name="idx_bot_group_room_wake_outbox_pending",
            table="bot_group_room_wake_outbox",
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
    if await db_conn.missing_or_invalid_indexes(conn, await _required_indexes()):
        return True
    return False


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    from .. import connection as db_conn

    del sql, state
    if not await pending(conn):
        return False
    indexes = await _required_indexes()
    idempotency_spec = next(spec for spec in indexes if spec.name == "uq_bot_group_room_messages_idempotency")
    if not await db_conn.index_ready(conn, idempotency_spec):
        await db_conn.assert_no_unique_duplicates(
            conn,
            table="bot_group_room_messages",
            index_name="uq_bot_group_room_messages_idempotency",
            columns=("room_id", "sender_id", "idempotency_key"),
            where="idempotency_key IS NOT NULL",
        )
    await db_conn.drop_mismatched_indexes(conn, indexes)
    await conn.execute(fresh_ddl)
    await conn.execute(
        "INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING",
        name,
    )
    return True
