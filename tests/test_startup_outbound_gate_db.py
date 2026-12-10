"""Exercise serve's real startup and journal with in-process platform stand-ins."""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from looper import components, ops_config
from looper.agents.bus import MessageBus, MessageJournal
from looper.agents.message import MessageEnvelope, MessageType, channel_address, manager_address
from tests.db_support import DSN, fresh_database_without_recording, run_db
from tests.time_scale_support import time_scale

ROOT = Path(__file__).resolve().parents[1]
CHATS = {"lark": "oc_test", "telegram": "1234"}
SENDER = "ou_test"
DIRECT_WRITES = ("notify", "notify_outcome", "post", "post_card", "edit", "edit_card")


@pytest.fixture(scope="module")
def database():
    if not DSN:
        pytest.skip("requires disposable PostgreSQL")
    with fresh_database_without_recording(DSN) as (url, _):
        yield url


def seed(root):
    root.mkdir()
    journal = MessageJournal(root / ".local" / "agent-bus")
    for channel, chat in CHATS.items():
        for part in range(2):
            journal.append(MessageEnvelope.create(
                source=manager_address("manager"), target=channel_address(channel, f"channel-{channel}"),
                message_type=MessageType.AGENT_REPLY, payload={"text": f"replay{part}"},
                metadata={"reply_route": {"chat_id": chat}},
            ))
    return journal


def sent(root, channel):
    path = root / f"{channel}.sent"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def run_child(root, dsn, boundary, log):
    from evals.prompt_regression.runner import free_port

    ops = ops_config.OpsConfig(runtime_root=root, path=root / ops_config.FILE, database_url=dsn,
                              port=free_port(), operator_notes_root=str(root / "notes"))
    ops_config.write_private(ops.path, ops_config.render(ops))
    home = root / "home"
    home.mkdir(exist_ok=True)
    guard = ROOT / "tests/runtime_root_guard"
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "PYTHONUNBUFFERED": "1",
           "PYTHONPATH": os.pathsep.join((str(guard), str(ROOT)))}
    if "LOOPER_TEST_TIME_SCALE" in os.environ:
        env["LOOPER_TEST_TIME_SCALE"] = os.environ["LOOPER_TEST_TIME_SCALE"]
    with log.open("w") as output:
        return subprocess.Popen(
            [sys.executable, "-m", "tests.test_startup_outbound_gate_db", str(root), boundary],
            cwd=root, env=env, stdout=output, stderr=subprocess.STDOUT,
        )


def wait_ready(process, ready, log):
    deadline = time.monotonic() + 20 * time_scale()
    while time.monotonic() < deadline:
        assert process.poll() is None, log.read_text()
        if ready.exists():
            return json.loads(ready.read_text())
        time.sleep(0.02)
    pytest.fail(f"startup boundary timed out\n{log.read_text()}")


def run_to_boundary(root, dsn, boundary, *, terminate_startup=False):
    ready = root / f"{boundary}.ready"
    log = root / f"{boundary}.log"
    with run_child(root, dsn, boundary, log) as process:
        try:
            state = wait_ready(process, ready, log)
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGTERM)
            try:
                code = process.wait(timeout=10 * time_scale())
            except subprocess.TimeoutExpired:
                process.kill()
                pytest.fail(f"SIGTERM did not stop serve\n{log.read_text()}")
        assert code == (-signal.SIGTERM if terminate_startup else 0), log.read_text()
    return state


def _assert_no_fallback(root: Path, boundary: str) -> None:
    log = (root / f"{boundary}.log").read_text()
    assert "outbound gate open by fallback" not in log
    assert log.count("outbound gate open: stop handlers installed") == 1


def _assert_sends_after_open(root: Path, state: dict, *, before: dict[str, int]) -> None:
    opened = state["opened_at"]
    for channel in CHATS:
        fresh = sent(root, channel)[before[channel]:]
        assert fresh
        assert all(when >= opened for _text, when in fresh)


def test_sigterm_before_the_gate_replays_each_message_once(database, tmp_path):
    root = tmp_path / "runtime"
    journal = seed(root)
    seeded_ids = {envelope.message_id for envelope in journal.undelivered()}
    held = run_to_boundary(root, database, "before_gate", terminate_startup=True)
    assert held == {"open": False, "writes": {"lark": [], "telegram": []}}
    assert seeded_ids <= {envelope.message_id for envelope in journal.undelivered()}
    assert sent(root, "lark") == [] and sent(root, "telegram") == []
    normal = run_to_boundary(root, database, "normal")
    assert normal["open"] and normal["fallback_count"] == 0
    _assert_no_fallback(root, "normal")
    _assert_sends_after_open(root, normal, before={"lark": 0, "telegram": 0})
    for channel in CHATS:
        assert [item[0] for item in sent(root, channel)] == ["replay0", "replay1"]
    assert journal.undelivered() == []


