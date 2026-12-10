"""A long stored step summary is delivered by code, in parts, or the task does not complete."""

from __future__ import annotations

import asyncio
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from looper.agents import body_delivery
from looper.agents.body_delivery import deliver
from looper.agents.delivery_state import (
    DeliveryState,
    PartOutcome,
    body_slices,
    idempotency_key,
    prefixed,
    user_visible,
)
from looper.agents.task_notice import web_end_text
from looper.agents.tiers import planner
from looper.db import migrations, step_check_runs

PART = re.compile(r"^\((\d+)/(\d+)\) ")
CLAIM = "delivered the complete document"


class _Stopped(Exception):
    pass


def _agent(tmp_path, monkeypatch, *, stored=True):
    agent = planner.PlannerAgent(task_id="task-body", runtime_root=tmp_path)
    from looper.db import task_delivery

    agent._run_no = 1
    monkeypatch.setattr(body_delivery, "_pause", AsyncMock())
    if stored:
        async def snapshot(_task_id):
            record = getattr(agent, "_delivery_record", None)
            row = getattr(agent, "_task_row", None) or {"chat_id": "7", "chat_kind": "chat"}
            return {**row, "run_no": 1, "summary": body_delivery.step_summary(agent._plan),
                    "delivery": record.to_json() if record else None}

        monkeypatch.setattr(task_delivery, "load_delivery_inputs", snapshot)
    agent._bus = SimpleNamespace(publish=AsyncMock())
    agent._save = AsyncMock()
    agent._activity = AsyncMock()
    agent._remove_workspaces = AsyncMock()
    agent._vault_closeout = AsyncMock()
    agent._process_record = AsyncMock(return_value=None)
    monkeypatch.setattr(planner, "update_task_phase", AsyncMock())
    monkeypatch.setattr(planner, "settle_completion", AsyncMock(return_value=True))
    monkeypatch.setattr(step_check_runs, "list_runs", AsyncMock(return_value=[]))
    return agent


def _plan(body: str, *, final: str = "", status: str = "executing"):
    step = planner.PlanStep(
        "step-1", 1, "Write the document.", status="verified",
        result={"status": "completed", "summary": body},
    )
    return planner.TaskPlan(
        "plan-1", "goal-1", "Write the document.", "work",
        steps=[step], final_summary=final, status=status,
    )


def _parts(sent):
    return [(text, key) for text, key in sent if PART.match(text)]


async def _send_all(sent, *, fail_at: str | None = None, uncertain_at: str | None = None):
    inflight = {"now": 0, "max": 0}

    async def sender(text, *, key):
        inflight["now"] += 1
        inflight["max"] = max(inflight["max"], inflight["now"])
        sent.append((text, key))
        inflight["now"] -= 1
        if fail_at is not None and key.endswith(fail_at):
            return PartOutcome.FAILED
        if uncertain_at is not None and key.endswith(uncertain_at):
            return PartOutcome.UNCERTAIN
        return PartOutcome.SENT

    return sender, inflight


def test_thirty_six_thousand_characters_deliver_nine_parts_and_full_state():
    async def main():
        body = "x" * 36000
        sent: list[tuple[str, str]] = []
        sender, inflight = await _send_all(sent)
        agent = SimpleNamespace(_task_id="task-body", _delivery_record=None)
        final = "## Delivered\nWe delivered the complete document.\n\n## How to use\nRead it."
        record = await deliver(agent, body, sender, final_text=final, run_no=1)
        assert record.state is DeliveryState.DELIVERED_FULL
        assert (record.parts_sent, record.parts_total, record.chars_sent, record.chars_total) == (9, 9, 36000, 36000)
        assert record.failed_part is None
        assert record.to_json()["state"] == "delivered_full"
        parts = _parts(sent)
        assert len(parts) == 9 and inflight["max"] == 1
        for index, (text, key) in enumerate(parts, start=1):
            assert text.startswith(f"({index}/9) ")
            assert len(text.split(" ", 1)[1]) == 4000
            assert key == idempotency_key("task-body", 1, index)
            assert 2000 < len(text) <= 4096
        assert sent[-1] == ("Delivered 36000 characters in 9 parts.", idempotency_key("task-body", 1, "line"))
        visible = user_visible(final, record)
        assert "Delivered 36000 characters in 9 parts." in visible
        assert "## Delivered\nWe delivered the complete document." in visible
        assert sent[0][0].startswith("正在发送任务结果")
        assert CLAIM not in sent[0][0]

    asyncio.run(main())


def test_forty_five_thousand_characters_send_ten_parts_and_a_pointer():
    async def main():
        body = "y" * 45000
        sent: list[tuple[str, str]] = []
        sender, _ = await _send_all(sent)
        agent = SimpleNamespace(_task_id="task-body", _delivery_record=None)
        record = await deliver(agent, body, sender, final_text="Notes.", run_no=1)
        assert record.state is DeliveryState.DELIVERED_PARTIAL
        assert (record.parts_sent, record.parts_total) == (10, 12)
        assert (record.chars_sent, record.chars_total) == (40000, 45000)
        parts = _parts(sent)
        assert len(parts) == 10
        assert [text.split(" ", 1)[1] for text, _ in parts] == body_slices(body)
        assert sum(len(text.split(" ", 1)[1]) for text, _ in parts) == 40000
        pointer = "Sent 40000 of 45000 characters. The rest is on the task page."
        assert sent[-1] == (pointer, idempotency_key("task-body", 1, "pointer"))
        shown = user_visible("Notes.", record)
        assert "## Delivered\n" in shown
        assert "Sent 10 of 12 parts (40000 of 45000 characters). The rest is on the task page." in shown

    asyncio.run(main())


