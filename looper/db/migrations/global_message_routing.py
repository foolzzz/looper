"""Global Message Routing & Digital Employee Phase 1 schema additions.

Extends ``managers`` with self-declared routing profile and capability baseline,
adds ``channel_chat_admissions`` (decoupled from ``manager_id``), and extends
``channel_configs`` with ``routing_mode`` and ``default_admit_mode``.
"""

from __future__ import annotations

import asyncpg

name = "global_message_routing"
order = pending_order = 2630

_MANAGERS_DDL = """\
ALTER TABLE managers
    ADD COLUMN IF NOT EXISTS routing_mode TEXT NOT NULL DEFAULT 'explicit_only'
        CONSTRAINT managers_routing_mode_check CHECK (routing_mode IN ('global', 'explicit_only', 'off')),
    ADD COLUMN IF NOT EXISTS access_scope TEXT NOT NULL DEFAULT 'operator_only'
        CONSTRAINT managers_access_scope_check CHECK (access_scope IN ('operator_only', 'all_admitted')),
    ADD COLUMN IF NOT EXISTS default_scope_id TEXT NULL REFERENCES capability_sets(id)
        CONSTRAINT managers_default_scope_id_check CHECK (
            default_scope_id IS NULL OR default_scope_id NOT IN ('full', 'legacy')
        ),
    ADD COLUMN IF NOT EXISTS routing_priority INTEGER NOT NULL DEFAULT 100
        CONSTRAINT managers_routing_priority_check CHECK (routing_priority BETWEEN 0 AND 1000);
"""

_ADMISSIONS_DDL = """\
CREATE TABLE IF NOT EXISTS channel_chat_admissions (
    channel_id         TEXT NOT NULL REFERENCES channel_configs(channel_id) ON DELETE CASCADE,
    chat_id            TEXT NOT NULL CHECK (btrim(chat_id) <> ''),
    admit_mode         TEXT NOT NULL DEFAULT 'mention_only'
                       CONSTRAINT channel_chat_admissions_admit_mode_check
                       CHECK (admit_mode IN ('off', 'mention_only', 'ambient')),
    sender_policy      TEXT NOT NULL DEFAULT 'listed'
                       CONSTRAINT channel_chat_admissions_sender_policy_check
                       CHECK (sender_policy IN ('operator_only', 'listed', 'chat')),
    allowed_senders    JSONB NOT NULL DEFAULT '[]'::jsonb
                       CONSTRAINT channel_chat_admissions_allowed_senders_check
                       CHECK (jsonb_typeof(allowed_senders) = 'array' AND jsonb_array_length(allowed_senders) <= 100),
    scope_cap_id       TEXT NULL REFERENCES capability_sets(id)
                       CONSTRAINT channel_chat_admissions_scope_cap_id_check
                       CHECK (scope_cap_id IS NULL OR scope_cap_id NOT IN ('full', 'legacy')),
    ambient_min_conf   DOUBLE PRECISION NOT NULL DEFAULT 0.75
                       CONSTRAINT channel_chat_admissions_ambient_min_conf_check
                       CHECK (ambient_min_conf >= 0.0 AND ambient_min_conf <= 1.0),
    ambient_rate_limit INTEGER NOT NULL DEFAULT 20
                       CONSTRAINT channel_chat_admissions_ambient_rate_limit_check
                       CHECK (ambient_rate_limit BETWEEN 1 AND 600),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (channel_id, chat_id)
);
"""

_CHANNEL_CONFIGS_DDL = """\
ALTER TABLE channel_configs
    ADD COLUMN IF NOT EXISTS routing_mode TEXT NOT NULL DEFAULT 'legacy_bot'
        CONSTRAINT channel_configs_routing_mode_check CHECK (routing_mode IN ('legacy_bot', 'global_router')),
    ADD COLUMN IF NOT EXISTS default_admit_mode TEXT NOT NULL DEFAULT 'mention_only'
        CONSTRAINT channel_configs_default_admit_mode_check CHECK (default_admit_mode IN ('off', 'mention_only', 'ambient'));
"""

fresh_ddl = _MANAGERS_DDL + "\n" + _ADMISSIONS_DDL + "\n" + _CHANNEL_CONFIGS_DDL

rollback_ddl = """\
DROP TABLE IF EXISTS channel_chat_admissions;
ALTER TABLE channel_configs
    DROP COLUMN IF EXISTS default_admit_mode,
    DROP COLUMN IF EXISTS routing_mode;
ALTER TABLE managers
    DROP COLUMN IF EXISTS routing_priority,
    DROP COLUMN IF EXISTS default_scope_id,
    DROP COLUMN IF EXISTS access_scope,
    DROP COLUMN IF EXISTS routing_mode;
"""


async def _missing_manager_columns(conn: asyncpg.Connection) -> bool:
    count = await conn.fetchval(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'managers' "
        "AND column_name = ANY($1::text[])",
        ["routing_mode", "access_scope", "default_scope_id", "routing_priority"],
    )
    return int(count or 0) < 4


async def _missing_channel_columns(conn: asyncpg.Connection) -> bool:
    count = await conn.fetchval(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'channel_configs' "
        "AND column_name = ANY($1::text[])",
        ["routing_mode", "default_admit_mode"],
    )
    return int(count or 0) < 2


async def _missing_table(conn: asyncpg.Connection) -> bool:
    return not bool(await conn.fetchval("SELECT to_regclass('channel_chat_admissions') IS NOT NULL"))


async def pending(conn: asyncpg.Connection) -> bool:
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return (
        await _missing_manager_columns(conn)
        or await _missing_channel_columns(conn)
        or await _missing_table(conn)
    )


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    if not await pending(conn):
        return False
    if await _missing_manager_columns(conn):
        await conn.execute(_MANAGERS_DDL)
        await conn.execute(
            "UPDATE managers SET routing_mode = 'global' WHERE id = 'manager' AND routing_mode = 'explicit_only'"
        )
    if await _missing_table(conn):
        await conn.execute(_ADMISSIONS_DDL)
    if await _missing_channel_columns(conn):
        await conn.execute(_CHANNEL_CONFIGS_DDL)
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return True
