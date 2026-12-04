"""The premise of trusting a positive health answer: the lock is session-scoped, so it survives a stalled client
and is released only when the database ends the backend or the connection drops."""
from __future__ import annotations

import asyncio

import asyncpg
import pytest

from db_support import DSN, until
from looper.agents import control_plane

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

_TRY = "SELECT pg_try_advisory_lock($1, $2)"
_UNLOCK = "SELECT pg_advisory_unlock($1, $2)"


def test_the_lock_survives_a_stalled_client_and_ends_with_its_session(monkeypatch):
    monkeypatch.setattr(control_plane, "HEALTH_INTERVAL_SECONDS", 3600.0)  # only the test queries

    async def run():
        reasons: list[str] = []
        observer = await asyncpg.connect(DSN)
        lease = await control_plane.ControlPlaneLease.acquire(DSN, on_lost=reasons.append)
        try:
            # A stalled client: the backend is busy for a while and then the client says nothing for seconds.
            stalled = asyncio.create_task(lease._conn.fetchval("SELECT pg_sleep(2)"))
            await asyncio.sleep(0.5)
            assert not await observer.fetchval(_TRY, *control_plane.LOCK_KEY)
            await stalled
            await asyncio.sleep(3)
            # The health query still answers held=True, and a competitor is still refused.
            assert await lease._conn.fetchval(control_plane._HEALTH, *control_plane.LOCK_KEY) is True
            assert not await observer.fetchval(_TRY, *control_plane.LOCK_KEY)
            assert not reasons

            # The database ends the backend: the lock is released at once and the health query does not
            # answer held=False, it fails with a connection error (which exits as proof of loss).
            assert await observer.fetchval("SELECT pg_terminate_backend($1)", lease._server_pid)
            await until(lambda: reasons, "the termination to reach the lease", timeout=10)
            assert lease.state is control_plane.LeaseState.LOST
            assert lease.loss_kind is control_plane.LossKind.PROVEN
            with pytest.raises((asyncpg.PostgresConnectionError, asyncpg.InterfaceError)):
                await lease._conn.fetchval(control_plane._HEALTH, *control_plane.LOCK_KEY)
            assert await observer.fetchval(_TRY, *control_plane.LOCK_KEY)
            await observer.fetchval(_UNLOCK, *control_plane.LOCK_KEY)

            # The client drops the connection: the session ends and the lock is free for the next server.
            second_reasons: list[str] = []
            second = await control_plane.ControlPlaneLease.acquire(DSN, on_lost=second_reasons.append)
            second._conn.terminate()
            await until(lambda: second_reasons, "the dropped connection to reach the lease", timeout=10)

            async def free() -> bool:
                if await observer.fetchval(_TRY, *control_plane.LOCK_KEY):
                    await observer.fetchval(_UNLOCK, *control_plane.LOCK_KEY)
                    return True
                return False

            for _ in range(50):
                if await free():
                    break
                await asyncio.sleep(0.1)
            else:
                pytest.fail("the lock stayed held after its connection dropped")
        finally:
            await lease.release()
            await observer.close()

    asyncio.run(asyncio.wait_for(run(), 60))
