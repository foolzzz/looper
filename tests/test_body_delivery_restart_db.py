"""Run ownership across PostgreSQL task restarts."""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from looper.agents import body_delivery
from looper.agents.delivery_state import PartOutcome
from looper.agents.tiers.planner import PlanStep, PlannerAgent, TaskPlan
from looper.db import task_delivery, tasks
from tests.db_support import run_db


TASK = "body-task"
BODY = "x" * 4001


async def seed(pool):
    await pool.execute("INSERT INTO projects (id, name) VALUES ('p', 'Project')")
    await tasks.create_task(task_id=TASK, requirement="Write the report", project_id="p", status="failed",
                            origin_channel_id="channel-telegram", chat_id="7", chat_kind="chat")
    await pool.execute("""
        INSERT INTO task_steps (id, task_id, step_index, instruction, status, result)
        VALUES ('step', $1, 1, 'Write the report', 'verified', jsonb_build_object('summary', $2::text))
        """, TASK, BODY)


@asynccontextmanager
async def started(runtime_root):
    agent = PlannerAgent(task_id=TASK, runtime_root=runtime_root)
    agent._message_loop = AsyncMock()
    agent._supervise_loop = AsyncMock()
    agent._idle_loop = AsyncMock()
    agent._body_sender = AsyncMock(return_value=PartOutcome.SENT)
    row = await tasks.get_task(TASK)
    await agent.start(AsyncMock(), run_no=row["run_no"])
    try:
        yield agent
    finally:
        await agent.stop()


def plan():
    return TaskPlan("plan", "", "Write the report", "", steps=[
        PlanStep("step", 1, "Write the report", status="verified", result={"summary": BODY}),
    ])


async def restart(conn, *, keep_steps, expected_status=None):
    assert await tasks.reset_task_for_restart(TASK, keep_steps=keep_steps, expected_status=expected_status,
                                              pool=conn, notify=False)
    row = await conn.fetchrow("SELECT run_no, delivery, result_summary FROM tasks WHERE id = $1", TASK)
    assert (row["run_no"], row["delivery"], row["result_summary"]) == (2, None, None)
    assert await conn.fetchval("SELECT count(*) FROM task_steps WHERE task_id = $1", TASK) == int(keep_steps)


def test_old_planner_cannot_start_body_delivery_after_restart(tmp_path, monkeypatch):
    async def check(pool):
        claim = AsyncMock(wraps=task_delivery.write_delivery)
        monkeypatch.setattr(task_delivery, "write_delivery", claim)
        async with started(tmp_path) as old:
            await restart(pool, keep_steps=True)
            assert (await body_delivery.prepare(old, plan())).blocked
            old._body_sender.assert_not_awaited()
            claim.assert_not_awaited()
            assert (await pool.fetchrow("SELECT delivery FROM tasks WHERE id = $1", TASK))["delivery"] is None
        async with started(tmp_path) as new:
            assert not (await body_delivery.prepare(new, plan())).blocked
            assert new._body_sender.await_count
            assert all(f":{TASK}:2:" in call.kwargs["key"] for call in new._body_sender.await_args_list)

    run_db(check, monkeypatch, setup=seed)


def race(tmp_path, monkeypatch, *, keep_steps):
    async def check(pool):
        arrived, release = asyncio.Event(), asyncio.Event()
        read = task_delivery.load_delivery_inputs

        async def paused(*args):
            snapshot = await read(*args)
            arrived.set()
            await release.wait()
            return snapshot

        monkeypatch.setattr(task_delivery, "load_delivery_inputs", paused)
        async with pool.acquire() as other, started(tmp_path) as agent:
            pending = asyncio.create_task(body_delivery.prepare(agent, plan()))
            try:
                async with asyncio.timeout(5):
                    await arrived.wait()
                    await restart(other, keep_steps=keep_steps, expected_status="failed")
            finally:
                release.set()
                prepared = await pending
            assert prepared.blocked
            agent._body_sender.assert_not_awaited()
            row = await pool.fetchrow("SELECT delivery, result_summary FROM tasks WHERE id = $1", TASK)
            assert row["delivery"] is None
            assert row["result_summary"] is None

    run_db(check, monkeypatch, setup=seed)


def test_restart_between_body_and_run_reads_cannot_claim_old_body_as_new(tmp_path, monkeypatch):
    race(tmp_path, monkeypatch, keep_steps=True)


@pytest.mark.parametrize("expected_status", [None, "failed"])
def test_start_over_does_not_use_deleted_steps_from_memory(tmp_path, monkeypatch, expected_status):
    async def check(pool):
        async with started(tmp_path) as old:
            await restart(pool, keep_steps=False, expected_status=expected_status)
            assert (await body_delivery.prepare(old, plan())).blocked
            old._body_sender.assert_not_awaited()
        async with started(tmp_path) as new:
            prepared = await body_delivery.prepare(new, plan())
            assert prepared.record is None
            assert not prepared.blocked
            new._body_sender.assert_not_awaited()

    run_db(check, monkeypatch, setup=seed)


def test_start_over_between_body_and_run_reads_drops_deleted_body(tmp_path, monkeypatch):
    race(tmp_path, monkeypatch, keep_steps=False)


