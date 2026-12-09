"""The weekday morning brief (morning brief RFC): one message to the operator's direct chat.

On a workday, at ``morning_brief.time`` (09:15 by default) in ``user.timezone`` (else the server's zone), the
service sends one brief through ``deliver``: what waits for the operator (the needs-you summary), reminders due
that local day, and proactive messages held for the digest. Every brief reads from the first attempt's digest
dates (Monday also Saturday and Sunday) through the day being sent, except digest rows already recorded by id.
The claim stores the ids that read returned, in that same write. A sent or uncertain brief records those ids,
in the same transaction as its row. A refusal records none and clears the stored ids, so a Tuesday brief that
was rejected is still in Wednesday's. Immediately before the channel call, the sender commits ``send_started_at``.
If it stops before that boundary, recovery refunds the attempt and consumes nothing. After that boundary,
recovery consumes exactly the stored ids and does not scan by time: a row whose insert had not committed is
still read once, on the next brief. A digest row whose schedule is already a line in that needs section is not
listed again: the line gains how many deferred pushes that schedule has, the row is left out of the digest section, and its id is still
one of the ids the read returned, so it is claimed and consumed with the rest. With triage enabled, the operator
DM also gets owned digest and important fallback events, using
the same window (bounded to the last 7 local days in the operator's time zone) and exact-id claim/settlement/recovery policy. No model sees those rendered fields.
Nothing in any section means
nothing is sent. The switch, the channel and the operator are read again after the summary and again
immediately before the post. The switch is read once more after the operator query returns: it can be turned
off while that query runs. A fresh claim that then fails the check is deleted. A claim that continued a refusal
is put back as that refusal, with the attempt count it had, so a later day still sees the first attempt. A
brief with something to say is sent uncounted outside quiet hours and before the local cutoff (12:00 by
default). Quiet or expired ticks retain the first unread date and consume nothing for the next eligible brief. ``decide`` records that
only while ``delivery.enabled`` is on, under the same key as the post, and the channel receipt is written on
that row. A later try replaces a rejected receipt on that row. One already recorded as sent or unknown keeps
its outcome, sent time and external id.

``morning_brief.enabled`` is off by default. While it is off a tick reads the in-memory switch and stops. One
row of ``morning_briefs`` per local date and direct chat makes a restart and a second server send it at most
once; a send that stopped in the middle is ``uncertain`` and is not sent again.

With ``morning_brief.task_sections`` on (separate switch, off by default) a bot DM brief gains two code-written
sections after the existing ones: "异常" (tasks that failed in the task window, unhealthy message
sources, completion-turn fallbacks; a sub-read that fails is one anomaly line, never an empty section) and
"昨天结束的任务" (completed tasks not created by a schedule, each with the first sentence of its summary).
The two sections share a cap of 15 lines. The window is the previous local day; Monday starts at Friday 00:00
local and runs through Sunday, because Friday's brief ends at Friday 00:00 and the weekend sends nothing.
A weekday holiday still sends and does not widen the window. There is no holiday calendar and no extra setting.
A brief skipped for any other reason does not widen the next day. While the switch is off those rows are neither
read nor rendered, so the brief stays byte-identical.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from ..db import chat as db_chat, connection, manager_events, morning_briefs as store, operator_sessions
from ..db import proactive_deliveries as deliveries, triage_events
from ..db import reminders as reminder_store
from ..db.tasks import task_name
from ..db.triage_events import BriefEvent
from . import attention, chat_settings, proactive_delivery, triage_settings, turn_metrics
from .channels.base import PostOutcome
from .completion_events import WEB_CHANNEL_ID
from .links import task_link
from .operator_identity import OPERATOR_KEY, operator_dm_target
from .proactive_delivery import ChatKind, Delivery, DeliveryKind, DeliveryState, Outcome, Urgency
from .reminders import target
from .subscriptions import strip_mentions
from .task_notice import NotifyTarget, TargetKind

logger = logging.getLogger(__name__)

TICK_SECONDS = 30.0
ATTEMPTS = 3  # refusals before the brief is left failed
STOP_GRACE_SECONDS = 15.0
TRIAGE_CARRY_DAYS = 7  # inclusive of the brief's local date (starts at day - 6 local midnight)
_CANCEL_SHARE = 0.25
_LOCK = (741926, 1)  # session advisory lock; 741923 is intent push, 741925 is reminders
_WEEKDAYS = "一二三四五六日"
_BOT_TYPES = frozenset({"telegram", "lark", "lark_bot"})
_KIND_LABELS = {"gate_reminder": "关卡提醒", "task_notice": "任务通知", "subscription": "订阅推送",
                "intent": "意图", "completion": "收尾", "user_reminder": "提醒", "metrics_alert": "质量告警",
                "message_stream_alert": "消息流告警", "triage": "事件分流"}
_REASON_LABELS = {"outside_active_hours": "不在生效时段", "quiet_hours": "免打扰", "daily_cap": "超过当天上限"}
_DETAIL_MAX = 500
# The anomalies and ended-tasks sections share this cap (completion ledger RFC section 5.2).
TASK_SECTION_CAP = 15
TASK_CONCLUSION_MAX_CHARS = 120
_HEALTH_LABELS = {"stale": "停滞", "degraded": "降级"}


def task_window_dates(day: date) -> tuple[date, ...]:
    """Local days whose task events belong in this brief.

    A non-Monday brief covers the previous local day, ``[yesterday 00:00, day 00:00)``. Monday covers Friday,
    Saturday and Sunday, ``[Friday 00:00, Monday 00:00)``. Friday's own brief ends at Friday 00:00, and Saturday
    and Sunday never send, so a Friday event would otherwise never appear. ``read_task_sections`` takes those
    edges as the zone's local midnights, not a fixed multiple of 24 hours, so a DST change does not slide them.

    There is no holiday calendar and no extra setting. A weekday holiday still sends (``is_due``) and still
    covers only the previous local day. A brief that does not send for any other reason (the switch is off,
    quiet hours, the cutoff, or a refusal) does not widen the next day's window.
    """
    if day.weekday() == 0:
        return (day - timedelta(days=3), day - timedelta(days=2), day - timedelta(days=1))
    return (day - timedelta(days=1),)


def _first_sentence(text: str) -> str:
    """The first sentence of a task's summary, as one plain line of at most 120 characters."""
    line = text.strip().split("\n", 1)[0]
    match = re.search(r"[。！？.!?]", line)
    if match:
        line = line[:match.end()]
    return _plain(line)[:TASK_CONCLUSION_MAX_CHARS]


