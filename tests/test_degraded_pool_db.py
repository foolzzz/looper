"""A degraded control plane writes nothing through the pool: not on a connection borrowed again after a release
(asyncpg's release-time RESET ALL clears a per-session setting), and not on one already checked out when it began."""
from __future__ import annotations

import uuid

import asyncpg
import pytest

from looper.db import connection
from tests.db_support import DSN

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

_WRITE_REFUSED = (asyncpg.ReadOnlySQLTransactionError, asyncpg.PostgresConnectionError, asyncpg.InterfaceError,
                  ConnectionError)


async def _with_pool(monkeypatch, body, *, max_size=1):
    schema = f"looper_test_{uuid.uuid4().hex[:12]}"
    admin = await asyncpg.connect(DSN)
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    await admin.execute(f'CREATE TABLE "{schema}".probe (id int PRIMARY KEY)')
    monkeypatch.setattr(connection, "_fenced", False)
    monkeypatch.setattr(connection, "_read_only", False)
    monkeypatch.setattr(connection, "_conn_read_only", set())
    monkeypatch.setattr(connection, "_pooled", {})
    # The server's own hooks: setup runs before every checkout.
    pool = await asyncpg.create_pool(DSN, min_size=1, max_size=max_size, init=connection._init_connection,
                                     setup=connection._check_connection_fence,
                                     server_settings={"search_path": schema})
    try:
        await body(pool, admin, schema)
    finally:
        connection.set_read_only(False)
        await pool.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


def _run(monkeypatch, body, **kwargs):
    import asyncio
    asyncio.run(_with_pool(monkeypatch, body, **kwargs))


async def _rows(admin, schema):
    return sorted(r["id"] for r in await admin.fetch(f'SELECT id FROM "{schema}".probe'))


def test_the_same_connection_borrowed_three_times_while_degraded_is_never_writable(monkeypatch):
    async def body(pool, admin, schema):
        async with pool.acquire() as conn:  # positive control: writable before the degrade
            await conn.execute("INSERT INTO probe VALUES (1)")
        connection.set_read_only(True)
        for n in (2, 3, 4):
            async with pool.acquire() as conn:
                with pytest.raises(asyncpg.ReadOnlySQLTransactionError):
                    await conn.execute(f"INSERT INTO probe VALUES ({n})")
        connection.set_read_only(False)
        async with pool.acquire() as conn:  # and writable again afterwards
            await conn.execute("INSERT INTO probe VALUES (5)")
        assert await _rows(admin, schema) == [1, 5]
    _run(monkeypatch, body)


def test_a_connection_checked_out_before_the_degrade_cannot_write_after_it(monkeypatch):
    async def body(pool, admin, schema):
        async with pool.acquire() as conn:
            await conn.execute("INSERT INTO probe VALUES (1)")  # committed before the degrade
            connection.set_read_only(True)
            with pytest.raises(_WRITE_REFUSED):
                await conn.execute("INSERT INTO probe VALUES (2)")
        assert await _rows(admin, schema) == [1]
        # the pool recovers on its own: the next checkout is a new connection, read-only while degraded
        async with pool.acquire() as conn:
            with pytest.raises(asyncpg.ReadOnlySQLTransactionError):
                await conn.execute("INSERT INTO probe VALUES (3)")
        assert await _rows(admin, schema) == [1]
    _run(monkeypatch, body)


def test_an_open_transaction_is_aborted_by_the_degrade_and_leaves_nothing(monkeypatch):
    async def body(pool, admin, schema):
        async with pool.acquire() as conn:
            tx = conn.transaction()
            await tx.start()
            await conn.execute("INSERT INTO probe VALUES (7)")
            connection.set_read_only(True)
            with pytest.raises(_WRITE_REFUSED):
                await tx.commit()
        assert await _rows(admin, schema) == []
    _run(monkeypatch, body)


def test_idle_pooled_connections_are_replaced_and_the_pool_keeps_serving_reads(monkeypatch):
    async def body(pool, admin, schema):
        async with pool.acquire() as a, pool.acquire() as b:
            await a.fetchval("SELECT 1")
            await b.fetchval("SELECT 1")
        connection.set_read_only(True)
        async with pool.acquire() as conn:
            assert await conn.fetchval("SELECT 1") == 1
    _run(monkeypatch, body, max_size=2)
