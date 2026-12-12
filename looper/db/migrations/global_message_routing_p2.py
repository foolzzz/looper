"""Global Message Routing & Digital Employee Phase 2 schema additions.

Adds:
- ``routing_rules`` deterministic R2 routing rules table;
- ``channel_configs.reply_attribution`` and ``channel_configs.handoff_context_turns``;
- ``chat_routing_events`` structured routing observability table (never stores text, names, or secrets);
- widens ``chat_message_routes.route_layer`` CHECK constraint to allow ``'rule_route'``.
"""

from __future__ import annotations

import asyncpg

from . import OnlineStep, _widen_check

name = "global_message_routing_p2"
order = pending_order = online_order = 2640

_CHECK_TABLE = "chat_message_routes"
_CHECK_COLUMN = "route_layer"
_CHECK_NAME = "chat_message_routes_route_layer_check"
_ADD_LAYERS = ("rule_route",)

_ROUTING_RULES_DDL = """\
CREATE TABLE IF NOT EXISTS routing_rules (
    id                TEXT PRIMARY KEY CHECK (btrim(id) <> ''),
    name              TEXT NOT NULL CHECK (btrim(name) <> '' AND length(name) <= 120),
    enabled           BOOLEAN NOT NULL DEFAULT TRUE,
    priority          INTEGER NOT NULL DEFAULT 100
                      CONSTRAINT routing_rules_priority_check CHECK (priority BETWEEN 0 AND 10000),
    channel_id        TEXT NULL REFERENCES channel_configs(channel_id) ON DELETE CASCADE,
    channel_type      TEXT NULL
                      CONSTRAINT routing_rules_channel_type_check
                      CHECK (channel_type IS NULL OR channel_type IN ('lark', 'lark_bot', 'telegram')),
    chat_id           TEXT NULL CHECK (chat_id IS NULL OR btrim(chat_id) <> ''),
    chat_kind         TEXT NULL
                      CONSTRAINT routing_rules_chat_kind_check
                      CHECK (chat_kind IS NULL OR chat_kind IN ('direct', 'group')),
    trigger_kind      TEXT NULL
                      CONSTRAINT routing_rules_trigger_kind_check
                      CHECK (trigger_kind IS NULL OR trigger_kind IN ('mention', 'ambient', 'direct')),
    sender_kind       TEXT NULL
                      CONSTRAINT routing_rules_sender_kind_check
                      CHECK (sender_kind IS NULL OR sender_kind IN ('operator', 'person', 'bot')),
    text_regex        TEXT NULL
                      CONSTRAINT routing_rules_text_regex_check
                      CHECK (text_regex IS NULL OR length(text_regex) <= 256),
    action            TEXT NOT NULL
                      CONSTRAINT routing_rules_action_check
                      CHECK (action IN ('route_to', 'narrow_pool', 'ignore')),
    target_manager_id TEXT NULL REFERENCES managers(id),
    pool_manager_ids  TEXT[] NOT NULL DEFAULT '{}'::text[],
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT routing_rules_action_target_check CHECK (
        (action = 'ignore' AND target_manager_id IS NULL AND cardinality(pool_manager_ids) = 0) OR
        (action = 'route_to' AND target_manager_id IS NOT NULL AND cardinality(pool_manager_ids) = 0) OR
        (action = 'narrow_pool' AND target_manager_id IS NULL AND cardinality(pool_manager_ids) > 0)
    )
);
CREATE INDEX IF NOT EXISTS idx_routing_rules_active ON routing_rules (enabled, priority, id);
"""

_CHANNEL_CONFIGS_DDL = """\
ALTER TABLE channel_configs
    ADD COLUMN IF NOT EXISTS reply_attribution TEXT NOT NULL DEFAULT 'prefix'
        CONSTRAINT channel_configs_reply_attribution_check
        CHECK (reply_attribution IN ('prefix', 'explicit_only', 'hidden')),
    ADD COLUMN IF NOT EXISTS handoff_context_turns INTEGER NOT NULL DEFAULT 0
        CONSTRAINT channel_configs_handoff_context_turns_check
        CHECK (handoff_context_turns BETWEEN 0 AND 4);
"""

_EVENTS_DDL = """\
CREATE TABLE IF NOT EXISTS chat_routing_events (
    id                BIGSERIAL PRIMARY KEY,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    channel_id        TEXT NOT NULL,
    chat_kind         TEXT NOT NULL,
    trigger_kind      TEXT NOT NULL,
    principal_kind    TEXT NOT NULL,
    action            TEXT NOT NULL,
    route_layer       TEXT NOT NULL,
    manager_id        TEXT NULL,
    matched_rule_id   TEXT NULL,
    confidence        DOUBLE PRECISION NULL,
    router_latency_ms DOUBLE PRECISION NULL,
    r0_pruned_count   INTEGER NOT NULL DEFAULT 0,
    reason            TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_chat_routing_events_created_at
    ON chat_routing_events (created_at DESC);
"""

online = (
    OnlineStep(
        migration=name,
        marker="global_message_routing_p2_online",
        validate=((_CHECK_TABLE, _CHECK_NAME),),
    ),
)

fresh_ddl = (
    _ROUTING_RULES_DDL
    + "\n"
    + _CHANNEL_CONFIGS_DDL
    + "\n"
    + _EVENTS_DDL
    + "\n"
    + _widen_check.ddl(_CHECK_TABLE, _CHECK_COLUMN, _CHECK_NAME, _ADD_LAYERS)
    + f"ALTER TABLE {_CHECK_TABLE} VALIDATE CONSTRAINT {_CHECK_NAME};"
)

rollback_ddl = """\
DROP TABLE IF EXISTS chat_routing_events;
DROP TABLE IF EXISTS routing_rules;
ALTER TABLE channel_configs
    DROP COLUMN IF EXISTS handoff_context_turns,
    DROP COLUMN IF EXISTS reply_attribution;
"""


async def _missing_channel_columns(conn: asyncpg.Connection) -> bool:
    count = await conn.fetchval(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'channel_configs' "
        "AND column_name = ANY($1::text[])",
        ["reply_attribution", "handoff_context_turns"],
    )
    return int(count or 0) < 2


async def _missing_rules_table(conn: asyncpg.Connection) -> bool:
    return not bool(await conn.fetchval("SELECT to_regclass('routing_rules') IS NOT NULL"))


async def _missing_events_table(conn: asyncpg.Connection) -> bool:
    return not bool(await conn.fetchval("SELECT to_regclass('chat_routing_events') IS NOT NULL"))


async def pending(conn: asyncpg.Connection) -> bool:
    if (
        await _missing_rules_table(conn)
        or await _missing_events_table(conn)
        or await _missing_channel_columns(conn)
    ):
        return True
    return await _widen_check.pending(conn, _CHECK_TABLE, _CHECK_COLUMN, _ADD_LAYERS)


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    did_work = False
    if await _missing_rules_table(conn):
        await conn.execute(_ROUTING_RULES_DDL)
        did_work = True
    if await _missing_channel_columns(conn):
        await conn.execute(_CHANNEL_CONFIGS_DDL)
        did_work = True
    if await _missing_events_table(conn):
        await conn.execute(_EVENTS_DDL)
        did_work = True
    if await _widen_check.pending(conn, _CHECK_TABLE, _CHECK_COLUMN, _ADD_LAYERS):
        await conn.execute(_widen_check.ddl(_CHECK_TABLE, _CHECK_COLUMN, _CHECK_NAME, _ADD_LAYERS))
        await conn.execute("DELETE FROM schema_migrations WHERE name = $1", online[0].marker)
        did_work = True
    if did_work:
        await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return did_work
