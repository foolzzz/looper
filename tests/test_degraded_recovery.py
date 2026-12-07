"""The degraded episode's retry loop and the transition back to the normal start-up. No database."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from looper.agents import serve
from looper.agents.degraded import DatabaseDegraded

ROOT = Path(__file__).resolve().parents[1]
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


def test_wait_for_database_returns_false_when_stopped_during_succeeding_attempt(monkeypatch):
    async def run():
        monkeypatch.setattr(serve, "backoff_delay", lambda attempt: 0.01)
        stop = asyncio.Event()

        async def connection_error(dsn):
            stop.set()
            return None

        monkeypatch.setattr(serve.self_check, "database_connection_error", connection_error)
        state = DatabaseDegraded(since=SINCE)

        answered = await serve._wait_for_database("postgresql://unused", state, stop)

        assert answered is False and state.attempts == 0

    asyncio.run(run())


def test_wait_for_database_honors_pending_signal_before_returning_true(monkeypatch):
    """A signal already delivered to the loop's wakeup pipe before reconnect returns must make
    ``_wait_for_database`` return False even though its callback has not run yet."""
    async def run():
        monkeypatch.setattr(serve, "backoff_delay", lambda attempt: 0.01)
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        previous = signal.getsignal(signal.SIGUSR1)
        loop.add_signal_handler(signal.SIGUSR1, stop.set)
        try:
            async def connection_error(dsn):
                os.kill(os.getpid(), signal.SIGUSR1)
                assert not stop.is_set()
                return None

            monkeypatch.setattr(serve.self_check, "database_connection_error", connection_error)
            state = DatabaseDegraded(since=SINCE)

            answered = await serve._wait_for_database("postgresql://unused", state, stop)

            assert answered is False and state.attempts == 0
            assert stop.is_set()
        finally:
            loop.remove_signal_handler(signal.SIGUSR1)
            signal.signal(signal.SIGUSR1, previous)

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
    """Once the retry loop connects, the same start-up check runs again while keeping the degraded listener;
    a still-failing check is the fatal pre-lease error it always was and failed-start cleanup stops the listener."""
    from looper import db
    from looper.ops_config import KeeperMode, OpsConfig

    async def run():
        fail = serve.self_check.Check(
            "database", "PostgreSQL", serve.self_check.FAIL, "unavailable", "fix",
            error=ConnectionRefusedError("synthetic outage"))
        events = []
        events_at_recheck = []
        check_calls = 0

        async def check_database(dsn):
            nonlocal check_calls
            check_calls += 1
            if check_calls == 2:
                events_at_recheck.extend(events)
            return fail

        monkeypatch.setattr(serve.self_check, "check_database", check_database)
        acquire = AsyncMock()
        monkeypatch.setattr(serve.ControlPlaneLease, "acquire", acquire)
        monkeypatch.setattr(db, "init_pool", AsyncMock())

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
        # When recovery exits on a failed re-check, the degraded handlers must be removed and restored so a
        # later signal is not swallowed by an event nobody awaits any more.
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

        assert check_calls == 2  # the initial check and the post-recovery re-check, in that order
        acquire.assert_not_awaited()  # the re-check fails before the lease, exactly like a cold failed start
        assert events_at_recheck == ["started"]  # recovery keeps the listener across the re-check
        assert events == ["started", "stopped"]  # failed-start cleanup stops it when the re-check fails
        assert added == [signal.SIGINT, signal.SIGTERM]
        assert removed == [signal.SIGINT, signal.SIGTERM]
        assert "degraded: database unreachable since" in caplog.text
        assert "recovered after" in caplog.text

    caplog.set_level("WARNING")
    asyncio.run(run())


def _probe_signal_child(probe: str, root: Path) -> int:
    import logging
    from looper.agents.log_redaction import log_to_stderr
    from looper.ops_config import KeeperMode, OpsConfig

    log_to_stderr(logging.INFO, "%(levelname)s %(name)s %(message)s")
    ready = root / "probe.ready"
    events_file = root / "listener.events"
    fail = serve.self_check.Check(
        "database", "PostgreSQL", serve.self_check.FAIL, "unavailable", "fix",
        error=ConnectionRefusedError("synthetic outage"))
    calls = 0

    async def check_database(dsn: str):
        nonlocal calls
        calls += 1
        if probe == "first" or (probe == "recovery" and calls == 2):
            ready.write_text(f"{probe}:{calls}\n", encoding="utf-8")
            await asyncio.Event().wait()
        return fail

    class FakeServer:
        listening = True

        async def stop(self) -> None:
            with events_file.open("a", encoding="utf-8") as handle:
                handle.write("stopped\n")

    async def start_listener(**kwargs):
        with events_file.open("a", encoding="utf-8") as handle:
            handle.write("started\n")
        return FakeServer()

    async def wait_for_database(dsn, state, stop_event):
        return True

    serve.self_check.check_database = check_database
    serve._start_degraded_listener = start_listener
    serve._wait_for_database = wait_for_database
    ops = OpsConfig(runtime_root=root, path=root / "ops.toml", keeper_mode=KeeperMode.OFF)
    asyncio.run(serve._run_agent_system_owned(ops=ops, runtime_root=root, work_dir=root))
    return 0


@pytest.mark.parametrize("probe", ["first", "recovery"])
def test_stop_signal_during_startup_database_probes_exits_gracefully(tmp_path: Path, probe: str) -> None:
    """A SIGTERM during either start-up database probe takes the graceful stop path instead of killing the process."""
    ready = tmp_path / "probe.ready"
    events_file = tmp_path / "listener.events"
    serve_log = tmp_path / "serve.log"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "PYTHONPATH": str(ROOT),
        "PYTHONUNBUFFERED": "1",
    }
    with serve_log.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, "-u", "-c",
             "from pathlib import Path; import sys; "
             "from tests.test_degraded_recovery import _probe_signal_child; "
             "raise SystemExit(_probe_signal_child(sys.argv[1], Path(sys.argv[2])))",
             probe, str(tmp_path)],
            cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        )
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and not ready.exists():
            assert proc.poll() is None, serve_log.read_text(encoding="utf-8")
            time.sleep(0.02)
        assert ready.exists(), serve_log.read_text(encoding="utf-8")
        proc.send_signal(signal.SIGTERM)
        code = proc.wait(timeout=10.0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
    output = serve_log.read_text(encoding="utf-8")
    assert code == 0, f"expected graceful exit 0 during {probe} probe, got {code}\n{output}"
    assert "agent system stopped" in output, output
    if probe == "recovery":
        assert events_file.read_text(encoding="utf-8").splitlines() == ["started", "stopped"]


def _handover_gap_child(sig_name: str, root: Path) -> int:
    import logging
    from looper.agents.log_redaction import log_to_stderr
    from looper.ops_config import KeeperMode, OpsConfig

    log_to_stderr(logging.INFO, "%(levelname)s %(name)s %(message)s")
    target_sig = getattr(signal, sig_name)
    events_file = root / "listener.events"
    fail = serve.self_check.Check(
        "database", "PostgreSQL", serve.self_check.FAIL, "unavailable", "fix",
        error=ConnectionRefusedError("synthetic outage"))
    calls = 0
    in_handover = False
    signalled = False

    async def run() -> None:
        nonlocal calls, in_handover, signalled
        loop = asyncio.get_running_loop()
        original_remove = loop.remove_signal_handler

        def spy_remove(sig):
            nonlocal signalled
            result = original_remove(sig)
            if in_handover and sig == target_sig and not signalled:
                signalled = True
                os.kill(os.getpid(), target_sig)
            return result

        loop.remove_signal_handler = spy_remove  # type: ignore[method-assign]

        async def check_database(dsn: str):
            nonlocal calls, in_handover, signalled
            calls += 1
            if calls == 2:
                in_handover = False
                if not signalled:
                    signalled = True
                    os.kill(os.getpid(), target_sig)
                await asyncio.Event().wait()
            return fail

        class FakeServer:
            listening = True

            async def stop(self) -> None:
                with events_file.open("a", encoding="utf-8") as handle:
                    handle.write("stopped\n")

        async def start_listener(**kwargs):
            with events_file.open("a", encoding="utf-8") as handle:
                handle.write("started\n")
            return FakeServer()

        async def wait_for_database(dsn, state, stop_event):
            nonlocal in_handover
            in_handover = True
            return True

        serve.self_check.check_database = check_database
        serve._start_degraded_listener = start_listener
        serve._wait_for_database = wait_for_database
        ops = OpsConfig(runtime_root=root, path=root / "ops.toml", keeper_mode=KeeperMode.OFF)
        await serve._run_agent_system_owned(ops=ops, runtime_root=root, work_dir=root)

    asyncio.run(run())
    return 0


@pytest.mark.parametrize("sig_name", ["SIGTERM", "SIGINT"])
def test_degraded_recovery_handover_keeps_stop_handlers_without_a_gap(tmp_path: Path, sig_name: str) -> None:
    """Leaving degraded mode must not restore default signal disposition before the post-recovery probe."""
    events_file = tmp_path / "listener.events"
    serve_log = tmp_path / "serve.log"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "PYTHONPATH": str(ROOT),
        "PYTHONUNBUFFERED": "1",
    }
    with serve_log.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, "-u", "-c",
             "from pathlib import Path; import sys; "
             "from tests.test_degraded_recovery import _handover_gap_child; "
             "raise SystemExit(_handover_gap_child(sys.argv[1], Path(sys.argv[2])))",
             sig_name, str(tmp_path)],
            cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        )
    try:
        code = proc.wait(timeout=10.0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
    output = serve_log.read_text(encoding="utf-8")
    assert code == 0, f"expected graceful exit 0 for {sig_name} during degraded handover, got {code}\n{output}"
    assert "agent system stopped" in output, output
    assert events_file.read_text(encoding="utf-8").splitlines() == ["started", "stopped"]


def _retry_stop_child(phase: str, root: Path) -> int:
    import logging
    from looper.agents.log_redaction import log_to_stderr
    from looper.ops_config import KeeperMode, OpsConfig

    log_to_stderr(logging.INFO, "%(levelname)s %(name)s %(message)s")
    ready = root / "retry.ready"
    events_file = root / "listener.events"
    probes_file = root / "probes.log"
    fail = serve.self_check.Check(
        "database", "PostgreSQL", serve.self_check.FAIL, "unavailable", "fix",
        error=ConnectionRefusedError("synthetic outage"))
    calls = 0

    async def run() -> None:
        nonlocal calls
        signal_seen = asyncio.Event()
        original_stop_handler = serve.stop_signal_handler

        def spy_stop_handler(*args, **kwargs):
            handler = original_stop_handler(*args, **kwargs)

            def wrapped() -> None:
                signal_seen.set()
                handler()

            return wrapped

        async def check_database(dsn: str):
            nonlocal calls
            calls += 1
            with probes_file.open("a", encoding="utf-8") as handle:
                handle.write(f"probe:{calls}\n")
            if calls == 2:
                raise AssertionError("second database probe started after SIGTERM")
            return fail

        class FakeServer:
            listening = True

            async def stop(self) -> None:
                with events_file.open("a", encoding="utf-8") as handle:
                    handle.write("stopped\n")

        async def start_listener(**kwargs):
            with events_file.open("a", encoding="utf-8") as handle:
                handle.write("started\n")
            return FakeServer()

        async def connection_error(dsn: str):
            ready.write_text("connecting\n", encoding="utf-8")
            try:
                await signal_seen.wait()
            except asyncio.CancelledError:
                pass
            return None

        async def wait_for_database_at_handover(dsn, state, stop_event):
            ready.write_text("handover\n", encoding="utf-8")
            try:
                await signal_seen.wait()
            except asyncio.CancelledError:
                pass
            return True

        serve.stop_signal_handler = spy_stop_handler
        serve.self_check.check_database = check_database
        serve._start_degraded_listener = start_listener
        if phase == "during_connect":
            serve.backoff_delay = lambda _attempt: 0.01
            serve.self_check.database_connection_error = connection_error
        else:
            serve._wait_for_database = wait_for_database_at_handover
        ops = OpsConfig(runtime_root=root, path=root / "ops.toml", keeper_mode=KeeperMode.OFF)
        await serve._run_agent_system_owned(ops=ops, runtime_root=root, work_dir=root)

    asyncio.run(run())
    return 0


@pytest.mark.parametrize("phase", ["during_connect", "at_handover"])
def test_stop_signal_during_succeeding_degraded_retry_does_not_start_second_probe(tmp_path: Path, phase: str) -> None:
    """A SIGTERM recorded while a degraded retry connection succeeds must win instead of entering a second probe."""
    ready = tmp_path / "retry.ready"
    events_file = tmp_path / "listener.events"
    probes_file = tmp_path / "probes.log"
    serve_log = tmp_path / "serve.log"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "PYTHONPATH": str(ROOT),
        "PYTHONUNBUFFERED": "1",
    }
    with serve_log.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, "-u", "-c",
             "from pathlib import Path; import sys; "
             "from tests.test_degraded_recovery import _retry_stop_child; "
             "raise SystemExit(_retry_stop_child(sys.argv[1], Path(sys.argv[2])))",
             phase, str(tmp_path)],
            cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        )
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and not ready.exists():
            assert proc.poll() is None, serve_log.read_text(encoding="utf-8")
            time.sleep(0.02)
        assert ready.exists(), serve_log.read_text(encoding="utf-8")
        proc.send_signal(signal.SIGTERM)
        code = proc.wait(timeout=10.0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
    output = serve_log.read_text(encoding="utf-8")
    assert code == 0, f"expected graceful exit 0 for {phase}, got {code}\n{output}"
    assert "agent system stopped" in output, output
    assert "recovered after" not in output, output
    assert probes_file.read_text(encoding="utf-8").splitlines() == ["probe:1"]
    assert events_file.read_text(encoding="utf-8").splitlines() == ["started", "stopped"]


def _pending_retry_stop_child(phase: str, sig_name: str, root: Path) -> int:
    import logging
    from looper.agents.log_redaction import log_to_stderr
    from looper.ops_config import KeeperMode, OpsConfig

    log_to_stderr(logging.INFO, "%(levelname)s %(name)s %(message)s")
    target_sig = getattr(signal, sig_name)
    events_file = root / "listener.events"
    probes_file = root / "probes.log"
    fail = serve.self_check.Check(
        "database", "PostgreSQL", serve.self_check.FAIL, "unavailable", "fix",
        error=ConnectionRefusedError("synthetic outage"))
    calls = 0

    def previous_handler(_signum: int, _frame: object) -> None:
        pass

    signal.signal(target_sig, previous_handler)

    async def run() -> None:
        nonlocal calls
        callback_ran = False
        original_stop_handler = serve.stop_signal_handler

        def spy_stop_handler(*args, **kwargs):
            handler = original_stop_handler(*args, **kwargs)

            def wrapped() -> None:
                nonlocal callback_ran
                callback_ran = True
                handler()

            return wrapped

        async def check_database(dsn: str):
            nonlocal calls
            calls += 1
            with probes_file.open("a", encoding="utf-8") as handle:
                handle.write(f"probe:{calls}\n")
            if calls == 2:
                await asyncio.Event().wait()
            return fail

        class FakeServer:
            listening = True

            async def stop(self) -> None:
                with events_file.open("a", encoding="utf-8") as handle:
                    handle.write("stopped\n")

        async def start_listener(**kwargs):
            with events_file.open("a", encoding="utf-8") as handle:
                handle.write("started\n")
            return FakeServer()

        async def connection_error(dsn: str):
            os.kill(os.getpid(), target_sig)
            assert not callback_ran, "expected the signal callback to still be pending"
            return None

        async def wait_for_database_at_handover(dsn, state, stop_event):
            os.kill(os.getpid(), target_sig)
            assert not callback_ran, "expected the signal callback to still be pending"
            assert not stop_event.is_set()
            return True

        serve.stop_signal_handler = spy_stop_handler
        serve.self_check.check_database = check_database
        serve._start_degraded_listener = start_listener
        if phase == "during_connect":
            serve.backoff_delay = lambda _attempt: 0.01
            serve.self_check.database_connection_error = connection_error
        else:
            serve._wait_for_database = wait_for_database_at_handover
        ops = OpsConfig(runtime_root=root, path=root / "ops.toml", keeper_mode=KeeperMode.OFF)
        await serve._run_agent_system_owned(ops=ops, runtime_root=root, work_dir=root)

    asyncio.run(run())
    assert signal.getsignal(target_sig) is previous_handler
    return 0


@pytest.mark.parametrize("phase", ["during_connect", "at_handover"])
@pytest.mark.parametrize("sig_name", ["SIGTERM", "SIGINT"])
def test_pending_stop_signal_before_degraded_reconnect_returns_wins(
    tmp_path: Path, phase: str, sig_name: str,
) -> None:
    """A stop signal that arrived before degraded reconnect commits must win even when its event-loop
    callback has not run yet: no recovery log, no second probe, graceful stop, handlers restored."""
    events_file = tmp_path / "listener.events"
    probes_file = tmp_path / "probes.log"
    serve_log = tmp_path / "serve.log"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "PYTHONPATH": str(ROOT),
        "PYTHONUNBUFFERED": "1",
    }
    with serve_log.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, "-u", "-c",
             "from pathlib import Path; import sys; "
             "from tests.test_degraded_recovery import _pending_retry_stop_child; "
             "raise SystemExit(_pending_retry_stop_child(sys.argv[1], sys.argv[2], Path(sys.argv[3])))",
             phase, sig_name, str(tmp_path)],
            cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        )
    try:
        code = proc.wait(timeout=10.0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
    output = serve_log.read_text(encoding="utf-8")
    assert code == 0, f"expected graceful exit 0 for {phase}/{sig_name}, got {code}\n{output}"
    assert "agent system stopped" in output, output
    assert "recovered after" not in output, output
    assert probes_file.read_text(encoding="utf-8").splitlines() == ["probe:1"]
    assert events_file.read_text(encoding="utf-8").splitlines() == ["started", "stopped"]
