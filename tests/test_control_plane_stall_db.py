"""Rehearsal: the database stops answering for a while. A lock check that gets no answer is unknown, not lost: the
server degrades and stays up, and exits only when a fresh connection reads that another server holds the lock.

The lease talks to the test database through a TCP proxy in this process that can stop forwarding (a starved or
paused database): bytes and closes are held in both directions, and new connections wait without an answer. The
health intervals are scaled down so several fresh-connection checks go unanswered inside the stall.
"""
from __future__ import annotations

import asyncio
import contextlib
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest

from db_support import DSN, until
from looper.agents import control_plane, output_gate, proc_tree
from looper.db import connection

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

STALL_SECONDS = 30.0


class BlackHole:
    """A TCP proxy in front of the database whose forwarding can be stopped and started again."""

    def __init__(self, dsn: str):
        parts = urlsplit(dsn)
        self._dsn, self._target = parts, (parts.hostname or "localhost", parts.port or 5432)
        self._door = asyncio.Event()  # shut: new connections get no answer
        self._door.set()
        self._gates: list[asyncio.Event] = []  # one per forwarded connection; shut: nothing passes either way
        self._handlers: set[asyncio.Task] = set()
        self._server: asyncio.Server | None = None
        self._port = 0

    async def start(self) -> str:
        """Listen, and return the DSN that reaches the database through the proxy."""
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        port = self._port = self._server.sockets[0].getsockname()[1]
        userinfo = self._dsn.netloc.rpartition("@")[0]
        return urlunsplit(self._dsn._replace(netloc=f"{userinfo}@127.0.0.1:{port}" if userinfo else
                                             f"127.0.0.1:{port}"))

    def refuse(self) -> None:
        """Stop listening: new connections are refused, as by a host that is down or unreachable."""
        assert self._server is not None
        self._server.close()

    async def listen_again(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", self._port)

    def stall(self) -> None:
        self._door.clear()
        for gate in self._gates:
            gate.clear()

    def admit_new(self) -> None:
        """New connections reach the database again; the ones open during the stall stay cut off (a partition)."""
        self._door.set()

    def resume(self) -> None:
        self._door.set()
        for gate in self._gates:
            gate.set()

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
        for handler in list(self._handlers):
            handler.cancel()
        await asyncio.gather(*self._handlers, return_exceptions=True)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        handler = asyncio.current_task()
        assert handler is not None
        self._handlers.add(handler)
        upstream: asyncio.StreamWriter | None = None
        try:
            await self._door.wait()
            gate = asyncio.Event()
            gate.set()
            self._gates.append(gate)
            up_reader, upstream = await asyncio.open_connection(*self._target)
            await asyncio.gather(self._pipe(reader, upstream, gate), self._pipe(up_reader, writer, gate))
        except (OSError, asyncio.CancelledError):
            pass
        finally:
            for end in (writer, upstream):
                if end is not None:
                    end.close()
            self._handlers.discard(handler)

    @staticmethod
    async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, gate: asyncio.Event) -> None:
        while True:
            data = await reader.read(65536)
            await gate.wait()  # held here while stalled, the end of the stream too
            if not data:
                writer.close()
                return
            writer.write(data)
            await writer.drain()


@pytest.fixture
def scaled(monkeypatch):
    """The lease's real logic on a shorter clock; process-wide degraded-mode switches restored afterwards."""
    for name, value in (("HEALTH_INTERVAL_SECONDS", 0.5), ("HEALTH_TIMEOUT_SECONDS", 1.0),
                        ("RECHECK_INTERVAL_SECONDS", 0.5), ("RECHECK_TIMEOUT_SECONDS", 2.0),
                        ("RECHECK_WINDOW_SECONDS", 2.0), ("MAX_UNCERTAIN_SECONDS", 5.0),
                        ("HOLDER_CHECK_TIMEOUT_SECONDS", 2.0), ("HOLDER_RETRY_SECONDS", 1.0),
                        ("HOLDER_RECHECK_SECONDS", 4.0), ("UNKNOWN_ALERT_SECONDS", 10.0)):
        monkeypatch.setattr(control_plane, name, value)
    monkeypatch.setattr(proc_tree, "_lease_uncertain", False)
    monkeypatch.setattr(proc_tree, "_spawns_fenced", False)
    monkeypatch.setattr(connection, "_read_only", False)
    monkeypatch.setattr(connection, "_conn_read_only", set())
    monkeypatch.setattr(connection, "_pooled", {})
    reads: list[control_plane.HolderRead] = []
    real = control_plane.ControlPlaneLease._read_holder

    async def recording(self):
        read = await real(self)
        reads.append(read)
        return read

    monkeypatch.setattr(control_plane.ControlPlaneLease, "_read_holder", recording)
    output_gate.reset()
    yield reads
    output_gate.reset()


@contextlib.asynccontextmanager
async def _behind_black_hole():
    proxy = BlackHole(DSN)
    dsn = await proxy.start()
    reasons: list[str] = []
    lease = await control_plane.ControlPlaneLease.acquire(dsn, on_lost=reasons.append)
    try:
        yield proxy, lease, reasons
    finally:
        proxy.resume()
        await lease.release()
        await proxy.close()