@dataclass(frozen=True)
class TaskSections:
    """The rendered lines of the two optional sections, plus how many lines each section had to leave out."""

    anomalies: tuple[str, ...] = ()
    ended_tasks: tuple[str, ...] = ()
    anomalies_more: int = 0
    ended_more: int = 0


@dataclass(frozen=True)
class _RenderedBrief:
    """Rendered brief text paired with the exact triage event ids included in that text."""

    text: str | None
    triage_ids: tuple[int, ...] = ()


def cap_task_sections(anomalies: Sequence[str], ended_tasks: Sequence[str]
                      ) -> tuple[tuple[str, ...], int, tuple[str, ...], int]:
    """Anomalies fill first, then ended tasks, up to ``TASK_SECTION_CAP`` lines across both sections."""
    shown_anomalies = tuple(anomalies[:TASK_SECTION_CAP])
    room = max(0, TASK_SECTION_CAP - len(shown_anomalies))
    shown_ended = tuple(ended_tasks[:room])
    return (shown_anomalies, len(anomalies) - len(shown_anomalies),
            shown_ended, len(ended_tasks) - len(shown_ended))


def digest_dates(day: date) -> tuple[date, ...]:
    """The digest dates a chat's first brief covers: Monday also takes Saturday and Sunday, so a Friday night's
    deferral is not dropped. A later brief reads what that chat has not yet consumed."""
    if day.weekday() == 0:
        return (day - timedelta(days=2), day - timedelta(days=1), day)
    return (day,)


def digest_dates_through(origin: date, day: date) -> tuple[date, ...]:
    """Digest dates from a chat's first attempt ``origin`` through ``day``.

    The attempt's own window is ``digest_dates(origin)`` (Monday also takes the weekend). While no brief has
    recorded a consumption boundary, a later day keeps reading from the start of that window."""
    start = min(digest_dates(origin))
    if day < start:
        return digest_dates(origin)
    return tuple(start + timedelta(days=offset) for offset in range((day - start).days + 1))


def triage_window_start(dates: Sequence[date], day: date, tz: ZoneInfo) -> datetime:
    """Start of the triage read window in ``tz``: earliest unread digest date, bounded to ``TRIAGE_CARRY_DAYS``
    local days ending on ``day`` (``day - 6`` at local midnight) so carried notes never widen the window."""
    floor = day - timedelta(days=TRIAGE_CARRY_DAYS - 1)
    start_day = max(min(dates), floor) if dates else floor
    return datetime.combine(start_day, time.min, tzinfo=tz)


def is_due(local: datetime, send_at: time, cutoff: time | chat_settings.MorningBriefBoundary | None = None) -> bool:
    """Whether ``local`` is a workday at or after ``send_at`` and strictly before ``cutoff``. A minute the clocks skip
    is due on the first tick after the gap; a repeated hour is still the same local date, so the row sends once."""
    if local.weekday() >= 5:
        return False
    if cutoff is None:
        cutoff = chat_settings.derived_morning_brief_cutoff(send_at.strftime("%H:%M"))
    local_time = local.time().replace(tzinfo=None)
    return send_at.replace(tzinfo=None) <= local_time and (
        cutoff is chat_settings.MorningBriefBoundary.END_OF_DAY or local_time < cutoff.replace(tzinfo=None))


def _plain(text: str) -> str:
    return attention._plain(text)


def _reminder_line(row: Mapping[str, Any], tz: ZoneInfo) -> str:
    local = row["due_at"].astimezone(tz)
    return f"- {local:%H:%M} {_plain(row['text'])}"