def test_invalid_startup_run_cannot_own_a_stored_body(tmp_path, monkeypatch):
    async def check(pool):
        await pool.execute("UPDATE tasks SET run_no = 0 WHERE id = $1", TASK)
        with pytest.raises(ValueError, match=TASK):
            async with started(tmp_path):
                pass
        row = await pool.fetchrow("SELECT run_no, delivery, result_summary FROM tasks WHERE id = $1", TASK)
        assert (row["run_no"], row["delivery"], row["result_summary"]) == (0, None, None)

    run_db(check, monkeypatch, setup=seed)


@pytest.mark.parametrize("expected_status", [None, "failed"])
def test_start_over_rolls_back_step_deletion_when_run_update_fails(monkeypatch, expected_status):
    import asyncpg

    async def check(pool):
        await pool.execute("""
            ALTER TABLE tasks ADD CHECK (run_no = 1)
            """)
        with pytest.raises(asyncpg.CheckViolationError):
            await tasks.reset_task_for_restart(TASK, expected_status=expected_status, notify=False)
        snapshot = await task_delivery.load_delivery_inputs(TASK)
        assert (snapshot["run_no"], snapshot["summary"]) == (1, BODY)

    run_db(check, monkeypatch, setup=seed, fresh=True)


def test_restart_after_body_claim_stops_stale_channel_dispatch(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from looper.agents.channels import outbound
    from looper.agents.channels.allowlist import SenderAllowlist
    from looper.agents.channels.registry import ChannelRegistry
    from looper.agents.channels.telegram import TelegramChannelAdapter
    from looper.agents.channels.telegram_request import TelegramOutboxTransport

    async def check(pool):
        arrival, release = asyncio.Event(), asyncio.Event()
        write = task_delivery.write_delivery

        async def after_claim(*args, **kwargs):
            result = await write(*args, **kwargs)
            if not arrival.is_set():
                assert result
                arrival.set()
                await release.wait()
            return result

        monkeypatch.setattr(task_delivery, "write_delivery", after_claim)
        platform = AsyncMock(return_value=SimpleNamespace(message_id=1))
        adapter = TelegramChannelAdapter(bot_token="0:synthetic",
                                         allowlist=SenderAllowlist("channel-telegram", frozenset()))
        adapter._app = SimpleNamespace(bot=SimpleNamespace(send_message=platform))
        gateway = outbound.Gateway(adapter.channel_id)
        outbox = adapter._channel_outbox = outbound.Outbox(
            adapter.channel_id, TelegramOutboxTransport(lambda: adapter._app.bot), gateway,
            protocol=outbound.OutboundProtocol.TELEGRAM)
        async with started(tmp_path) as old:
            old._body_sender = None
            registry = old._channels = ChannelRegistry(AsyncMock())
            registry._channels["channel-telegram"] = adapter
            pending = asyncio.create_task(body_delivery.prepare(old, plan()))
            try:
                async with asyncio.timeout(5):
                    await arrival.wait()
                    async with pool.acquire() as other:
                        await restart(other, keep_steps=True, expected_status="failed")
                    release.set()
                    assert (await pending).blocked
            finally:
                release.set()
                await pending
                await outbox.stop()
                await gateway.stop()
            platform.assert_not_awaited()
            assert not await pool.fetchval("SELECT count(*) FROM channel_outbox WHERE state IN ('pending', 'sending')")

    run_db(check, monkeypatch, setup=seed)


@pytest.mark.parametrize("route", ["telegram", "lark-outbox", "lark-direct", "lark-gateway", "web"])
def test_stale_body_cannot_enqueue_or_direct_post_after_restart(tmp_path, monkeypatch, route):
    import subprocess
    from types import SimpleNamespace

    from looper.agents import chat_settings
    from looper.agents.channels.allowlist import SenderAllowlist
    from looper.agents.channels import lark_cli, outbound
    from looper.agents.channels.lark import LarkChannelAdapter
    from looper.agents.channels.lark_transport import CliTransport
    from looper.agents.channels.registry import ChannelRegistry
    from looper.agents.channels.telegram import TelegramChannelAdapter
    from looper.agents.channels.telegram_request import TelegramOutboxTransport
    from looper.agents.channels.web import WebChannelAdapter
    from looper.agents.task_notice import NotifyTarget, TargetKind
    from looper.db import channel_outbox

    async def check(pool):
        arrival, release = asyncio.Event(), asyncio.Event()
        platform = AsyncMock(return_value="message")
        popen_calls: list[tuple] = []
        outbox = gateway = None
        monkeypatch.setattr(chat_settings, "_outbound_enabled", route.endswith(("outbox", "gateway")))

        async def pause():
            if not arrival.is_set():
                arrival.set()
                await release.wait()

        if route == "telegram":
            platform.return_value = SimpleNamespace(message_id=1)
            adapter = TelegramChannelAdapter(bot_token="0:synthetic",
                                             allowlist=SenderAllowlist("channel-telegram", frozenset()))
            adapter._app = SimpleNamespace(bot=SimpleNamespace(send_message=platform))
            gateway = outbound.Gateway(adapter.channel_id)
            outbox = adapter._channel_outbox = outbound.Outbox(
                adapter.channel_id, TelegramOutboxTransport(lambda: adapter._app.bot), gateway,
                protocol=outbound.OutboundProtocol.TELEGRAM)
            target = NotifyTarget(TargetKind.CHAT, "7")
        elif route == "lark-outbox":
            inner = SimpleNamespace(send=platform, reply=platform)
            adapter = LarkChannelAdapter(allowlist=SenderAllowlist("channel-lark", frozenset()),
                                         runtime_root=tmp_path, transport=inner)
            outbox, gateway = adapter._channel_outbox, adapter._gateway
            target = NotifyTarget(TargetKind.CHAT, "oc_test")
        elif route.startswith("lark"):
            class FakeProcess:
                returncode = 0

                def communicate(self, timeout=None):
                    return b'{"ok": true, "data": {"message_id": "om_ok"}}', b""

            def fake_popen(*args, **kwargs):
                popen_calls.append(args)
                return FakeProcess()

            monkeypatch.setattr(subprocess, "Popen", fake_popen)
            monkeypatch.setattr(lark_cli, "environment", lambda: {})
            adapter = LarkChannelAdapter(allowlist=SenderAllowlist("channel-lark", frozenset()),
                                         runtime_root=tmp_path, transport=CliTransport())
            outbox, gateway = adapter._channel_outbox, adapter._gateway
            target = NotifyTarget(TargetKind.CHAT, "oc_test")
            if route == "lark-direct":
                adapter._transport.startup_gate = SimpleNamespace(wait=lambda _: pause())
            if route == "lark-gateway":
                adapter._transport.outbox = None
                write = gateway.write

                async def delayed_write(*args, **kwargs):
                    await pause()
                    return await write(*args, **kwargs)

                monkeypatch.setattr(gateway, "write", delayed_write)
        else:
            adapter = WebChannelAdapter(port=18075)
            adapter.outbound_gate = SimpleNamespace(wait=lambda _: pause())
            target = NotifyTarget(TargetKind.WEB_SESSION, "thread")
        if route in ("telegram", "lark-outbox"):
            insert = channel_outbox.insert_or_get

            async def delayed_insert(*args):
                await pause()
                return await insert(*args)

            monkeypatch.setattr(channel_outbox, "insert_or_get", delayed_insert)

        registry = ChannelRegistry(AsyncMock())
        registry._channels[adapter.channel_id] = adapter

        async def submit():
            with outbound.body_post(retry_rejected=False, owner=(TASK, 1)):
                return await registry.post(adapter.channel_id, target, "stale", idempotency_key="stale")

        pending = asyncio.create_task(submit())
        try:
            async with asyncio.timeout(5):
                await arrival.wait()
                async with pool.acquire() as other:
                    await restart(other, keep_steps=True, expected_status="failed")
                release.set()
                assert (await pending).result is outbound.PostOutcome.SUPERSEDED
                if route == "web":
                    assert await pool.fetchval("SELECT count(*) FROM chat_messages WHERE session_id = 'thread'") == 0
                elif route in ("lark-direct", "lark-gateway"):
                    assert popen_calls == []
                else:
                    platform.assert_not_awaited()
                assert await pool.fetchval("SELECT count(*) FROM channel_outbox WHERE state IN ('pending', 'sending')") == 0
                assert (await registry.post(adapter.channel_id, target, "valid", idempotency_key="valid")).success
                if route == "web":
                    assert await pool.fetchval("SELECT count(*) FROM chat_messages WHERE session_id = 'thread'") == 1
                elif route in ("lark-direct", "lark-gateway"):
                    assert len(popen_calls) == 1
                else:
                    assert platform.await_count == 1
        finally:
            release.set()
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            if outbox is not None:
                await outbox.stop()
            if gateway is not None:
                await gateway.stop()

    run_db(check, monkeypatch, setup=seed)


def _receipt_window(tmp_path, monkeypatch, *, saved):
    async def check(pool):
        from looper.agents.delivery_state import idempotency_key

        part = idempotency_key(TASK, 1, 1)
        arrived, release = asyncio.Event(), asyncio.Event()
        keys = []

        async def sender(_text, *, key):
            keys.append(key)
            if key == part and not saved:
                arrived.set()
                await release.wait()
            return PartOutcome.SENT

        persist = task_delivery.write_delivery

        async def write(*args, **kwargs):
            result = await persist(*args, **kwargs)
            if saved and args[1]["parts_sent"] == 1 and not arrived.is_set():
                assert result
                arrived.set()
                await release.wait()
            return result

        monkeypatch.setattr(task_delivery, "write_delivery", write)
        async with started(tmp_path) as old:
            old._body_sender = sender
            pending = asyncio.create_task(body_delivery.prepare(old, plan()))
            try:
                async with asyncio.timeout(5):
                    await arrived.wait()
                    async with pool.acquire() as other:
                        await restart(other, keep_steps=True, expected_status="failed")
                    release.set()
                    assert (await pending).blocked
            finally:
                release.set()
                await pending
            assert keys == [idempotency_key(TASK, 1, "notice"), part]
            assert await task_delivery.read_delivery(TASK) is None

    run_db(check, monkeypatch, setup=seed)


def test_restart_before_body_receipt_write_rejects_stale_success(tmp_path, monkeypatch):
    _receipt_window(tmp_path, monkeypatch, saved=False)


def test_task_restart_between_body_slices_prevents_next_claim(tmp_path, monkeypatch):
    _receipt_window(tmp_path, monkeypatch, saved=True)


@pytest.mark.parametrize("when", ["before_event", "before_write"])
def test_restart_after_final_body_receipt_rejects_old_completion_event(tmp_path, monkeypatch, caplog, when):
    from looper.agents.message import MessageEnvelope, MessageType, TASK_ROUTER_ADDRESS
    from looper.agents.tiers.task import Task, TaskRouter

    async def check(pool):
        router = TaskRouter(runtime_root=tmp_path)
        router._bus = AsyncMock()
        router._finish_workspace = AsyncMock(return_value=None)
        router._teardown_task = AsyncMock()
        router._tasks[TASK] = Task.from_row(TASK, await tasks.get_task(TASK))
        router._tasks[TASK].status = "running"
        caplog.set_level("INFO")
        arrived, release = asyncio.Event(), asyncio.Event()

        write = AsyncMock(wraps=tasks.update_task_status)
        if when == "before_event":
            monkeypatch.setattr(tasks, "update_task_status", write)
        else:

            async def paused(*args, **kwargs):
                arrived.set()
                await release.wait()
                return await write(*args, **kwargs)

            monkeypatch.setattr(tasks, "update_task_status", paused)
        async with started(tmp_path) as old:
            prepared = await body_delivery.prepare(old, plan())
            assert not prepared.blocked
            event = MessageEnvelope.create(
                source=old.agent_address, target=TASK_ROUTER_ADDRESS, message_type=MessageType.GOAL_STATUS,
                payload={"task_id": TASK, "run_no": 1, "status": "completed", "summary": "Old result"})

            async def consume():
                if when == "before_event":
                    arrived.set()
                    await release.wait()
                await router._handle_planner_status(event)

            pending = asyncio.create_task(consume())
            try:
                async with asyncio.timeout(5):
                    await arrived.wait()
                    async with pool.acquire() as other:
                        await restart(other, keep_steps=True, expected_status="failed")
                    release.set()
                    await pending
            finally:
                release.set()
                await pending
        router._finish_workspace.assert_not_awaited()
        router._teardown_task.assert_not_awaited()
        router._bus.publish.assert_not_awaited()
        row = await tasks.get_task(TASK)
        assert row["status"] == "pending"
        assert row["result_summary"] is None
        assert sum("discarded completion" in r.message and TASK in r.message for r in caplog.records) == 1

    run_db(check, monkeypatch, setup=seed)


def test_restart_before_operator_resend_event_prevents_stale_completion(tmp_path, monkeypatch, caplog):
    from looper.agents.message import MessageEnvelope, MessageType, TASK_ROUTER_ADDRESS

    async def check(pool):
        async with started(tmp_path) as old:
            assert not (await body_delivery.prepare(old, plan())).blocked
            old._plan = plan()
            old._plan.status = "executing"
            caplog.set_level("INFO")
            old._complete_plan = AsyncMock()
            record = old._delivery_record
            event = MessageEnvelope.create(
                source=TASK_ROUTER_ADDRESS, target=old.agent_address, message_type=MessageType.SYSTEM_EVENT,
                payload={"type": body_delivery.RESUME_EVENT, "task_id": TASK, "run_no": 1,
                         "body_sha256": record.body_sha256})
            await restart(pool, keep_steps=True, expected_status="failed")
            await old._handle_event(event)
            old._complete_plan.assert_not_awaited()
            assert (await tasks.get_task(TASK))["result_summary"] is None
            assert sum("discarded body resend" in r.message and TASK in r.message for r in caplog.records) == 1

    run_db(check, monkeypatch, setup=seed)


def test_old_completion_cannot_change_the_restarted_run_phase(tmp_path, monkeypatch):
    async def check(pool):
        async with started(tmp_path) as old:
            await restart(pool, keep_steps=True, expected_status="failed")
            await old._send_completed(plan())
            assert (await tasks.get_task(TASK))["phase"] == "pending"
            old._bus.publish.assert_not_awaited()

    run_db(check, monkeypatch, setup=seed)


def test_manager_discards_delayed_completion_after_restart(tmp_path, monkeypatch):
    from looper.agents.message import MANAGER_ADDRESS, TASK_ROUTER_ADDRESS, MessageEnvelope, MessageType
    from looper.agents.tiers.manager import ManagerAgent, ManagerConfig

    async def check(pool):
        manager = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path)
        manager._bus = AsyncMock()
        manager._web_thread_reply = AsyncMock()
        await restart(pool, keep_steps=True, expected_status="failed")
        await manager._handle_goal_status(MessageEnvelope.create(
            source=TASK_ROUTER_ADDRESS, target=MANAGER_ADDRESS, message_type=MessageType.GOAL_STATUS,
            payload={"task_id": TASK, "run_no": 1, "goal_id": "goal", "status": "completed", "summary": "Old result"},
            metadata={"origin_thread": "thread"}))
        manager._web_thread_reply.assert_not_awaited()
        assert "goal" not in manager._goal_snapshots

    run_db(check, monkeypatch, setup=seed)