async def _acquire_directly(reasons: list[str]) -> control_plane.ControlPlaneLease:
    return await control_plane.ControlPlaneLease.acquire(DSN, on_lost=reasons.append)


def test_a_database_that_stops_answering_for_30_s_degrades_and_does_not_exit(scaled, caplog):
    reads = scaled

    async def run():
        async with _behind_black_hole() as (proxy, lease, reasons):
            backend = lease._server_pid
            loop = asyncio.get_running_loop()
            proxy.stall()
            stalled_at = loop.time()
            await until(lambda: lease.state is control_plane.LeaseState.UNCERTAIN, "the degraded state", 10)
            assert proc_tree.spawns_fenced() and connection._read_only
            # A second server cannot start: the stalled server's backend still holds the session lock.
            with pytest.raises(control_plane.LockHeld) as refused:
                await _acquire_directly([])
            assert refused.value.holder.pid == backend
            await until(lambda: reads.count(control_plane.HolderRead.UNKNOWN) >= 3, "unanswered fresh checks", 25)
            await asyncio.sleep(max(0.0, STALL_SECONDS - (loop.time() - stalled_at)))
            assert lease.state is control_plane.LeaseState.UNCERTAIN
            assert not reasons and lease.loss_kind is None
            assert set(reads) == {control_plane.HolderRead.UNKNOWN}
            assert "still unknown after" in caplog.text  # the bound was passed: loud, still no exit

            proxy.resume()  # the database answers again
            await until(lambda: lease.state is control_plane.LeaseState.HELD, "the recovery", 20)
            assert not reasons and not proc_tree.spawns_fenced() and not connection._read_only
            assert lease.uncertain_windows == 1
            with pytest.raises(control_plane.LockHeld):
                await _acquire_directly([])

    with caplog.at_level("WARNING", logger=control_plane.__name__):
        asyncio.run(asyncio.wait_for(run(), STALL_SECONDS + 60))


def test_the_client_closing_a_timed_out_lock_connection_is_not_proof(scaled):
    """asyncpg sends a cancel request over a new connection for a query that timed out, and closes the connection
    itself when that request cannot be sent. Once the lock is unconfirmed this is not proof of loss: the lease stays
    degraded until a fresh connection reads who holds the lock."""
    reads = scaled

    async def run():
        async with _behind_black_hole() as (proxy, lease, reasons):
            proxy.stall()
            proxy.refuse()
            await until(lambda: lease._conn.is_closed(), "the client closing the lock connection", 15)
            await until(lambda: reads.count(control_plane.HolderRead.UNKNOWN) >= 2, "refused fresh checks", 20)
            assert lease.state is control_plane.LeaseState.UNCERTAIN
            assert not reasons and lease.loss_kind is None
            # The stalled session still holds the lock: a second server cannot start.
            with pytest.raises(control_plane.LockHeld):
                await _acquire_directly([])
            await proxy.listen_again()
            proxy.resume()  # the database learns that the session ended: nobody holds the lock
            await until(lambda: reasons, "the exit on a positive read", 20)
            assert reads[-1] is control_plane.HolderRead.NONE
            assert lease.loss_kind is control_plane.LossKind.UNCONFIRMED

    asyncio.run(asyncio.wait_for(run(), 90))


def test_unknown_then_another_server_holds_the_lock_exits(scaled):
    reads = scaled

    async def run():
        async with _behind_black_hole() as (proxy, lease, reasons):
            backend = lease._server_pid
            proxy.stall()
            await until(lambda: control_plane.HolderRead.UNKNOWN in reads, "an unanswered fresh check", 20)
            assert lease.state is control_plane.LeaseState.UNCERTAIN and not reasons
            # The database ends the stalled server's backend (its client never hears of it: the connection stays
            # cut off) and a second server takes the lock.
            observer = await asyncpg.connect(DSN)
            try:
                assert await observer.fetchval("SELECT pg_terminate_backend($1)", backend)
            finally:
                await observer.close()
            second_reasons: list[str] = []
            second = None
            for _ in range(50):
                try:
                    second = await _acquire_directly(second_reasons)
                    break
                except control_plane.LockHeld:
                    await asyncio.sleep(0.1)
            assert second is not None, "the lock stayed held after its backend ended"
            try:
                assert lease.state is control_plane.LeaseState.UNCERTAIN and not reasons
                proxy.admit_new()  # a fresh connection can answer again
                await until(lambda: reasons, "the exit on a positive read", 20)
                assert reads[-1] is control_plane.HolderRead.OTHER
                assert lease.state is control_plane.LeaseState.LOST
                assert lease.loss_kind is control_plane.LossKind.UNCONFIRMED
                assert second.state is control_plane.LeaseState.HELD and not second_reasons
            finally:
                await second.release()

    asyncio.run(asyncio.wait_for(run(), 90))