def _digest_line(row: Mapping[str, Any], tz: ZoneInfo, *, dashboard_url: str = "") -> str:
    if row.get("rule_notice"):
        from .intent_rule_delivery import notice_text
        return "- " + notice_text(row["rule_notice"], dashboard_url=dashboard_url).replace("\n", "；")
    kind = _KIND_LABELS.get(row["kind"], row["kind"])
    reason = _REASON_LABELS.get(row["reason"], row["reason"])
    when = row["decided_at"].astimezone(tz)
    bits = [reason, f"{when:%m-%d %H:%M}"]
    if row.get("task_id"):
        bits.append(f"任务 {row['task_id']}")
    if row.get("schedule_id"):
        bits.append(f"定时 {row['schedule_id']}")
    return f"- {kind}（{'，'.join(bits)}）"


def _schedule_id(item: Mapping[str, Any]) -> str | None:
    key = item.get("key")
    prefix = "schedule:"
    if isinstance(key, str) and key.startswith(prefix):
        return key[len(prefix):]
    return None


def _with_deferred_note(line: str, count: int) -> str:
    note = f"，另有 {count} 条推迟的推送"
    if line.endswith("）"):
        return f"{line[:-1]}{note}）"
    return f"{line}{note}"


def _replace_line_once(text: str, line: str, replacement: str) -> str | None:
    lines = text.split("\n")
    for index, current in enumerate(lines):
        if current == line:
            lines[index] = replacement
            return "\n".join(lines)
    return None


def _fold_same_source(needs: str | None, digests: list[Mapping[str, Any]], summary: Mapping[str, Any]
                      ) -> tuple[str | None, list[Mapping[str, Any]]]:
    """One schedule, one line: deferred rows for a schedule the needs section lists join that line.

    Any other row stays in the digest section, in the same order. A row whose schedule line is not in ``needs``
    stays too. This does not decide which ids are consumed."""
    if not needs or needs == attention.NOTHING or not digests:
        return needs, digests
    items: list[Mapping[str, Any]] = []
    for section in summary.get("sections") or ():
        if section.get("kind") == "schedules" and section.get("state") == "ok":
            items.extend(section.get("items") or ())
    listed: set[str] = set()
    for item in items:
        schedule_id = _schedule_id(item)
        if schedule_id:
            listed.add(schedule_id)
    counts: dict[str, int] = {}
    for row in digests:
        schedule_id = row.get("schedule_id")
        if schedule_id in listed:
            counts[schedule_id] = counts.get(schedule_id, 0) + 1
    if not counts:
        return needs, list(digests)
    text = needs
    folded: set[str] = set()
    now = datetime.now(timezone.utc)
    for item in items:
        schedule_id = _schedule_id(item)
        count = counts.get(schedule_id or "")
        if not schedule_id or not count:
            continue
        line = attention._line("schedules", item, now)
        updated = _replace_line_once(text, line, _with_deferred_note(line, count))
        if updated is None:
            continue
        text = updated
        folded.add(schedule_id)
    if not folded:
        return needs, list(digests)
    return text, [row for row in digests if row.get("schedule_id") not in folded]


def _render_brief(*, day: date, needs: str | None, reminders: list[Mapping[str, Any]], digests: list[Mapping[str, Any]],
                  tz: ZoneInfo, triage: Sequence[BriefEvent] = (), triage_more: int = 0, dashboard_url: str = "",
                  summary: Mapping[str, Any] | None = None, failed_reminders: Sequence[Mapping[str, Any]] = (),
                  task_sections: TaskSections | None = None, triage_has_other: bool | None = None) -> _RenderedBrief:
    listed = {item["key"] for section in (summary or {}).get("sections", ())
              if section["kind"] == "reminders" and section["state"] == "ok" for item in section["items"]
              } if needs and needs != attention.NOTHING else set()
    failures = [attention._reminder_item(row) for row in failed_reminders if f"reminder:{row['id']}" not in listed]
    shown = listed | {item["key"] for item in failures}
    digests = [row for row in digests if not (
        row["kind"] == "user_reminder" and f"reminder:{row.get('source_ref')}" in shown)]
    if summary is not None:
        needs, digests = _fold_same_source(needs, digests, summary)
    sections: list[str] = []
    if needs and needs != attention.NOTHING:
        sections.append(needs)
    if reminders:
        sections.append("今天的提醒\n" + "\n".join(_reminder_line(row, tz) for row in reminders))
    if failures:
        sections.append("未确认送达的提醒\n" + "\n".join(
            attention._line("reminders", item, datetime.now(timezone.utc))
            + f"；回复「取消提醒 {item['ref']}」处理" for item in failures))
    if digests:
        sections.append("推迟到这份晨报的消息\n" + "\n".join(_digest_line(row, tz, dashboard_url=dashboard_url) for row in digests))
    task_blocks: list[str] = []
    if task_sections is not None:
        if task_sections.anomalies or task_sections.anomalies_more:
            lines = [*task_sections.anomalies]
            if task_sections.anomalies_more:
                lines.append(f"另有 {task_sections.anomalies_more} 项")
            task_blocks.append("异常\n" + "\n".join(lines))
        if task_sections.ended_tasks or task_sections.ended_more:
            lines = [*task_sections.ended_tasks]
            if task_sections.ended_more:
                lines.append(f"另有 {task_sections.ended_more} 项")
            task_blocks.append("昨天结束的任务\n" + "\n".join(lines))
    has_other_triage = any(not event.operator_own for event in triage) if triage_has_other is None else triage_has_other
    rendered_triage_ids: tuple[int, ...] = ()
    if triage and (sections or task_blocks or has_other_triage):
        lines = [_triage_line(event, tz) for event in triage]
        if triage_more > 0:
            lines.append(f"另有 {triage_more} 条，见消息流页")
        sections.append("进摘要的事件\n" + "\n".join(lines))
        rendered_triage_ids = tuple(event.id for event in triage)
    sections.extend(task_blocks)
    if not sections:
        return _RenderedBrief(None)
    title = f"晨报 · {day:%m-%d}（周{_WEEKDAYS[day.weekday()]}）"
    return _RenderedBrief("\n\n".join([title, *sections]), rendered_triage_ids)