@pytest.mark.parametrize("keep_steps", [True, False])
def test_operator_resend_after_restart_requires_current_run_body(tmp_path, monkeypatch, keep_steps):
    from uuid import uuid4

    from looper.agents.channels.base import PostReceipt
    from looper.agents.ops import ErrorCode, OpError
    from looper.agents.v1_domains import task_body_delivery
    from looper.db import channel_outbox

    async def check(pool):
        old = await channel_outbox.insert_or_get({
            "channel_id": "channel-telegram", "idempotency_key": f"body:{TASK}:1:1", "kind": "send",
            "chat": "7", "body": {"text": "stale"}, "source": "post", "task_id": TASK, "run_no": 1,
        })
        token = uuid4()
        assert await channel_outbox.mark_sending(old["id"], claim_token=token)
        await channel_outbox.mark_failed(old["id"], "rejected", "denied", claim_token=token)
        await restart(pool, keep_steps=keep_steps, expected_status="failed")
        registry = AsyncMock()
        registry.post.return_value = PostReceipt(True)
        monkeypatch.setattr(body_delivery, "channels", registry)
        args = {"task_id": TASK}
        with pytest.raises(OpError) as refused:
            await task_body_delivery.run(None, None, args, None, {})
        assert refused.value.code == ErrorCode.INVALID
        registry.post.assert_not_awaited()
        assert (await channel_outbox.get(old["id"]))["state"] == "failed"
        if keep_steps:
            record = body_delivery._record(BODY, run_no=2, parts_sent=1, chars_sent=4000,
                                           failed_part=2, failed_message="part:2", notice_sent=True)
            assert await task_delivery.write_delivery(TASK, record.to_json())
            result = await task_body_delivery.run(None, None, args, None, {})
            assert result["state"] == "delivered_full"
            assert registry.post.await_args_list[0].kwargs["idempotency_key"] == f"body:{TASK}:2:2"
            assert all(f":{TASK}:2:" in call.kwargs["idempotency_key"] for call in registry.post.await_args_list)

    run_db(check, monkeypatch, setup=seed)


