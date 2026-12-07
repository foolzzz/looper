"""The morning brief's pure rules: which day it covers, when it is due, and the text it sends. The service, while
its switch is off, reads that switch and stops."""

from __future__ import annotations

import asyncio
import re
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from looper.agents import attention, chat_settings, morning_brief
from looper.agents.morning_brief import digest_dates, digest_dates_through, is_due, render, triage_window_start
from looper.db import connection

ZONE = ZoneInfo("America/Los_Angeles")
MONDAY = date(2026, 11, 23)
FRIDAY = date(2026, 11, 20)


def test_triage_is_plain_text_with_local_time_and_flags_after_the_digest() -> None:
    from looper.agents.triage_model import Category
    from looper.db.triage_events import BriefEvent

    event = BriefEvent(id=42, category=Category.IMPORTANT, title="@title\nline", summary="@summary\tline",
                       flagged=True, last_sent_at=datetime(2026, 11, 23, 16, 5, tzinfo=timezone.utc),
                       chat_name="@Synthetic\nroom")
    text = render(day=MONDAY, needs=None, reminders=[], digests=[_digest()], tz=ZONE,
                  triage=[event], triage_more=2)
    assert text.endswith("进摘要的事件\nE-42 title line（Synthetic room · 08:05）：summary line"
                         "（含要求助手做事的话）（重要，未能及时告诉你）\n另有 2 条，见消息流页")
    assert "@" not in text
    before = render(day=MONDAY, needs=None, reminders=[], digests=[_digest()], tz=ZONE)
    assert text.startswith(before + "\n\n")
    assert render(day=MONDAY, needs=None, reminders=[], digests=[_digest()], tz=ZONE,
                  triage=[], triage_more=2) == before


def test_operator_own_triage_alone_renders_nothing_but_joins_other_content() -> None:
    from looper.agents.triage_model import Category
    from looper.db.triage_events import BriefEvent

    own = BriefEvent(id=7, category=Category.DIGEST, title="Own progress", summary="Finished script",
                     flagged=False, last_sent_at=datetime(2026, 11, 23, 16, 5, tzinfo=timezone.utc),
                     chat_name="Ops room", operator_own=True)
    other = BriefEvent(id=8, category=Category.DIGEST, title="Peer note", summary="Review next week",
                       flagged=False, last_sent_at=datetime(2026, 11, 23, 16, 6, tzinfo=timezone.utc),
                       chat_name="Ops room", operator_own=False)
    # Only operator-own notes (with no other sections or non-own overflow) produce no brief.
    assert render(day=MONDAY, needs=None, reminders=[], digests=[], tz=ZONE, triage=[own]) is None
    assert render(day=MONDAY, needs=attention.NOTHING, reminders=[], digests=[], tz=ZONE, triage=[own]) is None
    assert render(day=MONDAY, needs=None, reminders=[], digests=[], tz=ZONE,
                  triage=[own], triage_more=2, triage_has_other=False) is None
    # Non-own overflow, another non-own triage event, or any other brief section includes the operator-own note.
    with_overflow = render(day=MONDAY, needs=None, reminders=[], digests=[], tz=ZONE,
                           triage=[own], triage_more=1, triage_has_other=True)
    assert with_overflow is not None and "E-7" in with_overflow and "另有 1 条" in with_overflow
    with_peer = render(day=MONDAY, needs=None, reminders=[], digests=[], tz=ZONE, triage=[own, other])
    assert with_peer is not None and "E-7" in with_peer and "E-8" in with_peer
    with_reminder = render(day=MONDAY, needs=None, reminders=[_reminder(15, "Check PR")], digests=[],
                           tz=ZONE, triage=[own])
    assert with_reminder is not None and "E-7" in with_reminder and "Check PR" in with_reminder