def test_part_four_fails_does_not_complete_and_resume_sends_the_rest(tmp_path, monkeypatch):
    async def main():
        agent = _agent(tmp_path, monkeypatch)
        body = "z" * 36000
        first: list[tuple[str, str]] = []

        async def fail_fourth(text, *, key):
            first.append((text, key))
            if key.endswith(":4"):
                return PartOutcome.FAILED
            return PartOutcome.SENT

        agent._body_sender = fail_fourth
        plan = agent._plan = _plan(body, final=f"The worker {CLAIM}.")
        await agent._complete_plan(plan)
        assert plan.status != "completed"
        record = agent._delivery_record
        assert record.state is DeliveryState.DELIVERY_FAILED
        assert record.failed_part == 4
        assert record.failed_message == "part:4"
        assert (record.parts_sent, record.chars_sent) == (3, 12000)
        assert not agent._bus.publish.await_count
        assert first[0][0].startswith("正在发送任务结果")
        assert _parts(first)[0][0].startswith("(1/9) ")
        part_keys = [key.rsplit(":", 1)[-1] for _, key in _parts(first)]
        assert part_keys[:3] == ["1", "2", "3"]
        assert part_keys[3:] == ["4"] * 6

        second: list[tuple[str, str]] = []

        async def resume(text, *, key):
            second.append((text, key))
            return PartOutcome.SENT

        agent._body_sender = resume
        await agent._complete_plan(plan)
        assert plan.status != "completed"
        assert second == []

        await deliver(agent, body, resume, prior=agent._delivery_record, run_no=1, manual=True)
        assert [key.rsplit(":", 1)[-1] for _, key in _parts(second)] == ["4", "5", "6", "7", "8", "9"]
        assert not any(key.endswith((":1", ":2", ":3")) for _, key in second)
        await agent._complete_plan(plan)
        assert plan.status == "completed"
        assert agent._delivery_record.state is DeliveryState.DELIVERED_FULL
        payload = agent._bus.publish.await_args.args[0].payload
        assert payload["body_channel"] is True
        assert "Delivered 36000 characters in 9 parts." in payload["summary"]

    asyncio.run(main())


def test_a_summary_at_most_1000_characters_does_not_send_a_body(tmp_path, monkeypatch):
    async def main():
        agent = _agent(tmp_path, monkeypatch)
        called = False

        async def sender(text, *, key):
            nonlocal called
            called = True
            return PartOutcome.SENT

        agent._body_sender = sender
        plan = agent._plan = _plan("n" * 1000, final="Short result.")
        await agent._complete_plan(plan)
        assert plan.status == "completed"
        assert called is False
        assert getattr(agent, "_delivery_record", None) is None
        payload = agent._bus.publish.await_args.args[0].payload
        assert "body_channel" not in payload
        assert payload["status"] == "completed"
        assert payload["summary"] == "Short result."

    asyncio.run(main())


def test_a_partial_delivery_replaces_the_delivered_section_with_the_typed_statement():
    """English and Chinese rewordings of a complete-delivery claim stay in the other fields.

    The old phrase regex was greedy from the start of a sentence, so it also deleted a quotation that
    contained the phrase. The statement the user sees is the one code writes from the typed state.
    """
    async def main():
        body = "q" * 45000
        sent: list[tuple[str, str]] = []
        sender, _ = await _send_all(sent)
        agent = SimpleNamespace(_task_id="task-body", _delivery_record=None)
        english = "The full write-up has now been provided to you in full."
        chinese = "完整文档已经全部交给你了。"
        final = (f"## Delivered\n{english}\n\n## How to use\n{chinese}\n\n"
                 f"## Verification\n{english}")
        record = await deliver(agent, body, sender, final_text=final, run_no=1)
        assert record.state is DeliveryState.DELIVERED_PARTIAL
        shown = user_visible(final, record)
        statement = ("Sent 10 of 12 parts (40000 of 45000 characters). The rest is on the task page.")
        delivered, _, rest = shown.partition("## How to use")
        assert delivered == f"## Delivered\n{statement}\n\n"
        assert chinese in rest
        assert english in rest
        assert record.to_json()["state"] == "delivered_partial"

    asyncio.run(main())


def test_a_restart_between_parts_does_not_resend_a_delivered_part():
    """A resolved part is not sent again. A crash after the send and before the resolved write leaves the
    part in flight, and that unconfirmed part is not sent again either."""
    async def main():
        body = "r" * 8000
        saved: list = []
        first: list[str] = []

        async def save(record):
            if record.inflight is None and record.parts_sent >= 1:
                raise _Stopped()
            saved.append(record)

        async def sender(text, *, key):
            first.append(key)
            return PartOutcome.SENT

        agent = SimpleNamespace(_task_id="task-restart", _delivery_record=None)
        with pytest.raises(_Stopped):
            await deliver(agent, body, sender, save=save, run_no=1)
        assert idempotency_key("task-restart", 1, 1) in first
        prior = saved[-1]
        assert prior.inflight == "part:1" and prior.parts_sent == 0 and prior.run_no == 1

        second: list[str] = []

        async def again(text, *, key):
            second.append(key)
            return PartOutcome.SENT

        agent._delivery_record = prior
        record = await deliver(agent, body, again, prior=prior, run_no=1)
        assert second == []
        assert record.uncertain is True
        assert record.failed_message == "part:1"

        confirmed = prior.__class__(
            DeliveryState.DELIVERY_FAILED, 1, 2, 4000, len(body), None, 1, False, prior.body_sha256,
        )
        third: list[str] = []

        async def rest(text, *, key):
            third.append(key)
            return PartOutcome.SENT

        finished = await deliver(agent, body, rest, prior=confirmed, run_no=1)
        assert idempotency_key("task-restart", 1, 1) not in third
        assert idempotency_key("task-restart", 1, 2) in third
        assert finished.state is DeliveryState.DELIVERED_FULL
        assert finished.run_no == 1

    asyncio.run(main())