@pytest.mark.parametrize("keep_steps", [True, False])
@pytest.mark.parametrize("when", ["before_snapshot", "before_claim"])
def test_restart_between_operator_resend_reads_rejects_stale_request(monkeypatch, keep_steps, when):
    from looper.agents.ops import ErrorCode, OpError
    from looper.agents.v1_domains import task_body_delivery

    async def check(pool):
        failed = body_delivery._record(BODY, run_no=1, failed_part=1, failed_message="part:1", notice_sent=True)
        assert await task_delivery.write_delivery(TASK, failed.to_json())
        registry = AsyncMock()
        monkeypatch.setattr(body_delivery, "channels", registry)
        arrived, release = asyncio.Event(), asyncio.Event()
        method = "load_delivery_inputs" if when == "before_snapshot" else "write_delivery"
        original = getattr(task_delivery, method)

        async def paused(*args, **kwargs):
            arrived.set()
            await release.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(task_delivery, method, paused)
        pending = asyncio.create_task(task_body_delivery.run(None, None, {"task_id": TASK}, None, {}))
        try:
            async with asyncio.timeout(5):
                await arrived.wait()
                async with pool.acquire() as other:
                    await restart(other, keep_steps=keep_steps, expected_status="failed")
                release.set()
                with pytest.raises(OpError) as stale:
                    await pending
                assert stale.value.code == ErrorCode.CONFLICT
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)
        registry.post.assert_not_awaited()
        assert await task_delivery.read_delivery(TASK) is None

    run_db(check, monkeypatch, setup=seed)


