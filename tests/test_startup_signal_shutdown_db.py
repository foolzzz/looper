"""A SIGTERM during start-up replay shuts down the same way as one after the service is running.

The real serve path replays a journal of undelivered web replies. The first outbound send notes the id, then
the process is signalled, before that send is settled. After a restart every reply was sent once and the
journal has nothing left to deliver. A signal before the bus exists still ends the process.
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

import pytest

from looper import ops_config
from looper.agents.bus import MessageJournal
from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType, channel_address
from tests.db_support import DSN, fresh_database_without_recording

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable PostgreSQL")
ROOT = Path(__file__).resolve().parents[1]
_REPLAY_TIMEOUT = 150.0
_RUNNING_TIMEOUT = 180.0


def _free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    assert port != 8767
    return port


def _tail(path: Path, limit: int = 80) -> str:
    if not path.exists():
        return ""
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(lines[-limit:])


def _launch(mode: str, runtime: Path, ops_path: Path, work: Path, send_log: Path,
           serve_log: Path) -> subprocess.Popen:
    guard = ROOT / "tests" / "runtime_root_guard"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(work / "home"),
        "PYTHONPATH": os.pathsep.join((str(guard), str(ROOT))),
        "PYTHONUNBUFFERED": "1",
        "LOOPER_START_SIGNAL_MODE": mode,
        "LOOPER_START_SIGNAL_RUNTIME": str(runtime),
        "LOOPER_START_SIGNAL_OPS": str(ops_path),
        "LOOPER_START_SIGNAL_SEND_LOG": str(send_log),
        "LOOPER_START_SIGNAL_WORK": str(work),
        "LOOPER_START_SIGNAL_IDS": str(runtime / "seed-ids.txt"),
    }
    env.update({key: value for key, value in os.environ.items() if key.startswith("PYTEST_LOOPER_")})
    log = serve_log.open("w", encoding="utf-8")
    return subprocess.Popen(
        [sys.executable, "-u", "-c",
         "from tests.test_startup_signal_shutdown_db import child_main; raise SystemExit(child_main())"],
        cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)


def _finish(proc: subprocess.Popen, timeout: float) -> int:
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise AssertionError("serve did not exit within its deadline") from exc


def _wait_until_ready(proc: subprocess.Popen, ready: Path, serve_log: Path, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if ready.exists():
            return
        if proc.poll() is not None:
            raise AssertionError(f"serve exited {proc.returncode} before readiness:\n{_tail(serve_log)}")
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for readiness:\n{_tail(serve_log)}")


def _seed_journal(runtime: Path) -> list[str]:
    journal = MessageJournal(runtime / ".local" / "agent-bus")
    ids: list[str] = []
    for number in range(3):
        envelope = MessageEnvelope.create(
            source=MANAGER_ADDRESS,
            target=channel_address("web"),
            message_type=MessageType.AGENT_REPLY,
            payload={"text": f"reply {number}"},
        )
        journal.append(envelope)
        ids.append(envelope.message_id)
    (runtime / "seed-ids.txt").write_text("\n".join(ids) + "\n", encoding="utf-8")
    return ids


@pytest.mark.parametrize("boundary", [
    "before-bus", "before-adapters", "cost-notices", "replay", "replay-int", "after-replay", "service-start",
    "keeper-service-start",
])
def test_signal_during_startup_replay_sends_each_message_once(tmp_path: Path, boundary: str) -> None:
    """Every reply reaches the transport exactly once across a graceful stop and restart."""
    runtime, work = tmp_path / "runtime", tmp_path / "work"
    for directory in (runtime, work, work / "home", runtime / "notes"):
        directory.mkdir(parents=True)
    os.chmod(runtime, 0o700)
    send_log = tmp_path / "sends.log"
    replay_log, running_log = tmp_path / "replay.log", tmp_path / "running.log"
    ids = _seed_journal(runtime)
    procs: list[subprocess.Popen] = []
    with fresh_database_without_recording(DSN) as (database_url, _offset):
        port = _free_port()
        ops = ops_config.OpsConfig(
            runtime_root=runtime, path=runtime / "ops.toml", database_url=database_url,
            host="127.0.0.1", port=port, operator_notes_root=str(runtime / "notes"),
            keeper_mode=(ops_config.KeeperMode.ON if boundary == "keeper-service-start" else ops_config.KeeperMode.OFF),
            pi_runtime="cli", dsh_runtime="cli")
        ops_config.write_private(ops.path, ops_config.render(ops))
        try:
            replay = _launch(boundary, runtime, ops.path, work, send_log, replay_log)
            procs.append(replay)
            replay_code = _finish(replay, _REPLAY_TIMEOUT)
            assert replay_code == 0, (
                f"a SIGTERM during start-up replay must shut down gracefully, got {replay_code}\n"
                f"{_tail(replay_log)}")
            if boundary == "keeper-service-start":
                actions = (work / "stops").read_text(encoding="utf-8").splitlines()
                assert len(actions) == len(set(actions))
                assert {"task managers", "fleet", "agent supervisor", "runner supervisor", "admission",
                        "failure service", "http", "bus", "lease"} <= set(actions)
                assert actions.index("http") < actions.index("bus") < actions.index("lease")
                epoch = next(action.removeprefix("epoch ") for action in actions if action.startswith("epoch "))
                assert f"detach workers {epoch}" in actions
                assert f"detach explorers {epoch}" in actions
            first_sends = send_log.read_text(encoding="utf-8").splitlines() if send_log.exists() else []
            if boundary in {"replay", "replay-int"}:
                assert first_sends == [ids[0]], first_sends
            if boundary in {"before-bus", "before-adapters"}:
                assert first_sends == []
            if boundary == "cost-notices":
                # Recovery runs after replay and the listener. Sends already in flight may finish; none repeat.
                assert len(first_sends) == len(set(first_sends))
                assert set(first_sends) <= set(ids)

            running = _launch("running", runtime, ops.path, work, send_log, running_log)
            procs.append(running)
            _wait_until_ready(running, work / "ready", running_log, _RUNNING_TIMEOUT)
            os.kill(running.pid, signal.SIGTERM)
            running_code = _finish(running, 45)
            assert running_code == 0, (
                f"a SIGTERM after the service is running must shut down gracefully, got {running_code}\n"
                f"{_tail(running_log)}")
            sent = Counter(line for line in send_log.read_text(encoding="utf-8").splitlines() if line)
            assert sent == Counter(ids), sent
            left = [envelope.message_id for envelope in MessageJournal(runtime / ".local" / "agent-bus").undelivered()]
            assert left == []
        finally:
            for proc in procs:
                if proc.poll() is None:
                    os.kill(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=10)


def test_startup_signal_deadline_includes_cancellation_of_the_starting_stage(tmp_path: Path) -> None:
    """A stage that still waits after cancellation consumes the same shutdown budget."""
    runtime, work = tmp_path / "runtime", tmp_path / "work"
    for directory in (runtime, work, work / "home", runtime / "notes"):
        directory.mkdir(parents=True)
    os.chmod(runtime, 0o700)
    _seed_journal(runtime)
    serve_log = tmp_path / "serve.log"
    proc: subprocess.Popen | None = None
    with fresh_database_without_recording(DSN) as (database_url, _offset):
        port = _free_port()
        ops = ops_config.OpsConfig(
            runtime_root=runtime, path=runtime / "ops.toml", database_url=database_url,
            host="127.0.0.1", port=port, operator_notes_root=str(runtime / "notes"),
            pi_runtime="cli", dsh_runtime="cli")
        ops_config.write_private(ops.path, ops_config.render(ops))
        try:
            proc = _launch("stalled-stage", runtime, ops.path, work, tmp_path / "sends.log", serve_log)
            _wait_until_ready(proc, work / "stalled", serve_log, _REPLAY_TIMEOUT)
            code = _finish(proc, 8)
            assert code == 1, f"expected the shutdown deadline to exit with 1, got {code}\n{_tail(serve_log)}"
        finally:
            if proc is not None and proc.poll() is None:
                os.kill(proc.pid, signal.SIGKILL)
                proc.wait(timeout=10)


def child_main() -> int:
    """Process entry for one serve. The mode selects where SIGTERM is delivered."""
    import logging

    from looper.agents import keeper
    from looper.agents.log_redaction import log_to_stderr
    from looper.agents.serve import _run_agent_system

    log_to_stderr(logging.INFO, "%(levelname)s %(name)s %(message)s")
    mode = os.environ["LOOPER_START_SIGNAL_MODE"]
    runtime = Path(os.environ["LOOPER_START_SIGNAL_RUNTIME"])
    work = Path(os.environ["LOOPER_START_SIGNAL_WORK"])
    # These fixtures leave no retained children, so the keeper never binds a run socket here.
    keeper.SOCKET_PATH_MAX = 4096
    if mode == "before-bus":
        _kill_when_the_bus_is_constructed()
    if mode != "before-bus" or (runtime / "seed-ids.txt").exists():
        _record_web_sends(mode)
    runner = _instrument_startup(mode, work)
    if mode == "running":
        from looper.agents.channels.down_alerts import Monitor

        run = Monitor.run

        async def record_ready(self: Monitor) -> None:
            (work / "ready").touch()
            await run(self)

        Monitor.run = record_ready
    ops = ops_config.load(
        ops_config.Flags(runtime_root=runtime, config=os.environ["LOOPER_START_SIGNAL_OPS"]),
        environ={}, dotenv=runtime / "absent.env")
    try:
        asyncio.run(_run_agent_system(ops=ops, runtime_root=runtime, work_dir=work, skip_backup=True,
                                      runner_supervisor=runner))
    except Exception:
        logging.exception("serve failed")
        return 1
    return 0


def _instrument_startup(mode: str, work: Path) -> object | None:
    from looper.agents import serve
    from looper.agents.bus import MessageBus

    if mode in {"before-bus", "before-adapters", "replay", "replay-int", "after-replay"}:
        async def unexpected_agent_start(self: object, agent_id: str) -> bool:
            raise AssertionError(f"{agent_id} started after the stop request")

        serve.AgentSupervisor._start_agent = unexpected_agent_start
    if mode in {"before-adapters", "cost-notices"}:
        from looper.agents import cost_holds

        async def signal_at_boundary(*args, **kwargs) -> None:
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.Event().wait()

        if mode == "before-adapters":
            async def unexpected_http_start(self: object) -> None:
                raise AssertionError("HTTP started after the stop request")

            serve.AgentHTTPServer.start = unexpected_http_start
            serve.WebChannelAdapter.start = signal_at_boundary
        else:
            # Recovery runs in the scheduler's background round, after agents and HTTP have started.
            cost_holds.resume_unanswered_questions = signal_at_boundary
    if mode == "after-replay":
        start = MessageBus.start

        async def signal_after_replay(self: MessageBus) -> None:
            await start(self)
            os.kill(os.getpid(), signal.SIGTERM)
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # A canceled stage can return normally. The next stage must still observe the stop.
                pass

        MessageBus.start = signal_after_replay
    if mode in {"service-start", "keeper-service-start"}:
        from looper.agents.drain import DrainScope

        async def signal_during_start(self: object) -> None:
            if mode == "keeper-service-start":
                self._drain.begin(DrainScope.TURNS)
            os.kill(os.getpid(), signal.SIGTERM)
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                pass

        async def unexpected_service_start(self: object) -> None:
            raise AssertionError("gate reminders started after the stop request")

        serve.Scheduler.start = signal_during_start
        serve.GateReminders.start = unexpected_service_start
    if mode == "keeper-service-start":
        return _watch_keeper_shutdown(work)
    if mode == "stalled-stage":
        serve.SHUTDOWN_DEADLINE_SEC = 1

        async def stall_during_cancellation(self: object) -> None:
            (work / "stalled").touch()
            os.kill(os.getpid(), signal.SIGTERM)
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await asyncio.Event().wait()

        serve.Scheduler.start = stall_during_cancellation
    return None


def _watch_keeper_shutdown(work: Path) -> object:
    from types import SimpleNamespace

    from looper.agents import admission, serve
    from looper.agents.failure_handling import FailureHandlingService
    from looper.agents.managers import ManagerFleet
    from looper.agents.ops.subagents import WorkerSubagents
    from looper.agents.tiers.task_manager import TaskManagerPool

    def record(name: str) -> None:
        with (work / "stops").open("a", encoding="utf-8") as stream:
            stream.write(name + "\n")

    def watch(owner: object, method: str, label: str, *, epoch: bool = False) -> None:
        original = getattr(owner, method)

        async def wrapped(*args, **kwargs):
            record(f"{label} {kwargs['epoch']}" if epoch else label)
            return await original(*args, **kwargs)

        setattr(owner, method, wrapped)

    bump_epoch = serve.ControlPlaneLease.bump_epoch

    async def note_epoch(self) -> int:
        epoch = await bump_epoch(self)
        record(f"epoch {epoch}")
        return epoch

    serve.ControlPlaneLease.bump_epoch = note_epoch
    watch(serve.ControlPlaneLease, "release", "lease")
    watch(TaskManagerPool, "shutdown", "task managers")
    watch(ManagerFleet, "stop", "fleet")
    watch(serve.AgentSupervisor, "stop_all", "agent supervisor")
    watch(admission, "stop", "admission")
    watch(FailureHandlingService, "close", "failure service")
    watch(serve.AgentHTTPServer, "stop", "http")
    watch(serve.MessageBus, "shutdown", "bus")
    watch(serve.WorkerPool, "detach_kept", "detach workers", epoch=True)
    watch(WorkerSubagents, "stop", "detach explorers", epoch=True)

    async def stop_runner() -> None:
        record("runner supervisor")

    return SimpleNamespace(stop=stop_runner)


def _kill_when_the_bus_is_constructed() -> None:
    from looper.agents.bus import MessageBus
    init = MessageBus.__init__

    def _init(self: MessageBus, runtime_root: Path) -> None:
        os.kill(os.getpid(), signal.SIGTERM)
        init(self, runtime_root)

    MessageBus.__init__ = _init  # type: ignore[method-assign]


def _record_web_sends(mode: str) -> None:
    from looper.agents.channels.base import DeliveryReceipt
    from looper.agents.channels.web import WebChannelAdapter

    send_log = Path(os.environ["LOOPER_START_SIGNAL_SEND_LOG"])
    seeded = set(Path(os.environ["LOOPER_START_SIGNAL_IDS"]).read_text(encoding="utf-8").split())
    state = {"first": True}

    async def deliver(self: WebChannelAdapter, envelope: MessageEnvelope) -> DeliveryReceipt:
        # Start-up can hand the web channel other messages. Only the seeded journal replies are the replay.
        if envelope.message_id not in seeded:
            return DeliveryReceipt(channel="web", success=True)
        with send_log.open("a", encoding="utf-8") as handle:
            handle.write(envelope.message_id + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        note = getattr(self._bus, "note_send_returned", None)
        if note is not None:
            note(envelope.message_id)
        if mode in {"replay", "replay-int"} and state["first"]:
            state["first"] = False
            os.kill(os.getpid(), signal.SIGINT if mode == "replay-int" else signal.SIGTERM)
            await asyncio.Event().wait()
        return DeliveryReceipt(channel="web", success=True)

    WebChannelAdapter.deliver = deliver  # type: ignore[method-assign]