@pytest.mark.parametrize("boundary", ["before_adapters", "replay", "after_replay", "services"])
def test_sigterm_after_the_gate_stops_cleanly_and_keeps_each_message_once(database, tmp_path, boundary):
    root = tmp_path / "runtime"
    journal = seed(root)
    held = run_to_boundary(root, database, boundary)
    assert held["open"] is True and held["fallback_count"] == 0
    _assert_no_fallback(root, boundary)
    if boundary == "before_adapters":
        assert held["writes"] == {"lark": [], "telegram": []}
        assert journal.undelivered()
    else:
        _assert_sends_after_open(root, held, before={"lark": 0, "telegram": 0})
        assert journal.undelivered() == []
    before = {channel: len(sent(root, channel)) for channel in CHATS}
    # A boundary that already settled the replay has nothing left to send. "normal" waits for those sends.
    restart = "normal" if boundary == "before_adapters" else "settled"
    normal = run_to_boundary(root, database, restart)
    assert normal["open"] and normal["fallback_count"] == 0
    _assert_no_fallback(root, restart)
    for channel in CHATS:
        assert [item[0] for item in sent(root, channel)] == ["replay0", "replay1"]
        assert len(sent(root, channel)) == max(before[channel], 2)
    assert journal.undelivered() == []


def test_direct_writes_and_early_inbound_replies_wait_for_handlers(database, tmp_path):
    root = tmp_path / "runtime"
    journal = seed(root)
    result = run_to_boundary(root, database, "inbound")
    assert result["before_handlers"]["open"] is True
    assert set(result["before_handlers"]["writes"]) == set(CHATS)
    assert result["open"] and result["fallback_count"] == 0
    _assert_no_fallback(root, "inbound")
    for channel in CHATS:
        messages = [text for text, _ in sent(root, channel)]
        assert sorted(messages) == sorted([*DIRECT_WRITES, "cost-recovery", "inbound", "replay0", "replay1", "reaction"])
    assert journal.undelivered() == []


def test_fallback_is_reported_by_health_and_self_check(database, tmp_path):
    """A waiter that outlasts the gate deadline is reported on health and the self-check.

    The stand-in below calls ``wait`` itself. A degraded ``looper serve`` does not: it installs the
    listener and opens the gate when the healthy path continues, so that start does not use the fallback.
    """
    root = tmp_path / "runtime"
    seed(root)
    result = run_to_boundary(root, database, "fallback")
    gate = result["health"]["outbound_startup_gate"]
    assert gate["open"] and gate["fallback_count"] == 1
    assert gate["fallback_caller"].startswith("channel-")
    assert gate["waited_seconds"] >= 0.05
    assert result["status"]["outbound_startup_gate"] == gate
    check = next(check for check in result["status"]["checks"] if check["id"] == "outbound_startup_gate")
    assert check["status"] == "warn"
    assert gate["fallback_caller"] in check["detail"]
    assert f"{gate['waited_seconds']:.3f} s" in check["detail"]
    log = (root / "fallback.log").read_text()
    assert log.count("outbound gate open") == 1
    assert f"outbound gate open by fallback after {gate['waited_seconds']:.3f} s: waiting {gate['fallback_caller']}" in log


def test_a_blocked_cost_question_does_not_delay_http(database, tmp_path):
    """A channel send that does not return must not hold the HTTP listener.

    The question is still sent once after the channel accepts another write. The readiness bound is fixed:
    it is the behavior under test, not a measure of the machine.
    """
    import asyncpg

    root = tmp_path / "runtime"
    root.mkdir()
    (root / "notes").mkdir()
    log = root / "cost_hold.log"
    blocked = root / "cost-blocked"
    ready = root / "http.ready"
    release = root / "release-cost"

    async def cleanup() -> None:
        connection = await asyncpg.connect(database)
        try:
            await connection.execute("DELETE FROM cost_holds WHERE scope_ref = 'sched-blocked'")
        finally:
            await connection.close()

    with run_child(root, database, "cost_hold", log) as process:
        try:
            deadline = time.monotonic() + 20 * time_scale()
            while time.monotonic() < deadline and not blocked.exists():
                assert process.poll() is None, log.read_text()
                time.sleep(0.02)
            assert blocked.exists(), log.read_text()
            limit = time.monotonic() + 2
            while time.monotonic() < limit and not ready.exists():
                assert process.poll() is None, log.read_text()
                time.sleep(0.02)
            assert ready.exists(), (
                f"HTTP was not ready while the cost question send was blocked\n{log.read_text()}")
            release.write_text("1")
            deadline = time.monotonic() + 20 * time_scale()
            lines: list[str] = []
            while time.monotonic() < deadline:
                lines = [text for text, _when in sent(root, "lark") if str(text).startswith("C-")]
                if len(lines) == 1:
                    break
                assert process.poll() is None, log.read_text()
                time.sleep(0.02)
            assert len(lines) == 1 and str(lines[0]).startswith("C-"), (lines, log.read_text())
            process.send_signal(signal.SIGTERM)
            try:
                code = process.wait(timeout=10 * time_scale())
            except subprocess.TimeoutExpired:
                process.kill()
                pytest.fail(f"SIGTERM did not stop serve\n{log.read_text()}")
            assert code == 0, log.read_text()
            lines = [text for text, _when in sent(root, "lark") if str(text).startswith("C-")]
            assert len(lines) == 1, lines
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10 * time_scale())
            asyncio.run(cleanup())


