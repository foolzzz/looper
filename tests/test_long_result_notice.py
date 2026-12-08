"""An end notice states when the last verified step's stored summary was not sent.

The planner only sees 1,000 characters of that summary. At or below that length,
and for a task with no notice target, the notice stays byte-identical.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents.links import task_link
from looper.agents.message import TASK_ROUTER_ADDRESS, MessageEnvelope, MessageType, planner_address
from looper.agents.task_notice import NotifyChannel, link_line, notice_text, web_end_text

LONG_RESULT_CHARS = 1000
PLANNER_NOTE_LEAD = "规划者的说明："
from looper.agents.tiers.task import Task, TaskRouter

DASHBOARD = "http://looper.test:8767"
TASK = "task-long"
MODEL = "The full result was delivered to you in this message."
SUMMARY = (
    f"## Delivered\n{MODEL}\n\n"
    "## How to use\nOpen the report.\n\n"
    "## Verification\npytest passed\n\n"
    "## Open issues\nnone"
)
LONG = "x" * 36_000


def _notice(stored: str | None, *, channel: NotifyChannel = NotifyChannel.TELEGRAM,
            group: bool = False, dashboard: str = DASHBOARD) -> str:
    return notice_text(TASK, "calc", "completed", SUMMARY, channel=channel, dashboard_url=dashboard,
                       group=group, stored_summary=stored)


def _plain(*, channel: NotifyChannel = NotifyChannel.TELEGRAM, group: bool = False,
           dashboard: str = DASHBOARD) -> str:
    return notice_text(TASK, "calc", "completed", SUMMARY, channel=channel, dashboard_url=dashboard, group=group)


def _delivered(text: str) -> str:
    return text.split("## Delivered\n", 1)[1]


@pytest.mark.parametrize("channel", [NotifyChannel.TELEGRAM, NotifyChannel.LARK])
def test_a_summary_of_36000_characters_opens_delivered_with_the_fact(channel: NotifyChannel) -> None:
    text = _notice(LONG, channel=channel)
    fact, lead, rest = _delivered(text).split("\n", 2)
    assert fact.startswith("结果共 ") and str(len(LONG)) in fact and "没有随这条消息发送" in fact
    assert link_line(task_link(DASHBOARD, TASK), channel) in fact
    assert lead == PLANNER_NOTE_LEAD
    assert rest.startswith(MODEL)
    assert len(LONG) > LONG_RESULT_CHARS


@pytest.mark.parametrize("count", [LONG_RESULT_CHARS, LONG_RESULT_CHARS - 1])
def test_at_or_below_1000_characters_the_notice_is_byte_identical(count: int) -> None:
    stored = "y" * count
    built = _notice(stored)
    plain = _plain()
    assert built == plain
    assert built == (
        "✅ 任务完成 · calc\n"
        "## Delivered\n"
        f"{MODEL}\n"
        f"{task_link(DASHBOARD, TASK)}"
    )
    assert built.encode() == plain.encode()


@pytest.mark.usefixtures("agent_db")
def test_a_task_with_no_notice_target_is_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.agents.tiers import task as task_mod

    called: list[str] = []

    async def load(task_id: str) -> str:
        called.append(task_id)
        return LONG

    monkeypatch.setattr(task_mod, "load_verified_summary", load)
    router = TaskRouter(runtime_root=tmp_path, dashboard_url=DASHBOARD)
    router._bus = SimpleNamespace(publish=AsyncMock())
    router._tasks["task-n1"] = Task(
        task_id="task-n1", requirement="Add division to calc.", goal_id="calc", work_dir="/w",
        project_id="proj-1", origin_channel_id="channel-web", notify=None, title="calc")
    envelope = MessageEnvelope.create(
        source=planner_address("task-n1"), target=TASK_ROUTER_ADDRESS, message_type=MessageType.GOAL_STATUS,
        payload={"task_id": "task-n1", "status": "completed", "summary": SUMMARY})
    asyncio.run(router._handle_planner_status(envelope))
    passed = [call.args[0].payload for call in router._bus.publish.await_args_list]
    assert len(passed) == 1
    assert "notice" not in passed[0]
    assert passed[0]["summary"] == SUMMARY
    assert called == []


def test_other_sections_stay_byte_identical() -> None:
    text = _notice(LONG, group=True, dashboard="http://127.0.0.1:9")
    body = text.split("\n", 1)[1]
    tail = "## How to use" + SUMMARY.split("## How to use", 1)[1]
    assert body.endswith(tail)
    assert tail.encode() == body[body.index("## How to use"):].encode()
    web = web_end_text("completed", "calc", SUMMARY, stored_summary=LONG, task_id=TASK, dashboard_url=DASHBOARD)
    assert web.split("## How to use", 1)[1] == SUMMARY.split("## How to use", 1)[1]
    assert "## Verification\npytest passed\n\n## Open issues\nnone" in web


def test_the_web_end_text_states_the_same_fact() -> None:
    web = web_end_text("completed", "calc", SUMMARY, stored_summary=LONG, task_id=TASK, dashboard_url=DASHBOARD)
    fact, lead, rest = _delivered(web).split("\n", 2)
    assert str(len(LONG)) in fact and task_link(DASHBOARD, TASK) in fact
    assert lead == PLANNER_NOTE_LEAD
    assert rest.startswith(MODEL)
    short = web_end_text("completed", "calc", SUMMARY)
    assert web_end_text("completed", "calc", SUMMARY, stored_summary="y" * LONG_RESULT_CHARS) == short


def test_the_fact_line_precedes_the_model_text() -> None:
    text = _notice(LONG)
    fact_at = text.index(str(len(LONG)))
    lead_at = text.index(PLANNER_NOTE_LEAD)
    model_at = text.index(MODEL)
    assert fact_at < lead_at < model_at
    assert text.split(PLANNER_NOTE_LEAD + "\n", 1)[1].startswith(MODEL)
