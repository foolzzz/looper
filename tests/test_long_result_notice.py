"""An end notice states when the last verified step's stored summary was not sent.

The fact line is inserted into text the builders have already produced. At or below
1,000 characters, and for a task with no notice target, that text stays byte-identical
to origin/main.
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents.acceptance_result import CheckCounts, ResultEvidence
from looper.agents.delivery_state import TRIGGER_CHARS
from looper.agents.links import DashboardUrl, task_link
from looper.agents.message import TASK_ROUTER_ADDRESS, MessageEnvelope, MessageType, planner_address
from looper.agents.task_notice import (
    LEAD_CHARS,
    LONG_RESULT_READ_SECONDS,
    LONG_RESULT_TURN_SECONDS,
    PLANNER_NOTE_LEAD,
    NotifyChannel,
    chat_fact_link,
    lead,
    link_line,
    annotate_long_result,
    long_result_fact,
    notice_text,
    web_end_text,
    web_fact_link,
    with_long_result_fact,
)
from looper.agents.tiers.task import Task, TaskRouter
from looper.db.connection import PoolNotInitializedError
from looper.db.task_delivery import load_delivery_inputs
from tests.db_support import DSN, run_db

LONG = "x" * 36_000
TASK = "task-long"
MODEL = "The full result was delivered to you in this message."
SUMMARY = (
    f"## Delivered\n{MODEL}\n\n"
    "## How to use\nOpen the report.\n\n"
    "## Verification\npytest passed\n\n"
    "## Open issues\nnone"
)
DASHBOARD = "http://looper.test:8767"
ROOT = Path(__file__).resolve().parents[1]


def _built(summary: str | None = SUMMARY, *, channel: NotifyChannel = NotifyChannel.TELEGRAM,
           group: bool = False, dashboard: str = DASHBOARD) -> str:
    return notice_text(TASK, "calc", "completed", summary, channel=channel, dashboard_url=dashboard, group=group)


def _final(stored: str | None, summary: str | None = SUMMARY, *, channel: NotifyChannel = NotifyChannel.TELEGRAM,
           group: bool = False, dashboard: str = DASHBOARD) -> str:
    built = _built(summary, channel=channel, group=group, dashboard=dashboard)
    return with_long_result_fact(
        built, stored, link=chat_fact_link(dashboard, TASK, channel, group=group), task_id=TASK)


def _fact_line(text: str) -> str:
    for line in text.split("\n"):
        if line.startswith("结果共 "):
            return line
    raise AssertionError("no fact line")


def _delivered(text: str) -> str:
    return text.split("## Delivered\n", 1)[1]


def _inserted(stored: str, link: str | None) -> str:
    return f"{long_result_fact(len(stored), link=link, task_id=TASK)}\n{PLANNER_NOTE_LEAD}\n"


def _origin_main():
    source = subprocess.check_output(["git", "show", "origin/main:looper/agents/task_notice.py"], text=True)
    source = source.replace("from ..db import tasks as db_tasks", "from looper.db import tasks as db_tasks")
    source = source.replace("from .acceptance_result import ResultEvidence",
                            "from looper.agents.acceptance_result import ResultEvidence")
    source = source.replace("from .links import is_public, task_link",
                            "from looper.agents.links import is_public, task_link")
    source = source.replace("from .message import builtin_channel_id, is_lark, parse_channel_id",
                            "from looper.agents.message import builtin_channel_id, is_lark, parse_channel_id")
    name = "origin_main_task_notice"
    spec = importlib.util.spec_from_loader(name, loader=None)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    exec(compile(source, "origin/main/looper/agents/task_notice.py", "exec"), module.__dict__)
    return module


def _function_source(source: str, name: str) -> str:
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            segment = ast.get_source_segment(source, node)
            assert segment is not None
            return segment
    raise AssertionError(name)


@pytest.fixture(scope="module")
def origin_main():
    return _origin_main()


def test_the_builder_sources_match_origin_main() -> None:
    branch = (ROOT / "looper/agents/task_notice.py").read_text()
    main = subprocess.check_output(["git", "show", "origin/main:looper/agents/task_notice.py"], text=True)
    for name in ("notice_text", "web_end_text"):
        assert _function_source(branch, name) == _function_source(main, name)
    assert LONG_RESULT_READ_SECONDS == 2
    assert LONG_RESULT_TURN_SECONDS == 5


@pytest.mark.parametrize("channel", [NotifyChannel.TELEGRAM, NotifyChannel.LARK])
def test_a_summary_of_36000_characters_opens_delivered_with_the_fact(channel: NotifyChannel) -> None:
    text = _final(LONG, channel=channel)
    fact, lead_line, rest = _delivered(text).split("\n", 2)
    assert fact == long_result_fact(len(LONG), link=link_line(task_link(DASHBOARD, TASK), channel), task_id=TASK)
    assert link_line(task_link(DASHBOARD, TASK), channel) in fact
    assert lead_line == PLANNER_NOTE_LEAD
    assert rest.startswith(MODEL)
    assert len(LONG) > TRIGGER_CHARS


@pytest.mark.parametrize("count", [TRIGGER_CHARS, TRIGGER_CHARS - 1])
def test_at_or_below_1000_characters_the_notice_is_byte_identical(count: int) -> None:
    stored = "y" * count
    built = _built()
    final = with_long_result_fact(
        built, stored, link=chat_fact_link(DASHBOARD, TASK, NotifyChannel.TELEGRAM, group=False), task_id=TASK)
    assert final is built
    assert final == (
        "✅ 任务完成 · calc\n"
        "## Delivered\n"
        f"{MODEL}\n"
        f"{task_link(DASHBOARD, TASK)}"
    )
    assert final.encode() == built.encode()
    assert with_long_result_fact(built, None, link="http://example/#tasks/t", task_id=TASK) is built
    assert with_long_result_fact(built, "", link="http://example/#tasks/t", task_id=TASK) is built
    not_text: Any = 12
    assert with_long_result_fact(built, not_text, link="http://example/#tasks/t", task_id=TASK) is built


@pytest.mark.usefixtures("agent_db")
def test_a_task_with_no_notice_target_is_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_no = 1  # The agent_db fixture reports run 1 as current.
    called: list[str] = []

    async def load(task_id: str) -> dict[str, object]:
        called.append(task_id)
        return {"summary": LONG, "run_no": run_no, "delivery": None}

    monkeypatch.setattr("looper.db.task_delivery.load_delivery_inputs", load)
    router = TaskRouter(runtime_root=tmp_path, dashboard_url=DASHBOARD)
    router._bus = SimpleNamespace(publish=AsyncMock())
    router._tasks["task-n1"] = Task(
        task_id="task-n1", requirement="Add division to calc.", goal_id="calc", work_dir="/w",
        project_id="proj-1", origin_channel_id="channel-web", notify=None, title="calc", run_no=run_no)
    envelope = MessageEnvelope.create(
        source=planner_address("task-n1"), target=TASK_ROUTER_ADDRESS, message_type=MessageType.GOAL_STATUS,
        payload={"task_id": "task-n1", "status": "completed", "run_no": run_no, "summary": SUMMARY})
    asyncio.run(router._handle_planner_status(envelope))
    passed = [call.args[0].payload for call in router._bus.publish.await_args_list]
    assert len(passed) == 1
    assert "notice" not in passed[0]
    assert passed[0]["summary"] == SUMMARY
    assert passed[0]["summary"].encode() == SUMMARY.encode()
    assert called == []


def test_other_sections_stay_byte_identical() -> None:
    text = _final(LONG, group=True, dashboard="http://127.0.0.1:9")
    body = text.split("\n", 1)[1]
    tail = "## How to use" + SUMMARY.split("## How to use", 1)[1]
    assert body.endswith(tail)
    assert tail.encode() == body[body.index("## How to use"):].encode()
    web_built = web_end_text("completed", "calc", SUMMARY)
    web = with_long_result_fact(web_built, LONG, link=web_fact_link(DASHBOARD, TASK), task_id=TASK)
    assert web.split("## How to use", 1)[1] == SUMMARY.split("## How to use", 1)[1]
    assert "## Verification\npytest passed\n\n## Open issues\nnone" in web


def test_the_web_end_text_states_the_same_fact() -> None:
    web_built = web_end_text("completed", "calc", SUMMARY)
    web = with_long_result_fact(web_built, LONG, link=web_fact_link(DASHBOARD, TASK), task_id=TASK)
    fact, lead_line, rest = _delivered(web).split("\n", 2)
    assert fact == long_result_fact(len(LONG), link=task_link(DASHBOARD, TASK), task_id=TASK)
    assert task_link(DASHBOARD, TASK) in fact
    assert lead_line == PLANNER_NOTE_LEAD
    assert rest.startswith(MODEL)
    short = web_end_text("completed", "calc", SUMMARY)
    assert with_long_result_fact(short, "y" * TRIGGER_CHARS, link=web_fact_link(DASHBOARD, TASK), task_id=TASK) is short


def test_the_fact_line_precedes_the_model_text() -> None:
    text = _final(LONG)
    fact_at = text.index(str(len(LONG)))
    lead_at = text.index(PLANNER_NOTE_LEAD)
    model_at = text.index(MODEL)
    assert fact_at < lead_at < model_at
    assert text.split(PLANNER_NOTE_LEAD + "\n", 1)[1].startswith(MODEL)


def test_a_long_delivered_body_is_not_displaced_by_the_fact() -> None:
    """The builders run first. Removing the inserted lines restores their output byte for byte, and the model
    body they kept is a contiguous substring of the final text."""
    body = "M" * 1500
    summary = f"## Delivered\n{body}\n\n## How to use\nOpen the report."
    stored = "x" * 36_000
    chat_built = _built(summary)
    chat_link = chat_fact_link(DASHBOARD, TASK, NotifyChannel.TELEGRAM, group=False)
    chat_final = with_long_result_fact(chat_built, stored, link=chat_link, task_id=TASK)
    assert chat_final.replace(_inserted(stored, chat_link), "", 1) == chat_built
    kept = lead(summary).split("\n", 1)[1]
    assert kept in chat_built and kept in chat_final
    assert len(lead(summary)) <= LEAD_CHARS + 1

    web_built = web_end_text("completed", "calc", summary)
    web_link = web_fact_link(DASHBOARD, TASK)
    web_final = with_long_result_fact(web_built, stored, link=web_link, task_id=TASK)
    assert web_final.replace(_inserted(stored, web_link), "", 1) == web_built
    assert body in web_built and body in web_final


def test_the_direct_chat_budget_matches_origin_main(origin_main) -> None:
    summary = "## Delivered\n" + ("M" * 5000)
    built = notice_text(TASK, "calc", "completed", summary, channel=NotifyChannel.TELEGRAM, dashboard_url=DASHBOARD)
    main_built = origin_main.notice_text(TASK, "calc", "completed", summary, channel=NotifyChannel.TELEGRAM,
                                         dashboard_url=DASHBOARD)
    assert built == main_built
    assert built.encode() == main_built.encode()
    link = chat_fact_link(DASHBOARD, TASK, NotifyChannel.TELEGRAM, group=False)
    final = with_long_result_fact(built, LONG, link=link, task_id=TASK)
    assert final.count(_inserted(LONG, link)) == 1  # the removal below is reversal, not a no-op
    reversed_text = final.replace(_inserted(LONG, link), "", 1)
    assert reversed_text == main_built
    assert reversed_text.encode() == main_built.encode()
    assert lead(summary) in main_built and lead(summary).split("\n", 1)[1] in final


def test_the_web_budget_matches_origin_main(origin_main) -> None:
    summary = "## Delivered\n" + ("M" * 4000) + "\n\n## Tail\nend"
    assert len(summary) > 2000
    built = web_end_text("completed", "calc", summary)
    main_built = origin_main.web_end_text("completed", "calc", summary)
    assert built == main_built
    assert built.encode() == main_built.encode()
    link = web_fact_link("", TASK)
    final = with_long_result_fact(built, LONG, link=link, task_id=TASK)
    assert final.count(_inserted(LONG, link)) == 1  # the removal below is reversal, not a no-op
    reversed_text = final.replace(_inserted(LONG, link), "", 1)
    assert reversed_text == main_built
    assert reversed_text.encode() == main_built.encode()
    assert "characters omitted" in built and "characters omitted" in final


def test_a_summary_without_a_delivered_heading_gets_the_line_after_its_first_line() -> None:
    from looper.agents.tiers.planner import closing_note

    summary = closing_note("A step failed and the Planner could not go on.", [("measure", "failed", None)])
    assert "## Delivered" not in summary
    built = _built(summary)
    link = chat_fact_link(DASHBOARD, TASK, NotifyChannel.TELEGRAM, group=False)
    final = with_long_result_fact(built, LONG, link=link, task_id=TASK)
    first, rest = built.split("\n", 1)
    lines = final.split("\n")
    assert lines[0] == first
    assert lines[1] == long_result_fact(len(LONG), link=link, task_id=TASK)
    assert lines[2] == PLANNER_NOTE_LEAD
    assert "\n".join(lines[3:]) == rest


@pytest.mark.parametrize("channel,group,dashboard", [
    (NotifyChannel.TELEGRAM, False, ""),
    (NotifyChannel.LARK, False, ""),
    (NotifyChannel.TELEGRAM, True, ""),
    (NotifyChannel.LARK, True, "http://127.0.0.1:9"),
    (NotifyChannel.TELEGRAM, True, "http://looper.test:8767"),
])
def test_no_usable_address_names_the_task_and_carries_no_address(channel, group, dashboard) -> None:
    fact = _fact_line(_final(LONG, channel=channel, group=group, dashboard=dashboard))
    assert fact == long_result_fact(len(LONG), link=None, task_id=TASK)
    assert TASK in fact
    assert "http" not in fact and "#tasks" not in fact and "://" not in fact


def test_a_public_group_base_keeps_the_address() -> None:
    base = DashboardUrl("https://looper.example", public=True)
    fact = _fact_line(_final(LONG, channel=NotifyChannel.LARK, group=True, dashboard=base))
    assert fact == long_result_fact(
        len(LONG), link=link_line(task_link(base, TASK), NotifyChannel.LARK), task_id=TASK)


def test_short_and_missing_stored_results_match_origin_main(origin_main, capsys) -> None:
    channels = (NotifyChannel.TELEGRAM, NotifyChannel.LARK, NotifyChannel.LARK_BOT)
    bases = ("", "http://127.0.0.1:9", "https://looper.example",
             DashboardUrl("https://dash.example", public=True), "/not-absolute")
    summaries = (
        None, "", "Checked synthetic evidence.",
        "## Delivered\n" + "m" * 50,
        "## Delivered\n" + "M" * 1500 + "\n\n## How to use\nOpen.",
        "## Why it ended\nstopped\n\n## Done\n- nothing\n\n## Not done\n- nothing",
        "M" * 2500, "line one\nline two",
    )
    stored_values: tuple[Any, ...] = (None, "", "y" * (TRIGGER_CHARS - 1), "y" * TRIGGER_CHARS)
    extras = (None, "Saved branch: topic")
    deliveries = (None, "Delivery complete")
    mismatches: list[str] = []
    compared = 0

    def check(kind: str, built: str, final: str, main_built: str) -> None:
        nonlocal compared
        compared += 1
        if final is not built or final != main_built or final.encode() != main_built.encode():
            mismatches.append(kind)

    for channel in channels:
        for group in (False, True):
            for base in bases:
                for status in ("completed", "failed"):
                    for summary in summaries:
                        for extra in extras:
                            for delivery in deliveries:
                                for stored in stored_values:
                                    built = notice_text(TASK, "calc", status, summary, channel=channel,
                                                        dashboard_url=base, group=group, extra=extra,
                                                        delivery_summary=delivery)
                                    main_built = origin_main.notice_text(
                                        TASK, "calc", status, summary, channel=channel, dashboard_url=base,
                                        group=group, extra=extra, delivery_summary=delivery)
                                    final = with_long_result_fact(
                                        built, stored, link=chat_fact_link(base, TASK, channel, group=group),
                                        task_id=TASK)
                                    check(f"notice {channel.value} {group} {status}", built, final, main_built)
    evidence = ResultEvidence("## Evidence\nmeasured", CheckCounts(recorded_line="Checks: 1 passed"))
    for group in (False, True):
        for stored in stored_values:
            summary = "## Delivered\nFixture.\n\n## Evidence\nmeasured\n\nDelivery complete"
            built = notice_text(TASK, "Measure", "completed", summary, channel=NotifyChannel.LARK, group=group,
                                evidence=evidence, delivery_summary="Delivery complete", extra="Branch fixture",
                                dashboard_url=DashboardUrl("https://dashboard.example", public=True))
            main_built = origin_main.notice_text(
                TASK, "Measure", "completed", summary, channel=NotifyChannel.LARK, group=group, evidence=evidence,
                delivery_summary="Delivery complete", extra="Branch fixture",
                dashboard_url=DashboardUrl("https://dashboard.example", public=True))
            final = with_long_result_fact(
                built, stored, link=chat_fact_link(DashboardUrl("https://dashboard.example", public=True), TASK,
                                                   NotifyChannel.LARK, group=group), task_id=TASK)
            check(f"evidence {group}", built, final, main_built)
    web_summaries = ("", "short", "## Delivered\n" + "m" * 50, "## Delivered\n" + "M" * 1500,
                     "M" * 2500, "## Why it ended\nstopped")
    for status in ("completed", "failed", "cancelled"):
        for summary in web_summaries:
            for delivery in ("", "Delivery complete"):
                for stored in stored_values:
                    built = web_end_text(status, "calc", summary, delivery)
                    main_built = origin_main.web_end_text(status, "calc", summary, delivery)
                    final = with_long_result_fact(built, stored, link=web_fact_link(DASHBOARD, TASK), task_id=TASK)
                    check(f"web {status} {delivery!r}", built, final, main_built)
    print(f"BYTE_IDENTICAL {compared - len(mismatches)}/{compared}")
    assert mismatches == []


def test_the_read_uses_the_last_verified_step_even_when_its_summary_is_empty(monkeypatch, tmp_path: Path) -> None:
    if not DSN:
        pytest.skip("LOOPER_TEST_DATABASE_URL is not set")
    from looper.db import projects, tasks

    async def test(pool) -> None:
        project = await projects.create_project(name="calc", work_dir=str(tmp_path), pool=pool)
        await tasks.create_task(task_id="t-empty", requirement="r", project_id=project["id"], status="completed",
                                title="calc", pool=pool)
        await tasks.create_task(task_id="t-long", requirement="r", project_id=project["id"], status="completed",
                                title="calc", pool=pool)
        await pool.execute(
            "INSERT INTO task_steps (id, task_id, step_index, instruction, status, result) VALUES "
            "('old-empty', 't-empty', 0, 'earlier', 'verified', $1::jsonb), "
            "('last-empty', 't-empty', 1, 'last', 'verified', '{\"summary\": \"\"}'::jsonb), "
            "('pending-empty', 't-empty', 2, 'later', 'pending', $1::jsonb), "
            "('old-long', 't-long', 0, 'earlier', 'verified', '{\"summary\": \"\"}'::jsonb), "
            "('last-long', 't-long', 1, 'last', 'verified', $1::jsonb)",
            json.dumps({"summary": "x" * 36000}))
        assert (await load_delivery_inputs("t-empty"))["summary"] == ""
        built = _built()
        final = await annotate_long_result(built, "t-empty", link="http://looper.test/#tasks/t-empty")
        assert final == built and final.encode() == built.encode() and "结果共" not in final
        stored = (await load_delivery_inputs("t-long"))["summary"]
        assert isinstance(stored, str) and len(stored) == 36000

    run_db(test, monkeypatch)


def test_a_read_that_exceeds_the_deadline_leaves_the_notice_unchanged(monkeypatch, caplog) -> None:
    async def fetchrow(*_args, **_kwargs):
        await asyncio.sleep(1)
        return {"summary": "x" * 36000, "run_no": 1, "delivery": None}

    monkeypatch.setattr("looper.db.task_delivery.get_pool", lambda: SimpleNamespace(fetchrow=fetchrow))
    monkeypatch.setattr("looper.agents.task_notice.LONG_RESULT_READ_SECONDS", 0.05)
    built = _built()
    with caplog.at_level("WARNING"):
        assert asyncio.run(annotate_long_result(built, TASK, link=None)) is built
    final = asyncio.run(annotate_long_result(built, TASK, link="http://looper.test/#tasks/task-long"))
    assert final == built
    assert final.encode() == built.encode()
    assert "结果共" not in final
    assert "cannot read long-result facts" not in caplog.text


def test_a_missing_pool_or_an_unexpected_read_error_leaves_the_notice_unchanged(monkeypatch, caplog) -> None:
    def missing_pool():
        raise PoolNotInitializedError("no pool")

    monkeypatch.setattr("looper.db.task_delivery.get_pool", missing_pool)
    built = _built()
    with caplog.at_level("WARNING"):
        assert asyncio.run(annotate_long_result(built, TASK, link=None)) is built
    assert caplog.text == ""

    async def fetchrow(*_args, **_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr("looper.db.task_delivery.get_pool", lambda: SimpleNamespace(fetchrow=fetchrow))
    with caplog.at_level("WARNING"):
        assert asyncio.run(annotate_long_result(built, TASK, link=None)) is built
    assert "cannot read long-result facts" in caplog.text
    assert with_long_result_fact(built, None, link=None, task_id=TASK) is built


def test_one_completion_turn_keeps_facts_already_read_and_drops_the_rest(monkeypatch) -> None:
    """More rows than the turn bound can read: reached rows keep their fact, the rest match no stored result."""
    from looper.agents.tiers.background_turn import _with_long_result_facts

    assert LONG_RESULT_TURN_SECONDS == 5
    assert LONG_RESULT_READ_SECONDS == 2
    bound = 0.3
    monkeypatch.setattr("looper.agents.task_notice.LONG_RESULT_TURN_SECONDS", bound)
    calls = {"n": 0}

    async def fetchrow(*_args, **_kwargs):
        calls["n"] += 1
        if calls["n"] <= 2:
            return {"summary": LONG, "run_no": 1, "delivery": None}
        await asyncio.sleep(5)
        return {"summary": LONG, "run_no": 1, "delivery": None}

    monkeypatch.setattr("looper.db.task_delivery.get_pool", lambda: SimpleNamespace(fetchrow=fetchrow))
    rows = [{"task_id": f"task-{index}", "payload": {}} for index in range(6)]
    text = f"任务完成\n## Delivered\n{MODEL}"
    agent = SimpleNamespace(_config=SimpleNamespace(dashboard_url=""))
    started = time.monotonic()
    result = asyncio.run(_with_long_result_facts(agent, rows, text))
    elapsed = time.monotonic() - started
    assert calls["n"] == 3  # two finished; the third is cancelled when the one bound expires
    assert elapsed < bound + 0.5
    assert elapsed < LONG_RESULT_READ_SECONDS

    reached = ("task-5", "task-4")  # the loop walks the batch from the end
    missed = ("task-3", "task-2", "task-1", "task-0")
    expected = text
    for task_id in reached:
        expected = with_long_result_fact(expected, LONG, link=None, task_id=task_id, lead=None)
    for task_id in missed:
        alone = with_long_result_fact(text, None, link=None, task_id=task_id)
        assert alone == text and alone.encode() == text.encode()
        expected = with_long_result_fact(expected, None, link=None, task_id=task_id)
        assert long_result_fact(len(LONG), link=None, task_id=task_id).encode() not in result.encode()
    assert result == expected
    assert result.encode() == expected.encode()
    for task_id in reached:
        assert long_result_fact(len(LONG), link=None, task_id=task_id) in result


def _completion_body(first: str, rest: str, links: str) -> str:
    return f"{first}\n{rest}\n\n{links}"


def _run_completion_facts(monkeypatch: pytest.MonkeyPatch, task_ids: tuple[str, ...], body: str,
                          stored: str | None) -> str:
    from looper.agents.tiers.background_turn import _with_long_result_facts

    async def load(_task_id: str) -> dict[str, object]:
        return {"summary": stored, "run_no": 1, "delivery": None}

    monkeypatch.setattr("looper.db.task_delivery.load_delivery_inputs", load)
    agent = SimpleNamespace(_config=SimpleNamespace(dashboard_url=""))
    return asyncio.run(_with_long_result_facts(agent, [{"task_id": task_id, "payload": {}} for task_id in task_ids], body))


def test_a_completion_turn_with_one_long_result_has_no_planner_lead(monkeypatch: pytest.MonkeyPatch) -> None:
    """The completion reply carries one fact line for that task and does not call it the planner's note."""
    stored = "x" * 1001
    task_id = "task-a"
    first, rest = "任务做完了。", "细节看下面。"
    links = "[task-a](http://h/#tasks/a)"
    fact = "结果共 1001 个字符，没有随这条消息发送，完整文本在 Looper 任务页（task-a）。"
    body = _completion_body(first, rest, links)
    result = _run_completion_facts(monkeypatch, (task_id,), body, stored)
    expected = f"{first}\n{fact}\n{rest}\n\n{links}"
    assert result == expected
    assert result.encode() == expected.encode()
    assert result.count(PLANNER_NOTE_LEAD) == 0
    assert result.count("结果共 ") == 1
    assert fact == long_result_fact(len(stored), link=None, task_id=task_id)
    assert result.index(fact) < result.index(rest) < result.index(links)


