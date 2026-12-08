"""``tasks.delivery`` is a nullable JSONB column added by its own migration."""

from __future__ import annotations

import asyncio

import asyncpg
import pytest

from looper.db.migrations import task_delivery
from tests.db_support import fresh_connection


def test_delivery_column_is_nullable_and_rejects_an_unknown_state():
    async def main():
        async with fresh_connection() as conn:
            await conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY)")
            await conn.execute("CREATE TABLE schema_migrations (name TEXT PRIMARY KEY)")
            assert await task_delivery.pending(conn) is True
            assert await task_delivery.apply(conn, sql="", state="empty") is True
            nullable = await conn.fetchval("""
                SELECT is_nullable FROM information_schema.columns
                WHERE table_schema = current_schema() AND table_name = 'tasks'
                  AND column_name = 'delivery'
            """)
            assert nullable == "YES"
            assert await task_delivery.pending(conn) is False
            assert await task_delivery.apply(conn, sql="", state="current") is False
            await conn.execute("INSERT INTO tasks (id) VALUES ('t')")
            await conn.execute("""
                UPDATE tasks SET delivery = '{"state": "delivered_full", "parts_sent": 1,
                    "parts_total": 1, "chars_sent": 1, "chars_total": 1,
                    "failed_part": null, "run_no": 1}'::jsonb
            """)
            await conn.execute("""
                UPDATE tasks SET delivery = '{"state": "not_applicable", "parts_sent": 0,
                    "parts_total": 9, "chars_sent": 0, "chars_total": 36000,
                    "failed_part": null, "run_no": 1}'::jsonb
            """)
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute("""UPDATE tasks SET delivery = '{"state": "nope"}'::jsonb""")

    asyncio.run(main())