def test_an_uncertain_part_is_not_sent_again(tmp_path, monkeypatch):
    async def main():
        agent = _agent(tmp_path, monkeypatch)
        body = "u" * 12000
        first: list[str] = []

        async def uncertain(text, *, key):
            first.append(key)
            if key.endswith(":2"):
                return PartOutcome.UNCERTAIN
            return PartOutcome.SENT

        agent._body_sender = uncertain
        plan = agent._plan = _plan(body, final="A note.")
        await agent._complete_plan(plan)
        assert plan.status != "completed"
        record = agent._delivery_record
        assert record.state is DeliveryState.DELIVERY_FAILED
        assert record.failed_part is None and record.uncertain is True
        assert record.failed_message == "part:2"
        assert record.chars_sent == 4000
        assert idempotency_key("task-body", 1, 2) in first
        assert idempotency_key("task-body", 1, 3) not in first

        second: list[str] = []

        async def again(text, *, key):
            second.append(key)
            return PartOutcome.SENT

        agent._body_sender = again
        await agent._complete_plan(plan)
        assert plan.status != "completed"
        assert idempotency_key("task-body", 1, 2) not in second
        assert second == []

    asyncio.run(main())


def test_exactly_forty_thousand_characters_is_ten_full_parts():
    assert [len(part) for part in body_slices("m" * 40000)] == [4000] * 10
    assert len(body_slices("m" * 40001)) == 10
    assert sum(map(len, body_slices("m" * 40001))) == 40000


def test_telegram_keeps_a_prefixed_body_part_in_one_message():
    from looper.agents.channels.telegram import TelegramChannelAdapter

    text = prefixed(1, 9, "x" * 4000)
    assert 4000 < len(text) <= 4096
    assert TelegramChannelAdapter._outbound_chunks(TelegramChannelAdapter, text, "body:task:1:1") == [text]
    assert len(TelegramChannelAdapter._split_message(text, max_len=4000)) > 1


def test_a_body_part_is_not_the_web_notice_clip():
    part = prefixed(1, 9, "x" * 4000)
    clipped = web_end_text("completed", "title", part)
    assert len(part) > 2000 and len(clipped) < len(part)
    assert "omitted" in clipped


def test_task_delivery_migration_uses_its_reserved_order():
    found = next(item for item in migrations.discover() if item.name == "task_delivery")
    assert (found.order, found.pending_order) == (2560, 2560)
    assert "delivery JSONB" in found.fresh_ddl
    assert "ADD COLUMN IF NOT EXISTS delivery" in found.fresh_ddl
    assert "not_applicable" in found.fresh_ddl


def _untargeted(**extra):
    row = {"origin_thread": None, "origin_channel_id": None, "chat_id": None, "chat_kind": None,
           "chat_mention": None, "chat_group": None, "client_id": None, "schedule_id": None, "run_no": 1}
    row.update(extra)
    return row


def _no_target_completes(tmp_path, monkeypatch, row):
    async def main():
        agent = _agent(tmp_path, monkeypatch)
        sent: list = []

        async def sender(text, *, key):
            sent.append(key)
            return PartOutcome.SENT

        agent._body_sender = sender
        agent._task_row = row
        plan = agent._plan = _plan("d" * 36000, final="Created without a chat.")
        await agent._complete_plan(plan)
        assert plan.status == "completed"
        assert sent == []
        assert agent._delivery_record.state is DeliveryState.NOT_APPLICABLE
        payload = agent._bus.publish.await_args.args[0].payload
        assert "body_channel" not in payload
        assert payload["summary"] == "Created without a chat."

    asyncio.run(main())


def test_a_dashboard_task_with_no_target_completes(tmp_path, monkeypatch):
    _no_target_completes(tmp_path, monkeypatch, _untargeted())


def test_a_cli_task_with_no_target_completes(tmp_path, monkeypatch):
    """``loopercli task-create`` uses the same create path and stores no chat and no origin thread."""
    _no_target_completes(tmp_path, monkeypatch, _untargeted())


def test_an_http_api_task_with_no_target_completes(tmp_path, monkeypatch):
    _no_target_completes(tmp_path, monkeypatch, _untargeted(client_id="api-client"))


def test_an_untargeted_schedule_task_completes(tmp_path, monkeypatch):
    _no_target_completes(tmp_path, monkeypatch, _untargeted(schedule_id="schedule-1"))


def test_a_new_run_delivers_again_even_when_the_body_is_identical():
    """The user restarted, so this run's result is this run's delivery even when the body matches."""
    async def main():
        from looper.agents.delivery_state import DeliveryRecord, body_digest

        body = "s" * 8000
        sent: list[str] = []

        async def sender(text, *, key):
            sent.append(key)
            return PartOutcome.SENT

        prior = DeliveryRecord(DeliveryState.DELIVERED_FULL, 2, 2, 8000, 8000, None, 1, False, body_digest(body))
        agent = SimpleNamespace(_task_id="task-body", _delivery_record=prior, _run_no=2)
        record = await deliver(agent, body, sender, prior=prior, run_no=2)
        assert record.run_no == 2
        assert record.state is DeliveryState.DELIVERED_FULL
        assert idempotency_key("task-body", 2, 1) in sent
        assert idempotency_key("task-body", 1, 1) not in sent

    asyncio.run(main())


def test_a_failed_send_retries_on_the_outbound_schedule_then_stops(monkeypatch):
    async def main():
        from looper.agents.channels import outbound

        body = "f" * 8000
        calls = {"n": 0}
        delays: list[float] = []
        notes: list[str] = []

        async def sender(text, *, key):
            if key.endswith(":1"):
                calls["n"] += 1
                return PartOutcome.FAILED
            return PartOutcome.SENT

        async def pause(delay):
            delays.append(delay)

        async def note(text):
            notes.append(text)
            return True

        monkeypatch.setattr(outbound.random, "uniform", lambda _low, _high: 1)
        monkeypatch.setattr(body_delivery, "_pause", pause)
        agent = SimpleNamespace(_task_id="task-body", _delivery_record=None, _operator_notice=note)
        record = await deliver(agent, body, sender, run_no=1)
        assert calls["n"] == outbound.MAX_RETRIES + 1
        assert delays == list(outbound.BACKOFF)
        assert record.state is DeliveryState.DELIVERY_FAILED
        assert record.failed_message == "part:1"
        assert len(notes) == 1
        again = await deliver(agent, body, sender, prior=record, run_no=1)
        assert calls["n"] == outbound.MAX_RETRIES + 1
        assert len(notes) == 1
        assert again.state is DeliveryState.DELIVERY_FAILED

    asyncio.run(main())