@pytest.mark.parametrize("channel", ["lark", "telegram"])
@pytest.mark.parametrize("returned", [False, True], ids=["in-flight", "returned"])
def test_running_stop_preserves_task_notice_progress(database, tmp_path, channel, returned):
    root = tmp_path / "runtime"
    seed(root)
    mode = "returned" if returned else "stop"
    run_to_boundary(root, database, f"notice_{mode}_{channel}")
    if returned:
        assert MessageJournal(root / ".local" / "agent-bus").undelivered() == []
    run_to_boundary(root, database, "notice_restart")
    messages = [text for text, _ in sent(root, channel)]
    assert messages.count("task notice") == 1
    if channel == "telegram":
        # An in-flight Telegram chunk without a transport receipt becomes uncertain on restart instead of replaying.
        assert messages.count("last part") == (1 if returned else 0)
    assert MessageJournal(root / ".local" / "agent-bus").undelivered() == []


def test_telegram_outbox_recovery_does_not_claim_while_gate_is_closed(database, tmp_path):
    import asyncpg

    from looper.db import channel_outbox

    root = tmp_path / "runtime"
    journal = seed(root)
    key = uuid4().hex

    async def prepare():
        async with asyncpg.create_pool(database, min_size=1, max_size=1) as pool:
            row = await channel_outbox.insert_or_get({
                "channel_id": "channel-telegram", "idempotency_key": key, "kind": "send",
                "chat": CHATS["telegram"], "body": {"chat_id": 1234, "text": "outbox"},
                "reply_to": None, "source": "notify",
            }, pool=pool)
            return row["id"]

    async def read(row_id):
        async with asyncpg.create_pool(database, min_size=1, max_size=1) as pool:
            return await channel_outbox.get(row_id, pool=pool)

    row_id = asyncio.run(prepare())
    held = run_to_boundary(root, database, "outbox_stop", terminate_startup=True)
    assert held == {"open": False, "writes": {"lark": [], "telegram": []}}
    row = asyncio.run(read(row_id))
    assert (row["state"], row["attempts"], row["first_possible_at"]) == ("pending", 0, None)
    normal = run_to_boundary(root, database, "outbox")
    assert normal["fallback_count"] == 0
    assert sorted(text for text, _ in sent(root, "telegram")) == ["outbox", "replay0", "replay1"]
    assert asyncio.run(read(row_id))["state"] == "sent"
    assert journal.undelivered() == []


def test_manager_sweep_leaves_schedule_notice_pending_until_gate_opens(tmp_path, monkeypatch):
    from looper.agents import completion_events
    from looper.agents.channels.base import PostOutcome
    from looper.agents.channels.startup_gate import OutboundStartupGate
    from looper.agents.completion_service import CompletionService
    from looper.agents.managers import ManagerFleet
    from looper.agents.supervisor import AgentSupervisor
    from looper.agents.tiers.manager import ManagerConfig
    from looper.db import manager_events, projects, tasks

    async def run(pool):
        bus = MessageBus(tmp_path)
        gate = OutboundStartupGate()
        service_ready = asyncio.Event()
        posted = asyncio.Event()
        sent = []
        original_wait = gate.wait_until_open

        async def wait_until_open():
            service_ready.set()
            await original_wait()

        class Scheduler:
            async def post_run_message(self, run_id, channel_id, chat, text, event_id, **kwargs):
                service_ready.set()
                await gate.wait("test.post_run_message")
                sent.append(text)
                posted.set()
                return PostOutcome.SENT, None

        monkeypatch.setattr(gate, "wait_until_open", wait_until_open)
        monkeypatch.setattr(completion_events, "_scheduler", Scheduler())
        fleet = ManagerFleet(platform=None, supervisor=AgentSupervisor(bus=bus, runtime_root=tmp_path),
                             runtime_root=tmp_path, url="", config=ManagerConfig(), broadcaster=None)
        service = CompletionService(bus=bus, manager_running=fleet.is_running, running_managers=list,
                                    outbound_gate=gate)
        channel_id, chat = "channel-telegram", CHATS["telegram"]
        await pool.execute("INSERT INTO managers (id, name, system_prompt) VALUES ('manager-off', 'Off', 'p')")
        project = await projects.create_project(name="recovery", work_dir=str(tmp_path), pool=pool)
        await tasks.create_task(task_id="t1", requirement="t1", project_id=project["id"], work_dir=str(tmp_path),
                                status="completed", pool=pool)
        event = await manager_events.record(
            manager_id="manager-off", task_id="t1", origin="schedule", target_kind="dm", channel_id=channel_id,
            chat=chat, dedupe_key="startup-schedule", payload={}, state="pending", reason=None,
            fallback=[{"via": "schedule", "run_id": "run", "text": "completion"}], pool=pool,
        )
        await bus.publish(MessageEnvelope.create(
            source=manager_address("manager"), target=manager_address("manager-off"),
            message_type=MessageType.COMPLETION_DUE,
            payload=completion_events.Target("manager-off", channel_id, chat).payload(),
        ))
        try:
            async with asyncio.timeout(3 * time_scale()):
                await fleet.sweep()
                await service.start()
                await service_ready.wait()
            row = await pool.fetchrow("SELECT state, delivery FROM manager_events WHERE id=$1", event.row["id"])
            assert tuple(row) == ("fallback", "pending")
            assert sent == []
            gate.release()
            async with asyncio.timeout(3 * time_scale()):
                await posted.wait()
            assert sent == ["completion"]
        finally:
            await service.stop()
            await bus.shutdown()

    run_db(run, monkeypatch)


