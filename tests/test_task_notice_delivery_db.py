"""Task end notices on the Manager → queue → channel path; no real chat is contacted."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import chat_settings, completion_events, proactive_delivery as delivery, turn_metrics
from looper.agents.bus import MessageBus
from looper.agents.channels.allowlist import SenderAllowlist
from looper.agents.channels.base import DeliveryReceipt
from looper.agents.channels.lark import LarkChannelAdapter
from looper.agents.channels.outbound import OutboxSource
from looper.agents.channels.telegram import TelegramChannelAdapter
from looper.agents.message import MANAGER_ADDRESS, TASK_ROUTER_ADDRESS, MessageEnvelope, MessageType
from looper.agents.task_notice import Notice, NotifyChannel, NotifyTarget, TargetKind
from looper.agents.tiers.manager import ManagerAgent, ManagerConfig
from looper.db import chat, projects, tasks
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
DAY = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)
NIGHT = DAY.replace(hour=23)


async def prepare(pool, tmp_path, monkeypatch, channel="lark", group=False, status="completed", now=DAY,
                  channel_id=None):
    target = NotifyTarget(TargetKind.CHAT if group or channel == "telegram" else TargetKind.USER,
                          "4242" if channel == "telegram" else "oc_team" if group else "ou_requester",
                          mention="ou_requester" if group and channel != "telegram" else None, group=group)
    channel_id = channel_id or f"channel-{channel}"
    project = await projects.create_project(name="notice-test", work_dir=str(tmp_path), pool=pool)
    await tasks.create_task(task_id="task-notice", requirement="Synthetic task", project_id=project["id"],
                            work_dir=str(tmp_path), origin_channel_id=channel_id, **target.columns(),
                            origin_reply_route={"chat_id": "oc_direct"}, pool=pool)
    monkeypatch.setattr(chat_settings, "_timezone", "UTC")
    real_decide = delivery.decide
    monkeypatch.setattr(delivery, "decide", lambda *a, **kw: real_decide(*a, **kw, now=now))
    text = ("✅ 任务完成" if status == "completed" else "❌ 任务失败") + " · example\n原文 *code*\n/#tasks/task-notice"
    notice = Notice(NotifyChannel(channel), target, text, channel_id=channel_id)
    bus = MessageBus(runtime_root=tmp_path)
    manager = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path)
    manager._bus = bus
    status_envelope = MessageEnvelope.create(source=TASK_ROUTER_ADDRESS, target=MANAGER_ADDRESS,
        message_type=MessageType.GOAL_STATUS, payload={"task_id": "task-notice", "status": status,
                                                    "summary": "Synthetic result", "notice": notice.payload()},
        correlation_id="notice-correlation", metadata={"origin_channel_id": channel_id})
    await manager._handle_goal_status(status_envelope)
    queued = bus.get_queue(channel_id).get_nowait()
    await bus.shutdown()
    if channel == "telegram":
        adapter = TelegramChannelAdapter(bot_token="0:synthetic",
                                         allowlist=SenderAllowlist(channel_id, frozenset()))
        sender = AsyncMock(return_value=DeliveryReceipt(channel, True))
        monkeypatch.setattr(adapter, "_send_answer", sender)
    else:
        adapter = LarkChannelAdapter(runtime_root=tmp_path, channel_type=channel,
                                    allowlist=SenderAllowlist(channel_id, frozenset()))
        sender = AsyncMock(return_value=DeliveryReceipt(channel, True))
        monkeypatch.setattr(adapter, "_send_notice", sender)
    return adapter, sender, notice, queued, status_envelope


@pytest.mark.parametrize("channel,group,status", [
    ("telegram", False, "completed"), ("telegram", True, "failed"),
    ("lark", False, "failed"), ("lark", True, "completed"), ("lark_bot", False, "completed"),
])
def test_off_keeps_exact_envelope_and_channel_calls(tmp_path, monkeypatch, channel, group, status):
    async def check(pool):
        adapter, sender, notice, queued, _ = await prepare(pool, tmp_path, monkeypatch, channel, group, status)
        decide = AsyncMock(side_effect=RuntimeError("off must not decide"))
        monkeypatch.setattr(delivery, "decide", decide)
        assert queued.payload == notice.payload()
        assert queued.metadata == {"origin_channel_id": notice.channel_id,
                                   "proactive": {"source": "task_notice", "source_ref": "task-notice", "manager_id": "manager"}}
        assert (await adapter.deliver(queued)).success
        decide.assert_not_awaited()
        [call] = sender.await_args_list
        assert call.args == (int(notice.target.id) if channel == "telegram" else notice.target, notice.text)
        if channel == "telegram":
            # The answer call also names the message (per part) and its outbox source for the outbound gateway,
            # which stays inert while it is off.
            assert set(call.kwargs) == {"message_id", "source"} and call.kwargs["source"] is OutboxSource.NOTICE
            assert call.kwargs["message_id"].startswith(queued.message_id)
        else:
            assert call.kwargs == {}
        [row] = await pool.fetch("SELECT * FROM proactive_deliveries")
        assert row["body"] == notice.text and row["decision"] is None
    run_db(check, monkeypatch)


@pytest.mark.parametrize("channel,group,status", [
    ("telegram", False, "completed"), ("lark", False, "failed"), ("lark_bot", True, "completed"),
])
def test_on_sends_same_notice_and_records_normal_urgency(tmp_path, monkeypatch, channel, group, status):
    async def check(pool):
        chat_settings.set_delivery_enabled(True)
        adapter, sender, notice, queued, _ = await prepare(pool, tmp_path, monkeypatch, channel, group, status)
        assert (await adapter.deliver(queued)).success
        assert sender.await_args.args == (int(notice.target.id) if channel == "telegram" else notice.target, notice.text)
        row = await pool.fetchrow("SELECT * FROM proactive_deliveries")
        assert (row["source"], row["urgency"], row["chat_kind"], row["channel_id"], row["chat"],
                row["task_id"], row["decision"], row["counted"], row["outcome"], row["sent_at"] is not None) == (
            "task_notice", "normal", "group" if group else "direct", notice.channel_id, notice.target.id,
            "task-notice", "send", not group, "sent", True)
    run_db(check, monkeypatch)


@pytest.mark.parametrize("channel", ["lark", "lark_bot", "telegram"])
@pytest.mark.parametrize("metrics_enabled,delivery_enabled", [(True, True), (True, False),
                                                             (False, True), (False, False)])
def test_outbound_metrics_share_the_notice_decision(tmp_path, monkeypatch, channel, metrics_enabled, delivery_enabled):
    async def check(pool):
        monkeypatch.setattr(chat_settings, "_metrics_enabled", metrics_enabled)
        chat_settings.set_delivery_enabled(delivery_enabled)
        adapter, sender, notice, queued, status = await prepare(pool, tmp_path, monkeypatch, channel=channel)
        sender.return_value = DeliveryReceipt(channel, True, external_id="synthetic-receipt")

        async def subscribe(channel_id, settle=True):
            yield queued

        adapter._bus = SimpleNamespace(subscribe=subscribe, settle_soon=lambda ids: None, runtime_root=tmp_path)
        adapter._running = True
        await adapter._outbound_loop()
        await asyncio.gather(*turn_metrics._pending)
        sender.assert_awaited_once()
        assert sender.await_args.args == (int(notice.target.id) if channel == "telegram" else notice.target, notice.text)
        rows = await pool.fetch("SELECT * FROM proactive_deliveries")
        assert len(rows) == 1
        if rows:
            [row] = rows
            assert row["dedupe_key"] == (f"task_notice:{status.message_id}" if delivery_enabled else queued.message_id)
            assert row["outcome"] == "sent" and row["external_id"] == "synthetic-receipt"
            assert row["sent_at"] is not None
            assert row["decision"] == ("send" if delivery_enabled else None)
            assert row["counted"] == (True if delivery_enabled else None)
            assert row["task_id"] == ("task-notice" if delivery_enabled else None)
    run_db(check, monkeypatch)


@pytest.mark.parametrize("over_cap", [False, True])
def test_on_defers_without_channel_calls_at_night_or_cap(tmp_path, monkeypatch, over_cap):
    async def check(pool):
        chat_settings.set_delivery_enabled(True)
        adapter, sender, notice, queued, _ = await prepare(pool, tmp_path, monkeypatch, now=DAY if over_cap else NIGHT)
        if over_cap:
            for n in range(5):
                await delivery.decide(delivery.Delivery(delivery.DeliveryKind.TASK_NOTICE, delivery.Urgency.NORMAL,
                                                       delivery.ChatKind.DIRECT), dedupe_key=f"earlier:{n}",
                                      channel_id=notice.channel_id, chat=notice.target.id, last_user_message_at=None)
        await adapter.deliver(queued)
        sender.assert_not_awaited()
        row = await pool.fetchrow("SELECT * FROM proactive_deliveries WHERE task_id = 'task-notice'")
        assert (row["decision"], row["reason"], row["digest_date"], row["sent_at"]) == (
            "digest", "daily_cap" if over_cap else "quiet_hours", (NIGHT + timedelta(days=1)).date(), None)
    run_db(check, monkeypatch)


@pytest.mark.parametrize("same_chat", [False, True])
def test_recent_user_reply_only_bypasses_quiet_hours_for_its_chat(tmp_path, monkeypatch, same_chat):
    async def check(pool):
        chat_settings.set_delivery_enabled(True)
        adapter, sender, _, queued, _ = await prepare(pool, tmp_path, monkeypatch, now=NIGHT)
        session = "lark:oc_direct" if same_chat else "lark:oc_other"
        await chat.save_message(session_id=session, message_id="user-message", role="user", content="Synthetic")
        await pool.execute("UPDATE chat_messages SET created_at = $1", NIGHT - timedelta(minutes=1))
        await adapter.deliver(queued)
        assert sender.await_count == int(same_chat)
        row = await pool.fetchrow("SELECT * FROM proactive_deliveries")
        assert (row["reason"], row["counted"]) == ("recent_reply" if same_chat else "quiet_hours", False)
    run_db(check, monkeypatch)


@pytest.mark.parametrize("session", [
    "channel-lark-2:oc_direct#manager-beta",  # the chat has since moved to another Manager
    "channel-lark-3:oc_direct#manager-beta",  # another bot's chat must not give this bot a grace period
])
def test_recent_reply_follows_the_bot_and_chat_across_manager_routing(tmp_path, monkeypatch, session):
    async def check(pool):
        chat_settings.set_delivery_enabled(True)
        adapter, sender, _, queued, _ = await prepare(pool, tmp_path, monkeypatch, now=NIGHT,
                                                      channel_id="channel-lark-2")
        await chat.save_message(session_id=session, message_id="routed-user-message", role="user", content="Synthetic")
        await pool.execute("UPDATE chat_messages SET created_at = $1", NIGHT - timedelta(minutes=1))
        await adapter.deliver(queued)
        same_bot = session == "channel-lark-2:oc_direct#manager-beta"
        assert sender.await_count == int(same_bot)
        row = await pool.fetchrow("SELECT * FROM proactive_deliveries")
        assert row["reason"] == ("recent_reply" if same_bot else "quiet_hours")
    run_db(check, monkeypatch)


def test_failed_send_reuses_decision_on_completion_fallback(tmp_path, monkeypatch):
    async def check(pool):
        chat_settings.set_delivery_enabled(True)
        adapter, sender, _, queued, status = await prepare(pool, tmp_path, monkeypatch)
        sender.return_value = DeliveryReceipt("lark", False, error="synthetic refusal")
        assert not (await adapter.deliver(queued)).success
        assert await pool.fetchval("SELECT sent_at FROM proactive_deliveries") is None
        event = dict(await pool.fetchrow("SELECT * FROM manager_events"))
        bus = SimpleNamespace(publish=AsyncMock())
        await completion_events._send_notice(bus, event)
        fallback = bus.publish.await_args.args[0]
        sender.return_value = DeliveryReceipt("lark", True)
        assert (await adapter.deliver(fallback)).success
        rows = await pool.fetch("SELECT * FROM proactive_deliveries")
        assert len(rows) == 1 and rows[0]["sent_at"] is not None
        assert rows[0]["dedupe_key"] == f"task_notice:{status.message_id}"
    run_db(check, monkeypatch)


def test_completion_reply_and_other_chat_notices_do_not_use_task_delivery(tmp_path, monkeypatch):
    async def check(pool):
        adapter, sender, _, queued, _ = await prepare(pool, tmp_path, monkeypatch)
        chat_settings.set_delivery_enabled(True)
        decide = AsyncMock(side_effect=RuntimeError("unmarked notice"))
        monkeypatch.setattr(delivery, "decide", decide)
        event = dict(await pool.fetchrow("SELECT * FROM manager_events"))
        bus = SimpleNamespace(publish=AsyncMock())
        await completion_events._send_reply(bus, MANAGER_ADDRESS, [event], "Synthetic completion", None)
        assert (await adapter.deliver(bus.publish.await_args.args[0])).success
        assert (await adapter.deliver(queued)).success
        assert sender.await_count == 2
        decide.assert_not_awaited()
        rows = await pool.fetch("SELECT source, body, decision FROM proactive_deliveries ORDER BY id")
        assert [tuple(row) for row in rows] == [
            ("completion", "Synthetic completion", None), ("task_notice", queued.payload["text"], None)]
    run_db(check, monkeypatch)


def test_drop_never_calls_channel_and_failed_receipt_record_does_not_resend(tmp_path, monkeypatch):
    async def check(pool):
        from looper.db import proactive_deliveries

        chat_settings.set_delivery_enabled(True)
        adapter, sender, _, queued, _ = await prepare(pool, tmp_path, monkeypatch)
        real_deliver = delivery.deliver
        monkeypatch.setattr(delivery, "deliver", lambda *args: delivery.Decision(delivery.Outcome.DROP,
                                                                                delivery.Reason.SILENT))
        await adapter.deliver(queued)
        sender.assert_not_awaited()
        assert await pool.fetchval("SELECT decision FROM proactive_deliveries") == "drop"
        await pool.execute("DELETE FROM proactive_deliveries")
        monkeypatch.setattr(delivery, "deliver", real_deliver)
        monkeypatch.setattr(proactive_deliveries, "record_receipt",
                            AsyncMock(side_effect=RuntimeError("synthetic outage")))
        assert (await adapter.deliver(queued)).success
        sender.assert_awaited_once()
    run_db(check, monkeypatch)


def test_decision_failure_still_sends_original_notice(tmp_path, monkeypatch):
    async def check(pool):
        chat_settings.set_delivery_enabled(True)
        adapter, sender, notice, queued, _ = await prepare(pool, tmp_path, monkeypatch)
        monkeypatch.setattr(delivery, "decide", AsyncMock(side_effect=RuntimeError("synthetic outage")))
        assert (await adapter.deliver(queued)).success
        assert sender.await_args.args == (notice.target, notice.text)
    run_db(check, monkeypatch)


@pytest.mark.parametrize("outcome,length,sent,total", [
    (None, 1000, 0, 0),
    ("delivered_full", 36000, 9, 9),
    ("delivered_partial", 45000, 10, 12),
    ("delivery_failed", 1201, 0, 1),
    ("not_applicable", 1201, 0, 1),
])
def test_long_result_notice_preserves_rehearsal_j_byte_equality_and_fact_line(
        tmp_path, monkeypatch, outcome, length, sent, total):
    """Build expected envelopes literally from fixture inputs and compare whole-text UTF-8 bytes.

    For full body delivery, the completion notice already carries the delivery receipt line
    so the long-result fact insertion must stay outside the compared whole-text bytes; any
    insertion inside breaks exact equality and leaves zero matches.
    """
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from looper.agents import body_delivery, completion_events
    from looper.agents.delivery_state import DeliveryState, PartOutcome, user_visible
    from looper.agents.message import TASK_ROUTER_ADDRESS, MessageEnvelope, MessageType, planner_address
    from looper.agents.tiers.manager import ManagerAgent, ManagerConfig
    from looper.agents.tiers.task import Task, TaskRouter
    from looper.db import task_delivery, tasks

    notice = "Report"
    title = " ".join(notice.split())
    claim = "delivered the complete document"
    base = "" if outcome == "delivered_full" else "https://dashboard.example.com"
    body = "x" * length
    switched = "failed" if outcome == "delivery_failed" else "completed"

    def literal_fact(link):
        if outcome == "delivered_partial":
            return f"结果共 {length} 个字符，正文已送达第 {sent}/{total} 部分，其余见任务页：{link}"
        if outcome == "delivery_failed":
            return f"结果共 {length} 个字符，正文未能送达，全文见任务页：{link}"
        return f"结果共 {length} 个字符，没有随这条消息发送，完整文本在任务页：{link}"

    async def check(pool):
        await pool.execute("INSERT INTO projects (id, name) VALUES ('p', 'Project')")
        manager = ManagerAgent(config=ManagerConfig(work_dir=tmp_path, dashboard_url=base), runtime_root=tmp_path)
        manager._bus = AsyncMock()
        manager._web_thread_reply = AsyncMock()
        monkeypatch.setattr(completion_events, "record_web_end", AsyncMock(return_value=None))
        router = TaskRouter(runtime_root=tmp_path, dashboard_url=base)
        router._bus = AsyncMock()
        for channel in ("lark", "web"):
            task_id = f"result-{channel}"
            await tasks.create_task(
                task_id=task_id, requirement=notice, project_id="p", status="running", title=notice,
                origin_channel_id=f"channel-{channel}", chat_id="oc_results" if channel == "lark" else None,
                chat_kind="chat" if channel == "lark" else None, origin_thread="thread" if channel == "web" else None)
            await pool.execute("""
                INSERT INTO task_steps (id, task_id, step_index, instruction, status, result)
                VALUES ($1, $2, 1, 'Write the report', 'verified', jsonb_build_object('summary', $3::text))
                """, f"step-{channel}", task_id, body)
            assert len((await task_delivery.load_delivery_inputs(task_id))["summary"]) == length
            record = None
            if outcome == "not_applicable":
                record = body_delivery._record(body, run_no=1, state=DeliveryState.NOT_APPLICABLE)
                assert await task_delivery.write_delivery(task_id, record.to_json())
            else:
                send = AsyncMock(return_value=PartOutcome.UNCERTAIN if outcome == "delivery_failed" else PartOutcome.SENT)
                agent = SimpleNamespace(_task_id=task_id, _run_no=1, _body_sender=send)
                final_in = f"{notice}\n## Delivered\n{claim}" if outcome == "delivered_full" else "Summary."
                result = await body_delivery.prepare(agent, SimpleNamespace(final_summary=final_in))
                record = result.record
                if outcome is None:
                    assert not send.await_count
                else:
                    assert record.state.value == outcome
                    assert (record.parts_sent, record.parts_total) == (sent, total)
                    parts = [call.args[0] for call in send.await_args_list if call.args[0].startswith("(")]
                    assert parts == [
                        f"({index + 1}/{sent}) {body[index * 4000:(index + 1) * 4000]}" for index in range(sent)
                    ]

            summary_text = (
                user_visible(f"{notice}\n## Delivered\n{claim}", record)
                if outcome == "delivered_full" and record is not None
                else "Summary."
            )
            router._tasks[task_id] = Task.from_row(task_id, await tasks.get_task(task_id))
            await router._handle_planner_status(MessageEnvelope.create(
                source=planner_address(task_id), target=TASK_ROUTER_ADDRESS, message_type=MessageType.GOAL_STATUS,
                payload={"task_id": task_id, "status": switched, "run_no": 1, "summary": summary_text},
                metadata={"origin_channel_id": f"channel-{channel}"}))
            event = router._bus.publish.await_args.args[0]
            link_url = f"{base}/#tasks/{task_id}"
            if channel == "lark":
                if outcome == "delivered_full":
                    receipt = f"Delivered {len(body)} characters in {sent} parts."
                    expected = (
                        f"✅ 任务完成 · {title}\n{notice}\n{receipt}\n## Delivered\n{claim}\n"
                        f"[{link_url}]({link_url})"
                    ).encode("utf-8")
                else:
                    md_link = f"[{link_url}]({link_url})"
                    line = "" if outcome is None else f"{literal_fact(md_link)}\n规划者的说明：\n"
                    prefix = "❌ 任务失败" if switched == "failed" else "✅ 任务完成"
                    expected = f"{prefix} · {title}\n{line}Summary.\n{md_link}".encode("utf-8")
                actual = [call.args[0].payload["notice"]["text"].encode("utf-8")
                          for call in router._bus.publish.await_args_list
                          if call.args[0].payload.get("task_id") == task_id]
            else:
                await manager._handle_goal_status(event)
                if outcome == "delivered_full":
                    receipt = f"Delivered {len(body)} characters in {sent} parts."
                    expected = f"任务「{notice}」已完成：{notice}\n{receipt}\n## Delivered\n{claim}".encode("utf-8")
                else:
                    prefix = f"任务「{notice}」失败：" if switched == "failed" else f"任务「{notice}」已完成："
                    line = "" if outcome is None else f"\n{literal_fact(link_url)}\n规划者的说明："
                    expected = f"{prefix}Summary.{line}".encode("utf-8")
                actual = [call.args[2].encode("utf-8") for call in manager._web_thread_reply.await_args_list]
            matched = [msg for msg in actual if msg == expected]
            assert len(matched) == 1
            assert actual == [expected]

    run_db(check, monkeypatch)


def test_notice_requires_a_sentence_for_each_delivery_state_at_import(monkeypatch):
    import importlib.util
    import sys
    from enum import StrEnum

    from looper.agents import delivery_state, task_notice

    values = {state.name: state.value for state in delivery_state.DeliveryState}
    values["NEW_STATE"] = "new_state"
    monkeypatch.setattr(delivery_state, "DeliveryState", StrEnum("DeliveryState", values))
    spec = importlib.util.spec_from_file_location("looper.agents._test_notice_import", task_notice.__file__)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    with pytest.raises(RuntimeError, match="Missing long-result notice sentences.*new_state"):
        spec.loader.exec_module(module)


@pytest.mark.parametrize("same_run", [True, False])
def test_long_result_fact_ignores_another_runs_body_or_receipt(monkeypatch, same_run):
    from looper.agents import body_delivery, task_notice
    from looper.agents.delivery_state import DeliveryState
    from looper.db import task_delivery, tasks

    async def check(pool):
        await pool.execute("INSERT INTO projects (id, name) VALUES ('p', 'Project')")
        await tasks.create_task(task_id="fact-task", requirement="Report", project_id="p")
        await pool.execute("""
            INSERT INTO task_steps (id, task_id, step_index, instruction, status, result)
            VALUES ('fact-step', 'fact-task', 1, 'Write', 'verified',
                    jsonb_build_object('summary', repeat('x', 1201)))
            """)
        old = body_delivery._record("y" * 1201, run_no=1, state=DeliveryState.DELIVERED_FULL)
        assert await task_delivery.write_delivery("fact-task", old.to_json())
        text = await task_notice.annotate_long_result("Result", "fact-task", expected_run_no=1 if same_run else 2,
                                                      link=None, lead=None)
        if same_run:
            assert text == "Result\n结果共 1201 个字符，没有随这条消息发送，完整文本在 Looper 任务页（fact-task）。"
        else:
            assert text == "Result"

    run_db(check, monkeypatch)
