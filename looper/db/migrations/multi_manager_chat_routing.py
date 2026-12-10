"""Add multi-manager chat capability pool, routing metadata, route ledger, and chat_router role checks."""

from __future__ import annotations

import asyncpg

from . import OnlineStep, _widen_check

name = "multi_manager_chat_routing"
order = 2530
pending_order = 2530
online_order = 2530

_CHECKS = (
    ("llm_records", "run_kind", "llm_records_run_kind_check"),
    ("agent_setting_layers", "role", "agent_setting_layers_role_check"),
)

_MANAGER_COLUMNS_DDL = """\
ALTER TABLE managers
    ADD COLUMN IF NOT EXISTS routing_aliases TEXT[] NOT NULL DEFAULT '{}'
        CONSTRAINT managers_routing_aliases_check CHECK (cardinality(routing_aliases) <= 12),
    ADD COLUMN IF NOT EXISTS routing_hint TEXT NOT NULL DEFAULT ''
        CONSTRAINT managers_routing_hint_check CHECK (length(routing_hint) <= 300);
"""

_TABLES_DDL = """\
CREATE TABLE IF NOT EXISTS chat_binding_managers (
    channel_id   TEXT NOT NULL,
    chat_id      TEXT NOT NULL,
    manager_id   TEXT NOT NULL REFERENCES managers(id) ON DELETE RESTRICT,
    access_scope TEXT NOT NULL DEFAULT 'all_admitted'
                 CONSTRAINT chat_binding_managers_access_scope_check
                 CHECK (access_scope IN ('all_admitted', 'operator_only')),
    priority     INTEGER NOT NULL DEFAULT 100
                 CONSTRAINT chat_binding_managers_priority_check
                 CHECK (priority BETWEEN 0 AND 1000),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (channel_id, chat_id, manager_id),
    FOREIGN KEY (channel_id, chat_id)
        REFERENCES manager_chat_bindings(channel_id, chat_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_chat_binding_managers_manager
    ON chat_binding_managers (manager_id, channel_id, chat_id);

CREATE TABLE IF NOT EXISTS chat_message_routes (
    channel_id  TEXT NOT NULL REFERENCES channel_configs(channel_id) ON DELETE CASCADE,
    message_id  TEXT NOT NULL CHECK (btrim(message_id) <> ''),
    chat_id     TEXT NOT NULL CHECK (btrim(chat_id) <> ''),
    manager_id  TEXT NOT NULL REFERENCES managers(id) ON DELETE RESTRICT,
    direction   TEXT NOT NULL CHECK (direction IN ('inbound', 'outbound')),
    route_layer TEXT NOT NULL CHECK (route_layer IN (
        'thread_affinity', 'explicit_tag', 'single_pool', 'intent_router', 'fallback_default', 'outbound_reply'
    )),
    thread_id   TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (channel_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_chat_message_routes_chat_created
    ON chat_message_routes (channel_id, chat_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_chat_message_routes_thread
    ON chat_message_routes (channel_id, chat_id, thread_id, created_at DESC)
    WHERE thread_id IS NOT NULL;
"""

online = (
    OnlineStep(
        migration=name,
        marker="multi_manager_chat_routing_online",
        validate=tuple((table, constraint) for table, _, constraint in _CHECKS),
    ),
)

fresh_ddl = (
    _MANAGER_COLUMNS_DDL
    + "\n"
    + _TABLES_DDL
    + "\n"
    + "\n".join(
        _widen_check.ddl(table, column, constraint, ("chat_router",))
        + f"ALTER TABLE {table} VALIDATE CONSTRAINT {constraint};"
        for table, column, constraint in _CHECKS
    )
)


async def _missing_columns(conn: asyncpg.Connection) -> bool:
    count = await conn.fetchval(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'managers' "
        "AND column_name = ANY($1::text[])",
        ["routing_aliases", "routing_hint"],
    )
    return int(count or 0) < 2


async def _missing_tables(conn: asyncpg.Connection) -> bool:
    return not bool(await conn.fetchval(
        "SELECT to_regclass('chat_binding_managers') IS NOT NULL "
        "AND to_regclass('chat_message_routes') IS NOT NULL"
    ))


async def _check_statements(conn: asyncpg.Connection) -> list[str]:
    return [
        _widen_check.ddl(table, column, constraint, ("chat_router",))
        for table, column, constraint in _CHECKS
        if await _widen_check.pending(conn, table, column, ("chat_router",))
    ]


async def pending(conn: asyncpg.Connection) -> bool:
    if await _missing_columns(conn) or await _missing_tables(conn):
        return True
    return bool(await _check_statements(conn))


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    did_work = False
    if await _missing_columns(conn):
        await conn.execute(_MANAGER_COLUMNS_DDL)
        did_work = True
    if await _missing_tables(conn):
        await conn.execute(_TABLES_DDL)
        did_work = True
    if ddl := await _check_statements(conn):
        for statement in ddl:
            await conn.execute(statement)
        await conn.execute("DELETE FROM schema_migrations WHERE name = $1", online[0].marker)
        did_work = True
    if did_work:
        await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return did_work