def test_a_completion_turn_with_three_long_results_inserts_contiguous_facts_and_no_lead(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Three fact lines sit together after the reply's first line, before the rest of it and the links."""
    stored = "x" * 1001
    task_ids = ("task-a", "task-b", "task-c")
    first, rest = "任务都做完了，三件事都落地了。", "细节看下面。"
    links = "\n".join(f"[{task_id}](http://h/#tasks/{task_id[-1]})" for task_id in task_ids)
    facts = (
        "结果共 1001 个字符，没有随这条消息发送，完整文本在 Looper 任务页（task-a）。\n"
        "结果共 1001 个字符，没有随这条消息发送，完整文本在 Looper 任务页（task-b）。\n"
        "结果共 1001 个字符，没有随这条消息发送，完整文本在 Looper 任务页（task-c）。"
    )
    body = _completion_body(first, rest, links)
    result = _run_completion_facts(monkeypatch, task_ids, body, stored)
    expected = f"{first}\n{facts}\n{rest}\n\n{links}"
    assert result == expected
    assert result.encode() == expected.encode()
    assert result.count(PLANNER_NOTE_LEAD) == 0
    lines = result.split("\n")
    fact_lines = [line for line in lines if line.startswith("结果共 ")]
    assert fact_lines == [long_result_fact(len(stored), link=None, task_id=task_id) for task_id in task_ids]
    indexes = [index for index, line in enumerate(lines) if line.startswith("结果共 ")]
    assert indexes == [1, 2, 3]
    rest_at = result.index(rest)
    links_at = result.index(links)
    for line in fact_lines:
        assert result.index(line) < rest_at
        assert result.index(line) < links_at


def test_a_completion_turn_at_or_below_the_threshold_leaves_the_reply_byte_identical(
        monkeypatch: pytest.MonkeyPatch, origin_main) -> None:
    """Short or missing stored results change neither path. Both stay equal to origin/main's builders."""
    from looper.agents.tiers.background_turn import _with_long_result_facts

    body = _completion_body("任务做完了。", "细节看下面。", "[task-a](http://h/#tasks/a)")
    rows = [{"task_id": "task-a", "payload": {}}, {"task_id": "task-b", "payload": {}}]
    held: dict[str, str | None] = {"stored": None}

    async def load(_task_id: str) -> dict[str, object]:
        return {"summary": held["stored"], "run_no": 1, "delivery": None}

    monkeypatch.setattr("looper.db.task_delivery.load_delivery_inputs", load)
    agent = SimpleNamespace(_config=SimpleNamespace(dashboard_url=""))
    summary = "## Delivered\n" + MODEL
    for stored in (None, "", "y" * (TRIGGER_CHARS - 1), "y" * TRIGGER_CHARS):
        held["stored"] = stored
        result = asyncio.run(_with_long_result_facts(agent, rows, body))
        assert result is body
        assert result.encode() == body.encode()
        assert "结果共" not in result and PLANNER_NOTE_LEAD not in result
        built = notice_text(TASK, "calc", "completed", summary, channel=NotifyChannel.TELEGRAM,
                            dashboard_url=DASHBOARD)
        main_built = origin_main.notice_text(TASK, "calc", "completed", summary, channel=NotifyChannel.TELEGRAM,
                                             dashboard_url=DASHBOARD)
        final = with_long_result_fact(
            built, stored, link=chat_fact_link(DASHBOARD, TASK, NotifyChannel.TELEGRAM, group=False),
            task_id=TASK, lead=None)
        assert final is built and final == main_built and final.encode() == main_built.encode()
        web = web_end_text("completed", "calc", summary)
        web_main = origin_main.web_end_text("completed", "calc", summary)
        web_final = with_long_result_fact(
            web, stored, link=web_fact_link(DASHBOARD, TASK), task_id=TASK, lead=None)
        assert web_final is web and web_final == web_main and web_final.encode() == web_main.encode()
