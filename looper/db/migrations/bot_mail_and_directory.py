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


async def pending(conn: asyncpg.Connection) -> bool:
    for table in _TABLES:
        exists = await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", table)
        if not exists:
            return True
    constraint_def = await conn.fetchval(
        """
        SELECT pg_get_constraintdef(c.oid)
        FROM pg_constraint c
        WHERE c.conname = 'work_item_links_target_kind_check'
          AND c.conrelid = to_regclass('work_item_links')
        """
    )
    if not constraint_def or "bot_mail_thread" not in constraint_def or "bot_group_room" not in constraint_def:
        return True
    return False


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    del sql, state
    if not await pending(conn):
        return False
    await conn.execute(fresh_ddl)
    await conn.execute(
        "INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING",
        name,
    )
    return True
