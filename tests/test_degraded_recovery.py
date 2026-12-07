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
        previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
        at_listener_start: list[dict[signal.Signals, object]] = []

        class FakeServer:
            listening = True

            async def stop(self) -> None:
                pass

        async def start_listener(**kwargs):
            at_listener_start.append({sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)})
            return FakeServer()

        async def wait_for_database(dsn, state, stop_event):
            return False  # a shutdown during the outage ends the episode

        monkeypatch.setattr(serve, "_start_degraded_listener", start_listener)
        monkeypatch.setattr(serve, "_wait_for_database", wait_for_database)
        ops = OpsConfig(runtime_root=tmp_path, path=tmp_path / "ops.toml", keeper_mode=KeeperMode.OFF)

        await serve._run_agent_system_owned(ops=ops, runtime_root=tmp_path, work_dir=tmp_path)

        assert len(at_listener_start) == 1
        for sig in (signal.SIGINT, signal.SIGTERM):
            installed = at_listener_start[0][sig]
            assert installed not in (previous[sig], signal.SIG_DFL, signal.SIG_IGN, None)
            assert signal.getsignal(sig) is previous[sig]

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
        previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
        events = []
        events_at_recheck = []
        handlers_at_recheck: dict[signal.Signals, object] = {}
        check_calls = 0

        async def check_database(dsn):
            nonlocal check_calls
            check_calls += 1
            if check_calls == 2:
                events_at_recheck.extend(events)
                for sig in (signal.SIGINT, signal.SIGTERM):
                    handlers_at_recheck[sig] = signal.getsignal(sig)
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
        ops = OpsConfig(runtime_root=tmp_path, path=tmp_path / "ops.toml", keeper_mode=KeeperMode.ON)

        with pytest.raises(serve.StartupCheckFailed, match="unavailable"):
            await serve._run_agent_system_owned(ops=ops, runtime_root=tmp_path, work_dir=tmp_path)

        assert check_calls == 2  # the initial check and the post-recovery re-check, in that order
        acquire.assert_not_awaited()  # the re-check fails before the lease, exactly like a cold failed start
        assert events_at_recheck == ["started"]  # recovery keeps the listener across the re-check
        assert events == ["started", "stopped"]  # failed-start cleanup stops it when the re-check fails
        for sig in (signal.SIGINT, signal.SIGTERM):
            assert handlers_at_recheck[sig] not in (previous[sig], signal.SIG_DFL, signal.SIG_IGN, None)
            assert signal.getsignal(sig) is previous[sig]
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


def _handover_race_child(mode: str, sig_name: str, root: Path) -> int:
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
        signal_sent = False
        original_stop_handler = serve.stop_signal_handler
        original_signal = signal.signal

        def spy_stop_handler(*args, **kwargs):
            handler = original_stop_handler(*args, **kwargs)

            def wrapped() -> None:
                nonlocal callback_ran
                callback_ran = True
                handler()

            return wrapped

        def signal_at_switch(signum: int, handler: object):
            nonlocal signal_sent
            if (mode == "handler_switch" and not signal_sent
                    and signum == target_sig and getattr(handler, "__name__", "") == "_sighandler_noop"):
                signal_sent = True
                print("one signal sent at handler switch", flush=True)
                os.kill(os.getpid(), target_sig)
            return original_signal(signum, handler)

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

        async def wait_for_database_at_handover(dsn, state, stop_event):
            nonlocal signal_sent
            if mode == "first_handover_turn":
                def send_signal() -> None:
                    nonlocal signal_sent
                    signal_sent = True
                    os.kill(os.getpid(), target_sig)
                    print(f"handover signal sent; callback_ran={callback_ran}", flush=True)

                asyncio.get_running_loop().call_soon(send_signal)
                assert not stop_event.is_set()
                return True
            if mode == "reconnect_turn":
                loop = asyncio.get_running_loop()
                reconnect_done: asyncio.Future[bool] = loop.create_future()

                def finish_reconnect() -> None:
                    nonlocal signal_sent
                    reconnect_done.set_result(True)
                    signal_sent = True
                    os.kill(os.getpid(), target_sig)

                loop.call_soon(finish_reconnect)
                result = await reconnect_done
                assert not callback_ran, "expected the signal callback to still be pending"
                assert not stop_event.is_set()
                return result
            if mode == "handler_switch":
                if not signal_sent:
                    signal_sent = True
                    print("one signal sent during degraded wait", flush=True)
                    os.kill(os.getpid(), target_sig)
                await stop_event.wait()
                return False
            raise AssertionError(f"unknown mode: {mode}")

        serve.stop_signal_handler = spy_stop_handler
        serve.self_check.check_database = check_database
        serve._start_degraded_listener = start_listener
        serve._wait_for_database = wait_for_database_at_handover
        if mode == "handler_switch":
            signal.signal = signal_at_switch
        try:
            ops = OpsConfig(runtime_root=root, path=root / "ops.toml", keeper_mode=KeeperMode.OFF)
            await serve._run_agent_system_owned(ops=ops, runtime_root=root, work_dir=root)
        finally:
            signal.signal = original_signal

    asyncio.run(run())
    assert signal.getsignal(target_sig) is previous_handler
    return 0


