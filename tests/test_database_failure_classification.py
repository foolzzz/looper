"""Typed classification of start-up database failures: only an unreachable server enters the degraded state;
authentication, catalog and DSN failures are configuration errors that exit as before. No database required."""

from __future__ import annotations

import asyncio
import logging
import socket
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import asyncpg
import pytest

from looper.agents import self_check, serve
from looper.agents.degraded import DatabaseDegraded
from looper.agents.self_check import (
    DatabaseMisconfigured,
    DatabaseUnreachable,
    classify_database_error,
    redacted_database_cause,
)

SINCE = datetime(2030, 1, 1, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (ConnectionRefusedError("[Errno 61] Connect call failed ('127.0.0.1', 9)"), DatabaseUnreachable),
        (ConnectionResetError(), DatabaseUnreachable),
        (ConnectionAbortedError(), DatabaseUnreachable),
        (TimeoutError(), DatabaseUnreachable),
        (socket.gaierror(8, "nodename nor servname"), DatabaseUnreachable),
        (asyncpg.ConnectionFailureError("connection failed"), DatabaseUnreachable),
        (asyncpg.ClientCannotConnectError("cannot connect"), DatabaseUnreachable),
        (asyncpg.ConnectionRejectionError("rejected"), DatabaseUnreachable),
        (asyncpg.CannotConnectNowError("the database system is starting up"), DatabaseUnreachable),
        (asyncpg.AdminShutdownError("admin shutdown"), DatabaseUnreachable),
        (asyncpg.CrashShutdownError("crash shutdown"), DatabaseUnreachable),
        (asyncpg.InvalidPasswordError("password authentication failed"), DatabaseMisconfigured),
        (asyncpg.InvalidCatalogNameError('database "x" does not exist'), DatabaseMisconfigured),
        (asyncpg.InvalidAuthorizationSpecificationError("no pg_hba entry"), DatabaseMisconfigured),
        (asyncpg.ClientConfigurationError("invalid DSN: wrong scheme"), DatabaseMisconfigured),
        (ValueError("invalid literal for int()"), DatabaseMisconfigured),
        (RuntimeError("something unexpected"), DatabaseMisconfigured),
    ],
    ids=lambda value: value.__name__ if isinstance(value, type) else type(value).__name__,
)
def test_the_exception_class_decides_unreachable_vs_misconfigured(exc, expected):
    assert classify_database_error(exc) is expected
    assert self_check.is_unreachable_database_error(exc) is (expected is DatabaseUnreachable)


def test_an_unknown_os_error_is_a_configuration_error_not_an_outage():
    # Failing closed: a plain OSError (for example an unparseable empty DSN) must not degrade forever.
    assert classify_database_error(OSError("Multiple exceptions")) is DatabaseMisconfigured
    assert self_check.is_unreachable_database_error(None) is False


@pytest.mark.parametrize(
    "exc",
    [
        ConnectionRefusedError("[Errno 61] Connect call failed ('10.20.30.40', 5555)"),
        TimeoutError(),
        socket.gaierror(8, "nodename nor servname provided"),
        asyncpg.ConnectionFailureError("connection failed"),
        asyncpg.CannotConnectNowError("the database system is starting up"),
        asyncpg.InvalidPasswordError("password authentication failed for user postgres"),
    ],
)
def test_the_redacted_cause_keeps_the_class_without_host_port_url_or_secret(exc):
    cause = redacted_database_cause(exc)
    assert cause.startswith(type(exc).__name__ + ":")
    # The fixed phrase carries no connection detail: the host, port, URL and the secret value never reach the log.
    assert "10.20.30.40" not in cause and "5555" not in cause
    assert "postgresql://" not in cause and "postgres" not in cause.split(":", 1)[1]


def test_a_failure_check_carries_the_exception_but_never_serializes_it():
    exc = asyncpg.InvalidPasswordError("bad password")
    check = self_check.database_failure_check("postgresql://u:s3cret@h.example:5432/db", exc)
    assert check.status == self_check.FAIL and check.error is exc
    serialized = check.to_dict()
    assert set(serialized) == {"id", "label", "status", "detail", "fix"}
    assert "error" not in serialized
    # The cold-start detail keeps its masked DSN (host included, byte-identical to the old message); only the
    # password and the exception object are kept out.
    assert "s3cret" not in serialized["detail"] and "u:***@h.example:5432" in serialized["detail"]


def test_check_database_on_a_closed_port_is_a_typed_unreachable_failure():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]

    check = asyncio.run(self_check.check_database(
        f"postgresql://looper:secret@127.0.0.1:{closed_port}/loopx"))

    assert check.status == self_check.FAIL
    assert isinstance(check.error, ConnectionRefusedError)
    assert self_check.is_unreachable_database_error(check.error)
    assert "secret" not in check.detail