def render(*, day: date, needs: str | None, reminders: list[Mapping[str, Any]], digests: list[Mapping[str, Any]],
           tz: ZoneInfo, triage: Sequence[BriefEvent] = (), triage_more: int = 0, dashboard_url: str = "",
           summary: Mapping[str, Any] | None = None, failed_reminders: Sequence[Mapping[str, Any]] = (),
           task_sections: TaskSections | None = None, triage_has_other: bool | None = None) -> str | None:
    """The brief, or None when every section is empty. ``needs`` is the needs-you summary; the empty summary is
    not a section. Fold reminder digests into their needs/fallback lines, then schedule digests into their
    schedule lines, without changing the consumed ids. ``task_sections`` None keeps the brief byte-identical to
    a brief without the optional anomalies and ended-tasks sections. Operator-own triage digest notes do not trigger
    a brief on their own; when another section (including non-empty task sections) or non-operator triage event is
    present they are included normally."""
    return _render_brief(
        day=day, needs=needs, reminders=reminders, digests=digests, tz=tz, triage=triage, triage_more=triage_more,
        dashboard_url=dashboard_url, summary=summary, failed_reminders=failed_reminders, task_sections=task_sections,
        triage_has_other=triage_has_other).text


async def _brief_summary(summary: dict[str, Any]) -> dict[str, Any]:
    """With attention off, terminal reminders use their own brief lines; keep other brief sources unchanged."""
    if await attention.enabled():
        return summary
    sections = [section for section in summary["sections"] if section["kind"] != "reminders"]
    return {**summary, "sections": sections, "total": sum(s["count"] for s in sections if s["state"] == "ok")}


def _triage_line(event: BriefEvent, tz: ZoneInfo) -> str:
    # Use memory_push's literal Markdown escaping after removing Lark mention markup.
    title, chat, summary = (re.sub(r'([\\`*_{}\[\]<>()#+\-.!|~])', r'\\\1',
                                   strip_mentions(_plain(value)).replace("@", ""))
                            for value in (event.title, event.chat_name, event.summary))
    when = event.last_sent_at.astimezone(tz)
    line = f"E-{event.id} {title}（{chat} · {when:%H:%M}）：{summary}"
    if event.flagged:
        line += "（含要求助手做事的话）"
    if event.category == "important":
        line += "（重要，未能及时告诉你）"
    return line


def _detail(text: str | None) -> str | None:
    if not text:
        return None
    return text[:_DETAIL_MAX]


def _key(day: date, channel_id: str, chat: str) -> str:
    """The brief's one key: its delivery row, its post's idempotency key and its receipt."""
    return f"morning_brief:{day.isoformat()}:{channel_id}:{chat}"


def _task_link_suffix(dashboard_url: str, task_id: str) -> str:
    return f" {task_link(dashboard_url, task_id)}" if dashboard_url else ""