@pytest.mark.parametrize("unavailable", ["not_applicable", "wrong_hash", "short", "untargeted"])
def test_operator_resend_requires_an_applicable_delivery_snapshot(monkeypatch, unavailable):
    from looper.agents.delivery_state import DeliveryState

    async def check(pool):
        body = "x" * 1000 if unavailable == "short" else BODY
        if unavailable == "short":
            await pool.execute("UPDATE task_steps SET result=jsonb_build_object('summary', $1::text)", body)
        if unavailable == "untargeted":
            await pool.execute("UPDATE tasks SET chat_id=NULL, chat_kind=NULL WHERE id=$1", TASK)
        stored = "different body" if unavailable == "wrong_hash" else body
        state = DeliveryState.NOT_APPLICABLE if unavailable == "not_applicable" else DeliveryState.DELIVERY_FAILED
        assert await task_delivery.write_delivery(TASK, body_delivery._record(stored, run_no=1, state=state).to_json())
        monkeypatch.setattr(body_delivery, "_pause", AsyncMock())
        registry = AsyncMock()
        monkeypatch.setattr(body_delivery, "channels", registry)
        with pytest.raises(ValueError, match="no body registered"):
            await body_delivery.resend_missing(TASK)
        registry.post.assert_not_awaited()

    run_db(check, monkeypatch, setup=seed)


