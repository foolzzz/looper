"""A SIGTERM/SIGINT during ``looper serve`` start-up must shut down gracefully once channels and the bus can send.

Regression tests for the window between ``supervisor.start_all()`` (which starts the message bus and replays
undelivered outbound journal entries) and ``agent system running``. Without graceful signal handlers installed before
channels/bus start, a signal landing as an outbound send returns hits the default disposition, terminates the process
immediately before ``settle_sent`` and ``bus.shutdown()`` flush the delivered mark, and makes the next restart send
that message a second time.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper import ops_config
from looper.agents.bus import MessageJournal
from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType, channel_address
from tests.db_support import DSN, fresh_database_without_recording, run_db
from tests.time_scale_support import time_scale

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
ROOT = Path(__file__).resolve().parents[1]

_SUBPROCESS_HARNESS = r"""
import asyncio
import json
import os
import signal
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from looper import db, ops_config
from looper.agents import profile_registry, serve
from looper.agents.channels.telegram import TelegramChannelAdapter
from looper.agents.runtimes import coco_login, codex_login, grok_login
from looper.agents.supervisor import AgentSupervisor

cfg = json.loads(sys.argv[1])
runtime_root = Path(cfg["runtime_root"])
work_dir = Path(cfg["work_dir"])
ops_path = Path(cfg["ops_path"])
sent_path = Path(cfg["sent_path"])
events_path = Path(cfg["events_path"])
mode = cfg["mode"]
expected_total = int(cfg["expected_total"])


