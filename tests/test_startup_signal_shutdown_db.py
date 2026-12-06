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
    except subprocess.TimeoutExpired:
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)
        return proc.returncode if proc.returncode is not None else -1


def _wait_until_logged(proc: subprocess.Popen, serve_log: Path, text: str, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if text in serve_log.read_text(encoding="utf-8", errors="replace"):
            return
        if proc.poll() is not None:
            raise AssertionError(f"serve exited {proc.returncode} before {text!r}:\n{_tail(serve_log)}")
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {text!r}:\n{_tail(serve_log)}")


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


def test_signal_during_startup_replay_sends_each_message_once(tmp_path: Path) -> None:
    """SIGTERM as the first replayed send returns: that send is kept, and a restart does not send it again."""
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
            pi_runtime="cli", dsh_runtime="cli")
        ops_config.write_private(ops.path, ops_config.render(ops))
        try:
            replay = _launch("replay", runtime, ops.path, work, send_log, replay_log)
            procs.append(replay)
            replay_code = _finish(replay, _REPLAY_TIMEOUT)
            assert replay_code == 0, (
                f"a SIGTERM during start-up replay must shut down gracefully, got {replay_code}\n"
                f"{_tail(replay_log)}")
            first_sends = [line for line in send_log.read_text(encoding="utf-8").splitlines() if line]
            assert first_sends == [ids[0]], first_sends

            running = _launch("running", runtime, ops.path, work, send_log, running_log)
            procs.append(running)
            _wait_until_logged(running, running_log, "agent system running", _RUNNING_TIMEOUT)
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


def test_signal_before_the_bus_starts_exits(tmp_path: Path) -> None:
    """A SIGTERM before the bus exists still ends the process, instead of leaving it running."""
    runtime, work = tmp_path / "runtime", tmp_path / "work"
    for directory in (runtime, work, work / "home", runtime / "notes"):
        directory.mkdir(parents=True)
    os.chmod(runtime, 0o700)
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
            proc = _launch("before-bus", runtime, ops.path, work, tmp_path / "sends.log", serve_log)
            code = _finish(proc, _REPLAY_TIMEOUT)
            assert code < 0, f"a signal before the bus starts must kill the process, got {code}\n{_tail(serve_log)}"
        finally:
            if proc is not None and proc.poll() is None:
                os.kill(proc.pid, signal.SIGKILL)
                proc.wait(timeout=10)


def child_main() -> int:
    """Process entry for one serve. The mode selects where SIGTERM is delivered."""
    import logging

    from looper.agents.log_redaction import log_to_stderr
    from looper.agents.serve import _run_agent_system

    log_to_stderr(logging.INFO, "%(levelname)s %(name)s %(message)s")
    mode = os.environ["LOOPER_START_SIGNAL_MODE"]
    runtime = Path(os.environ["LOOPER_START_SIGNAL_RUNTIME"])
    work = Path(os.environ["LOOPER_START_SIGNAL_WORK"])
    if mode == "before-bus":
        _kill_when_the_bus_is_constructed()
    else:
        _record_web_sends(mode)
    ops = ops_config.load(
        ops_config.Flags(runtime_root=runtime, config=os.environ["LOOPER_START_SIGNAL_OPS"]),
        environ={}, dotenv=runtime / "absent.env")
    try:
        asyncio.run(_run_agent_system(ops=ops, runtime_root=runtime, work_dir=work, skip_backup=True))
    except Exception:
        logging.exception("serve failed")
        return 1
    return 0


def _kill_when_the_bus_is_constructed() -> None:
    from looper.agents.bus import MessageBus

    def _init(self: MessageBus, runtime_root: Path) -> None:
        os.kill(os.getpid(), signal.SIGTERM)
        raise SystemExit(1)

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
        if mode == "replay" and state["first"]:
            state["first"] = False
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.Event().wait()
        return DeliveryReceipt(channel="web", success=True)

    WebChannelAdapter.deliver = deliver  # type: ignore[method-assign]
