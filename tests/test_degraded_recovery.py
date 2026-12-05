"""The degraded episode's retry loop and the transition back to the normal start-up. No database."""

from __future__ import annotations

import asyncio
import signal
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from looper.agents import serve
from looper.agents.degraded import DatabaseDegraded

SINCE = datetime(2030, 1, 1, tzinfo=timezone.utc)


def test_wait_for_database_retries_with_backoff_until_it_answers(monkeypatch):
    async def run():
        scheduled = []
        monkeypatch.setattr(serve, "backoff_delay", lambda attempt: scheduled.append(attempt) or 0.01)
        attempts = {"n": 0}

        async def connection_error(dsn):
            attempts["n"] += 1
            return ConnectionRefusedError("synthetic outage") if attempts["n"] < 3 else None

        monkeypatch.setattr(serve.self_check, "database_connection_error", connection_error)
        state = DatabaseDegraded(since=SINCE)

        answered = await serve._wait_for_database("postgresql://unused", state, asyncio.Event())

        assert answered is True
        assert scheduled == [1, 2, 3]  # one backoff wait before every connection attempt
        assert state.attempts == 2 and state.last_error_class == "ConnectionRefusedError"

    asyncio.run(run())


def test_wait_for_database_returns_false_without_connecting_when_stopped(monkeypatch):
    async def run():
        monkeypatch.setattr(serve, "backoff_delay", lambda attempt: 30.0)

        async def must_not_connect(dsn):
            raise AssertionError("a shutdown during the outage must not open another connection")

        monkeypatch.setattr(serve.self_check, "database_connection_error", must_not_connect)
        stop = asyncio.Event()
        stop.set()
        state = DatabaseDegraded(since=SINCE)

        answered = await serve._wait_for_database("postgresql://unused", state, stop)

        assert answered is False and state.attempts == 0

    asyncio.run(run())


def test_shutdown_handlers_are_installed_before_the_degraded_listener_accepts(monkeypatch, tmp_path):
    """A signal that lands the moment the degraded port accepts must start a graceful shutdown. The handlers
    therefore register before the listener starts; otherwise the signal keeps its default disposition and
    kills the process (observed as a SIGTERM death instead of a clean exit on a loaded runner)."""
    from looper.ops_config import KeeperMode, OpsConfig

    async def run():
        fail = serve.self_check.Check(
            "database", "PostgreSQL", serve.self_check.FAIL, "unavailable", "fix",
            error=ConnectionRefusedError("synthetic outage"))
        monkeypatch.setattr(serve.self_check, "check_database", AsyncMock(return_value=fail))
        loop = asyncio.get_running_loop()
        registered: set[signal.Signals] = set()
        add_handler, remove_handler = loop.add_signal_handler, loop.remove_signal_handler

        def spy_add(sig, callback):
            registered.add(sig)
            return add_handler(sig, callback)

        def spy_remove(sig):
            registered.discard(sig)
            return remove_handler(sig)

        monkeypatch.setattr(loop, "add_signal_handler", spy_add)
        monkeypatch.setattr(loop, "remove_signal_handler", spy_remove)
        at_listener_start: list[set[signal.Signals]] = []

        class FakeServer:
            listening = True

            async def stop(self) -> None:
                pass

        async def start_listener(**kwargs):
            at_listener_start.append(set(registered))
            return FakeServer()

        async def wait_for_database(dsn, state, stop_event):
            return False  # a shutdown during the outage ends the episode

        monkeypatch.setattr(serve, "_start_degraded_listener", start_listener)
        monkeypatch.setattr(serve, "_wait_for_database", wait_for_database)
        ops = OpsConfig(runtime_root=tmp_path, path=tmp_path / "ops.toml", keeper_mode=KeeperMode.OFF)

        await serve._run_agent_system_owned(ops=ops, runtime_root=tmp_path, work_dir=tmp_path)

        assert at_listener_start == [{signal.SIGINT, signal.SIGTERM}]
        assert registered == set()  # the episode removes its handlers again on the way out

    asyncio.run(run())


def test_recovery_reruns_the_database_check_and_then_keeps_the_normal_startup_order(monkeypatch, tmp_path, caplog):
    """Once the retry loop connects, the same start-up check runs again; a still-failing check is the fatal
    pre-lease error it always was, and the degraded listener is left for the process-exit cleanup."""
    from looper import db
    from looper.ops_config import KeeperMode, OpsConfig

    async def run():
        fail = serve.self_check.Check(
            "database", "PostgreSQL", serve.self_check.FAIL, "unavailable", "fix",
            error=ConnectionRefusedError("synthetic outage"))
        checks = AsyncMock(side_effect=[fail, fail])  # the initial check fails, and so does the recovery re-check
        monkeypatch.setattr(serve.self_check, "check_database", checks)
        acquire = AsyncMock()
        monkeypatch.setattr(serve.ControlPlaneLease, "acquire", acquire)
        monkeypatch.setattr(db, "init_pool", AsyncMock())
        events = []

        class FakeServer:
            listening = True

            async def start(self):
                events.append("started")

            async def stop(self):
                events.append("stopped")

        async def start_listener(**kwargs):
            server = FakeServer()
            await server.start()
            return server

        async def wait_for_database(dsn, state, stop_event):
            return True  # the database answers again

        monkeypatch.setattr(serve, "_start_degraded_listener", start_listener)
        monkeypatch.setattr(serve, "_wait_for_database", wait_for_database)
        # The degraded handlers must be removed when the episode ends, or a later signal is swallowed by an
        # event nobody awaits any more (the normal shutdown handlers only install once the agents have started).
        loop = asyncio.get_running_loop()
        added, removed = [], []
        add_handler, remove_handler = loop.add_signal_handler, loop.remove_signal_handler
        monkeypatch.setattr(loop, "add_signal_handler",
                            lambda sig, callback: (added.append(sig), add_handler(sig, callback)))
        monkeypatch.setattr(loop, "remove_signal_handler",
                            lambda sig: (removed.append(sig), remove_handler(sig)))
        ops = OpsConfig(runtime_root=tmp_path, path=tmp_path / "ops.toml", keeper_mode=KeeperMode.ON)

        with pytest.raises(serve.StartupCheckFailed, match="unavailable"):
            await serve._run_agent_system_owned(ops=ops, runtime_root=tmp_path, work_dir=tmp_path)

        assert checks.await_count == 2  # the initial check and the post-recovery re-check, in that order
        acquire.assert_not_awaited()  # the re-check fails before the lease, exactly like a cold failed start
        assert events == ["started"]  # recovery keeps the listener; only process exit reclaims it
        assert added == [signal.SIGINT, signal.SIGTERM]
        assert removed == [signal.SIGINT, signal.SIGTERM]
        assert "degraded: database unreachable since" in caplog.text
        assert "recovered after" in caplog.text

    caplog.set_level("WARNING")
    asyncio.run(run())