def test_wait_for_database_escalates_a_configuration_error_instead_of_retrying_forever(monkeypatch):
    async def run():
        monkeypatch.setattr(serve, "backoff_delay", lambda attempt: 0.01)

        async def connection_error(dsn):
            return asyncpg.InvalidCatalogNameError('database "gone" does not exist')

        monkeypatch.setattr(serve.self_check, "database_connection_error", connection_error)
        state = DatabaseDegraded(since=SINCE)

        with pytest.raises(serve.StartupCheckFailed, match="cannot connect"):
            await serve._wait_for_database("postgresql://unused", state, asyncio.Event())

        assert state.attempts == 0  # the misconfiguration ended the episode without a retry count

    asyncio.run(run())


def test_wait_for_database_keeps_retrying_only_typed_unreachable_failures(monkeypatch):
    async def run():
        monkeypatch.setattr(serve, "backoff_delay", lambda attempt: 0.01)
        answers = [ConnectionRefusedError("refused"), TimeoutError(), None]

        async def connection_error(dsn):
            return answers.pop(0)

        monkeypatch.setattr(serve.self_check, "database_connection_error", connection_error)
        state = DatabaseDegraded(since=SINCE)

        answered = await serve._wait_for_database("postgresql://unused", state, asyncio.Event())

        assert answered is True and state.attempts == 2
        assert state.last_error_class == "TimeoutError"

    asyncio.run(run())


def test_a_misconfigured_database_exits_before_the_degraded_listener_starts(monkeypatch, tmp_path, caplog):
    from looper.ops_config import KeeperMode, OpsConfig

    async def run():
        check = self_check.Check(
            "database", "PostgreSQL", self_check.FAIL, "cannot connect (InvalidPasswordError: bad)",
            error=asyncpg.InvalidPasswordError("bad"))
        monkeypatch.setattr(self_check, "check_database", AsyncMock(return_value=check))
        started = []

        async def start_listener(**kwargs):
            started.append("started")
            raise AssertionError("a configuration error must not open the degraded listener")

        monkeypatch.setattr(serve, "_start_degraded_listener", start_listener)
        ops = OpsConfig(runtime_root=tmp_path, path=tmp_path / "ops.toml", keeper_mode=KeeperMode.OFF)

        with pytest.raises(serve.StartupCheckFailed, match="InvalidPasswordError"):
            await serve._run_agent_system_owned(ops=ops, runtime_root=tmp_path, work_dir=tmp_path)

        assert started == []
        assert "degraded: database unreachable" not in caplog.text

    caplog.set_level(logging.WARNING)
    asyncio.run(run())


def test_a_fail_check_without_a_typed_exception_fails_closed_into_the_old_exit(monkeypatch, tmp_path):
    from looper.ops_config import KeeperMode, OpsConfig

    async def run():
        # A stand-in FAIL check (older test doubles, refreshed checks) carries no exception: never degrade on it.
        check = self_check.Check("database", "PostgreSQL", self_check.FAIL, "unavailable")
        monkeypatch.setattr(self_check, "check_database", AsyncMock(return_value=check))
        monkeypatch.setattr(serve, "_start_degraded_listener",
                            AsyncMock(side_effect=AssertionError("must not degrade")))
        ops = OpsConfig(runtime_root=tmp_path, path=tmp_path / "ops.toml", keeper_mode=KeeperMode.OFF)

        with pytest.raises(serve.StartupCheckFailed, match="unavailable"):
            await serve._run_agent_system_owned(ops=ops, runtime_root=tmp_path, work_dir=tmp_path)

    asyncio.run(run())


def test_begin_logs_the_redacted_original_cause_once(caplog):
    with caplog.at_level(logging.WARNING, logger="looper.agents.degraded"):
        DatabaseDegraded.begin(now=SINCE, clock=lambda: 0.0,
                               cause="ConnectionRefusedError: connection refused")
    lines = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert any(line == "degraded: first connection failure: ConnectionRefusedError: connection refused"
               for line in lines)
    assert all("postgresql://" not in line for line in lines)


def test_record_failure_logs_when_the_error_class_changes(caplog):
    state = DatabaseDegraded(since=SINCE, clock=lambda: 0.0)
    with caplog.at_level(logging.WARNING, logger="looper.agents.degraded"):
        state.record_failure("ConnectionRefusedError",
                             cause="ConnectionRefusedError: connection refused", now_monotonic=0.0)
        state.record_failure("ConnectionRefusedError",
                             cause="ConnectionRefusedError: connection refused", now_monotonic=1.0)
        state.record_failure("TimeoutError", cause="TimeoutError: connection timed out", now_monotonic=2.0)
    lines = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    # Same-class retries stay silent; the class change gets exactly one line carrying the redacted cause.
    assert lines == ["degraded: database failure changed to TimeoutError: connection timed out"]