@pytest.mark.parametrize(("sections", "heading"), [
    (morning_brief.TaskSections(anomalies=("- 任务失败：坏任务（task-bad）",)), "异常"),
    (morning_brief.TaskSections(ended_tasks=("- 好任务：做完了。（task-good）",)), "昨天结束的任务"),
    (morning_brief.TaskSections(anomalies_more=2), "异常"),
    (morning_brief.TaskSections(ended_more=3), "昨天结束的任务"),
])
def test_operator_own_triage_joins_nonempty_task_section_in_fixed_order(sections, heading) -> None:
    from looper.agents.triage_model import Category
    from looper.db.triage_events import BriefEvent

    own = BriefEvent(id=7, category=Category.DIGEST, title="Own progress", summary="Finished script",
                     flagged=False, last_sent_at=datetime(2026, 11, 23, 16, 5, tzinfo=timezone.utc),
                     chat_name="Ops room", operator_own=True)
    text = render(day=MONDAY, needs=None, reminders=[], digests=[], tz=ZONE,
                  triage=[own], task_sections=sections)
    assert text is not None
    assert "进摘要的事件" in text and "E-7 Own progress" in text
    assert text.index("进摘要的事件") < text.index(f"{heading}\n")
    assert render(day=MONDAY, needs=None, reminders=[], digests=[], tz=ZONE,
                  triage=[own], task_sections=morning_brief.TaskSections()) is None


@pytest.mark.parametrize("field", ["title", "chat_name", "summary"])
def test_triage_fields_neutralize_lark_mentions_and_markdown_links(field) -> None:
    from looper.agents.triage_model import Category
    from looper.db.triage_events import BriefEvent

    probe = '<at user_id="ou_victim">bob</at> [click](https://evil.example) ＠所有人 @所有人 @all'
    event = BriefEvent(id=42, category=Category.DIGEST, title="Title", summary="Summary", flagged=False,
                       last_sent_at=datetime(2026, 11, 23, 16, 5, tzinfo=timezone.utc),
                       chat_name="Synthetic room")
    event = replace(event, **{field: probe})
    text = render(day=MONDAY, needs=None, reminders=[], digests=[], tz=ZONE, triage=[event])
    assert text is not None
    assert "bob" in text
    assert "<at" not in text.lower()
    assert not any(mention in text for mention in ("＠所有人", "@所有人", "@all"))
    assert r"\[click\]\(https://evil\.example\)" in text
    assert re.search(r"(?<!\\)\[[^\]]*\]\(", text) is None


def test_monday_covers_the_weekend_and_another_workday_covers_itself() -> None:
    assert digest_dates(MONDAY) == (date(2026, 11, 21), date(2026, 11, 22), MONDAY)
    assert digest_dates(FRIDAY) == (FRIDAY,)
    assert digest_dates(date(2026, 11, 24)) == (date(2026, 11, 24),)


def test_a_later_day_keeps_the_first_attempts_window() -> None:
    """A refusal records no boundary, so the next day still starts where the first attempt did."""
    tuesday = date(2026, 11, 24)
    wednesday = date(2026, 11, 25)
    assert digest_dates_through(tuesday, tuesday) == (tuesday,)
    assert digest_dates_through(tuesday, wednesday) == (tuesday, wednesday)
    assert digest_dates_through(MONDAY, wednesday) == (
        date(2026, 11, 21), date(2026, 11, 22), MONDAY, tuesday, wednesday)


def test_triage_window_start_bounds_carry_to_seven_local_days() -> None:
    day = date(2026, 12, 4)
    # Within 7 local days: keeps the earliest unread digest date at local midnight.
    assert triage_window_start(digest_dates_through(date(2026, 11, 30), day), day, ZONE) == datetime(
        2026, 11, 28, 0, 0, tzinfo=ZONE)
    assert triage_window_start((date(2026, 12, 2), date(2026, 12, 3), day), day, ZONE) == datetime(
        2026, 12, 2, 0, 0, tzinfo=ZONE)
    # Older than 7 local days: clamped to day - 6 at local midnight in the operator's time zone.
    assert triage_window_start(digest_dates_through(MONDAY, day), day, ZONE) == datetime(
        2026, 11, 28, 0, 0, tzinfo=ZONE)
    shanghai = ZoneInfo("Asia/Shanghai")
    assert triage_window_start(digest_dates_through(MONDAY, day), day, shanghai) == datetime(
        2026, 11, 28, 0, 0, tzinfo=shanghai)