def test_a_failed_send_then_succeeds_within_the_retry_budget(monkeypatch):
    async def main():
        from looper.agents.channels import outbound

        body = "g" * 4001
        calls = {"n": 0}

        async def sender(text, *, key):
            if key.endswith(":1"):
                calls["n"] += 1
                if calls["n"] < 3:
                    return PartOutcome.FAILED
            return PartOutcome.SENT

        async def pause(_delay):
            return None

        monkeypatch.setattr(body_delivery, "_pause", pause)
        agent = SimpleNamespace(_task_id="task-body", _delivery_record=None)
        record = await deliver(agent, body, sender, run_no=1)
        assert calls["n"] == 3
        assert record.state is DeliveryState.DELIVERED_FULL
        assert outbound.MAX_RETRIES >= 3

    asyncio.run(main())


def test_a_persist_failure_stops_before_the_next_part():
    async def main():
        body = "h" * 8000
        sent: list[str] = []

        async def sender(text, *, key):
            sent.append(key)
            return PartOutcome.SENT

        async def save(record):
            if record.inflight == "part:2":
                raise RuntimeError("disk")

        agent = SimpleNamespace(_task_id="task-body", _delivery_record=None)
        with pytest.raises(RuntimeError):
            await deliver(agent, body, sender, save=save, run_no=1)
        assert idempotency_key("task-body", 1, 2) not in sent

    asyncio.run(main())


def test_a_fence_cut_closes_when_the_markers_fit_and_stays_exact_when_they_do_not():
    import math

    from looper.agents.delivery_state import MAX_PARTS, PART_CHARS

    fenced = "```python\n" + ("x" * 8000)
    slices = body_slices(fenced)
    assert len(slices) == min(math.ceil(len(fenced) / PART_CHARS), MAX_PARTS)
    assert slices[0].endswith("\n```")
    assert slices[1].startswith("```python\n")
    huge = ("`" * 3) + ("a" * 200) + "\n" + ("y" * 8000)
    plain = body_slices(huge)
    # The long opener does not fit on a full next window, so that window stays exact. A short last window can
    # still take the closer and the reopened fence without passing TELEGRAM_LIMIT, and the part count stays exact.
    assert len(plain) == min(math.ceil(len(huge) / PART_CHARS), MAX_PARTS)
    assert len(plain[0]) == PART_CHARS
    assert plain[1].endswith("\n```")
    assert plain[2].startswith("```")


def test_registry_post_marks_every_group_part_and_mentions_only_the_notice(tmp_path, monkeypatch):
    from looper.db import task_delivery

    monkeypatch.setattr(task_delivery, "is_current_run", AsyncMock(return_value=True))
    async def main():
        from looper.agents.bus import MessageBus
        from looper.agents.channels.base import PostReceipt
        from looper.agents.channels.registry import ChannelRegistry

        seen: list[tuple] = []

        class Adapter:
            async def post(self, target, text, *, reply_to=None, idempotency_key=None):
                seen.append((target.mention, target.kind, text, idempotency_key))
                return PostReceipt(True)

        guard = Mock(side_effect=lambda text: text)
        monkeypatch.setattr("looper.agents.channels.registry.for_group", guard)
        registry = ChannelRegistry(MessageBus(runtime_root=tmp_path))
        registry._channels["channel-lark-1"] = Adapter()
        agent = SimpleNamespace(
            _task_id="task-body", _delivery_record=None, _channels=registry,
            _task_row={"origin_thread": None, "origin_channel_id": "channel-lark-1", "run_no": 1,
                       "chat_id": "oc_group", "chat_kind": "chat", "chat_mention": "ou_requester",
                       "chat_group": True},
        )
        record = await deliver(agent, "z" * 4001, body_delivery._production_sender(agent, SimpleNamespace(
            origin_channel_id="channel-lark-1")), final_text="Group result.", run_no=1)
        assert record.state is DeliveryState.DELIVERED_FULL
        assert [call.args[0] for call in guard.call_args_list] == [item[2] for item in seen]
        mentions = [mention for mention, _kind, _text, key in seen]
        assert mentions[0] == "ou_requester"
        assert all(mention is None for mention in mentions[1:])
        assert all(key.startswith("body:task-body:1:") for _m, _k, _t, key in seen)

    asyncio.run(main())


def test_web_delivery_posts_through_the_adapter_with_the_idempotency_key(tmp_path, monkeypatch):
    from looper.db import task_delivery

    monkeypatch.setattr(task_delivery, "is_current_run", AsyncMock(return_value=True))
    async def main():
        from looper.agents.bus import MessageBus
        from looper.agents.channels.base import PostReceipt
        from looper.agents.channels.registry import ChannelRegistry
        from looper.agents.task_notice import TargetKind

        seen: list[tuple] = []

        class Adapter:
            async def post(self, target, text, *, reply_to=None, idempotency_key=None):
                seen.append((target.kind, target.id, idempotency_key))
                return PostReceipt(True)

        registry = ChannelRegistry(MessageBus(runtime_root=tmp_path))
        registry._channels["channel-web"] = Adapter()
        row = {"origin_thread": "thread-1", "origin_channel_id": "channel-web", "run_no": 1,
               "chat_id": None, "chat_kind": None, "chat_mention": None, "chat_group": False}
        agent = SimpleNamespace(_task_id="task-web", _delivery_record=None, _channels=registry, _task_row=row,
                                _bus=SimpleNamespace(publish=AsyncMock()))
        sender = body_delivery._production_sender(agent, SimpleNamespace(origin_channel_id="channel-web"))
        record = await deliver(agent, "w" * 4001, sender, final_text="Web result.", run_no=1)
        assert record.state is DeliveryState.DELIVERED_FULL
        assert seen and all(kind is TargetKind.WEB_SESSION and thread == "thread-1" and key
                            for kind, thread, key in seen)
        assert agent._bus.publish.await_count == 0
        again: list = []

        class Quiet:
            async def post(self, target, text, *, reply_to=None, idempotency_key=None):
                again.append(idempotency_key)
                return PostReceipt(True)

        registry._channels["channel-web"] = Quiet()
        repeat = await deliver(agent, "w" * 4001, sender, prior=record, run_no=1)
        assert repeat.state is DeliveryState.DELIVERED_FULL
        assert again == []

    asyncio.run(main())


