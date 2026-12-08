"""A long stored step summary is delivered by code, in parts, or the task does not complete."""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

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


def _agent(tmp_path, monkeypatch):
    agent = planner.PlannerAgent(task_id="task-body", runtime_root=tmp_path)
    agent._bus = SimpleNamespace(publish=AsyncMock())
    agent._save = AsyncMock()
    agent._activity = AsyncMock()
    agent._remove_workspaces = AsyncMock()
    agent._vault_closeout = AsyncMock()
    agent._process_record = AsyncMock(return_value=None)
    monkeypatch.setattr(planner, "update_task_phase", AsyncMock())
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
        record = await deliver(agent, body, sender, final_text=final)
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
        visible = "\n".join(text for text, _ in sent)
        assert CLAIM not in visible.lower()
        assert CLAIM not in user_visible(final, record).lower()
        assert "Delivered 36000 characters in 9 parts." in user_visible(final, record)

    asyncio.run(main())


def test_forty_five_thousand_characters_send_ten_parts_and_a_pointer():
    async def main():
        body = "y" * 45000
        sent: list[tuple[str, str]] = []
        sender, _ = await _send_all(sent)
        agent = SimpleNamespace(_task_id="task-body", _delivery_record=None)
        record = await deliver(agent, body, sender, final_text="Notes.")
        assert record.state is DeliveryState.DELIVERED_PARTIAL
        assert (record.parts_sent, record.parts_total) == (10, 12)
        assert (record.chars_sent, record.chars_total) == (40000, 45000)
        parts = _parts(sent)
        assert len(parts) == 10
        assert [text.split(" ", 1)[1] for text, _ in parts] == body_slices(body)
        assert sum(len(text.split(" ", 1)[1]) for text, _ in parts) == 40000
        pointer = "Sent 40000 of 45000 characters. The rest is on the task page."
        assert sent[-1][0] == pointer
        assert "complete" not in pointer.lower()
        assert CLAIM not in "\n".join(text for text, _ in sent).lower()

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
        plan = _plan(body, final=f"The worker {CLAIM}.")
        await agent._complete_plan(plan)
        assert plan.status != "completed"
        record = agent._delivery_record
        assert record.state is DeliveryState.DELIVERY_FAILED
        assert record.failed_part == 4
        assert (record.parts_sent, record.chars_sent) == (3, 12000)
        visible = "\n".join(text for text, _ in first)
        assert CLAIM not in visible.lower()
        assert "任务完成" not in visible
        assert not any(text.startswith("Delivered ") or text.startswith("Sent ") for text, _ in first)
        assert not agent._bus.publish.await_count
        assert _parts(first)[0][0].startswith("(1/9) ")
        assert [key.rsplit(":", 1)[-1] for _, key in _parts(first)] == ["1", "2", "3", "4"]

        second: list[tuple[str, str]] = []

        async def resume(text, *, key):
            second.append((text, key))
            return PartOutcome.SENT

        agent._body_sender = resume
        await agent._complete_plan(plan)
        assert plan.status == "completed"
        assert agent._delivery_record.state is DeliveryState.DELIVERED_FULL
        resumed = [key.rsplit(":", 1)[-1] for _, key in _parts(second)]
        assert resumed == ["4", "5", "6", "7", "8", "9"]
        assert not any(key.endswith((":1", ":2", ":3")) for _, key in second)
        payload = agent._bus.publish.await_args.args[0].payload
        assert payload["body_channel"] is True
        assert CLAIM not in payload["summary"].lower()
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
        plan = _plan("n" * 1000, final="Short result.")
        await agent._complete_plan(plan)
        assert plan.status == "completed"
        assert called is False
        assert getattr(agent, "_delivery_record", None) is None
        payload = agent._bus.publish.await_args.args[0].payload
        assert "body_channel" not in payload
        assert payload["status"] == "completed"

    asyncio.run(main())


def test_a_partial_delivery_strips_a_false_complete_document_claim():
    async def main():
        body = "q" * 45000
        sent: list[tuple[str, str]] = []
        sender, _ = await _send_all(sent)
        agent = SimpleNamespace(_task_id="task-body", _delivery_record=None)
        final = f"## Delivered\nThe worker {CLAIM}.\n\n## How to use\nOpen the task."
        record = await deliver(agent, body, sender, final_text=final)
        assert record.state is DeliveryState.DELIVERED_PARTIAL
        visible = "\n".join(text for text, _ in sent)
        assert CLAIM not in visible.lower()
        shown = user_visible(final, record)
        assert CLAIM not in shown.lower()
        assert "Sent 40000 of 45000 characters. The rest is on the task page." in shown
        assert "complete" not in shown.lower()

    asyncio.run(main())


def test_a_restart_between_parts_does_not_resend_a_delivered_part():
    async def main():
        body = "r" * 8000
        saved: list = []
        first: list[str] = []

        async def save(record):
            saved.append(record)
            if record.parts_sent == 1 and record.failed_part is None and record.state is DeliveryState.DELIVERY_FAILED:
                raise _Stopped()

        async def sender(text, *, key):
            first.append(key)
            return PartOutcome.SENT

        agent = SimpleNamespace(_task_id="task-restart", _delivery_record=None)
        with pytest.raises(_Stopped):
            await deliver(agent, body, sender, save=save)
        assert first == [idempotency_key("task-restart", 1, 1)]
        prior = saved[-1]
        assert prior.parts_sent == 1 and prior.run_no == 1

        second: list[str] = []

        async def again(text, *, key):
            second.append(key)
            return PartOutcome.SENT

        agent._delivery_record = prior
        record = await deliver(agent, body, again, prior=prior)
        assert idempotency_key("task-restart", 1, 1) not in second
        assert idempotency_key("task-restart", 1, 2) in second
        assert record.state is DeliveryState.DELIVERED_FULL
        assert record.run_no == 1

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
        plan = _plan(body, final="A note.")
        await agent._complete_plan(plan)
        assert plan.status != "completed"
        record = agent._delivery_record
        assert record.state is DeliveryState.DELIVERY_FAILED
        assert record.failed_part is None and record.uncertain is True
        assert idempotency_key("task-body", 1, 2) in first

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
    assert (found.order, found.pending_order) == (2530, 2530)
    assert "delivery JSONB" in found.fresh_ddl
    assert "ADD COLUMN IF NOT EXISTS delivery" in found.fresh_ddl