def test_web_reply_and_task_event_wait_for_handlers(tmp_path):
    from looper.agents.channels.registry import ChannelRegistry
    from looper.agents.channels.startup_gate import OutboundStartupGate
    from looper.agents.channels.web import WebChannelAdapter
    from looper.db.chat import task_thread

    async def run():
        gate = OutboundStartupGate()
        registry = ChannelRegistry(MessageBus(tmp_path))
        registry.outbound_gate = gate
        web = WebChannelAdapter()
        await registry.register(web)
        correlation = await web.begin_reply(None, None)
        replies = web._sse_queues[correlation]
        events = web._chats.subscribe(task_thread("t1"))
        envelope = MessageEnvelope.create(
            source=manager_address("manager"), target=channel_address("web"),
            message_type=MessageType.AGENT_REPLY, correlation_id=correlation, payload={"text": "answer"},
        )
        try:
            async with asyncio.TaskGroup() as group:
                group.create_task(web.deliver(envelope))
                group.create_task(web.publish_task_event("t1", {"text": "event"}))
                await asyncio.sleep(0)
                try:
                    assert replies.empty() and events.empty()
                    assert gate.status()["held_sends"] == 2
                finally:
                    gate.release()
            assert replies.get_nowait()["payload"]["text"] == "answer"
            assert events.get_nowait()["payload"]["text"] == "event"
        finally:
            await registry.stop_all()

    asyncio.run(run())


def test_lark_callback_content_waits_for_handlers(tmp_path, monkeypatch):
    from looper.agents.channels.allowlist import SenderAllowlist
    from looper.agents.channels.lark import LarkChannelAdapter
    from looper.agents.channels.lark_bot import make_adapter
    from looper.agents.channels.startup_gate import OutboundStartupGate

    response = {"toast": {"type": "success", "content": "done"}}
    monkeypatch.setattr(LarkChannelAdapter, "_card_action", AsyncMock(return_value=response))

    async def run():
        gate = OutboundStartupGate()
        adapter = make_adapter(
            {"app_id": "cli_test", "domain": "feishu"}, "synthetic", runtime_root=tmp_path,
            allowlist=SenderAllowlist("channel-lark_bot", frozenset({SENDER})), on_rejected=None, bot_open_id="ou_bot",
        )
        adapter.outbound_gate = gate
        async with asyncio.TaskGroup() as group:
            reply = group.create_task(adapter._transport.inner.on_card({}))
            await asyncio.sleep(0)
            try:
                assert not reply.done()
                assert gate.status()["held_sends"] == 1
            finally:
                gate.release()
        assert reply.result() == response

    asyncio.run(run())