def test_restart_clears_the_stored_delivery_claim():
    from looper.db import tasks

    assert "delivery = NULL" in tasks._RESET_FOR_RESTART


def test_a_body_channel_goal_updates_the_snapshot_and_sends_the_original_notice(tmp_path):
    async def main():
        from looper.agents.message import MANAGER_ADDRESS, TASK_ROUTER_ADDRESS, MessageEnvelope, MessageType
        from looper.agents.task_notice import Notice, NotifyChannel, NotifyTarget, TargetKind
        from looper.agents.tiers.manager import GoalSnapshot, ManagerAgent, ManagerConfig

        manager = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path)
        manager._bus = SimpleNamespace(publish=AsyncMock())
        manager._goal_snapshots["goal-1"] = GoalSnapshot(goal_id="goal-1", status="running")
        notice = Notice(NotifyChannel.TELEGRAM, NotifyTarget(TargetKind.CHAT, "123"), "ended",
                        channel_id="channel-telegram")
        envelope = MessageEnvelope.create(
            source=TASK_ROUTER_ADDRESS, target=MANAGER_ADDRESS, message_type=MessageType.GOAL_STATUS,
            payload={"goal_id": "goal-1", "task_id": "task-body", "status": "completed", "summary": "done",
                     "body_channel": True,
                     "notice": notice.payload()},
            correlation_id="c1", metadata={"origin_channel_id": "channel-telegram"},
        )
        await manager._handle_goal_status(envelope)
        assert "goal-1" not in manager._goal_snapshots
        assert manager._bus.publish.await_args.args[0].payload == notice.payload()

    asyncio.run(main())


def test_opening_notice_resumes_at_second_piece(monkeypatch):
    async def main():
        # A split opening preserves the renderer's text and boundaries, including whitespace.
        opening = "Sending in progress\n" + "A" * 4096 + "\nBranch and link"
        monkeypatch.setattr(body_delivery, "opening_notice", lambda *args: opening)
        monkeypatch.setattr(body_delivery, "_pause", AsyncMock())
        from looper.agents.task_notice import split_message
        pieces = split_message(opening, 4096)
        calls = []
        sender, _ = await _send_all(calls, fail_at="notice-2")
        agent = SimpleNamespace(_task_id="split")
        failed = await deliver(agent, "x" * 4001, sender, final_text="Result", run_no=1)
        assert not failed.notice_sent
        assert calls[0][0] == pieces[0]
        assert calls[1][0] == pieces[1]

        from looper.agents.delivery_state import DeliveryRecord

        recovered_record = DeliveryRecord.from_json(json.loads(json.dumps(failed.to_json())))
        assert recovered_record is not None
        changed = "Changed opening\n" + "B" * 4300 + "\nUpdated task link"
        monkeypatch.setattr(body_delivery, "opening_notice", lambda *args: changed)
        recovered = []
        sender, _ = await _send_all(recovered)
        restarted = SimpleNamespace(_task_id="split")
        record = await deliver(restarted, "x" * 4001, sender, prior=recovered_record, manual=True, final_text="Changed result", run_no=1)
        assert [text for text, key in recovered if ":notice" in key] == pieces[1:]
        assert record.notice_sent

    asyncio.run(main())


def test_opening_notice_does_not_claim_completion(monkeypatch):
    async def main():
        monkeypatch.setattr(body_delivery, "_pause", AsyncMock())
        calls = []
        sender, _ = await _send_all(calls, fail_at=":1")
        from looper.agents.task_notice import NotifyChannel, notice_text

        dashboard_url = "https://dashboard.example.com"
        monkeypatch.setattr(body_delivery, "_dashboard_url", dashboard_url, raising=False)
        agent = SimpleNamespace(
            _task_id="opening", _task_row={"title": "Long document", "run_no": 1,
                                          "origin_channel_id": "channel-telegram",
                                          "chat_id": "7", "chat_kind": "chat"})
        record = await deliver(agent, "x" * 4001, sender,
                               final_text="## Delivered\nEntire result delivered.", run_no=1)
        assert record.state is DeliveryState.DELIVERY_FAILED
        assert "正在发送" in calls[0][0]
        assert "任务完成" not in calls[0][0]
        assert "Entire result delivered" not in calls[0][0]
        original = notice_text("opening", "Long document", "completed", None,
                               channel=NotifyChannel.TELEGRAM, dashboard_url=dashboard_url)
        assert calls[0][0].partition(" · ")[1:] == original.partition(" · ")[1:]
        assert dashboard_url in calls[0][0]

    asyncio.run(main())


def test_false_operator_receipt_is_retried(monkeypatch):
    async def main():
        monkeypatch.setattr(body_delivery, "_pause", AsyncMock())
        calls = []
        sender, _ = await _send_all(calls, fail_at=":1")
        notice = AsyncMock(side_effect=[False, True])
        agent = SimpleNamespace(_task_id="notice", _operator_notice=notice)
        failed = await deliver(agent, "x" * 4001, sender, run_no=1)
        assert failed.operator_notified is False
        notified = await deliver(agent, "x" * 4001, sender, prior=failed, run_no=1)
        assert notified.operator_notified is True
        assert notice.await_count == 2

    asyncio.run(main())