def test_restart_during_completion_settles_atomically_and_blocks_stale_recovery(tmp_path, monkeypatch, caplog):
    from looper.agents.message import MessageEnvelope, MessageType, TASK_ROUTER_ADDRESS
    from looper.agents.tiers import planner as planner_module
    from looper.db import plans

    async def check(pool):
        await pool.execute("UPDATE tasks SET status = 'running', phase = 'executing' WHERE id = $1", TASK)
        initial = TaskPlan("plan-1", "goal-1", "Write the report", str(tmp_path), status="executing", run_no=1,
                           steps=[PlanStep("step", 1, "Write the report", status="verified",
                                           result={"summary": "short"})])
        await plans.save(TASK, plan=initial.row(), pool=pool)
        caplog.set_level("INFO")

        # Barrier between completion preparation (where plan completion used to be written)
        # and checking/settling the run in the database.
        before_settle, after_restart = asyncio.Event(), asyncio.Event()
        real_settle = planner_module.settle_completion

        async def paused_settle(*args, **kwargs):
            if not before_settle.is_set():
                before_settle.set()
                await after_restart.wait()
            return await real_settle(*args, **kwargs)

        monkeypatch.setattr(planner_module, "settle_completion", paused_settle)

        async with started(tmp_path) as old:
            old._activity = AsyncMock()
            old._remove_workspaces = AsyncMock()
            old._vault_closeout = AsyncMock()
            old._process_record = AsyncMock(return_value=None)
            completing = TaskPlan("plan-1", "goal-1", "Write the report", str(tmp_path), status="executing",
                                  final_summary="old run report", run_no=1,
                                  steps=[PlanStep("step", 1, "Write the report", status="verified",
                                                  result={"summary": "short"})])
            pending = asyncio.create_task(old._complete_plan(completing))
            try:
                async with asyncio.timeout(5):
                    await before_settle.wait()
                    # Nothing was written to task_plans yet while waiting at the settlement boundary.
                    mid_plan = await pool.fetchrow("SELECT status, final_summary, run_no FROM task_plans WHERE task_id = $1", TASK)
                    assert mid_plan["status"] == "executing"
                    assert mid_plan["final_summary"] == ""
                    async with pool.acquire() as other:
                        await restart(other, keep_steps=True)
                    after_restart.set()
                    await pending
            finally:
                after_restart.set()
                await pending

            row = await pool.fetchrow("SELECT status, phase, result_summary, run_no FROM tasks WHERE id = $1", TASK)
            assert (row["status"], row["phase"], row["result_summary"], row["run_no"]) == ("pending", "pending", None, 2)
            plan_row = await pool.fetchrow("SELECT status, final_summary, run_no FROM task_plans WHERE task_id = $1", TASK)
            assert plan_row["status"] == "executing"
            assert plan_row["final_summary"] == ""
            assert plan_row["run_no"] == 1
            old._bus.publish.assert_not_awaited()
            assert sum("discarded completion" in r.message and TASK in r.message for r in caplog.records) == 1

        # Recovery must never treat an old run's completed plan row as finished for run 2.
        await pool.execute(
            "UPDATE task_plans SET status = 'completed', final_summary = 'old run report', run_no = 1 WHERE task_id = $1",
            TASK,
        )
        async with started(tmp_path) as recovered:
            recovered._activity = AsyncMock()
            recovered._vault_closeout = AsyncMock()
            recovered._process_record = AsyncMock(return_value=None)
            await recovered._load_plan(plans.STATUSES)
            assert recovered._plan is not None
            assert (recovered._plan.status, recovered._plan.run_no) == ("completed", 1)
            await recovered._resume(MessageEnvelope.create(
                source=TASK_ROUTER_ADDRESS, target=recovered.agent_address,
                message_type=MessageType.TASK_RESUME, payload={"task_id": TASK},
            ))
            assert recovered._bus.publish.await_count == 1
            sent = recovered._bus.publish.await_args.args[0]
            assert sent.payload["status"] == "failed"
            assert "run 1" in sent.payload["summary"] and "run 2" in sent.payload["summary"]

        # Positive settlement on run 2 writes tasks, task_plans (with run_no=2) and emits one completion event.
        await pool.execute("UPDATE tasks SET status = 'running', phase = 'executing' WHERE id = $1", TASK)
        async with started(tmp_path) as current:
            current._activity = AsyncMock()
            current._remove_workspaces = AsyncMock()
            current._vault_closeout = AsyncMock()
            current._process_record = AsyncMock(return_value=None)
            fresh_plan = TaskPlan("plan-2", "goal-1", "Write the report", str(tmp_path), status="executing",
                                  final_summary="new run report", run_no=2,
                                  steps=[PlanStep("step", 1, "Write the report", status="verified",
                                                  result={"summary": "short"})])
            await current._complete_plan(fresh_plan)
            row = await pool.fetchrow("SELECT status, phase, result_summary, run_no FROM tasks WHERE id = $1", TASK)
            assert (row["status"], row["phase"], row["result_summary"], row["run_no"]) == (
                "completed", "completed", "new run report\nDelivered 4001 characters in 2 parts.", 2)
            plan_row = await pool.fetchrow("SELECT status, final_summary, run_no FROM task_plans WHERE task_id = $1", TASK)
            assert (plan_row["status"], plan_row["final_summary"], plan_row["run_no"]) == (
                "completed", "new run report", 2)
            assert current._bus.publish.await_count == 1
            assert current._bus.publish.await_args.args[0].payload["status"] == "completed"

    run_db(check, monkeypatch, setup=seed)