async def child(root: Path, boundary: str):
    import httpx
    from telegram.request import HTTPXRequest

    from looper import db as db_module
    from looper.agents import card_actions, cost_holds, gate_service, profile_registry, serve
    from looper.agents.channels.allowlist import SenderAllowlist
    from looper.agents.channels.lark import LarkChannelAdapter
    from looper.agents.channels.telegram_request import outbox_attempt
    from looper.agents.task_notice import NotifyTarget, TargetKind
    from looper.agents.tiers.manager import ManagerAgent
    from looper.db import channel_outbox
    from looper.agents import task_notice_delivery
    from looper.agents.channels import lark_cli
    from looper.agents.channels.lark_transport import CliTransport
    from looper.agents.task_notice import Notice, NotifyChannel

    notice_returned = boundary.startswith("notice_returned_")
    notice_in_flight = boundary.startswith("notice_stop_")
    notice_channel = boundary.rsplit("_", 1)[-1] if notice_in_flight or notice_returned else None
    registry = None
    server = None
    handlers = set()
    writes = {channel: [] for channel in CHATS}
    platform_waiting = {channel: asyncio.Event() for channel in CHATS}
    outbox_waiting = asyncio.Event()
    outbox_sent = asyncio.Event()
    sent_all = asyncio.Event()
    lark_inbound = asyncio.Event()
    telegram_inbound = asyncio.Event()
    reply_queued = {channel: asyncio.Event() for channel in CHATS}
    direct_waiting = {f"{channel}-{method}": asyncio.Event() for channel in CHATS for method in DIRECT_WRITES}
    before_handlers = {}
    background = set()
    telegram_update_served = False
    opened_at = None
    created_gates = []
    replay_settled = asyncio.Event()
    seeded_replay_ids = {
        env.message_id for env in MessageJournal(root / ".local" / "agent-bus").undelivered()
        if env.payload.get("text") in {"replay0", "replay1"}
    }
    settled_ids: set[str] = set()
    database_failed = False

    def record(channel, text):
        writes[channel].append(text)
        platform_waiting[channel].set()
        if text in DIRECT_WRITES:
            direct_waiting[f"{channel}-{text}"].set()
        with (root / f"{channel}.sent").open("a") as output:
            output.write(json.dumps([text, time.monotonic()]) + "\n")
        expected = {*DIRECT_WRITES, "replay1", "inbound", "reaction", "cost-recovery"} \
            if boundary == "inbound" else {"replay1"}
        if all(expected <= set(messages) for messages in writes.values()):
            sent_all.set()
        return len(writes[channel])

    def ready(state):
        temp = root / "ready.tmp"
        temp.write_text(json.dumps(state))
        temp.replace(root / f"{boundary}.ready")

    async def halt():
        gate = getattr(registry, "outbound_gate", None) if registry is not None else None
        ready({
            "open": bool(gate is not None and gate.is_open),
            "fallback_count": gate.status()["fallback_count"] if gate is not None else 0,
            "opened_at": opened_at,
            "writes": writes,
        })
        await asyncio.Future()

    async def cli_send(argv, **kwargs):
        assert argv[argv.index("--markdown") + 1] == "task notice"
        record("lark", "task notice")
        return {"data": {"message_id": "om_notice", "chat_id": CHATS["lark"], "thread_id": "omt_test"}}

    async def record_thread(chat, thread):
        ready({})
        await asyncio.Future()

    cli = CliTransport()
    cli.on_thread_activity = record_thread

    class Lark:
        def available(self):
            return True

        async def events(self):
            if boundary == "inbound":
                await lark_inbound.wait()
                yield {"type": "im.message.receive_v1", "chat_id": CHATS["lark"], "chat_type": "p2p",
                       "message_id": "om_test", "sender_id": SENDER, "message_type": "text", "content": "hello"}
            await asyncio.Future()

        async def aclose(self):
            pass

        async def send(self, *, text=None, markdown=None, **kwargs):
            body = text or markdown or ""
            if notice_in_flight and notice_channel == "lark" and body == "task notice":
                return await cli.send(markdown=markdown, **kwargs)
            if boundary == "cost_hold" and str(body).startswith("C-"):
                (root / "cost-blocked").write_text("1")
                while not (root / "release-cost").exists():
                    await asyncio.sleep(0.01)
            return str(record("lark", body))

        async def reply(self, message_id, **kwargs):
            return await self.send(**kwargs)

        async def edit(self, message_id, *, text=None, markdown=None, **kwargs):
            record("lark", text or markdown)

        async def send_card(self, card, **kwargs):
            return str(record("lark", "post_card")), CHATS["lark"]

        async def reply_card(self, message_id, card, **kwargs):
            return await self.send_card(card, **kwargs)

        async def update_card(self, message_id, card):
            record("lark", "edit_card")

        async def react(self, message_id):
            record("lark", "reaction")

    async def lark_adapter(config, runtime_root, *, channel_id, manager_id, manager_running,
                           resolve_chat, stop_chat, **kwargs):
        return LarkChannelAdapter(
            transport=Lark(), allowlist=SenderAllowlist(channel_id, frozenset({SENDER})), runtime_root=runtime_root,
            channel_id=channel_id, manager_id=manager_id, manager_running=manager_running,
            resolve_chat=resolve_chat, stop_chat=stop_chat,
        )

    async def telegram_request(self, url, **kwargs):
        nonlocal telegram_update_served
        method = url.rsplit("/", 1)[-1]
        result = True
        if method == "getMe":
            result = {"id": 987, "is_bot": True, "first_name": "Test", "username": "test_bot"}
        elif method == "getUpdates":
            await asyncio.sleep(0.05)
            result = []
            if telegram_inbound.is_set() and not telegram_update_served:
                telegram_update_served = True
                result = [{"update_id": 1, "message": {
                    "message_id": 1, "date": int(time.time()), "text": "hello",
                    "chat": {"id": 1234, "type": "private"},
                    "from": {"id": 1234, "is_bot": False, "first_name": "Test"},
                }}]
        elif method in {"sendMessage", "editMessageText"}:
            text = kwargs["request_data"].parameters["text"]
            if notice_in_flight and notice_channel == "telegram" and text == "last part":
                ready({})
                await asyncio.Future()
            result = {"message_id": record("telegram", text), "chat": {"id": 1234, "type": "private"},
                      "date": 1, "text": text}
        elif method == "setMessageReaction":
            record("telegram", "reaction")
        elif method == "setMyCommands":
            writes["telegram"].append(method)
        return 200, json.dumps({"ok": True, "result": result}).encode()

    bots = [
        {"channel_id": "channel-telegram", "channel_type": "telegram", "config": {"allowed_user_ids": [1234]},
         "secret": "987:synthetic"},
        {"channel_id": "channel-lark", "channel_type": "lark", "config": {}, "secret": ""},
    ]
    original_register = serve.ChannelRegistry.register
    original_deliver = MessageBus._deliver
    original_bus_start = MessageBus.start
    original_scheduler_start = serve.Scheduler.start
    original_http_start = serve.AgentHTTPServer.start
    original_settle_soon = MessageBus.settle_soon
    original_receive = ManagerAgent._receive
    original_mark_sent = channel_outbox.mark_sent
    original_cost_recovery = cost_holds.resume_unanswered_questions
    loop = asyncio.get_running_loop()
    original_handler = loop.add_signal_handler

    async def register(self, adapter):
        nonlocal registry
        registry = self
        if adapter.channel_id == "channel-telegram":
            split = adapter._split_message
            adapter._split_message = lambda text, **kwargs: (
                text.splitlines() if text.startswith("task notice") else split(text, **kwargs))
        if adapter.channel_id == "channel-web" and (gate := getattr(self, "outbound_gate", None)) is not None:
            original_wait = gate.wait

            async def wait(caller):
                if caller == "channel-telegram.outbox.worker" or (
                        boundary == "outbox_stop" and caller == "channel-telegram.sendMessage" and outbox_attempt.get()):
                    outbox_waiting.set()
                for channel, operation in {"lark": "send", "telegram": "sendMessage"}.items():
                    if caller == f"channel-{channel}.{operation}":
                        platform_waiting[channel].set()
                if (event := direct_waiting.get(asyncio.current_task().get_name())) is not None:
                    event.set()
                await original_wait(caller)

            gate.wait = wait
        if boundary == "before_adapters":
            await halt()
        await original_register(self, adapter)

    async def deliver(self, envelope, **kwargs):
        await original_deliver(self, envelope, **kwargs)
        if not self._started and envelope.payload.get("text") == "replay0":
            with (root / "replay.times").open("a") as output:
                output.write(f"{time.monotonic()}\n")
    async def let_adapters_run():
        async with asyncio.timeout(5 * time_scale()):
            for event in platform_waiting.values():
                await event.wait()

    async def bus_start(self):
        # start() holds the journal lock across replay. Answer delivery records progress with that same lock, so
        # the already-running outbound loops can finish the replay only after start() returns it.
        await original_bus_start(self)
        if boundary in {"replay", "after_replay"}:
            async with asyncio.timeout(8 * time_scale()):
                await replay_settled.wait()
            await halt()

    async def scheduler_start(self):
        await original_scheduler_start(self)
        if boundary == "services":
            async with asyncio.timeout(8 * time_scale()):
                await replay_settled.wait()
            await halt()
        if boundary == "outbox_stop":
            async with asyncio.timeout(5 * time_scale()):
                await outbox_waiting.wait()
            await halt()
        if boundary == "inbound":
            await let_adapters_run()
            lark_inbound.set()
            telegram_inbound.set()
            for channel, chat in CHATS.items():
                channel_id = f"channel-{channel}"
                target = NotifyTarget(TargetKind.CHAT, chat)
                card = card_actions.Card("post_card")
                calls = {
                    "notify": registry.notify(channel_id, chat, "notify"),
                    "notify_outcome": registry.notify_outcome(channel_id, chat, "notify_outcome"),
                    "post": registry.post(channel_id, target, "post", reply_to="123"),
                    "post_card": registry.post_card(channel_id, target, card, reply_to="123"),
                    "edit": registry.edit(channel_id, target, "123", "edit"),
                    "edit_card": registry.edit_card(channel_id, target, "123", card_actions.Card("edit_card")),
                }
                for method, call in calls.items():
                    background.add(asyncio.create_task(call, name=f"{channel}-{method}"))
            async with asyncio.timeout(5 * time_scale()):
                for event in reply_queued.values():
                    await event.wait()
                for event in direct_waiting.values():
                    await event.wait()
            before_handlers.update(open=registry.outbound_gate.is_open,
                                   writes={channel: list(messages) for channel, messages in writes.items()})
        if boundary == "fallback":
            await let_adapters_run()
            async with asyncio.timeout(5 * time_scale()):
                await sent_all.wait()

    async def http_start(self):
        nonlocal server
        await original_http_start(self)
        server = self
        if boundary == "cost_hold":
            assert getattr(cost_holds, "_poster", None) == registry.post
            (root / "http.ready").write_text("ready\n")

    async def mark_sent(row_id, external_id, **kwargs):
        await original_mark_sent(row_id, external_id, **kwargs)
        outbox_sent.set()

    async def recover_cost_questions(**kwargs):
        if boundary == "inbound":
            # The early installation uses signal.signal. The running-state add_signal_handler set is still empty.
            assert signal.getsignal(signal.SIGINT) not in (signal.SIG_DFL, signal.SIG_IGN, None)
            assert signal.getsignal(signal.SIGTERM) not in (signal.SIG_DFL, signal.SIG_IGN, None)
            assert registry.outbound_gate.is_open
            for channel, chat in CHATS.items():
                assert (await registry.notify(f"channel-{channel}", chat, "cost-recovery"))[0]
        else:
            await original_cost_recovery(**kwargs)

    def settle_soon(self, ids):
        settlement = original_settle_soon(self, ids)
        settled_ids.update(ids)
        if seeded_replay_ids <= settled_ids and all({"replay0", "replay1"} <= set(messages) for messages in writes.values()):
            replay_settled.set()
        return settlement

    def receive(self, envelope):
        channel = envelope.source.channel
        if boundary != "inbound" or channel not in CHATS or envelope.payload.get("text") != "hello":
            return original_receive(self, envelope)

        async def reply():
            await self._bus.publish(MessageEnvelope.create(
                source=self.agent_address, target=envelope.source, message_type=MessageType.AGENT_REPLY,
                payload={"text": "inbound"}, correlation_id=envelope.correlation_id,
                metadata={"reply_route": {"chat_id": CHATS[channel]}},
            ))
            reply_queued[channel].set()

        background.add(asyncio.create_task(reply()))
        return True

    send_notice = task_notice_delivery.send

    async def hold_after_send(envelope, post):
        receipt = await send_notice(envelope, post)
        if notice_returned and envelope.message_type is MessageType.CHAT_NOTICE:
            assert receipt.success
            ready({})
            await asyncio.Future()
        return receipt

    async def publish_notice():
        assert notice_channel in CHATS
        async with asyncio.timeout(8 * time_scale()):
            await replay_settled.wait()
        channel_id = f"channel-{notice_channel}"
        notice = Notice(NotifyChannel(notice_channel), NotifyTarget(TargetKind.CHAT, CHATS[notice_channel]),
                        "task notice\nlast part" if notice_channel == "telegram" else "task notice", channel_id)
        await registry._bus.publish(MessageEnvelope.create(
            source=manager_address("manager"), target=channel_address(notice_channel, channel_id),
            message_type=MessageType.CHAT_NOTICE, payload=notice.payload(),
        ))

    async def normal_ready():
        async with asyncio.timeout(8 * time_scale()):
            if boundary != "notice_restart":
                await sent_all.wait()
            if boundary == "outbox":
                await outbox_sent.wait()
            if boundary in {"normal", "inbound", "outbox", "notice_restart"}:
                while MessageJournal(root / ".local" / "agent-bus").undelivered():
                    await asyncio.sleep(0.01)
        # Check handler registration and actual transport receipts independently.
        gate = getattr(registry, "outbound_gate", None)
        assert handlers == {signal.SIGINT, signal.SIGTERM}
        state = gate.status() if gate is not None else {"open": True, "fallback_count": 0}
        state["opened_at"] = opened_at
        if boundary == "inbound":
            await asyncio.gather(*background)
            state["before_handlers"] = before_handlers
        if boundary == "fallback":
            port = server._server.sockets[0].getsockname()[1]
            headers = {"Authorization": f"Bearer {server._operator_token}"}
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", headers=headers, trust_env=False) as client:
                for name in ("health", "status"):
                    response = await client.post(f"/api/v1/system/{name}", json={})
                    response.raise_for_status()
                    state[name] = response.json()["result"]
        ready(state)

    def install(sig, callback, *args):
        original_handler(sig, callback, *args)
        handlers.add(sig)
        # The degraded listener installs handlers before a registry exists. The running replacement is later.
        if sig == signal.SIGTERM and registry is not None and boundary == "settled":
            # The replay already settled. Ready once the running handlers are installed, with no further send.
            gate = getattr(registry, "outbound_gate", None)
            ready({
                "open": bool(gate is not None and gate.is_open),
                "fallback_count": gate.status()["fallback_count"] if gate is not None else 0,
                "opened_at": opened_at,
                "writes": {channel: list(messages) for channel, messages in writes.items()},
            })
        elif sig == signal.SIGTERM and registry is not None and notice_channel:
            asyncio.create_task(publish_notice())
        elif (sig == signal.SIGTERM and registry is not None
                and boundary in {"normal", "inbound", "fallback", "outbox", "notice_restart"}):
            asyncio.create_task(normal_ready())

    real_gate = serve.OutboundStartupGate

    def make_gate():
        gate = real_gate(timeout=0.05) if boundary == "fallback" else real_gate()
        original_release = gate.release

        def release(*args, **kwargs):
            nonlocal opened_at
            original_release(*args, **kwargs)
            if opened_at is None and gate.is_open:
                opened_at = time.monotonic()

        gate.release = release
        created_gates.append(gate)
        return gate

    original_check_database = serve.self_check.check_database
    original_wait_for_database = serve._wait_for_database
    original_ensure_schema = db_module.ensure_schema
    original_dashboard_target = gate_service.dashboard_target

    async def ensure_schema(pool):
        await original_ensure_schema(pool)
        if boundary == "cost_hold":
            await pool.execute(
                "INSERT INTO cost_holds(scope, scope_ref, reason, pushes) "
                "VALUES ('schedule', 'sched-blocked', 'unanswered', 3)")

    async def dashboard_target():
        if boundary != "cost_hold":
            return await original_dashboard_target()
        from looper.agents.task_notice import NotifyChannel

        return gate_service.GateChat(
            NotifyChannel.LARK, NotifyTarget(TargetKind.CHAT, CHATS["lark"]), channel_id="channel-lark")

    async def check_database(dsn):
        nonlocal database_failed
        if boundary in {"before_gate", "outbox_stop"}:
            ready({"open": False, "writes": {channel: [] for channel in CHATS}})
            await asyncio.Future()
        if boundary == "fallback" and not database_failed:
            database_failed = True
            return serve.self_check.database_failure_check(
                dsn, ConnectionRefusedError(111, "Connection refused"))
        return await original_check_database(dsn)

    async def wait_for_database(dsn, state, stop):
        if boundary != "fallback":
            return await original_wait_for_database(dsn, state, stop)
        async with asyncio.timeout(5 * time_scale()):
            while not created_gates:
                await asyncio.sleep(0)
        # This stand-in is the waiter. Production degraded start does not wait on the gate.
        await created_gates[0].wait("channel-degraded.send")
        return True

    ops = ops_config.load(ops_config.Flags(runtime_root=root, config=root / ops_config.FILE))
    with ExitStack() as stack:
        for patcher in (
            patch.object(serve, "OutboundStartupGate", make_gate),
            patch.object(serve.self_check, "check_database", check_database),
            patch.object(serve, "_wait_for_database", wait_for_database),
            patch.object(db_module, "ensure_schema", ensure_schema),
            patch.object(gate_service, "dashboard_target", dashboard_target),
            patch.object(serve.ChannelRegistry, "register", register),
            patch.object(serve.AgentHTTPServer, "start", http_start),
            patch.object(serve, "_enabled_bot_rows", AsyncMock(return_value=bots)),
            patch.object(serve, "_lark_adapter", lark_adapter),
            patch.object(serve, "_advisory_startup_checks", AsyncMock()),
            patch.object(components, "prepare_loaded_manifest", AsyncMock()),
            patch.object(profile_registry, "register_found_runtimes", AsyncMock(return_value=[])),
            patch.object(HTTPXRequest, "do_request", telegram_request),
            patch.object(task_notice_delivery, "send", hold_after_send),
            patch.object(channel_outbox, "mark_sent", mark_sent),
            patch.object(cost_holds, "resume_unanswered_questions", recover_cost_questions),
            patch.object(MessageBus, "start", bus_start),
            patch.object(MessageBus, "_deliver", deliver),
            patch.object(MessageBus, "settle_soon", settle_soon),
            patch.object(ManagerAgent, "_receive", receive),
            patch.object(serve.Scheduler, "start", scheduler_start),
            patch.object(loop, "add_signal_handler", install),
        ):
            stack.enter_context(patcher)
        if notice_in_flight and notice_channel == "lark":
            stack.enter_context(patch.object(lark_cli, "run_json", cli_send))
        await serve._run_agent_system(ops=ops, runtime_root=root, work_dir=root,
                                      claude_bin="missing-test-cli", skip_backup=True)


if __name__ == "__main__":
    import logging

    logging.basicConfig(level=logging.INFO)
    asyncio.run(child(Path(sys.argv[1]), sys.argv[2]))