def test_group_replacement_does_not_deliver_the_body(tmp_path, monkeypatch):
    from looper.db import task_delivery

    monkeypatch.setattr(task_delivery, "is_current_run", AsyncMock(return_value=True))
    from looper.agents.bus import MessageBus
    from looper.agents.channels.base import PostReceipt
    from looper.agents.channels.registry import ChannelRegistry

    async def main():
        monkeypatch.setattr("looper.agents.channels.registry.for_group",
                            lambda text: "Withheld" if PART.match(text) else text)
        adapter = SimpleNamespace(post=AsyncMock(return_value=PostReceipt(True)))
        registry = ChannelRegistry(MessageBus(runtime_root=tmp_path))
        registry._channels["channel-lark-1"] = adapter
        agent = SimpleNamespace(
            _task_id="group", _channels=registry,
            _task_row={"origin_channel_id": "channel-lark-1", "run_no": 1,
                       "chat_id": "oc_group", "chat_kind": "chat", "chat_group": True},
        )
        record = await deliver(agent, "x" * 4001, body_delivery._production_sender(agent, None), run_no=1)
        assert record.state is DeliveryState.DELIVERY_FAILED
        assert record.parts_sent == 0
        assert [call.args[1] for call in adapter.post.await_args_list if call.args[1] == "Withheld"] == ["Withheld"]

    asyncio.run(main())


def test_manual_resend_reopens_outbox_and_finishes_live_planner(tmp_path, monkeypatch):

    from looper.agents import chat_settings
    from looper.agents.bus import MessageBus
    from looper.agents.channels.allowlist import SenderAllowlist
    from looper.agents.channels.outbound import ErrorClass, Gateway, OutboundProtocol, Outbox
    from looper.agents.channels.registry import ChannelRegistry
    from looper.agents.channels.telegram import TelegramChannelAdapter
    from looper.agents.channels.telegram_request import TelegramOutboxTransport, TelegramWriteError
    from looper.db import tasks
    from tests.db_support import run_db

    async def check(pool):
        await pool.execute("INSERT INTO projects (id, name) VALUES ('body-project', 'Body project')")
        await tasks.create_task(task_id="task-body", requirement="Write", project_id="body-project")
        body = "x" * 4001
        await pool.execute("""
            UPDATE tasks SET title = 'Document', origin_channel_id = 'channel-telegram',
                             chat_id = '7', chat_kind = 'chat' WHERE id = 'task-body'
            """)
        await pool.execute("""
            INSERT INTO task_steps (id, task_id, step_index, instruction, status, result)
            VALUES ('step-1', 'task-body', 1, 'Write', 'verified', jsonb_build_object('summary', $1::text))
            """, body)
        monkeypatch.setattr(body_delivery, "_pause", AsyncMock())
        monkeypatch.setattr(chat_settings, "_outbound_enabled", True)
        agent = _agent(tmp_path, monkeypatch, stored=False)
        events = agent._bus
        bus = MessageBus(tmp_path)
        registry = ChannelRegistry(bus)
        adapter = TelegramChannelAdapter(bot_token="0:synthetic", allowlist=SenderAllowlist("channel-telegram", frozenset()))
        registry._channels["channel-telegram"] = adapter
        monkeypatch.setattr(body_delivery, "channels", registry)
        monkeypatch.setattr(body_delivery, "_bus", bus, raising=False)
        monkeypatch.setattr(bus, "publish", events.publish)
        rejected = True
        attempts = []

        async def platform(*, text, **kwargs):
            if PART.match(text):
                attempts.append(text[1:4])
                if rejected:
                    raise TelegramWriteError("synthetic rejection", ErrorClass.REJECTED)
            return SimpleNamespace(message_id=len(attempts) + 1)

        adapter._app = SimpleNamespace(bot=SimpleNamespace(send_message=platform))
        gateway = Gateway(adapter.channel_id)
        adapter._channel_outbox = Outbox(adapter.channel_id, TelegramOutboxTransport(lambda: adapter._app.bot),
                                         gateway, protocol=OutboundProtocol.TELEGRAM)
        plan = agent._plan = _plan(body, final="## Delivered\nDocument")
        try:
            await agent._complete_plan(plan)
            assert plan.status == "executing"
            assert attempts
            assert await pool.fetchval("SELECT count(*) FROM channel_outbox WHERE state = 'failed'") == 1
            rejected = False
            before = len(attempts)
            record = await body_delivery.resend_missing("task-body")
            assert attempts[before:] == ["1/2", "2/2"]
            assert record.state is DeliveryState.DELIVERED_FULL
            assert agent._delivery_record.state is DeliveryState.DELIVERY_FAILED
            event = events.publish.await_args.args[0]
            await agent._handle_event(event)
            assert plan.status == "completed"
        finally:
            await adapter._channel_outbox.stop()
            await gateway.stop()
            await bus.shutdown()

    run_db(check, monkeypatch)


def test_default_contract_matches_main_snapshot():
    from pathlib import Path

    from looper.agents.tiers.planner_protocol import reply_contract

    assert "what the task delivered" in reply_contract()
    fixture = Path(__file__).parent / "fixtures/planner_contract_main.txt"
    assert reply_contract().strip() == fixture.read_text().strip()