@pytest.mark.parametrize("sig_name", ["SIGTERM", "SIGINT"])
def test_handover_yield_does_not_lose_stop_signal_to_recovery(tmp_path: Path, sig_name: str) -> None:
    """A signal sent during the first event-loop turn of the handover must never lose to recovery."""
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
             "from tests.test_degraded_recovery import _handover_race_child; "
             "raise SystemExit(_handover_race_child(sys.argv[1], sys.argv[2], Path(sys.argv[3])))",
             "first_handover_turn", sig_name, str(tmp_path)],
            cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        )
    try:
        code = proc.wait(timeout=10.0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
    output = serve_log.read_text(encoding="utf-8")
    assert code == 0, f"expected graceful exit 0 for {sig_name}, got {code}\n{output}"
    assert "agent system stopped" in output, output
    assert output.count("shutdown signal received") == 1, output
    assert "another shutdown signal" not in output, output
    sent_at = output.find("handover signal sent")
    recovered_at = output.find("recovered after")
    assert sent_at != -1, output
    assert not (recovered_at != -1 and sent_at < recovered_at), output
    if recovered_at == -1:
        assert probes_file.read_text(encoding="utf-8").splitlines() == ["probe:1"]
    assert events_file.read_text(encoding="utf-8").splitlines() == ["started", "stopped"]


@pytest.mark.parametrize("sig_name", ["SIGTERM", "SIGINT"])
def test_stop_signal_in_reconnect_completion_turn_wins(tmp_path: Path, sig_name: str) -> None:
    """A signal delivered in the event-loop turn where reconnect completes must win before recovery commits."""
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
             "from tests.test_degraded_recovery import _handover_race_child; "
             "raise SystemExit(_handover_race_child(sys.argv[1], sys.argv[2], Path(sys.argv[3])))",
             "reconnect_turn", sig_name, str(tmp_path)],
            cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        )
    try:
        code = proc.wait(timeout=10.0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
    output = serve_log.read_text(encoding="utf-8")
    assert code == 0, f"expected graceful exit 0 for {sig_name}, got {code}\n{output}"
    assert "agent system stopped" in output, output
    assert "recovered after" not in output, output
    assert output.count("shutdown signal received") == 1, output
    assert "another shutdown signal" not in output, output
    assert probes_file.read_text(encoding="utf-8").splitlines() == ["probe:1"]
    assert events_file.read_text(encoding="utf-8").splitlines() == ["started", "stopped"]


@pytest.mark.parametrize("sig_name", ["SIGTERM", "SIGINT"])
def test_single_stop_signal_at_handler_switch_stops_once(tmp_path: Path, sig_name: str) -> None:
    """One signal sent at a handler switch must be handled once, exit 0, and restore original handlers."""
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
             "from tests.test_degraded_recovery import _handover_race_child; "
             "raise SystemExit(_handover_race_child(sys.argv[1], sys.argv[2], Path(sys.argv[3])))",
             "handler_switch", sig_name, str(tmp_path)],
            cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        )
    try:
        code = proc.wait(timeout=10.0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
    output = serve_log.read_text(encoding="utf-8")
    assert code == 0, f"expected graceful exit 0 for {sig_name}, got {code}\n{output}"
    assert output.count("shutdown signal received") == 1, output
    assert "another shutdown signal" not in output, output
    assert "agent system stopped" in output, output
    assert events_file.read_text(encoding="utf-8").splitlines() == ["started", "stopped"]


def _steady_handover_switch_child(mode: str, sig_name: str) -> int:
    import logging
    from looper.agents.log_redaction import log_to_stderr

    log_to_stderr(logging.INFO, "%(levelname)s %(name)s %(message)s")
    target_sig = getattr(signal, sig_name)

    def previous_handler(_signum: int, _frame: object) -> None:
        pass

    signal.signal(target_sig, previous_handler)

    async def run() -> None:
        loop = asyncio.get_running_loop()
        stop_event = asyncio.Event()
        original_signal = signal.signal
        sent_at_switch = False

        def stop_cb(_sig: int):
            return serve.stop_signal_handler(stop_event, exit_now=os._exit)

        stop_signals = serve._StopSignals(loop, stop_cb)
        stop_signals.install_startup()
        try:
            if mode == "switch_once":
                def signal_between_destinations(signum: int, handler: object):
                    nonlocal sent_at_switch
                    if (not sent_at_switch and signum == target_sig
                            and getattr(handler, "__name__", "") == "_sighandler_noop"):
                        sent_at_switch = True
                        print("one signal sent at steady-state handover", flush=True)
                        os.kill(os.getpid(), target_sig)
                    return original_signal(signum, handler)

                signal.signal = signal_between_destinations
                try:
                    stop_signals.hand_over_to_loop(stop_cb)
                finally:
                    signal.signal = original_signal
                assert sent_at_switch, "expected signal.signal(_sighandler_noop) to be intercepted"
                async with asyncio.timeout(5.0):
                    await stop_event.wait()
                # Let any spurious duplicate wakeup-fd callback run before exiting.
                for _ in range(5):
                    await asyncio.sleep(0)
            elif mode == "second_startup":
                os.kill(os.getpid(), target_sig)
                async with asyncio.timeout(5.0):
                    await stop_event.wait()
                os.kill(os.getpid(), target_sig)
                await asyncio.sleep(1.0)
            elif mode == "second_after_handover":
                stop_signals.hand_over_to_loop(stop_cb)
                os.kill(os.getpid(), target_sig)
                async with asyncio.timeout(5.0):
                    await stop_event.wait()
                os.kill(os.getpid(), target_sig)
                await asyncio.sleep(1.0)
            else:
                raise AssertionError(f"unknown mode: {mode}")
        finally:
            stop_signals.restore()

    asyncio.run(run())
    assert signal.getsignal(target_sig) is previous_handler
    return 0


@pytest.mark.parametrize("sig_name", ["SIGTERM", "SIGINT"])
def test_single_stop_signal_at_steady_state_handover_stops_once(tmp_path: Path, sig_name: str) -> None:
    """One signal sent across the Python-to-loop steady-state handover triggers one stop and restores handlers."""
    serve_log = tmp_path / "handover.log"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "PYTHONPATH": str(ROOT),
        "PYTHONUNBUFFERED": "1",
    }
    with serve_log.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, "-u", "-c",
             "import sys; "
             "from tests.test_degraded_recovery import _steady_handover_switch_child; "
             "raise SystemExit(_steady_handover_switch_child(sys.argv[1], sys.argv[2]))",
             "switch_once", sig_name],
            cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        )
    try:
        code = proc.wait(timeout=10.0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
    output = serve_log.read_text(encoding="utf-8")
    assert code == 0, f"expected graceful exit 0 for {sig_name}, got {code}\n{output}"
    assert "one signal sent at steady-state handover" in output, output
    assert output.count("shutdown signal received") == 1, output
    assert "another shutdown signal" not in output, output


@pytest.mark.parametrize("mode", ["second_startup", "second_after_handover"])
@pytest.mark.parametrize("sig_name", ["SIGTERM", "SIGINT"])
def test_genuine_second_stop_signal_still_forces_exit(tmp_path: Path, mode: str, sig_name: str) -> None:
    """A genuinely second stop signal keeps forced-exit behaviour during startup and after steady-state handover."""
    serve_log = tmp_path / "second.log"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "PYTHONPATH": str(ROOT),
        "PYTHONUNBUFFERED": "1",
    }
    with serve_log.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, "-u", "-c",
             "import sys; "
             "from tests.test_degraded_recovery import _steady_handover_switch_child; "
             "raise SystemExit(_steady_handover_switch_child(sys.argv[1], sys.argv[2]))",
             mode, sig_name],
            cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        )
    try:
        code = proc.wait(timeout=10.0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
    output = serve_log.read_text(encoding="utf-8")
    assert code == 1, f"expected forced exit 1 for {mode}/{sig_name}, got {code}\n{output}"
    assert output.count("shutdown signal received") == 1, output
    assert "another shutdown signal: exiting now" in output, output
