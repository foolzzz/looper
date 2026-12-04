"""Control-plane lease health and terminal ownership transitions."""
from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, Mock

import pytest

from looper.agents import control_plane as control
from looper.db import connection


def test_holder_identifies_the_database_backend_pid():
    holder = control.LockHolder(123, "looper serve 456@host", "127.0.0.1", None)
    assert holder.describe().startswith("backend_pid=123, application_name=looper serve 456@host")


def test_hidden_holder_fields_are_unknown():
    assert control.LockHolder(None, None, None, None).describe().count("unknown") == 4


@pytest.mark.parametrize("failure", [False, OSError("silent connection failure"),
                                     control.asyncpg.ConnectionDoesNotExistError("connection lost")])
def test_the_health_check_catches_a_silent_loss(monkeypatch, failure):
    async def run():
        conn = Mock(is_closed=Mock(return_value=False))
        conn.fetchval = AsyncMock(return_value=True)
        conn.close = AsyncMock()
        monkeypatch.setattr(control.asyncpg, "connect", AsyncMock(return_value=conn))
        monkeypatch.setattr(control, "HEALTH_INTERVAL_SECONDS", 0.01)
        monkeypatch.setattr(control, "HEALTH_TIMEOUT_SECONDS", 0.02)
        reasons = []
        lease = await control.ControlPlaneLease.acquire("unused", on_lost=reasons.append)
        async def health(*args):
            if failure == "timeout":
                await asyncio.Event().wait()
            if isinstance(failure, Exception):
                raise failure
            return failure
        conn.fetchval.side_effect = health
        try:
            async with asyncio.timeout(0.5):
                while not reasons:
                    await asyncio.sleep(0.01)
            assert lease.state is control.LeaseState.LOST
            lease.lose("again")
            await lease.release()
            assert lease.state is control.LeaseState.LOST
            assert len(reasons) == 1
            with pytest.raises(RuntimeError, match="held"):
                await lease.bump_epoch()
            assert conn.fetchval.call_count == 2
        finally:
            await lease.release()
    asyncio.run(run())


def test_release_does_not_report_a_lost_lock(monkeypatch):
    async def run():
        conn = Mock()
        conn.fetchval = AsyncMock(return_value=True)
        reasons = []
        async def close():
            conn.add_termination_listener.call_args.args[0](conn)
        conn.close = close
        monkeypatch.setattr(control.asyncpg, "connect", AsyncMock(return_value=conn))
        lease = await control.ControlPlaneLease.acquire("unused", on_lost=reasons.append)
        await lease.release()
        lease.lose("late notification")
        assert lease.state is control.LeaseState.RELEASED
        assert reasons == []
    asyncio.run(run())


def test_an_acquisition_error_closes_the_connection(monkeypatch):
    async def run():
        conn = Mock(fetchval=AsyncMock(side_effect=OSError("query failed")), close=AsyncMock())
        monkeypatch.setattr(control.asyncpg, "connect", AsyncMock(return_value=conn))
        with pytest.raises(OSError):
            await control.ControlPlaneLease.acquire("unused", on_lost=Mock())
        conn.close.assert_awaited_once()
    asyncio.run(run())


def test_a_holder_that_released_during_inspection_is_unknown(monkeypatch):
    async def run():
        conn = Mock(fetchval=AsyncMock(return_value=False), fetchrow=AsyncMock(return_value=None), close=AsyncMock())
        monkeypatch.setattr(control.asyncpg, "connect", AsyncMock(return_value=conn))
        with pytest.raises(control.LockHeld, match="unknown") as caught:
            await control.ControlPlaneLease.acquire("unused", on_lost=Mock())
        assert caught.value.holder == control.LockHolder(None, None, None, None)
        conn.close.assert_awaited_once()
    asyncio.run(run())