def test_unreadable_delivery_stops_automatic_and_operator_sends(tmp_path, monkeypatch):
    from looper.db import task_delivery, tasks

    async def main():
        agent = _agent(tmp_path, monkeypatch)
        agent._task_row = {"run_no": 1, "chat_id": "7", "chat_kind": "chat",
                           "origin_channel_id": "channel-telegram"}
        agent._body_sender = AsyncMock(return_value=PartOutcome.SENT)
        monkeypatch.setattr(tasks, "get_task", AsyncMock(return_value=agent._task_row))
        monkeypatch.setattr(task_delivery, "load_delivery_inputs", AsyncMock(side_effect=OSError("unavailable")))
        production_sender = AsyncMock(return_value=PartOutcome.SENT)
        monkeypatch.setattr(body_delivery, "_production_sender", lambda agent, plan: production_sender)
        plan = _plan("x" * 4001)
        await agent._complete_plan(plan)
        assert plan.status == "executing"
        agent._body_sender.assert_not_awaited()
        with pytest.raises(OSError, match="unavailable"):
            await body_delivery.resend_missing(agent._task_id)
        production_sender.assert_not_awaited()

    asyncio.run(main())


def test_start_without_a_run_number_is_a_type_error(tmp_path):
    async def main():
        agent = planner.PlannerAgent(task_id="task-body", runtime_root=tmp_path)
        with pytest.raises(TypeError):
            await agent.start(object())

    asyncio.run(main())


def test_completion_without_a_run_number_names_the_task_and_nothing_else(tmp_path, monkeypatch):
    async def main():
        agent = _agent(tmp_path, monkeypatch)
        agent._run_no = None
        plan = _plan("body text", final="UNIQUE-SUMMARY", status="completed")
        with pytest.raises(RuntimeError, match="task-body") as raised:
            await agent._send_completed(plan)
        message = str(raised.value)
        assert message == "task task-body cannot complete without a run number"
        assert "UNIQUE-SUMMARY" not in message
        assert "completed" not in message
        assert "None" not in message
        assert not any(character.isdigit() for character in message)
        agent._bus.publish.assert_not_awaited()

    asyncio.run(main())


@pytest.mark.parametrize("run_no", [None, 0, -1, True, 1])
def test_start_rejects_a_run_number_that_is_not_a_positive_int(tmp_path, run_no):
    async def main():
        agent = planner.PlannerAgent(task_id="task-body", runtime_root=tmp_path)
        agent._load_plan = AsyncMock()
        agent._message_loop = AsyncMock()
        agent._supervise_loop = AsyncMock()
        agent._idle_loop = AsyncMock()
        if type(run_no) is int and run_no > 0:
            await agent.start(AsyncMock(), run_no=run_no)
            assert agent._run_no == 1
            for task in (agent._loop_task, agent._supervise_task, agent._idle_task):
                await task
            return
        with pytest.raises(ValueError, match="task-body") as raised:
            await agent.start(AsyncMock(), run_no=run_no)
        message = str(raised.value)
        assert "task-body" in message
        assert type(run_no).__name__ in message
        if type(run_no) is int:
            assert str(run_no) in message

    asyncio.run(main())


def test_operator_notice_distinguishes_rejection_active_claim_and_confirmation(monkeypatch):
    from looper.agents import admission_notices, gate_service
    from looper.agents.admission_notices import NoticeReceipt, operator_notice_receipt
    from looper.agents.task_notice import NotifyTarget, TargetKind
    from tests.db_support import run_db

    async def check(pool):
        dashboard = SimpleNamespace(channel_id="channel-web", target=NotifyTarget(TargetKind.WEB_SESSION, "thread"))
        target = AsyncMock(side_effect=[None, dashboard, dashboard])
        monkeypatch.setattr(gate_service, "dashboard_target", target)
        sent = asyncio.Event()
        release = asyncio.Event()

        async def sender(*args, **kwargs):
            sent.set()
            await release.wait()
            return True, None

        notify = AsyncMock(side_effect=[(False, "synthetic rejection")])
        monkeypatch.setattr(admission_notices, "_sender", notify)
        key = "body-delivery:test:1:part:1"
        assert await operator_notice_receipt(key, "stopped") is NoticeReceipt.NOT_SENT
        assert await operator_notice_receipt(key, "stopped") is NoticeReceipt.NOT_SENT
        notify.assert_awaited_once()
        monkeypatch.setattr(admission_notices, "_sender", sender)
        active = asyncio.create_task(operator_notice_receipt(key, "stopped"))
        try:
            async with asyncio.timeout(5):
                await sent.wait()
                assert await operator_notice_receipt(key, "stopped") is NoticeReceipt.NOT_SENT
        finally:
            release.set()
            assert await active is NoticeReceipt.CONFIRMED
        assert await operator_notice_receipt(key, "stopped") is NoticeReceipt.PREVIOUSLY_CONFIRMED

    run_db(check, monkeypatch)


def test_delivery_budget_stops_starting_new_parts_in_wind_down(monkeypatch):
    """Once remaining time enters the wind-down margin, already-started parts keep their receipts
    and no new parts start; delivery ends cleanly as failed with budget_exhausted=True."""
    from datetime import datetime, timezone

    body = "A" * 4000 + "B" * 4000 + "C" * 500  # 3 parts
    now = [0.0]

    def clock() -> float:
        return now[0]

    sent: list[str] = []
    notified: list[str] = []

    async def sender(text: str, *, key: str) -> PartOutcome:
        sent.append(key)
        now[0] += 4.0  # Part 1 ends at t=4, part 2 ends at t=8 (>= wind_down_at=7).
        return PartOutcome.SENT

    async def alert(text: str) -> bool:
        notified.append(text)
        return True

    async def main():
        agent = SimpleNamespace(_task_id="task-budget", _delivery_record=None, _operator_notice=alert)
        record = await deliver(
            agent, body, sender, run_no=1,
            budget_seconds=10.0, wind_down_seconds=3.0,
            clock=clock,
            wall_clock=lambda: datetime(2026, 12, 10, 0, 0, 0, tzinfo=timezone.utc),
        )
        assert record.state is DeliveryState.DELIVERY_FAILED
        assert record.budget_exhausted is True
        assert record.parts_sent == 2
        assert record.parts_total == 3
        assert record.failed_part == 3
        assert record.failed_message == "part:3"
        assert record.budget_seconds == 10.0
        assert record.wind_down_seconds == 3.0
        assert record.started_at == "2026-12-10T00:00:00+00:00"
        assert sent == ["body:task-budget:1:1", "body:task-budget:1:2"]
        assert len(notified) == 1 and "time budget" in notified[0]

    asyncio.run(main())