async def read_task_sections(*, conn: Any, day: date, tz: ZoneInfo, now: datetime,
                             dashboard_url: str) -> TaskSections:
    """Read the anomalies and ended-tasks sections for the previous local day(s). Called only while
    ``morning_brief.task_sections`` is on and the destination is an operator bot DM.

    A sub-read that fails becomes one anomaly line rather than an empty section: a failed read must not read as
    "nothing happened" (completion ledger RFC section 5.2).
    """
    from ..db import message_collection, message_stream
    from . import source_service

    window = task_window_dates(day)
    # Local midnights, not ``end - timedelta(days=N)``: a DST change keeps each edge at 00:00.
    start = datetime.combine(min(window), time.min, tzinfo=tz)
    end = datetime.combine(day, time.min, tzinfo=tz)
    anomalies: list[str] = []

    try:
        failed = await conn.fetch(
            "SELECT id, title, goal_id, requirement, error FROM tasks "
            "WHERE status = 'failed' AND attempt_ended_at >= $1 AND attempt_ended_at < $2 "
            "ORDER BY created_at, id", start, end)
        for row in failed:
            name = _plain(task_name(title=row["title"], goal_id=row["goal_id"],
                                    requirement=row["requirement"], task_id=row["id"]))
            line = f"- 任务失败：{name}（{row['id']}）"
            reason = _plain(row["error"])
            if reason:
                line += f"：{reason}"
            anomalies.append(line + _task_link_suffix(dashboard_url, row["id"]))
    except Exception:
        logger.warning("morning brief: the failed-task anomaly read failed", exc_info=True)
        anomalies.append("- 晨报的「异常」一节读取失败")

    try:
        for source in await message_stream.list_sources(db=conn):
            if source["ingest_mode"] == "collect":
                source = await message_collection.collector_source(source["id"], db=conn)
                # Deleted between the list and this read. Skip it; do not fail the whole section.
                if source is None:
                    continue
            runs = await message_stream.list_runs(source["id"], limit=1, db=conn)
            state = source_service.health(source, runs[0]["status"] if runs else None, now)
            if state in ("stale", "degraded"):
                anomalies.append(f"- 消息来源 {_plain(source['name'])}：{_HEALTH_LABELS[state]}")
    except Exception:
        logger.warning("morning brief: the source-health anomaly read failed", exc_info=True)
        anomalies.append("- 晨报的「异常」一节读取失败")

    try:
        fallback_count = await conn.fetchval(
            "SELECT count(*) FROM manager_events WHERE state = 'fallback' AND reason = ANY($1::text[]) "
            "AND created_at >= $2 AND created_at < $3",
            list(manager_events.FAILING_REASONS), start, end)
        if fallback_count:
            anomalies.append(f"- 收尾回合连续兜底 {int(fallback_count)} 次")
    except Exception:
        logger.warning("morning brief: the completion-fallback anomaly read failed", exc_info=True)
        anomalies.append("- 晨报的「异常」一节读取失败")

    ended_tasks: list[str] = []
    try:
        completed = await conn.fetch(
            "SELECT id, title, goal_id, requirement, result_summary FROM tasks "
            "WHERE status = 'completed' AND schedule_id IS NULL "
            "AND completed_at >= $1 AND completed_at < $2 ORDER BY completed_at, id", start, end)
        for row in completed:
            name = _plain(task_name(title=row["title"], goal_id=row["goal_id"],
                                    requirement=row["requirement"], task_id=row["id"]))
            conclusion = _first_sentence(row["result_summary"] or "") or "已完成"
            ended_tasks.append(
                f"- {name}：{conclusion}（{row['id']}）" + _task_link_suffix(dashboard_url, row["id"]))
    except Exception:
        logger.warning("morning brief: the ended-tasks read failed", exc_info=True)
        anomalies.append("- 晨报的「昨天结束的任务」一节读取失败")

    shown_anomalies, anomalies_more, shown_ended, ended_more = cap_task_sections(anomalies, ended_tasks)
    return TaskSections(shown_anomalies, shown_ended, anomalies_more, ended_more)


def _send_at() -> time:
    raw = chat_settings.morning_brief_time()
    try:
        return datetime.strptime(raw, "%H:%M").time()
    except ValueError:
        return datetime.strptime(chat_settings.DEFAULT_MORNING_BRIEF_TIME, "%H:%M").time()


async def operator_targets() -> list[tuple[str, str]]:
    """Enabled Telegram and Lark bots that name an operator, as ``(channel_id, operator_sender_id)``."""
    from ..db import channel_configs

    found: list[tuple[str, str]] = []
    for row in await channel_configs.list_configs():
        if not row.get("enabled") or row.get("channel_type") not in _BOT_TYPES:
            continue
        config = row.get("config")
        value = config.get(OPERATOR_KEY) if isinstance(config, dict) else None
        if isinstance(value, str) and value.strip():
            found.append((row["channel_id"], value.strip()))
    return found


async def delivery_status() -> dict[str, Any] | None:
    """Resolved morning-brief delivery readiness for settings UI, without leaking raw sender IDs.

    Returns ``None`` when the database pool is not initialized.
    """
    from ..db import channel_configs

    try:
        pool = connection.get_pool()
    except RuntimeError:
        return None

    targets: list[dict[str, str]] = []
    missing_operator_ids: list[dict[str, str]] = []
    for row in await channel_configs.list_configs():
        channel_type = row.get("channel_type")
        if not row.get("enabled") or channel_type not in _BOT_TYPES:
            continue
        config = row.get("config")
        value = config.get(OPERATOR_KEY) if isinstance(config, dict) else None
        entry = {
            "channel_id": str(row.get("channel_id") or ""),
            "channel_type": str(channel_type),
            "name": str(row.get("display_name") or row.get("name") or row.get("channel_id") or ""),
        }
        if isinstance(value, str) and value.strip():
            targets.append(entry)
        else:
            missing_operator_ids.append(entry)
    if not targets:
        async with pool.acquire() as conn:
            if await operator_sessions.in_use(pool=conn) and await db_chat.latest_main_web_thread(conn) is not None:
                targets.append({
                    "channel_id": WEB_CHANNEL_ID,
                    "channel_type": "web",
                    "name": "Web Chat",
                })
    return {
        "ready": bool(targets),
        "targets": targets,
        "missing_operator_ids": missing_operator_ids,
    }


async def _brief_targets(conn: Any, day: date) -> list[tuple[str, str]]:
    configured = await operator_targets()
    if not await operator_sessions.in_use(pool=conn):
        return configured
    # A successful or uncertain send keeps its destination for this date. A failed web attempt also
    # keeps its thread while there is no bot destination, including retries after the operator chats elsewhere.
    rows = await conn.fetch(
        "SELECT channel_id, chat, status FROM morning_briefs WHERE local_date = $1 "
        "AND (channel_id = $2 OR status IN ('sending', 'sent', 'uncertain'))",
        day, WEB_CHANNEL_ID)
    web = next((row for row in rows if row["channel_id"] == WEB_CHANNEL_ID), None)
    if web is not None and (not configured or web["status"] in ("sending", "sent", "uncertain")):
        return [(WEB_CHANNEL_ID, web["chat"])]
    if configured or rows:
        return configured
    thread = await db_chat.latest_main_web_thread(conn)
    return [(WEB_CHANNEL_ID, thread)] if thread is not None else []