@pytest.mark.parametrize("start_outcome", ["raises", "succeeds"])
def test_stop_during_planner_start_wins_over_workspace_failed_and_assign(tmp_path, monkeypatch, start_outcome):
    from looper.agents.message import MessageEnvelope, MessageType, TASK_ROUTER_ADDRESS
    from looper.agents.tiers.task import Task, TaskRouter

    async def check(pool):
        await pool.execute("UPDATE tasks SET status = 'pending', phase = 'pending' WHERE id = $1", TASK)
        router = TaskRouter(runtime_root=tmp_path)
        router._bus = AsyncMock()
        router._bus.drain_queue = AsyncMock(return_value=[])
        task = Task.from_row(TASK, await tasks.get_task(TASK))
        router._tasks[TASK] = task

        entered_start, release_start = asyncio.Event(), asyncio.Event()
        real_start = PlannerAgent.start

        async def paused_start(self, bus, *, run_no):
            entered_start.set()
            await release_start.wait()
            if start_outcome == "raises":
                raise RuntimeError("planner start boom")
            self._message_loop = AsyncMock()
            self._supervise_loop = AsyncMock()
            self._idle_loop = AsyncMock()
            await real_start(self, bus, run_no=run_no)

        monkeypatch.setattr(PlannerAgent, "start", paused_start)
        envelope = MessageEnvelope.create(
            source=TASK_ROUTER_ADDRESS, target=TASK_ROUTER_ADDRESS, message_type=MessageType.TASK_REQUEST,
            payload={"requirement": task.requirement, "goal_id": task.goal_id,
                     "work_dir": str(tmp_path), "project_id": task.project_id},
        )
        assign = asyncio.create_task(router._assign_task(task, envelope))
        try:
            async with asyncio.timeout(5):
                await entered_start.wait()
                await router._handle_stop(MessageEnvelope.create(
                    source=TASK_ROUTER_ADDRESS, target=TASK_ROUTER_ADDRESS,
                    message_type=MessageType.TASK_STOP, payload={"task_id": TASK},
                ))
                assert task.status == "stopped"
                release_start.set()
                await assign
        finally:
            release_start.set()
            await asyncio.gather(assign, return_exceptions=True)

        assert task.status == "stopped"
        assert (await tasks.get_task(TASK))["status"] == "stopped"
        assert TASK not in router._planners
        published_types = [call.args[0].message_type for call in router._bus.publish.await_args_list]
        assert MessageType.GOAL_STATUS not in published_types
        assert MessageType.TASK_REQUEST not in published_types

    run_db(check, monkeypatch, setup=seed)


def test_cancelled_error_during_planner_start_removes_planner_from_router(tmp_path, monkeypatch):
    from looper.agents.message import MessageEnvelope, MessageType, TASK_ROUTER_ADDRESS
    from looper.agents.tiers.task import Task, TaskRouter

    async def check(pool):
        await pool.execute("UPDATE tasks SET status = 'pending', phase = 'pending' WHERE id = $1", TASK)
        router = TaskRouter(runtime_root=tmp_path)
        router._bus = AsyncMock()
        router._bus.drain_queue = AsyncMock(return_value=[])
        task = Task.from_row(TASK, await tasks.get_task(TASK))
        router._tasks[TASK] = task

        entered_start, never_set = asyncio.Event(), asyncio.Event()
        stops = AsyncMock()
        monkeypatch.setattr(PlannerAgent, "stop", stops)

        async def paused_start(self, bus, *, run_no):
            entered_start.set()
            await never_set.wait()

        monkeypatch.setattr(PlannerAgent, "start", paused_start)
        envelope = MessageEnvelope.create(
            source=TASK_ROUTER_ADDRESS, target=TASK_ROUTER_ADDRESS, message_type=MessageType.TASK_REQUEST,
            payload={"requirement": task.requirement, "goal_id": task.goal_id,
                     "work_dir": str(tmp_path), "project_id": task.project_id},
        )
        assign = asyncio.create_task(router._assign_task(task, envelope))
        async with asyncio.timeout(5):
            await entered_start.wait()
            assert TASK in router._planners
            assign.cancel()
            with pytest.raises(asyncio.CancelledError):
                await assign

        assert TASK not in router._planners
        stops.reset_mock()
        await router.stop()
        stops.assert_not_awaited()

    run_db(check, monkeypatch, setup=seed)


