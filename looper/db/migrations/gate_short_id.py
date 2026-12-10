"""Stable numeric short ID (``task_user_gates.gate_id``) for ``G-<id>`` addressing.

Existing rows receive monotonically increasing positive IDs via ``BIGSERIAL``,
and the unique index is built concurrently in the online step after commit.
"""

from __future__ import annotations

import asyncpg

from . import OnlineStep

name = "gate_short_id"
order = 2520
pending_order = 2520
online_order = 2520

UNIQUE_INDEXES = (
    ("idx_task_user_gates_gate_id", "ON task_user_gates (gate_id)"),
)
_COLUMN_DDL = "ALTER TABLE task_user_gates ADD COLUMN IF NOT EXISTS gate_id BIGSERIAL;\n"
fresh_ddl = (
    _COLUMN_DDL
    + "".join(f"CREATE UNIQUE INDEX IF NOT EXISTS {index} {definition};\n" for index, definition in UNIQUE_INDEXES)
)
rollback_ddl = (
    "DROP INDEX IF EXISTS idx_task_user_gates_gate_id; "
    "ALTER TABLE task_user_gates DROP COLUMN IF EXISTS gate_id"
)
online = (
    OnlineStep(
        migration=name,
        marker="gate_short_id_online",
        unique_indexes=UNIQUE_INDEXES,
    ),
)


async def pending(conn: asyncpg.Connection) -> bool:
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return not await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'task_user_gates' AND column_name = 'gate_id')"
    )


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(_COLUMN_DDL)
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return True
