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


@pytest.mark.parametrize("payload", ["{}", '{"state": null}'])
def test_delivery_requires_a_non_null_state(payload):
    async def main():
        async with fresh_connection() as conn:
            await conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY)")
            await conn.execute(task_delivery.fresh_ddl)
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute("INSERT INTO tasks VALUES ('t', $1::jsonb)", payload)

    asyncio.run(main())


def test_old_run_cannot_write_delivery_after_restart(monkeypatch):
    from looper.db import task_delivery as store

    async def main():
        async with fresh_connection() as conn:
            await conn.execute("""
                CREATE TABLE tasks (id TEXT PRIMARY KEY, run_no INTEGER, updated_at TIMESTAMPTZ)
            """)
            await conn.execute(task_delivery.fresh_ddl)
            await conn.execute("INSERT INTO tasks (id, run_no) VALUES ('t', 2)")
            monkeypatch.setattr(store, "get_pool", lambda: conn)
            await store.write_delivery("t", {"state": "delivery_failed", "run_no": 1})
            assert await store.read_delivery("t") is None

    asyncio.run(main())


def test_two_senders_with_the_same_snapshot_only_one_posts(monkeypatch):
    from types import SimpleNamespace

    from looper.agents.body_delivery import deliver
    from looper.agents.delivery_state import PartOutcome
    from looper.db import task_delivery as store

    async def main():
        async with fresh_connection() as conn:
            await conn.execute("""
                CREATE TABLE tasks (id TEXT PRIMARY KEY, run_no INTEGER, updated_at TIMESTAMPTZ)
            """)
            await conn.execute(task_delivery.fresh_ddl)
            await conn.execute("INSERT INTO tasks (id, run_no) VALUES ('t', 1)")
            monkeypatch.setattr(store, "get_pool", lambda: conn)
            entered, release = asyncio.Event(), asyncio.Event()
            calls = []

            async def winner(text, *, key):
                entered.set()
                await release.wait()
                return PartOutcome.SENT

            async def loser(text, *, key):
                calls.append(key)
                return PartOutcome.SENT

            first = asyncio.create_task(deliver(SimpleNamespace(_task_id="t"), "x" * 4001, winner, run_no=1))
            try:
                async with asyncio.timeout(5):
                    await entered.wait()
                    await deliver(SimpleNamespace(_task_id="t"), "x" * 4001, loser, run_no=1)
            finally:
                release.set()
                await first
            assert calls == []

    asyncio.run(main())