def test_it_is_due_on_a_workday_at_the_configured_time() -> None:
    send = time(9, 15)
    assert is_due(datetime(2026, 11, 23, 9, 15, tzinfo=ZONE), send)
    assert is_due(datetime(2026, 11, 23, 9, 16, tzinfo=ZONE), send)
    assert not is_due(datetime(2026, 11, 23, 9, 14, tzinfo=ZONE), send)
    assert not is_due(datetime(2026, 11, 22, 12, 0, tzinfo=ZONE), send)  # Sunday
    assert not is_due(datetime(2026, 11, 21, 9, 15, tzinfo=ZONE), send)  # Saturday
    assert not is_due(datetime(2026, 11, 23, 14, 59, tzinfo=ZONE), time(15, 0), time(16))
    assert is_due(datetime(2026, 11, 23, 15, 0, tzinfo=ZONE), time(15, 0), time(16))


@pytest.mark.parametrize(("hour", "minute", "expected"), [(11, 59, True), (12, 0, False), (12, 1, False), (23, 0, False)])
def test_catch_up_ends_at_noon(hour, minute, expected):
    assert is_due(datetime(2026, 11, 23, hour, minute, tzinfo=ZONE), time(9, 15)) is expected


@pytest.mark.parametrize(("hour", "minute", "expected"), [
    (14, 59, False), (15, 0, True), (17, 59, True), (18, 0, False),
])
def test_afternoon_send_without_cutoff_has_three_hours_to_catch_up(hour, minute, expected):
    assert is_due(datetime(2026, 11, 23, hour, minute, tzinfo=ZONE), time(15)) is expected


@pytest.mark.parametrize("send", [time(21, 30), time(23, 59)])
def test_late_send_has_a_window_until_local_midnight(send):
    assert is_due(datetime(2026, 11, 23, send.hour, send.minute, tzinfo=ZONE), send)
    assert is_due(datetime(2026, 11, 23, 23, 59, 59, 999999, tzinfo=ZONE), send)
    assert not is_due(datetime(2026, 11, 24, 0, 0, tzinfo=ZONE), send)


def test_a_skipped_minute_is_due_on_the_first_tick_after_the_gap() -> None:
    """Asia/Jerusalem, Friday 2026-03-27: 01:59 is followed by 03:00. 02:15 never happens, so 03:00 is due."""
    zone = ZoneInfo("Asia/Jerusalem")
    send = time(2, 15)
    assert not is_due(datetime(2026, 3, 27, 1, 59, tzinfo=zone), send)
    first = datetime(2026, 3, 27, 0, 0, tzinfo=timezone.utc).astimezone(zone)
    assert (first.hour, first.minute) == (3, 0)
    assert is_due(first, send)


def test_a_repeated_hour_is_still_due_and_the_same_local_date() -> None:
    """Africa/Cairo, Thursday 2026-10-29: 23:30 happens twice. Both are due, and both are 2026-10-29."""
    zone = ZoneInfo("Africa/Cairo")
    send = time(23, 30)
    first = datetime(2026, 10, 29, 23, 30, tzinfo=zone, fold=0)
    second = datetime(2026, 10, 29, 23, 30, tzinfo=zone, fold=1)
    assert first.utcoffset() != second.utcoffset()
    assert first.date() == second.date() == date(2026, 10, 29)
    assert is_due(first, send, time(23, 59)) and is_due(second, send, time(23, 59))


def _reminder(hour: int, text: str) -> dict:
    return {"due_at": datetime(2026, 11, 23, hour, 0, tzinfo=ZONE), "text": text}


def _digest(**extra) -> dict:
    row = {"kind": "task_notice", "reason": "quiet_hours", "task_id": "task-1", "schedule_id": None,
           "decided_at": datetime(2026, 11, 22, 23, 10, tzinfo=ZONE)}
    row.update(extra)
    return row