def test_a_fence_during_pool_creation_cannot_publish_a_new_pool(monkeypatch):
    from looper.db import connection

    async def run():
        pool = Mock()
        async def create_pool(*args, **kwargs):
            connection.fence()
            return pool
        monkeypatch.setattr(connection, "_fenced", False)
        monkeypatch.setattr(connection, "_pool", None)
        monkeypatch.setattr(connection.asyncpg, "create_pool", create_pool)
        with pytest.raises(RuntimeError, match="fenced"):
            await connection.init_pool("unused")
        pool.terminate.assert_called_once()
        with pytest.raises(RuntimeError, match="fenced"):
            connection.get_pool()
        with pytest.raises(RuntimeError, match="fenced"):
            await connection.init_pool("unused")
        assert connection._pool is None
    asyncio.run(run())


def test_releasing_a_half_open_connection_is_bounded(monkeypatch):
    async def run():
        conn = Mock(fetchval=AsyncMock(return_value=True))
        async def close():
            await asyncio.Event().wait()
        conn.close = close
        monkeypatch.setattr(control.asyncpg, "connect", AsyncMock(return_value=conn))
        monkeypatch.setattr(control, "HEALTH_TIMEOUT_SECONDS", 0.01)
        reasons = []
        lease = await control.ControlPlaneLease.acquire("unused", on_lost=reasons.append)
        await asyncio.wait_for(lease.release(), 0.5)
        conn.terminate.assert_called_once()
        assert lease.state is control.LeaseState.RELEASED
        assert reasons == []
    asyncio.run(run())


@pytest.mark.parametrize("recheck", [True, False, "timeout", "closed"])
def test_uncertain_lease_fences_spawns_until_rechecked(monkeypatch, recheck):
    from looper.agents import proc_tree

    async def run():
        monkeypatch.setattr(proc_tree, "_spawns_fenced", False)
        monkeypatch.setattr(proc_tree, "_lease_uncertain", False, raising=False)
        monkeypatch.setattr(connection, "_read_only", False)
        monkeypatch.setattr(control, "HEALTH_INTERVAL_SECONDS", 0.001)
        monkeypatch.setattr(control, "HEALTH_TIMEOUT_SECONDS", 0.01)
        monkeypatch.setattr(control, "RECHECK_TIMEOUT_SECONDS", 0.02, raising=False)
        monkeypatch.setattr(control, "RECHECK_WINDOW_SECONDS", 0.04, raising=False)
        conn = Mock(close=AsyncMock(), is_closed=Mock(return_value=False))
        reasons, calls = [], []
        recovered = asyncio.Event()

        async def query(*args):
            calls.append(asyncio.get_running_loop().time())
            if len(calls) == 1 or recheck == "timeout":
                await asyncio.sleep(6)
            assert lease.state is control.LeaseState.UNCERTAIN
            assert proc_tree.spawns_fenced()
            with pytest.raises(RuntimeError, match="uncertain"):
                await proc_tree.spawn("must-not-start")
            if recheck == "closed":
                raise control.asyncpg.ConnectionDoesNotExistError("disconnected")
            recovered.set()
            return recheck

        conn.fetchval = query
        lease = control.ControlPlaneLease(conn, reasons.append)
        lease._health_task = asyncio.create_task(lease._health())
        try:
            async with asyncio.timeout(0.5):
                if recheck is True:
                    await recovered.wait()
                    assert lease.state is control.LeaseState.HELD
                    assert not proc_tree.spawns_fenced()
                    assert not reasons
                elif recheck in ("timeout", "closed"):
                    # Only timeouts, or a lock connection that fails once ownership is already unconfirmed, and no
                    # fresh connection to ask: ownership is unknown, so it stays degraded.
                    while len(calls) < 4:
                        await asyncio.sleep(0.001)
                    if recheck == "timeout":
                        assert calls[2] - calls[1] >= 0.015
                    assert lease.state is control.LeaseState.UNCERTAIN
                    assert proc_tree.spawns_fenced()
                    assert not reasons
                else:
                    while not reasons:
                        await asyncio.sleep(0.001)
                    assert lease.state is control.LeaseState.LOST
        finally:
            await lease.release()
    asyncio.run(run())