class MorningBriefService:
    """Sends the morning brief once each workday while ``morning_brief.enabled`` is on (one in-memory read per
    tick while it is off), and not while the server drains."""

    def __init__(self, registry: Any, *, drain: Any = None, clock: Callable[[], datetime] | None = None,
                 managers: Any = None, interval: float = TICK_SECONDS, dashboard_url: str = "") -> None:
        self._registry = registry
        self._dashboard_url = dashboard_url
        self._drain = drain
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._managers = managers
        self._interval = interval
        self._task: asyncio.Task | None = None
        self._stopping = asyncio.Event()

    async def start(self) -> None:
        self._stopping.clear()
        self._task = asyncio.create_task(self._loop(), name="morning-brief")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        self._stopping.set()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + STOP_GRACE_SECONDS
        done, _ = await asyncio.wait({task}, timeout=STOP_GRACE_SECONDS * (1 - _CANCEL_SHARE))
        if not done:
            task.cancel()
            done, _ = await asyncio.wait({task}, timeout=max(0.0, deadline - loop.time()))
        if not done:
            logger.warning("morning brief did not stop within %s s; left to the event loop", STOP_GRACE_SECONDS)

    def _running(self) -> bool:
        return chat_settings.morning_brief_enabled() and not self._stopping.is_set() and (
            self._drain is None or not self._drain.draining)

    async def _accepts(self, conn: Any, day: date, channel_id: str, chat: str) -> bool:
        """The switch is still on, and ``chat`` is still a brief destination.

        The switch is read again after the operator query returns: it can be turned off while that query runs."""
        if not self._running():
            return False
        current = (channel_id, chat) in await _brief_targets(conn, day)
        return current and self._running()

    def _can_send(self, day: date) -> bool:
        now = self._clock()
        policy = proactive_delivery.load_policy()
        local = now.astimezone(policy.timezone)
        cutoff = chat_settings.morning_brief_cutoff()
        if local.date() != day or not is_due(local, _send_at(), cutoff):
            return False
        delivery = Delivery(DeliveryKind.MORNING_BRIEF, Urgency.NORMAL, ChatKind.DIRECT)
        return proactive_delivery.deliver(delivery, policy, DeliveryState(now)).outcome is Outcome.SEND

    async def _loop(self) -> None:
        while not self._stopping.is_set():
            try:
                await self.run_once()
            except Exception:
                logger.warning("morning brief failed; trying again at the next tick", exc_info=True)
            try:
                await asyncio.wait_for(self._stopping.wait(), self._interval)
            except asyncio.TimeoutError:
                pass

    async def run_once(self) -> None:
        if (self._drain is not None and self._drain.draining) or not chat_settings.morning_brief_enabled():
            return
        async with connection.get_pool().acquire() as conn:
            if not await conn.fetchval("SELECT pg_try_advisory_lock($1::int, $2::int)", *_LOCK):
                return  # another server's tick is sending
            try:
                await self._tick(conn)
            finally:
                await conn.execute("SELECT pg_advisory_unlock($1::int, $2::int)", *_LOCK)

    async def _tick(self, conn: Any) -> None:
        now = self._clock()
        policy = proactive_delivery.load_policy()
        local = now.astimezone(policy.timezone)
        if local.weekday() >= 5 or local.time().replace(tzinfo=None) < _send_at():
            return
        day = local.date()
        if await store.orphans_uncertain(conn, now):
            logger.warning("a morning brief was being sent when its sender stopped: settled uncertain")
        targets = await _brief_targets(conn, day)
        if not targets:
            await store.skip(conn, day, "", "", now, "no operator direct chat")
            return
        if not self._can_send(day):
            for channel_id, chat in targets:
                await store.defer(conn, day, channel_id, chat, now, "outside brief delivery window")
            return
        # A date already sent, skipped or left uncertain is not read again. A refusal under the attempt limit is.
        # This is read before the summary: a day with nothing left to send does not collect.
        pending = False
        for channel_id, chat in targets:
            if await _pending(conn, day, channel_id, chat):
                pending = True
                break
        if not pending:
            return
        summary = await _brief_summary(await attention.collect(managers=self._managers))
        # The switch, the channel and the operator can change while the summary is read.
        if not self._running():
            return
        needs = attention.summary_text(summary)
        start = datetime.combine(day, time.min, tzinfo=policy.timezone)
        for channel_id, chat in await _brief_targets(conn, day):
            if not self._running():
                return
            if not await _pending(conn, day, channel_id, chat):
                continue
            await self._one(conn, policy, now, day, start, needs, summary, channel_id, chat)

    async def _one(self, conn: Any, policy: Any, now: datetime, day: date, start: datetime, needs: str,
                   summary: Mapping[str, Any], channel_id: str, chat: str) -> None:
        from . import leads_model

        if not await leads_model.rules_enabled(db=conn):
            await self._one_current(conn, policy, now, day, start, needs, summary, channel_id, chat)
            return
        from .intent_rule_delivery import confirmation_locks, discovery_locks

        # The intents the brief lists are collect()'s pending ones (acknowledged intents are not pending).
        read = await attention.read_section('intents', self._managers)
        intent_ids = [int(item['key'].removeprefix('intent:')) for item in read['pending'][:attention.SHOWN]] \
            if read['state'] == 'ok' else []
        # Digest progress may refer to a merged intent. Protect that parent too.
        origin = await store.first_attempt_date(conn, channel_id, chat) or day
        deferred = await store.digests(conn, channel_id=channel_id, chat=chat, until=now,
                                       dates=list(digest_dates_through(origin, day)))
        refs = [int(row['source_ref']) for row in deferred
                if row.get('kind') == 'intent' and str(row.get('source_ref', '')).isdecimal()]
        if refs:
            sources = await conn.fetch('SELECT id,merged_into FROM intents WHERE id=ANY($1::bigint[])', refs)
            intent_ids.extend(row['id'] for row in sources)
            intent_ids.extend(row['merged_into'] for row in sources if row['merged_into'] is not None)
        discovery_ids = [row['rule_notice']['discovery_id'] for row in deferred
                         if row.get('rule_notice', {}).get('kind') == 'discovery_confirmation']
        async with confirmation_locks(conn, intent_ids), discovery_locks(conn, discovery_ids):
            # Keep all non-intent sections current too. The final refresh cannot
            # reintroduce a handled candidate while its execution gate is held.
            summary = await _brief_summary(await attention.collect(managers=self._managers))
            intent_section = next((section for section in summary['sections'] if section['kind'] == 'intents'), None)
            if intent_section and intent_section.get('state') == 'ok':
                intent_section['items'] = [item for item in intent_section['items']
                                           if item['key'] in {f'intent:{iid}' for iid in intent_ids}]
                intent_section['count'] = len(intent_section['items'])
                summary['total'] = sum(section.get('count', 0) for section in summary['sections'])
            await self._one_current(conn, policy, now, day, start, attention.summary_text(summary), summary,
                                    channel_id, chat,
                                    protected_intents=set(intent_ids), protected_discoveries=set(discovery_ids))

    async def _one_current(self, conn: Any, policy: Any, now: datetime, day: date, start: datetime, needs: str,
                           summary: Mapping[str, Any], channel_id: str, chat: str, *,
                           protected_intents: set[int] | None = None,
                           protected_discoveries: set[int] | None = None) -> None:
        if not await self._accepts(conn, day, channel_id, chat):
            return
        if not await _pending(conn, day, channel_id, chat):
            return
        reminders = await store.reminders_today(conn, channel_id=channel_id, chat=chat, start=start,
                                                end=start + timedelta(days=1))
        failures = await reminder_store.needing_attention(now=now, db=conn, channel_id=channel_id, chat=chat)
        # The window stays the first attempt's dates through today. Rows already read are excluded by id, so a
        # custom time does not drop a message held later that morning and does not repeat one. The claim stores
        # this read's ids; a refusal records none. An insert that has not committed is not among them, so the
        # next brief still reads it, including when recovery runs after the sender stops before settle.
        origin = await store.first_attempt_date(conn, channel_id, chat)
        preserve_date = origin == day  # A zero-attempt deferral already established this first unread date.
        dates = list(digest_dates_through(origin or day, day))
        deferred = await store.digests(
            conn, channel_id=channel_id, chat=chat, until=now, dates=dates)
        if protected_intents is not None:
            # A row committed after the protected read remains for the next brief.
            deferred = [row for row in deferred if not (
                row.get('kind') == 'intent' and str(row.get('source_ref', '')).isdecimal()
                and int(row['source_ref']) not in protected_intents)]
            deferred = [row for row in deferred if not (
                row.get('rule_notice', {}).get('kind') == 'discovery_confirmation'
                and row['rule_notice']['discovery_id'] not in (protected_discoveries or set()))]
        triage: list[BriefEvent] = []
        triage_more = 0
        triage_has_other = False
        if await triage_settings.enabled(db=conn):
            dm = await operator_dm_target()
            if dm is not None and (channel_id, chat) == (dm.channel_id, dm.chat):
                dates_start = triage_window_start(dates, day, policy.timezone)
                triage, triage_more = await triage_events.for_brief(conn, dates_start=dates_start)
                triage_has_other = any(not event.operator_own for event in triage) or (
                    triage_more > 0 and await triage_events.has_non_operator_for_brief(conn, dates_start=dates_start))
        # Default off: while the switch is off these rows are neither read nor rendered, so the brief is
        # byte-identical to one from an installation without the sections.
        task_sections = None
        # Dashboard posts enter conversation history that a new Manager session can read.
        if channel_id != WEB_CHANNEL_ID and chat_settings.morning_brief_task_sections():
            task_sections = await read_task_sections(
                conn=conn, day=day, tz=policy.timezone, now=now, dashboard_url=self._dashboard_url)
        rendered = _render_brief(day=day, needs=needs, reminders=reminders, digests=deferred, tz=policy.timezone,
                                 triage=triage, triage_more=triage_more, dashboard_url=self._dashboard_url,
                                 summary=summary, failed_reminders=failures, task_sections=task_sections,
                                 triage_has_other=triage_has_other)
        text = rendered.text
        delivery = Delivery(DeliveryKind.MORNING_BRIEF, Urgency.NORMAL, ChatKind.DIRECT, silent=text is None)
        decision = proactive_delivery.deliver(delivery, policy, DeliveryState(now))
        if not await self._accepts(conn, day, channel_id, chat):
            return
        if not self._can_send(day) or (text is not None and decision.outcome is not Outcome.SEND):
            await store.defer(conn, day, channel_id, chat, now, "outside brief delivery window")
            return
        if text is None:
            await store.skip(conn, day, channel_id, chat, now, "nothing to say")
            return
        # Folding a row into its schedule's needs line drops it from the digest section only. The id is still
        # one this read returned, so a sent or uncertain brief consumes it and it does not come back.
        read_ids = [row["id"] for row in deferred]
        triage_ids = list(rendered.triage_ids)
        if not await store.claim(conn, day, channel_id, chat, now, attempts_limit=ATTEMPTS, read_ids=read_ids,
                                 triage_ids=triage_ids):
            return
        key = _key(day, channel_id, chat)
        decided = False
        if chat_settings.delivery_enabled():
            try:
                await proactive_delivery.decide(
                    delivery, dedupe_key=key, channel_id=channel_id, chat=chat, last_user_message_at=None, now=now)
                decided = True
            except Exception:
                logger.warning("morning brief delivery decision failed; sending anyway", exc_info=True)
        if not await self._accepts(conn, day, channel_id, chat):
            await store.release(conn, day, channel_id, chat, preserve_date=preserve_date)
            return
        if any(row.get('source_ref') for row in deferred):
            deferred = await store.filter_rule_digests(conn, deferred, channel_id=channel_id, chat=chat)
            rendered = _render_brief(day=day, needs=needs, reminders=reminders, digests=deferred, tz=policy.timezone,
                                     triage=triage, triage_more=triage_more, dashboard_url=self._dashboard_url,
                                     summary=summary, failed_reminders=failures, task_sections=task_sections,
                                     triage_has_other=triage_has_other)
            text = rendered.text
            read_ids = [row['id'] for row in deferred]
            triage_ids = list(rendered.triage_ids)
            if text is None:
                await store.release(conn, day, channel_id, chat, preserve_date=preserve_date)
                return
            # Recovery consumes exactly what is still present in this final rendering.
            await conn.execute('UPDATE morning_briefs SET read_ids=$4::bigint[], triage_ids=$5::bigint[] '
                               "WHERE local_date=$1 AND channel_id=$2 AND chat=$3 AND status='sending'",
                               day, channel_id, chat, read_ids, triage_ids)
        # Collection, identity checks and persistence may cross the cutoff or quiet-hours boundary.
        if not self._can_send(day):
            await store.release(conn, day, channel_id, chat, preserve_date=preserve_date)
            await store.defer(conn, day, channel_id, chat, self._clock(), "outside brief delivery window")
            return
        if not await store.mark_send_started(conn, day, channel_id, chat, self._clock()):
            return
        if not self._can_send(day):
            # No channel call occurred. Under the sender lock it is safe to undo this marker,
            # preserving crash recovery's distinction between an unposted and a possibly sent brief.
            async with conn.transaction():
                await conn.execute("UPDATE morning_briefs SET send_started_at = NULL "
                                   "WHERE local_date = $1 AND channel_id = $2 AND chat = $3 AND status = 'sending'",
                                   day, channel_id, chat)
                await store.release(conn, day, channel_id, chat, preserve_date=preserve_date)
                await store.defer(conn, day, channel_id, chat, self._clock(), "outside brief delivery window")
            return
        external: str | None = None
        try:
            destination = NotifyTarget(TargetKind.WEB_SESSION, chat) if channel_id == WEB_CHANNEL_ID else target(chat)
            with turn_metrics.proactive_send(turn_metrics.ProactiveSource.MORNING_BRIEF, dedupe_key=key):
                receipt = await self._registry.post(channel_id, destination, text, idempotency_key=key)
            outcome, error = receipt.result, receipt.error
            external = receipt.external_ids[0] if receipt.external_ids else None
        except Exception as exc:
            outcome, error = PostOutcome.UNKNOWN, type(exc).__name__
        if outcome is PostOutcome.SENT:
            status = "sent"
        elif outcome is PostOutcome.REJECTED:
            status = "failed"
        else:
            status = "uncertain"
        await store.settle(conn, day, channel_id, chat, status, now=self._clock(), detail=_detail(error),
                           consumed_until=None if status == "failed" else now,
                           read_ids=None if status == "failed" else read_ids,
                           triage_ids=None if status == "failed" else triage_ids)
        if decided:
            try:
                await deliveries.record_receipt(key, outcome.value, external)
            except Exception:
                logger.warning("morning brief receipt was not recorded", exc_info=True)
        logger.info("morning brief %s %s: %s", day.isoformat(), channel_id, outcome.value)


async def _pending(conn: Any, day: date, channel_id: str, chat: str) -> bool:
    """Whether this date's brief is still to send: no row yet, or a refusal under the attempt limit."""
    row = await store.get(conn, day, channel_id, chat)
    return row is None or (row["status"] == "failed" and row["attempts"] < ATTEMPTS)