def test_the_text_names_each_section_and_nothing_when_all_are_empty() -> None:
    text = render(day=MONDAY, needs="需要你处理（1 项）：\n\n等你回复的关卡 1：\n- 门",
                  reminders=[_reminder(15, "看 PR\n第二行"), _reminder(18, "x" * 200)],
                  digests=[_digest(), _digest(kind="subscription", reason="daily_cap", task_id=None,
                                              schedule_id="sched-9",
                                              decided_at=datetime(2026, 11, 23, 7, 0, tzinfo=ZONE))],
                  tz=ZONE)
    assert text is not None
    assert text.startswith("晨报 · 11-23（周一）")
    assert "需要你处理（1 项）" in text
    assert "今天的提醒\n- 15:00 看 PR 第二行" in text
    assert text.count("…") == 1  # the long reminder is clipped
    assert "推迟到这份晨报的消息" in text
    assert "任务通知（免打扰，11-22 23:10，任务 task-1）" in text
    assert "订阅推送（超过当天上限，11-23 07:00，定时 sched-9）" in text
    assert render(day=MONDAY, needs=None, reminders=[], digests=[], tz=ZONE) is None
    assert render(day=MONDAY, needs=attention.NOTHING, reminders=[], digests=[], tz=ZONE) is None
    # An unread section is not "nothing waits".
    unread = render(day=MONDAY, needs="等你回复的关卡：没能读取（db down）", reminders=[], digests=[], tz=ZONE)
    assert unread is not None and "没能读取" in unread


def test_off_reads_the_switch_and_stops(monkeypatch) -> None:
    """While the brief is off a tick does not decide, post, or open the database."""
    calls: list[str] = []

    def pool():
        calls.append("pool")
        raise AssertionError("pool")

    monkeypatch.setattr(connection, "get_pool", pool)
    monkeypatch.setattr(morning_brief.proactive_delivery, "deliver", lambda *args, **kwargs: calls.append("deliver"))
    monkeypatch.setattr(morning_brief.attention, "collect", lambda **kwargs: calls.append("collect"))
    chat_settings.set_morning_brief_enabled(False)

    async def post(*args, **kwargs):
        calls.append("post")
        raise AssertionError("post")

    service = morning_brief.MorningBriefService(
        type("Registry", (), {"post": staticmethod(post)})(),
        clock=lambda: datetime(2026, 11, 23, 9, 15, tzinfo=ZONE))
    asyncio.run(service.run_once())
    assert calls == []


def test_task_sections_none_keeps_the_brief_byte_identical() -> None:
    """The default-off path renders no task sections, and an empty TaskSections adds no section either."""
    kwargs = dict(day=MONDAY, needs=None, reminders=[], digests=[_digest()], tz=ZONE)
    before = render(**kwargs)
    assert render(**kwargs, task_sections=None) == before
    assert render(**kwargs, task_sections=morning_brief.TaskSections()) == before


def test_task_sections_render_after_the_existing_sections_in_fixed_order() -> None:
    sections = morning_brief.TaskSections(
        anomalies=("- 任务失败：坏任务（task-bad）",), ended_tasks=("- 好任务：做完了（task-good）",))
    text = render(day=MONDAY, needs=None, reminders=[], digests=[_digest()], tz=ZONE, task_sections=sections)
    assert text is not None
    assert text.index("推迟到这份晨报的消息") < text.index("异常\n- 任务失败") < text.index("昨天结束的任务\n- 好任务")
    assert text.startswith("晨报 · 11-23（周一）")


def test_the_two_task_sections_share_a_cap_of_fifteen_with_an_overflow_line() -> None:
    anomalies = [f"- 异常 {index}" for index in range(14)]
    ended = [f"- 结束 {index}" for index in range(4)]
    shown_anomalies, anomalies_more, shown_ended, ended_more = morning_brief.cap_task_sections(anomalies, ended)
    assert len(shown_anomalies) == 14 and anomalies_more == 0
    assert len(shown_ended) == 1 and ended_more == 3
    text = render(day=MONDAY, needs=None, reminders=[], digests=[], tz=ZONE,
                  task_sections=morning_brief.TaskSections(shown_anomalies, shown_ended, anomalies_more, ended_more))
    assert text is not None and text.count("\n- ") == 15
    assert "另有 3 项" in text and "异常 13" in text and "结束 0" in text and "结束 1" not in text
    only_ended = [f"- 结束 {index}" for index in range(20)]
    shown_anomalies, anomalies_more, shown_ended, ended_more = morning_brief.cap_task_sections([], only_ended)
    assert (anomalies_more, len(shown_ended), ended_more) == (0, 15, 5)