def test_delivery_budget_persists_and_surfaces_in_task_detail_and_outbox_wait_db(monkeypatch):
    """Persisted delivery budget surfaces consistently on task_detail, and Outbox.send respects body_deadline."""
    from datetime import datetime, timezone
    import time
    from types import SimpleNamespace
    from looper.agents import projects
    from looper.agents.channels import outbound
    from looper.agents.delivery_state import DeliveryRecord, DeliveryState, delivery_retry_after_seconds

    async def check(pool):
        started = datetime.now(timezone.utc)
        in_progress = DeliveryRecord(
            state=DeliveryState.DELIVERY_FAILED,
            parts_sent=1, parts_total=3, chars_sent=4000, chars_total=len(BODY),
            failed_part=None, run_no=1, body_sha256=body_delivery.body_digest(BODY),
            inflight="part:2",
            started_at=started.isoformat(), budget_seconds=120.0, wind_down_seconds=20.0,
        )
        assert await task_delivery.write_delivery(TASK, in_progress.to_json())
        detail = await projects.task_detail(TASK)
        delivery_view = detail["delivery"]
        assert delivery_view["state"] == "delivery_failed"
        assert delivery_view["in_progress"] is True
        assert delivery_view["budget_seconds"] == 120.0
        assert delivery_view["wind_down_seconds"] == 20.0
        assert delivery_view["budget_exhausted"] is False
        expected_remaining = delivery_retry_after_seconds(in_progress)
        assert delivery_view["remaining_seconds"] is not None
        assert abs(delivery_view["remaining_seconds"] - expected_remaining) <= 1

        # Outbox.send bounds its receipt wait to body_deadline instead of waiting the full SEND_WAIT_SECONDS.
        never_finishes = asyncio.Event()

        async def slow_send(**body):
            await never_finishes.wait()
            return "late"

        gw = outbound.Gateway("channel-lark")
        box = outbound.Outbox("channel-lark", SimpleNamespace(send=slow_send, reply=slow_send), gw)
        try:
            t0 = time.monotonic()
            with outbound.body_post(retry_rejected=False, owner=(TASK, 1), deadline=t0 + 0.15):
                receipt = await box.send("send", "7", {"text": "bounded"}, None,
                                         "budget-bound-1", "post", require_persistence=True)
            elapsed = time.monotonic() - t0
            assert not receipt.success
            assert receipt.result is outbound.PostOutcome.UNKNOWN
            assert elapsed < 2.0
        finally:
            never_finishes.set()
            await box.stop()
            await gw.stop()

    run_db(check, monkeypatch, setup=seed)


def test_rolled_back_completion_settlement_emits_failed_not_completed_db(tmp_path, monkeypatch):
    """If completion settlement rolls back, Planner emits failed instead of completed and leaves plan executing."""
    from looper.agents.tiers import planner as planner_mod
    from looper.db import plans

    async def check(pool):
        await pool.execute("UPDATE tasks SET status = 'running', phase = 'executing' WHERE id = $1", TASK)
        initial = TaskPlan("plan-rb", "goal-1", "Write the report", str(tmp_path), status="executing", run_no=1,
                           steps=[PlanStep("step", 1, "Write the report", status="verified",
                                           result={"summary": "short"})])
        await plans.save(TASK, plan=initial.row(), pool=pool)

        async def broken_settle(*args, **kwargs):
            raise RuntimeError("synthetic settlement rollback")

        monkeypatch.setattr(planner_mod, "settle_completion", broken_settle)
        async with started(tmp_path) as agent:
            agent._activity = AsyncMock()
            agent._remove_workspaces = AsyncMock()
            agent._vault_closeout = AsyncMock()
            agent._process_record = AsyncMock(return_value=None)
            plan = TaskPlan("plan-rb", "goal-1", "Write the report", str(tmp_path), status="executing",
                            final_summary="real report", run_no=1,
                            steps=[PlanStep("step", 1, "Write the report", status="verified",
                                            result={"summary": "short"})])
            await agent._complete_plan(plan)
            assert agent._bus.publish.await_count == 1
            sent = agent._bus.publish.await_args.args[0]
            assert sent.payload["status"] == "failed"
            assert "RuntimeError" in sent.payload["summary"]
            plan_row = await pool.fetchrow("SELECT status, final_summary FROM task_plans WHERE task_id = $1", TASK)
            assert plan_row["status"] == "executing"
            assert plan_row["final_summary"] == ""

    run_db(check, monkeypatch, setup=seed)


def test_task_plans_run_no_migration_backfills_and_null_plan_recovers_as_missing_db(tmp_path, monkeypatch, caplog):
    """Upgrading backfills task_plans.run_no from tasks.run_no; a still-NULL row logs once and loads as no plan."""
    from looper.db import connection
    from looper.db.migrations import task_plans_run_no

    async def check(pool):
        await pool.execute("UPDATE tasks SET run_no = 3 WHERE id = $1", TASK)
        await pool.execute("""
            DELETE FROM schema_migrations WHERE name = 'task_plans_run_no';
            ALTER TABLE task_plans DROP COLUMN run_no;
            """)
        await pool.execute(
            "INSERT INTO task_plans (task_id, plan_id, status, final_summary) VALUES ($1, 'plan-pre', 'executing', '')",
            TASK,
        )
        async with pool.acquire() as conn:
            assert await task_plans_run_no.pending(conn) is True
            await connection.ensure_schema(conn)
            assert await task_plans_run_no.pending(conn) is False
        assert await pool.fetchval("SELECT run_no FROM task_plans WHERE task_id = $1", TASK) == 3

        # Simulate a still-NULL run_no row: recovery logs once and behaves as if there were no saved plan.
        await pool.execute("UPDATE task_plans SET run_no = NULL WHERE task_id = $1", TASK)
        caplog.set_level("WARNING", logger="looper.agents.tiers.planner")
        async with started(tmp_path) as agent:
            assert agent._plan is None
            assert sum("has no run number" in r.message for r in caplog.records) == 1

    run_db(check, monkeypatch, setup=seed, migrate=True)