def _fast(monkeypatch, *, window=0.04, cap=0.1):
    from looper.agents import proc_tree

    monkeypatch.setattr(proc_tree, "_lease_uncertain", False)
    monkeypatch.setattr(proc_tree, "_spawns_fenced", False)
    monkeypatch.setattr(connection, "_read_only", False)
    monkeypatch.setattr(control, "HEALTH_INTERVAL_SECONDS", 0.001)
    monkeypatch.setattr(control, "RECHECK_INTERVAL_SECONDS", 0.001)
    monkeypatch.setattr(control, "HEALTH_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(control, "RECHECK_TIMEOUT_SECONDS", 0.02)
    monkeypatch.setattr(control, "RECHECK_WINDOW_SECONDS", window)
    monkeypatch.setattr(control, "MAX_UNCERTAIN_SECONDS", cap)
    monkeypatch.setattr(control, "HOLDER_RECHECK_SECONDS", 0.03)
    monkeypatch.setattr(control, "HOLDER_RETRY_SECONDS", 0.005)
    monkeypatch.setattr(control, "HOLDER_CHECK_TIMEOUT_SECONDS", 0.02)
    return proc_tree


def _lease(conn, reasons, **kwargs):
    conn.get_server_pid = Mock(return_value=4242)
    lease = control.ControlPlaneLease(conn, reasons.append, **kwargs)
    lease._health_task = asyncio.create_task(lease._health())
    return lease


async def _until(predicate, limit=1.0):
    async with asyncio.timeout(limit):
        while not predicate():
            await asyncio.sleep(0.001)


def test_a_positive_answer_confirms_the_lock_whatever_the_loop_lag(monkeypatch):
    async def run():
        _fast(monkeypatch)
        watch = Mock(stall_seconds_between=Mock(return_value=6.0))
        calls = 0

        async def query(*args):
            nonlocal calls
            calls += 1
            return True

        reasons = []
        conn = Mock(fetchval=query, close=AsyncMock(), is_closed=Mock(return_value=False))
        lease = _lease(conn, reasons, loop_watch=watch)
        try:
            await _until(lambda: calls >= 4)
            assert lease.state is control.LeaseState.HELD
            assert lease.uncertain_windows == 0
            assert not reasons
        finally:
            await lease.release()
    asyncio.run(run())


@pytest.mark.parametrize("lag", [0.0, 6.0])
def test_timeouts_alone_degrade_instead_of_exiting_while_a_fresh_connection_shows_us(monkeypatch, lag):
    from looper.agents import proc_tree

    async def run():
        _fast(monkeypatch)
        watch = Mock(stall_seconds_between=Mock(return_value=lag))
        slow = True
        holder_checks = []

        async def query(*args):
            if slow:
                await asyncio.sleep(6)  # a slow database: the query itself does not answer in time
            return True

        async def holder():
            holder_checks.append(1)
            return 4242

        reasons = []
        conn = Mock(fetchval=query, close=AsyncMock(), is_closed=Mock(return_value=False))
        lease = _lease(conn, reasons, loop_watch=watch, holder_check=holder)
        try:
            await _until(lambda: len(holder_checks) >= 2)  # past the cap, twice
            assert lease.state is control.LeaseState.UNCERTAIN
            assert not reasons
            assert proc_tree.spawns_fenced()
            assert connection._read_only  # writes are refused while degraded
            slow = False
            await _until(lambda: lease.state is control.LeaseState.HELD)
            assert not proc_tree.spawns_fenced()
            assert not connection._read_only
            assert lease.uncertain_windows == 1
            assert not reasons
        finally:
            await lease.release()
    asyncio.run(run())


def _holder_check(answers, checks):
    """A fresh-connection check that gives the next answer each time (the last one repeats): a backend pid, None
    (nobody holds the lock), "hang" (no answer in time) or an exception."""
    async def check():
        checks.append(time.monotonic())
        answer = answers[min(len(checks), len(answers)) - 1]
        if answer == "hang":
            await asyncio.sleep(6)
        if isinstance(answer, BaseException):
            raise answer
        return answer
    return check


def _stalled_conn():
    async def query(*args):
        await asyncio.sleep(6)  # the lock connection never answers in time
    return Mock(fetchval=query, close=AsyncMock(), is_closed=Mock(return_value=False))


@pytest.mark.parametrize("answer, read", [
    (4242, control.HolderRead.OURS),
    (9999, control.HolderRead.OTHER),
    (None, control.HolderRead.NONE),
    ("hang", control.HolderRead.UNKNOWN),
    (TimeoutError(), control.HolderRead.UNKNOWN),
    (OSError("connection refused"), control.HolderRead.UNKNOWN),
    (control.asyncpg.ConnectionDoesNotExistError("gone"), control.HolderRead.UNKNOWN),
    (control.asyncpg.TooManyConnectionsError("too many"), control.HolderRead.UNKNOWN),
    (ValueError("unexpected"), control.HolderRead.UNKNOWN),
])
def test_the_fresh_holder_read_is_typed(monkeypatch, answer, read):
    async def run():
        _fast(monkeypatch)
        lease = control.ControlPlaneLease(Mock(get_server_pid=Mock(return_value=4242)), Mock(),
                                          holder_check=_holder_check([answer], []))
        assert await lease._read_holder() is read
    asyncio.run(run())


def test_without_a_fresh_connection_the_holder_is_unknown(monkeypatch):
    lease = control.ControlPlaneLease(Mock(get_server_pid=Mock(return_value=4242)), Mock())
    assert asyncio.run(lease._read_holder()) is control.HolderRead.UNKNOWN


def test_unanswered_holder_checks_back_off_up_to_the_recheck_interval():
    assert [control.holder_retry_seconds(n) for n in (1, 2, 3, 4, 5, 20)] == [5.0, 10.0, 20.0, 30.0, 30.0, 30.0]
    assert control.holder_retry_seconds(5000) == 30.0  # days without an answer still retry every 30 s


@pytest.mark.parametrize("holder", [9999, None])
def test_a_fresh_read_that_the_lock_is_not_ours_exits(monkeypatch, holder):
    async def run():
        _fast(monkeypatch)
        reasons, checks = [], []
        lease = _lease(_stalled_conn(), reasons, holder_check=_holder_check([holder], checks))
        try:
            await _until(lambda: reasons)
            assert lease.state is control.LeaseState.LOST
            assert lease.loss_kind is control.LossKind.UNCONFIRMED
            assert len(checks) == 1 and len(reasons) == 1
            assert ("another backend" if holder else "no backend") in reasons[0]
        finally:
            await lease.release()
    asyncio.run(run())


@pytest.mark.parametrize("failure", ["hang", TimeoutError(), OSError("connection refused"),
                                     control.asyncpg.ConnectionDoesNotExistError("gone"),
                                     control.asyncpg.TooManyConnectionsError("too many")])
def test_a_fresh_check_without_an_answer_stays_degraded_then_recovers(monkeypatch, failure):
    from looper.agents import proc_tree

    async def run():
        _fast(monkeypatch)
        slow = True
        reasons, checks = [], []

        async def query(*args):
            if slow:
                await asyncio.sleep(6)
            return True

        conn = Mock(fetchval=query, close=AsyncMock(), is_closed=Mock(return_value=False))
        lease = _lease(conn, reasons, holder_check=_holder_check([failure], checks))
        try:
            await _until(lambda: len(checks) >= 3)  # retried, never an answer
            assert lease.state is control.LeaseState.UNCERTAIN
            assert not reasons and lease.loss_kind is None
            assert proc_tree.spawns_fenced()
            assert connection._read_only  # still no writes as the holder
            slow = False  # the database answers again: a positive reply on the lock connection
            await _until(lambda: lease.state is control.LeaseState.HELD)
            assert not proc_tree.spawns_fenced() and not connection._read_only
            assert lease.uncertain_windows == 1 and not reasons
        finally:
            await lease.release()
    asyncio.run(run())


@pytest.mark.parametrize("appears", [9999, None])
def test_unknown_then_another_holder_appears_exits(monkeypatch, appears):
    async def run():
        _fast(monkeypatch)
        reasons, checks = [], []
        answers = ["hang", OSError("connection refused"), "hang", appears]
        lease = _lease(_stalled_conn(), reasons, holder_check=_holder_check(answers, checks))
        try:
            await _until(lambda: reasons, limit=2.0)
            assert len(checks) == 4  # three checks without an answer kept it up; the first answer ended it
            assert lease.state is control.LeaseState.LOST
            assert lease.loss_kind is control.LossKind.UNCONFIRMED
        finally:
            await lease.release()
    asyncio.run(run())


@pytest.mark.parametrize("failure", ["closed", control.asyncpg.ConnectionDoesNotExistError("gone"),
                                     ConnectionResetError("reset")])
@pytest.mark.parametrize("holder", [9999, None])
def test_a_lock_connection_failing_while_unconfirmed_waits_for_a_positive_read(monkeypatch, failure, holder):
    """The client closes the lock connection itself when it cannot send the cancel request for a timed-out query;
    once ownership is unconfirmed, a closed or failing lock connection is not proof: a fresh read decides."""
    async def run():
        _fast(monkeypatch)
        closed = False
        calls, reasons, checks = [], [], []

        async def query(*args):
            calls.append(1)
            if len(calls) == 1:
                await asyncio.sleep(6)  # the first check times out: unconfirmed
            if failure == "closed":
                raise control.asyncpg.InterfaceError("connection is closed")
            raise failure

        conn = Mock(fetchval=query, close=AsyncMock(), is_closed=lambda: closed)
        lease = _lease(conn, reasons, holder_check=_holder_check(["hang", "hang", "hang", holder], checks))
        try:
            await _until(lambda: lease.state is control.LeaseState.UNCERTAIN)
            if failure == "closed":
                closed = True
                lease._lock_connection_closed()  # what the termination listener calls
            await _until(lambda: len(checks) >= 3)
            assert lease.state is control.LeaseState.UNCERTAIN and not reasons
            await _until(lambda: reasons, limit=2.0)
            assert len(checks) == 4  # the first answer ended it
            assert lease.loss_kind is control.LossKind.UNCONFIRMED
        finally:
            await lease.release()
    asyncio.run(run())


def test_a_lock_connection_closed_while_held_is_proof(monkeypatch):
    async def run():
        _fast(monkeypatch)
        reasons = []
        conn = Mock(fetchval=AsyncMock(return_value=True), close=AsyncMock(), is_closed=Mock(return_value=False))
        lease = _lease(conn, reasons)
        try:
            lease._lock_connection_closed()
            assert lease.state is control.LeaseState.LOST and lease.loss_kind is control.LossKind.PROVEN
            assert reasons == ["lock connection closed"]
        finally:
            await lease.release()
    asyncio.run(run())


def test_unknown_past_the_bound_is_an_error_but_not_an_exit(monkeypatch, caplog):
    async def run():
        _fast(monkeypatch)
        monkeypatch.setattr(control, "UNKNOWN_ALERT_SECONDS", 0.15)
        monkeypatch.setattr(control, "DEGRADED_RESTART_SECONDS", 0.05)  # applies only to a read of our own backend
        reasons, checks, restarts = [], [], []
        lease = _lease(_stalled_conn(), reasons, holder_check=_holder_check(["hang"], checks))
        lease.on_restart = lambda: restarts.append(1)
        try:
            await _until(lambda: caplog.text.count("still unknown after") >= 2, limit=3.0)
            assert lease.state is control.LeaseState.UNCERTAIN
            assert not reasons and not restarts and not lease._health_task.done()
            alerts = [r for r in caplog.records if "still unknown after" in r.getMessage()]
            assert all(r.levelname == "ERROR" for r in alerts)
            assert len(alerts) == 2  # once per bound, not once per check
            assert len(checks) > len(alerts)
        finally:
            await lease.release()
    with caplog.at_level("WARNING", logger=control.__name__):
        asyncio.run(run())


@pytest.mark.parametrize("answer", [False, control.asyncpg.ConnectionDoesNotExistError("gone"), "closed"])
def test_proof_of_loss_exits_at_once_even_with_loop_lag(monkeypatch, answer):
    async def run():
        _fast(monkeypatch)
        watch = Mock(stall_seconds_between=Mock(return_value=6.0))
        calls = 0
        closed = False

        async def query(*args):
            nonlocal calls, closed
            calls += 1
            if answer == "closed":
                closed = True
                return True
            if isinstance(answer, Exception):
                raise answer
            return answer

        async def holder():
            raise AssertionError("proof of loss needs no holder check")

        reasons = []
        conn = Mock(fetchval=query, close=AsyncMock(), is_closed=lambda: closed)
        lease = _lease(conn, reasons, loop_watch=watch, holder_check=holder)
        try:
            await _until(lambda: reasons)
            assert calls == 1
            assert lease.loss_kind is control.LossKind.PROVEN
        finally:
            await lease.release()
    asyncio.run(run())


def test_an_error_overlapping_a_stall_is_uncertain_not_lost(monkeypatch):
    from looper.agents import proc_tree

    async def run():
        _fast(monkeypatch)
        lags = [6.0]
        watch = Mock(stall_seconds_between=Mock(side_effect=lambda a, b: lags.pop(0) if lags else 0.0))
        calls = 0
        recovered = asyncio.Event()

        async def query(*args):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ValueError("delayed reply")
            assert lease.state is control.LeaseState.UNCERTAIN
            assert proc_tree.spawns_fenced()
            recovered.set()
            return True

        reasons = []
        conn = Mock(fetchval=query, close=AsyncMock(), is_closed=Mock(return_value=False))
        lease = _lease(conn, reasons, loop_watch=watch)
        try:
            await _until(recovered.is_set)
            await _until(lambda: lease.state is control.LeaseState.HELD)
            assert not reasons
        finally:
            await lease.release()
    asyncio.run(run())


def test_the_window_is_extended_by_the_measured_stall_up_to_the_cap(monkeypatch):
    _fast(monkeypatch, window=30.0, cap=120.0)
    watch = Mock(stall_seconds_between=Mock(return_value=20.0))
    lease = control.ControlPlaneLease(Mock(get_server_pid=Mock(return_value=1)), Mock(), loop_watch=watch)
    assert lease._extended_deadline(100.0, 160.0) == 150.0
    watch.stall_seconds_between.return_value = 500.0
    assert lease._extended_deadline(100.0, 160.0) == 220.0  # the cap
    lease._loop_watch = None
    assert lease._extended_deadline(100.0, 160.0) == 130.0


def test_degraded_mode_sets_every_checkout_read_only_and_sets_back_after(monkeypatch):
    async def run():
        monkeypatch.setattr(connection, "_fenced", False)
        monkeypatch.setattr(connection, "_read_only", False)
        monkeypatch.setattr(connection, "_conn_read_only", set())
        monkeypatch.setattr(connection, "_pooled", {})
        conn = Mock(get_server_pid=Mock(return_value=7), execute=AsyncMock(), add_termination_listener=Mock())
        await connection._check_connection_fence(conn)
        conn.execute.assert_not_awaited()  # normal mode costs no round trip
        connection.set_read_only(True)
        conn.terminate.assert_called_once()  # a connection seen before the degrade is ended by it
        for n in (1, 2, 3):  # the release-time RESET ALL clears the setting, so every checkout sets it
            await connection._check_connection_fence(conn)
            assert conn.execute.await_count == n
            conn.execute.assert_awaited_with("SET default_transaction_read_only = on")
        connection.set_read_only(False)
        await connection._check_connection_fence(conn)
        conn.execute.assert_awaited_with("SET default_transaction_read_only = off")
        assert conn.execute.await_count == 4
        await connection._check_connection_fence(conn)
        assert conn.execute.await_count == 4  # set back once
        conn.add_termination_listener.call_args.args[0](conn)
        assert connection._pooled == {} and connection._conn_read_only == set()
    asyncio.run(run())


@pytest.mark.parametrize("state_first", ["held", "unconfirmed"])
@pytest.mark.parametrize("failure", [control.asyncpg.QueryCanceledError("canceling statement due to statement timeout"),
                                     ValueError("unexpected")])
def test_an_error_that_is_not_a_positive_read_is_unknown_not_proof(monkeypatch, failure, state_first):
    """Only a lock read of False, a failed connection and a fresh positive read end the lease: a statement
    cancelled by the server's timeout or any other error leaves it degraded, whatever the loop lag was."""
    async def run():
        _fast(monkeypatch)
        calls, reasons, checks = [], [], []

        async def query(*args):
            calls.append(1)
            if state_first == "unconfirmed" and len(calls) == 1:
                await asyncio.sleep(6)
            raise failure

        conn = Mock(fetchval=query, close=AsyncMock(), is_closed=Mock(return_value=False))
        lease = _lease(conn, reasons, holder_check=_holder_check(["hang", 4242], checks))
        try:
            await _until(lambda: len(checks) >= 2)
            assert lease.state is control.LeaseState.UNCERTAIN and not reasons
            assert len(calls) > 3  # the lock connection kept being rechecked and kept failing
        finally:
            await lease.release()
    asyncio.run(run())


def test_an_error_on_the_lock_connection_then_a_positive_other_holder_read_exits(monkeypatch):
    async def run():
        _fast(monkeypatch)
        reasons, checks = [], []
        conn = Mock(fetchval=AsyncMock(side_effect=control.asyncpg.QueryCanceledError("statement timeout")),
                    close=AsyncMock(), is_closed=Mock(return_value=False))
        lease = _lease(conn, reasons, holder_check=_holder_check(["hang", 9999], checks))
        try:
            await _until(lambda: reasons, limit=2.0)
            assert lease.loss_kind is control.LossKind.UNCONFIRMED
        finally:
            await lease.release()
    asyncio.run(run())


def test_a_health_task_that_dies_with_an_error_fails_closed(monkeypatch):
    async def run():
        _fast(monkeypatch)
        reasons = []
        conn = Mock(fetchval=AsyncMock(return_value=True), close=AsyncMock(), is_closed=Mock(return_value=False))
        conn.get_server_pid = Mock(return_value=4242)
        lease = control.ControlPlaneLease(conn, reasons.append)
        monkeypatch.setattr(lease, "_query_health", AsyncMock(side_effect=TimeoutError))
        monkeypatch.setattr(lease, "_enter_degraded", Mock(side_effect=RuntimeError("bug")))  # outside the checks
        lease._health_task = asyncio.create_task(lease._health())
        lease._health_task.add_done_callback(lease._health_task_ended)
        try:
            await _until(lambda: reasons)
            assert reasons == ["lock health task failed: RuntimeError"]
        finally:
            with pytest.raises(RuntimeError, match="bug"):  # release surfaces the task's error
                await lease.release()
    asyncio.run(run())