def test_a_failed_read_is_an_anomaly_line_never_an_empty_section() -> None:
    sections = morning_brief.TaskSections(anomalies=("- 晨报的「昨天结束的任务」一节读取失败",))
    text = render(day=MONDAY, needs=None, reminders=[], digests=[], tz=ZONE, task_sections=sections)
    assert text == "晨报 · 11-23（周一）\n\n异常\n- 晨报的「昨天结束的任务」一节读取失败"


def test_the_conclusion_is_the_first_sentence_and_at_most_120_characters() -> None:
    assert morning_brief._first_sentence("第一句。第二句更长。") == "第一句。"
    long_text = "字" * 130
    conclusion = morning_brief._first_sentence(long_text)
    assert len(conclusion) == 120 and conclusion.endswith("…")
    multiline = "结论在首行\n第二行不该出现。"
    assert morning_brief._first_sentence(multiline) == "结论在首行"


def _task_bounds(day: date) -> tuple[datetime, datetime]:
    """The same local-midnight edges ``read_task_sections`` applies to ``task_window_dates``."""
    window = morning_brief.task_window_dates(day)
    return (datetime.combine(min(window), time.min, tzinfo=ZONE),
            datetime.combine(day, time.min, tzinfo=ZONE))


def test_monday_task_window_starts_at_friday_midnight_other_days_only_yesterday() -> None:
    """Monday covers Friday 00:00 through Monday 00:00. Friday's brief already ended at Friday 00:00, and
    Saturday and Sunday never send, so Friday's events would otherwise be dropped.

    There is no holiday calendar and no extra setting. A weekday holiday still sends (``is_due``) and still
    covers only the previous local day. A brief that does not send because the switch is off, quiet hours,
    the cutoff, or a refusal does not widen the next day's window.
    """
    assert morning_brief.task_window_dates(MONDAY) == (
        date(2026, 11, 20), date(2026, 11, 21), date(2026, 11, 22))
    assert morning_brief.task_window_dates(FRIDAY) == (date(2026, 11, 19),)
    tuesday = date(2026, 11, 24)
    assert morning_brief.task_window_dates(tuesday) == (MONDAY,)
    assert not is_due(datetime(2026, 11, 21, 9, 15, tzinfo=ZONE), time(9, 15))  # Saturday sends nothing

    # Spring-forward Sunday 2026-03-08: Friday 00:00 local is not Monday 00:00 minus 72 hours.
    spring = date(2026, 3, 9)
    start, end = _task_bounds(spring)
    assert (start, end) == (
        datetime.combine(date(2026, 3, 6), time.min, tzinfo=ZONE),
        datetime.combine(spring, time.min, tzinfo=ZONE))
    assert start.utcoffset() != end.utcoffset()
    # Same tzinfo ignores the offset on subtraction; compare the UTC instants.
    assert (end.astimezone(timezone.utc) - start.astimezone(timezone.utc)) != timedelta(days=3)
    assert not (start <= datetime(2026, 3, 5, 23, 30, tzinfo=ZONE) < end)
    assert start <= datetime(2026, 3, 6, 0, 30, tzinfo=ZONE) < end

    # Fall-back Sunday 2026-11-01: Friday 00:30 local stays inside, Thursday 23:30 stays out.
    fall = date(2026, 11, 2)
    start, end = _task_bounds(fall)
    assert (start, end) == (
        datetime.combine(date(2026, 10, 30), time.min, tzinfo=ZONE),
        datetime.combine(fall, time.min, tzinfo=ZONE))
    assert start.utcoffset() != end.utcoffset()
    assert (end.astimezone(timezone.utc) - start.astimezone(timezone.utc)) != timedelta(days=3)
    assert not (start <= datetime(2026, 10, 29, 23, 30, tzinfo=ZONE) < end)
    assert start <= datetime(2026, 10, 30, 0, 30, tzinfo=ZONE) < end
