"""``activity.category``: an additive nullable column; old rows stay NULL and count as progress."""

import pytest

from looper.db import activity, connection, migrations
from looper.db.migrations import activity_category
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")


async def _seed(pool):
    await pool.execute("INSERT INTO projects(id,name) VALUES ('p','p')")
    await pool.execute("INSERT INTO tasks(id,requirement,project_id,status) VALUES ('t','x','p','running')")


def test_the_migration_is_additive_and_leaves_old_rows_without_a_category(monkeypatch):
    async def run(pool):
        await _seed(pool)
        await pool.execute("ALTER TABLE activity DROP COLUMN category")
        await pool.execute("DELETE FROM schema_migrations WHERE name='activity_category'")
        await pool.execute("INSERT INTO activity(task_id,kind,summary) VALUES ('t','phase','old')")
        assert (activity_category.order, activity_category.pending_order, activity_category.online_order) == (2260, 2260, 2260)
        async with pool.acquire() as conn:
            assert await activity_category.pending(conn)
            async with conn.transaction():
                assert await activity_category.apply(conn, sql="", state={})
            assert not await activity_category.pending(conn)
            assert not await activity_category.apply(conn, sql="", state={})
            # The partial index of the notifying categories is built after commit, concurrently.
            await conn.execute("DROP INDEX IF EXISTS idx_activity_task_notifying")
            await conn.execute("DELETE FROM schema_migrations WHERE name='activity_category_online'")
            await connection._finish_online(conn)
            definition = await conn.fetchval("SELECT pg_get_indexdef('idx_activity_task_notifying'::regclass)")
            assert "(task_id, seq)" in definition and all(c in definition for c in activity.NOTIFYING_CATEGORIES)
            assert "progress" not in definition
            assert await conn.fetchval("SELECT indisvalid FROM pg_index "
                                       "WHERE indexrelid='idx_activity_task_notifying'::regclass")
            column = await conn.fetchrow("SELECT data_type,is_nullable,column_default FROM information_schema.columns "
                                         "WHERE table_name='activity' AND column_name='category'")
            assert (column["data_type"], column["is_nullable"], column["column_default"]) == ("text", "YES", None)
            assert await conn.fetchval("SELECT category FROM activity WHERE summary='old'") is None
            await conn.execute(activity_category.rollback_ddl)
            assert await activity_category.pending(conn) is False  # the marker is still there
            await conn.execute("DELETE FROM schema_migrations WHERE name='activity_category'")
            assert await conn.fetchval("SELECT to_regclass('idx_activity_task_notifying')") is None
            assert await activity_category.pending(conn)
    run_db(run, monkeypatch)


def test_the_order_is_unique_among_the_migrations():
    modules = migrations.discover()
    assert sum(getattr(m, "order", None) == 2260 for m in modules) == 1
    assert sum(getattr(m, "pending_order", None) == 2260 for m in modules) == 1
    assert activity_category in connection._MIGRATIONS


def test_a_written_row_keeps_its_category_and_a_missing_one_is_refused(monkeypatch):
    async def run(pool):
        await _seed(pool)
        for category in activity.ActivityCategory:
            await activity.insert_activity(task_id="t", kind="phase", category=category, summary=category.value,
                                           pool=pool)
        rows = await pool.fetch("SELECT summary,category FROM activity ORDER BY seq")
        assert [(r["summary"], r["category"]) for r in rows] == [(c.value, c.value) for c in activity.ActivityCategory]
        with pytest.raises(TypeError):
            await activity.insert_activity(task_id="t", kind="phase", pool=pool)
        with pytest.raises(ValueError):
            await activity.insert_activity(task_id="t", kind="phase", category="made_up", pool=pool)
    run_db(run, monkeypatch)