def test_delivery_budget_bounds_retry_loop_before_wind_down(monkeypatch):
    """Explicit rejections do not sleep past the wind-down boundary or run unbounded retries."""
    from looper.agents.channels import outbound

    body = "X" * 4500
    now = [0.0]
    pauses: list[float] = []

    async def fake_pause(delay: float) -> None:
        pauses.append(delay)
        now[0] += delay

    monkeypatch.setattr(body_delivery, "_pause", fake_pause)
    monkeypatch.setattr(outbound, "backoff", lambda attempt, *args: 4.0)

    attempts = 0

    async def sender(text: str, *, key: str) -> PartOutcome:
        nonlocal attempts
        attempts += 1
        now[0] += 1.0
        return PartOutcome.FAILED

    async def main():
        agent = SimpleNamespace(_task_id="task-retry-budget", _delivery_record=None)
        record = await deliver(
            agent, body, sender, run_no=1,
            budget_seconds=10.0, wind_down_seconds=3.0,  # active window = 7s
            clock=lambda: now[0],
        )
        assert record.state is DeliveryState.DELIVERY_FAILED
        assert record.budget_exhausted is True
        # Attempt 1 finishes at t=1 (pause 4 -> t=5); attempt 2 finishes at t=6 (next pause 4 >= 1s left -> stop!).
        assert attempts == 2
        assert pauses == [4.0]
        assert now[0] == 6.0

    asyncio.run(main())


def test_delivery_budget_times_out_hanging_sender_as_uncertain():
    """A hanging sender is bounded by the overall budget and recorded as uncertain rather than unsent."""
    body = "H" * 4500

    async def hanging_sender(text: str, *, key: str) -> PartOutcome:
        await asyncio.sleep(5.0)
        return PartOutcome.SENT

    async def main():
        agent = SimpleNamespace(_task_id="task-hang-budget", _delivery_record=None)
        record = await deliver(
            agent, body, hanging_sender, run_no=1,
            budget_seconds=0.15, wind_down_seconds=0.05,
        )
        assert record.state is DeliveryState.DELIVERY_FAILED
        assert record.uncertain is True
        assert record.budget_exhausted is True
        assert record.inflight == "part:1"
        assert record.failed_message == "part:1"

    asyncio.run(main())


def test_delivery_remaining_budget_seconds_is_consistent_across_views():
    """Dashboard, CLI, and chat helpers all compute the exact same remaining N seconds."""
    from datetime import datetime, timedelta, timezone
    from looper.agents.delivery_state import (
        DeliveryRecord,
        delivery_retry_after_seconds,
        delivery_status_view,
    )

    started = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
    in_flight = DeliveryRecord(
        state=DeliveryState.DELIVERY_FAILED,
        parts_sent=1, parts_total=3, chars_sent=4000, chars_total=10000,
        failed_part=None, run_no=1, inflight="part:2",
        started_at=started.isoformat(), budget_seconds=300.0, wind_down_seconds=30.0,
    )
    at_90s = started + timedelta(seconds=90)
    assert in_flight.in_progress is True
    assert in_flight.remaining_budget_seconds(now=at_90s) == 210
    assert delivery_retry_after_seconds(in_flight, now=at_90s) == 210
    view = delivery_status_view(in_flight, now=at_90s)
    assert view is not None
    assert view["remaining_seconds"] == 210
    assert view["budget_seconds"] == 300.0
    assert view["wind_down_seconds"] == 30.0
    assert view["in_progress"] is True
    assert view["budget_exhausted"] is False

    # Past hard deadline clamps cleanly at 0.
    assert delivery_retry_after_seconds(in_flight, now=started + timedelta(seconds=350)) == 0

    # Completed or non-in-progress records report remaining_seconds=None.
    done = DeliveryRecord(
        state=DeliveryState.DELIVERED_FULL,
        parts_sent=3, parts_total=3, chars_sent=10000, chars_total=10000,
        failed_part=None, run_no=1,
        started_at=started.isoformat(), budget_seconds=300.0, wind_down_seconds=30.0,
    )
    assert done.in_progress is False
    assert delivery_retry_after_seconds(done, now=at_90s) is None
    assert delivery_status_view(done, now=at_90s)["remaining_seconds"] is None
    assert delivery_status_view(None) is None


def test_delivery_budget_inherits_started_at_across_non_manual_restart():
    """Resuming a failed non-manual delivery preserves the original started_at budget instead of resetting 300s."""
    from datetime import datetime, timedelta, timezone
    from looper.agents.delivery_state import DeliveryRecord, body_digest

    body = "R" * 4500
    started = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
    prior = DeliveryRecord(
        state=DeliveryState.DELIVERY_FAILED,
        parts_sent=0, parts_total=2, chars_sent=0, chars_total=len(body),
        failed_part=1, run_no=1, body_sha256=body_digest(body),
        failed_message="part:1", notice_sent=True, attempts=1,
        started_at=started.isoformat(), budget_seconds=300.0, wind_down_seconds=30.0,
    )
    sender = AsyncMock(side_effect=AssertionError("expired resumed budget must not start a new send"))

    async def main():
        agent = SimpleNamespace(_task_id="task-inherit-budget", _delivery_record=prior)
        record = await deliver(
            agent, body, sender, prior=prior, run_no=1, manual=False,
            budget_seconds=300.0, wind_down_seconds=30.0,
            clock=lambda: 1000.0,
            wall_clock=lambda: started + timedelta(seconds=280),  # 20s left <= 30s wind-down
        )
        assert record.state is DeliveryState.DELIVERY_FAILED
        assert record.budget_exhausted is True
        assert record.started_at == started.isoformat()
        sender.assert_not_awaited()

    asyncio.run(main())