def record_line(path: Path, text: str) -> None:
    with path.open("a", encoding="utf-8") as stream:
        stream.write(text + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def read_sent_count() -> int:
    if not sent_path.exists():
        return 0
    return len([line for line in sent_path.read_text(encoding="utf-8").splitlines() if line])


first_send_signaled = asyncio.Event()
sent_in_run = 0
stop_after_all_sent = asyncio.Event()
active_buses = []


class FakeBot:
    async def send_message(self, chat_id: int, text: str, **kwargs):
        global sent_in_run
        if mode == "signal_on_first_replay_send" and sent_in_run >= 1:
            # Hold any subsequent send BEFORE transmitting so shutdown cancels it cleanly and leaves the
            # remaining journal entries for the restart to replay.
            await asyncio.Event().wait()
        sent_in_run += 1
        record_line(sent_path, text)
        if mode == "signal_on_first_replay_send" and sent_in_run == 1:
            first_send_signaled.set()
            os.kill(os.getpid(), signal.SIGTERM)
        if mode == "restart_complete" and read_sent_count() >= expected_total:
            stop_after_all_sent.set()
        return SimpleNamespace(message_id=sent_in_run)


async def fake_telegram_start(self, bus):
    self._bus = bus
    active_buses.append(bus)
    self._running = True
    self._app = SimpleNamespace(bot=FakeBot(), updater=None, running=False, shutdown=AsyncMock())
    self._outbound_task = asyncio.create_task(self._outbound_loop())


real_prepare_stop = TelegramChannelAdapter.prepare_stop


def hooked_prepare_stop(self):
    record_line(events_path, "prepare_stop")
    real_prepare_stop(self)


TelegramChannelAdapter.start = fake_telegram_start
TelegramChannelAdapter.prepare_stop = hooked_prepare_stop

# Keep startup free of external CLI probes.
profile_registry.register_found_runtimes = AsyncMock(return_value=[])
serve._advisory_startup_checks = AsyncMock()
for login_mod in (codex_login, grok_login, coco_login):
    login_mod.inspect_at_start = AsyncMock(return_value=None)

real_start_all = AgentSupervisor.start_all


async def hooked_start_all(self):
    record_line(events_path, "start_all_enter")
    await real_start_all(self)
    if mode == "signal_on_first_replay_send":
        # Hold start_all open deterministically until the first replayed outbound send has returned and raised SIGTERM.
        await first_send_signaled.wait()
    record_line(events_path, "start_all_exit")


AgentSupervisor.start_all = hooked_start_all

if mode == "signal_before_handlers":
    real_init_pool = db.init_pool

    async def hooked_init_pool(dsn):
        pool = await real_init_pool(dsn)
        record_line(events_path, "before_handlers_signal")
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.sleep(0)
        return pool

    db.init_pool = hooked_init_pool

if mode == "signal_before_bus_start":
    real_http_start = serve.AgentHTTPServer.start

    async def hooked_http_start(self):
        await real_http_start(self)
        record_line(events_path, "before_bus_start_signal")
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.sleep(0)

    serve.AgentHTTPServer.start = hooked_http_start

if mode == "restart_complete":
    real_gate_courier_start = serve.GateCourier.start

    async def hooked_gate_courier_start(self):
        await real_gate_courier_start(self)

        async def stop_when_drained():
            await stop_after_all_sent.wait()
            for bus in active_buses:
                await bus.wait_for_delivered()
            os.kill(os.getpid(), signal.SIGTERM)

        asyncio.create_task(stop_when_drained())

    serve.GateCourier.start = hooked_gate_courier_start


async def run():
    ops = ops_config.load(ops_config.Flags(runtime_root=runtime_root, config=ops_path))
    serve._configure_logging("info")
    await serve._run_agent_system(
        ops=ops,
        runtime_root=runtime_root,
        work_dir=work_dir,
        skip_backup=True,
        runner_supervisor=SimpleNamespace(stop=AsyncMock()),
    )


asyncio.run(run())
"""


def _seed_outbound_journal(runtime_root: Path, texts: list[str]) -> list[str]:
    journal = MessageJournal(runtime_root / ".local" / "agent-bus")
    ids: list[str] = []
    for index, text in enumerate(texts, 1):
        envelope = MessageEnvelope.create(
            source=MANAGER_ADDRESS,
            target=channel_address("telegram", "channel-telegram"),
            message_type=MessageType.AGENT_REPLY,
            payload={"text": text},
            correlation_id=f"corr-startup-{index}",
            metadata={"reply_route": {"chat_id": "1000001"}},
        )
        journal.append(envelope)
        ids.append(envelope.message_id)
    return ids


async def _enable_telegram_channel(dsn: str) -> None:
    import asyncpg

    conn = await asyncpg.connect(dsn, timeout=10, command_timeout=30)
    try:
        await conn.execute(
            """
            INSERT INTO channel_configs (channel_id, channel_type, display_name, enabled, config)
            VALUES ('channel-telegram', 'telegram', 'Telegram Bot', true, $1::jsonb)
            ON CONFLICT (channel_id) DO UPDATE
            SET enabled = true, config = EXCLUDED.config
            """,
            json.dumps({"allowed_user_ids": ["1000001"]}),
        )
        await conn.execute(
            """
            INSERT INTO channel_secrets (channel_id, bot_token)
            VALUES ('channel-telegram', '0:synthetic')
            ON CONFLICT (channel_id) DO UPDATE SET bot_token = EXCLUDED.bot_token
            """
        )
    finally:
        await conn.close()


def _run_serve_subprocess(
    *,
    tmp_path: Path,
    runtime_root: Path,
    work_dir: Path,
    ops_path: Path,
    sent_path: Path,
    events_path: Path,
    log_path: Path,
    mode: str,
    expected_total: int,
) -> tuple[int, str]:
    guard = ROOT / "tests/runtime_root_guard"
    home = tmp_path / "home"
    home.mkdir(mode=0o700, exist_ok=True)
    env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(home),
        "PYTHONPATH": os.pathsep.join((str(guard), str(ROOT))),
        "PYTHONUNBUFFERED": "1",
        **{key: value for key, value in os.environ.items() if key.startswith("PYTEST_LOOPER_")},
    }
    payload = json.dumps({
        "runtime_root": str(runtime_root),
        "work_dir": str(work_dir),
        "ops_path": str(ops_path),
        "sent_path": str(sent_path),
        "events_path": str(events_path),
        "mode": mode,
        "expected_total": expected_total,
    })
    timeout = 60.0 * time_scale()
    with log_path.open("w", encoding="utf-8") as log:
        process = subprocess.Popen(
            [sys.executable, "-u", "-c", _SUBPROCESS_HARNESS, payload],
            cwd=work_dir,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            returncode = process.wait(timeout=timeout)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=10)
    return returncode, log_path.read_text(encoding="utf-8", errors="replace")


def _free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    assert port != 8767
    return port


def _prepare_runtime(tmp_path: Path, dsn: str) -> tuple[Path, Path, Path]:
    runtime_root = tmp_path / "runtime"
    work_dir = tmp_path / "work"
    for directory in (runtime_root, work_dir):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    ops = ops_config.OpsConfig(
        runtime_root=runtime_root,
        path=runtime_root / ops_config.FILE,
        database_url=dsn,
        host="127.0.0.1",
        port=_free_port(),
        operator_notes_root=str(tmp_path / "notes"),
        pi_runtime="cli",
        dsh_runtime="cli",
    )
    ops_config.write_private(ops.path, ops_config.render(ops))
    return runtime_root, work_dir, ops.path


def test_sigterm_during_startup_replay_delivers_each_outbound_message_once(tmp_path: Path) -> None:
    texts = ["startup-msg-1", "startup-msg-2", "startup-msg-3"]
    with fresh_database_without_recording(DSN) as (dsn, _):
        asyncio.run(_enable_telegram_channel(dsn))
        runtime_root, work_dir, ops_path = _prepare_runtime(tmp_path, dsn)
        message_ids = _seed_outbound_journal(runtime_root, texts)
        sent_path = tmp_path / "sent.log"
        events_path = tmp_path / "events.log"

        # Run 1: SIGTERM lands as the first outbound send returns during supervisor.start_all() replay.
        rc1, log1 = _run_serve_subprocess(
            tmp_path=tmp_path,
            runtime_root=runtime_root,
            work_dir=work_dir,
            ops_path=ops_path,
            sent_path=sent_path,
            events_path=events_path,
            log_path=tmp_path / "run1.log",
            mode="signal_on_first_replay_send",
            expected_total=len(texts),
        )
        assert rc1 == 0, f"expected graceful exit on SIGTERM during startup replay, got {rc1}:\n{log1}"
        assert "shutdown signal received" in log1
        assert "shutdown mode=end_runs" in log1
        assert "agent system running" not in log1
        events = events_path.read_text(encoding="utf-8").splitlines()
        assert "prepare_stop" in events

        # The message already sent in Run 1 is durably marked delivered and flushed before Run 1 exits; unsent ones remain.
        journal_after_run1 = MessageJournal(runtime_root / ".local" / "agent-bus")
        remaining_ids = [env.message_id for env in journal_after_run1.undelivered()]
        assert message_ids[0] not in remaining_ids
        assert remaining_ids == message_ids[1:]
        journal_lines = [
            json.loads(line)["message_id"]
            for line in (runtime_root / ".local" / "agent-bus" / "journal.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert message_ids[0] not in journal_lines, "bus.shutdown() must compact the settled in-flight mark on early stop"

        # Run 2: restart on the same runtime root and database replays only the remaining unsent messages.
        rc2, log2 = _run_serve_subprocess(
            tmp_path=tmp_path,
            runtime_root=runtime_root,
            work_dir=work_dir,
            ops_path=ops_path,
            sent_path=sent_path,
            events_path=events_path,
            log_path=tmp_path / "run2.log",
            mode="restart_complete",
            expected_total=len(texts),
        )
        assert rc2 == 0, f"expected clean restart shutdown, got {rc2}:\n{log2}"
        assert "agent system running" in log2

        sent = sent_path.read_text(encoding="utf-8").splitlines()
        assert sent == texts, f"each message must be sent exactly once across restart, got {sent}"
        assert MessageJournal(runtime_root / ".local" / "agent-bus").undelivered() == []


@pytest.mark.parametrize("stage", ["before_handlers", "before_bus_start"])
def test_signal_before_bus_starts_exits_cleanly_without_hang(tmp_path: Path, stage: str) -> None:
    texts = ["early-msg-1", "early-msg-2"]
    with fresh_database_without_recording(DSN) as (dsn, _):
        asyncio.run(_enable_telegram_channel(dsn))
        runtime_root, work_dir, ops_path = _prepare_runtime(tmp_path, dsn)
        message_ids = _seed_outbound_journal(runtime_root, texts)
        sent_path = tmp_path / "sent.log"
        events_path = tmp_path / "events.log"

        rc, log = _run_serve_subprocess(
            tmp_path=tmp_path,
            runtime_root=runtime_root,
            work_dir=work_dir,
            ops_path=ops_path,
            sent_path=sent_path,
            events_path=events_path,
            log_path=tmp_path / f"{stage}.log",
            mode=f"signal_{stage}",
            expected_total=len(texts),
        )
        events = events_path.read_text(encoding="utf-8").splitlines() if events_path.exists() else []
        assert "start_all_enter" not in events, f"bus must not start after an earlier signal:\n{log}"
        assert not sent_path.exists() or sent_path.read_text(encoding="utf-8").strip() == ""
        remaining_ids = [env.message_id for env in MessageJournal(runtime_root / ".local" / "agent-bus").undelivered()]
        assert remaining_ids == message_ids
        if stage == "before_handlers":
            assert rc == -signal.SIGTERM, f"expected immediate SIGTERM exit before handlers, got {rc}:\n{log}"
        else:
            assert rc == 0, f"expected graceful exit after handlers installed before bus start, got {rc}:\n{log}"
            assert "prepare_stop" in events
            assert "shutdown signal received" in log


def test_startup_signal_handlers_install_before_start_all_and_preserve_stop_contract(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from looper import db
    from looper.agents import operator_notes, profile_registry, serve
    from looper.agents.runtimes import coco_login, codex_login, grok_login
    from looper.agents.runtimes.runner import turn as runner_turn
    from looper.agents.supervisor import AgentSupervisor

    async def test(pool: Any) -> None:
        await pool.execute("INSERT INTO system_settings (key, value) VALUES ('llmrec.enabled', 'false')")
        order: list[str] = []
        signals: dict[int, Any] = {}
        removed: list[int] = []
        exits: list[int] = []
        loop = asyncio.get_running_loop()

        def spy_add(sig: int, callback: Any) -> None:
            signals[sig] = callback
            order.append(f"add_signal:{sig.name}")

        def spy_remove(sig: int) -> bool:
            removed.append(sig)
            return True

        real_register_bots = serve._register_bots
        real_start_all = AgentSupervisor.start_all

        async def spy_register_bots(*args: Any, **kwargs: Any) -> None:
            order.append("register_bots")
            await real_register_bots(*args, **kwargs)

        async def spy_start_all(self: AgentSupervisor) -> None:
            order.append("start_all")
            await real_start_all(self)
            assert signal.SIGINT in signals and signal.SIGTERM in signals
            # Deliver SIGTERM during startup: must invoke prepare_stop and start graceful shutdown.
            signals[signal.SIGTERM]()
            # A second signal during startup must still trigger immediate exit through exit_now(1).
            signals[signal.SIGTERM]()

        monkeypatch.setattr(loop, "add_signal_handler", spy_add)
        monkeypatch.setattr(loop, "remove_signal_handler", spy_remove)
        monkeypatch.setattr(serve, "_register_bots", spy_register_bots)
        monkeypatch.setattr(AgentSupervisor, "start_all", spy_start_all)
        monkeypatch.setattr(operator_notes, "_root", str(tmp_path))
        monkeypatch.setattr(db, "init_pool", AsyncMock(return_value=pool))
        monkeypatch.setattr(db, "close_pool", AsyncMock())
        monkeypatch.setattr(profile_registry, "register_found_runtimes", AsyncMock(return_value=[]))
        monkeypatch.setattr(serve, "_enabled_bot_rows", AsyncMock(return_value=[]))
        monkeypatch.setattr(serve, "_advisory_startup_checks", AsyncMock())
        for login_mod in (codex_login, grok_login, coco_login):
            monkeypatch.setattr(login_mod, "inspect_at_start", AsyncMock(return_value=None))
        monkeypatch.setattr(
            serve.self_check, "check_database",
            AsyncMock(return_value=serve.self_check.Check("database", "Database", serve.self_check.OK, "ready")),
        )
        ops = ops_config.OpsConfig(
            runtime_root=tmp_path,
            path=tmp_path / "ops.toml",
            database_url=DSN,
            host="127.0.0.1",
            port=0,
            operator_notes_root=str(tmp_path),
            pi_runtime="cli",
            dsh_runtime="cli",
        )
        await serve._run_agent_system_owned(
            ops=ops,
            runtime_root=tmp_path,
            work_dir=tmp_path,
            skip_backup=True,
            exit_now=exits.append,
        )
        assert order.index("add_signal:SIGTERM") < order.index("register_bots") < order.index("start_all")
        assert order.index("add_signal:SIGINT") < order.index("register_bots")
        assert runner_turn.join_seconds() == runner_turn.SHUTDOWN_TOOL_JOIN_SECONDS
        assert exits == [1]
        assert set(removed) == {signal.SIGINT, signal.SIGTERM}

    run_db(test, monkeypatch, timeout=60)
