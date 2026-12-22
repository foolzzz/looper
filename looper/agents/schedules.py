"""Schedules over HTTP: validation, the views and the preview (scheduled-tasks RFC §5, §9, §10).

A schedule belongs to a project and fires a full task of it on a time rule
(``looper/agents/cron.py``); the scheduler (``looper/agents/scheduler.py``)
does the firing. A new schedule is disabled. Enabling one, or changing the
rule of an enabled one, sets its next fire time from now, so nothing missed
before is run. Two fires of a rule are at least ``min_interval_seconds``
apart, checked over the next 24 hours when it is saved: 5 minutes, or 1 minute
for a schedule with a gate command, whose run ends at its gate when there is
nothing new (``skipped_gate``: no task, no cost). Removing the gate of a
schedule that fires more often is refused.
The minimum interval is a system setting (``scheduler_settings``).

S2 adds a gate command (run before each run), a daily spend cap, and whom to
tell (``notify`` and a ``notify_target``: a sender the built-in channel's
allowlist allows or an explicitly bound chat; none means the dashboard only).
Each schedule's view carries what its runs cost today and its active
alerts; ``schedule_overview`` is the dashboard's summary.

A schedule's ``profile_overrides`` and ``task_limits`` (how many of a run's
Workers or Reviewers run at once in its task) become each run's task's own,
as a task's own choices (``projects.set_task_agents``).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any

import asyncio
import base64
import logging
import os
import re
from pathlib import Path

import asyncpg

from ..paths import home_runtime_root
from ..db import channel_configs as db_channel_configs, connection as db_connection, llm_records as db_llm_records
from ..db import message_stream as db_message_stream, projects as db_projects, schedules as db_schedules
from ..db import subscriptions as db_subs
from ..db import chat_bindings as db_chat_bindings
from . import cron, schedule_throttle, subscriptions
from .agent_settings import CONCURRENCY_MAX, TASK_LIMIT_ROLES, budget_usd
from .channels.allowlist import SENDER_ID_FORMATS, sender_ids
from .message import builtin_channel_id
from .projects import HTTP_400, HTTP_404, HTTP_409, TASK_PROFILE_ROLES, RequestError, _concurrency_limits
from .projects import _profile_overrides
from . import scheduler_settings as scheduler_settings_module
from .scheduler_settings import RUN_TIMEOUT_MAX_SECONDS, RunTimeoutMode
from .scheduler_settings import default_run_timeout, min_interval_seconds
from .scheduler import GATE_TIMEOUT_DEFAULT_SECONDS, GATE_TIMEOUT_MAX_SECONDS
from .system_prompt import TASK_REQUIREMENT_LIMIT
from .tiers.task import resolve_work_dir

logger = logging.getLogger(__name__)

NAME_MAX_CHARS = 80
# A run's task requirement is the schedule's and the run context the scheduler appends (``scheduler.run_requirement``).
# The schedule's own leaves this much under the task limit, enough for the longest context: its fixed lines (the
# name, the rule, missed fires, the latest runs' outcomes: under 2,000), the gate's line with its command (up to
# 2,000) and the least room for the outputs with their labels (``scheduler.GATE_CONTEXT_MIN_CHARS`` and a few
# hundred more).
RUN_CONTEXT_RESERVE_CHARS = 5000
REQUIREMENT_MAX_CHARS = TASK_REQUIREMENT_LIMIT - RUN_CONTEXT_RESERVE_CHARS
PREVIEW_COUNT = 5
PREVIEW_MAX = 20
RUNS_DEFAULT = 50
RUNS_MAX = 200
GATE_COMMAND_MAX_CHARS = 2000
MAX_PARALLEL_RUNS_LIMIT = 10

# A schedule's run_timeout_seconds in a request and in its view, for the system default.
TIMEOUT_DEFAULT = "default"

NO_WORK_DIR = "a work directory is required: set one on the schedule or on its project"


def running_command_delete(runs: Sequence[Mapping[str, Any]]) -> str:
    """Why a command schedule with a running run is not deleted (``blocks_delete``), as information for the user."""
    text = ("a command schedule is not deleted while its command runs: it can be deleted once the command finishes; "
            "disabling it first stops new fires")
    if any(run["status"] == db_schedules.QUEUED for run in runs):
        text += ("; its queued run still starts when the running one ends, even when the schedule is disabled, so "
                 "deleting it waits for that run too")
    return text


def blocks_delete(row: Mapping[str, Any], runs: Sequence[Mapping[str, Any]]) -> bool:
    """Whether a command schedule has a running run, whose runner outlives the server: it is not deleted then."""
    return row["kind"] == "command" and any(run["status"] == db_schedules.RUNNING for run in runs)


class Overlap(str, Enum):
    SKIP = "skip"  # a firing while the previous run's task is in progress is skipped
    QUEUE = "queue"  # it waits for that task to end; at most one waits
    PARALLEL = "parallel"  # it starts beside the runs in progress, up to max_parallel_runs (reentrant)


class Kind(str, Enum):
    AGENT = "agent"
    COMMAND = "command"
    SUBSCRIPTION = "subscription"  # reads a message source's new events, runs the processor, pushes (``subscriptions``)


class CatchUp(str, Enum):
    ONCE = "once"  # missed fires run once, told how many were missed
    SKIP = "skip"  # missed fires are skipped unless the latest is within the grace period


class UserGates(str, Enum):
    OFF = "off"
    ON = "on"


class SkipRows(str, Enum):
    """Whether a list of runs shows the routine skips (``ROUTINE_SKIPS``)."""

    SHOW = "show"
    HIDE = "hide"


# Runs that only say there was nothing to do: the gate found nothing new, or the previous run was still going.
ROUTINE_SKIPS = ("skipped_gate", "skipped_overlap")


class NotifyFormat(str, Enum):
    REPORT = "report"
    DELIVERABLE = "deliverable"


class Notify(str, Enum):
    FAILURES = "failures"  # failed runs, the alerts and their recoveries
    ALERTS = "alerts"  # the alerts and their recoveries only, no run's own message
    ALWAYS = "always"  # every run that ran something, the alerts and their recoveries
    NEVER = "never"  # nothing is sent; the dashboard still shows the alerts


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _seconds_text(seconds: int) -> str:
    if seconds % 60 == 0:
        minutes = seconds // 60
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    return f"{seconds} second{'s' if seconds != 1 else ''}"


def checked_rule(rule_text: Any, zone_name: Any, *, now: datetime, gated: bool = False,
                 base_interval: int | None = None) -> tuple[cron.CronRule, Any]:
    """The rule and zone, checked: valid, firing at all, and never closer than the minimum interval of a schedule
    with a gate command (``gated``) or without one over the next 24 hours (``base_interval``: the minimum interval to
    check against, instead of the one in effect). Raises ``ValueError`` saying why not."""
    if not isinstance(rule_text, str) or not rule_text.strip():
        raise ValueError("cron is required: a 5-field rule such as '0 9 * * 1-5'")
    rule = cron.parse(rule_text)
    tz = cron.zone(zone_name)
    if cron.next_fire(rule, tz, now) is None:
        raise ValueError(f"the rule {rule.text!r} never fires")
    least = min_interval_seconds(gated=gated, base=base_interval)
    if close := cron.too_close(rule, tz, now, least):
        first, second = (moment.astimezone(tz).strftime("%Y-%m-%d %H:%M") for moment in close)
        gap = int((close[1] - close[0]).total_seconds())
        gated_least = min_interval_seconds(gated=True, base=base_interval)
        hint = (f" (a schedule with a gate command may fire every {_seconds_text(gated_least)})"
                if not gated and gated_least < least else "")
        raise ValueError(f"the rule {rule.text!r} fires {_seconds_text(gap)} apart ({first} and {second}, "
                         f"{zone_name}); fires must be at least {_seconds_text(least)} apart{hint}")
    return rule, tz


def describe(rule_text: str, zone_name: str) -> str:
    try:
        return cron.describe(cron.parse(rule_text), zone_name)
    except ValueError:
        return f"{rule_text} ({zone_name})"


# --- Views ---


def run_view(row: Mapping[str, Any], cost: Mapping[str, Any] | None = None, *,
             runtime_root: Path | None = None) -> dict[str, Any]:
    """A run; a running one's cost is its task's so far (``cost``)."""
    cost_usd = row.get("cost_usd")
    if cost_usd is None and cost is not None:
        cost_usd = cost["cost_usd"]
    start = row.get("started_at")
    # Agent runs predate started_at; command runs must actually have launched a child.
    if start is None and row.get("kind") != Kind.COMMAND.value:
        start = row.get("fired_at")
    if row["status"] in db_schedules.SKIPPED:
        start = None
    finish = row.get("finished_at")
    return {
        "run_id": row["id"], "schedule_id": row["schedule_id"], "scheduled_for": row["scheduled_for"],
        "manager_id": row.get("manager_id", "manager"),
        "fired_at": row.get("fired_at"), "trigger": row["trigger"], "missed": row["missed"],
        "status": row["status"], "task_id": row.get("task_id"), "task_status": row.get("task_status"),
        "task_title": row.get("task_title"),
        "summary": row.get("summary"), "cost_usd": cost_usd, "error": row.get("error"),
        "finished_at": row.get("finished_at"), "gate_output": row.get("gate_output"),
        "started_at": row.get("started_at"), "exit_code": row.get("exit_code"), "kind": row.get("kind", Kind.AGENT.value),
        "exit_signal": row.get("exit_signal"),
        "duration_seconds": (finish - start).total_seconds() if finish is not None and start is not None else None,
        "log": {"path": str(((runtime_root or home_runtime_root()) / row["log_path"]).absolute()),
                "bytes": row.get("log_bytes"),
                "truncated": row.get("log_truncated", False)} if row.get("log_path") else None,
        "log_tail": row.get("log_tail"),
        "execution_snapshot": row.get("execution_snapshot"),
        "carried_from": row.get("carried_from"),
        # A skip that repeated counts every firing it stands for, from scheduled_for to finished_at.
        "firings": row.get("firings") or 1,
        **{key: row.get(key) for key in (
            "planner_context_tokens", "planner_cost_usd", "planner_session_action", "planner_session_reason",
            "planner_session_before_tokens", "planner_session_after_tokens", "failure_kind")},
    }


async def _run_views(rows: list[dict[str, Any]], *, runtime_root: Path | None = None) -> list[dict[str, Any]]:
    running = [row["task_id"] for row in rows if row.get("task_id") and row.get("cost_usd") is None]
    costs = await db_llm_records.task_costs(running) if running else {}
    streams = await db_subs.get_runs([row["id"] for row in rows if row.get("kind") == Kind.SUBSCRIPTION.value])
    sent = await db_subs.deliveries_of(list(streams))
    views = [run_view(row, costs.get(row.get("task_id") or ""), runtime_root=runtime_root) for row in rows]
    for view, row in zip(views, rows):
        if row["id"] in streams:
            view["subscription"] = {**subscription_run_view(streams[row["id"]]),
                                    "deliveries": [{k: d[k] for k in ("segment", "state", "attempts", "error")}
                                                   for d in sent.get(row["id"], [])]}
    return views


def _triage_counts(raw: Any) -> dict[str, Any] | None:
    """Triage's stored counters, or None for a push, leads or intents run (those views stay unchanged)."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return None
    if isinstance(raw, Mapping) and "important" in raw:
        return dict(raw)
    return None


def subscription_run_view(row: Mapping[str, Any]) -> dict[str, Any]:
    """What a subscription run read and made: its window (cursor positions, events in it, selected, dropped as too old
    or over the cap), the processor's record and its outcome with the output, and why a skipped run skipped it.
    A triage run also carries its category counts when they were stored."""
    view = {"from_seq": row["from_seq"], "to_seq": row["to_seq"], "events_in_window": row["events_in_window"],
            "events_selected": row["events_selected"], "events_too_old": row["events_too_old"],
            "events_over_cap": row["events_over_cap"], "record_id": row["record_id"], "outcome": row["outcome"],
            "output_text": row["output_text"], "notification_id": row["notification_id"],
            "skip_reason": row.get("skip_reason")}
    counts = _triage_counts(row.get("extract_counts"))
    if counts is not None:
        view["extract_counts"] = counts
    return view


def _timeout_view(row: Mapping[str, Any], default: int | None) -> tuple[Any, int | None]:
    """A schedule's ``run_timeout_seconds`` as a request writes it (``"default"``, a number, or null for no limit)
    and the timeout a run that starts now would get."""
    mode = row["run_timeout_mode"]
    if mode == RunTimeoutMode.INHERIT.value:
        return TIMEOUT_DEFAULT, default
    if mode == RunTimeoutMode.NONE.value:
        return None, None
    return row["run_timeout_seconds"], row["run_timeout_seconds"]


def _stale_after_seconds_view(row: Mapping[str, Any], window: timedelta | None) -> int:
    """Show the runtime's window even before the schedule has run or been enabled."""
    from .schedule_notify import STALE_LIMIT, stale_deadline

    if window is not None:
        return int(window.total_seconds())
    rule, tz = cron.parse(row["cron"]), cron.zone(row["timezone"])
    enabled_at = row.get("enabled_at") or row["created_at"]
    since = max(moment for moment in (row.get("last_ok_at"), enabled_at, row.get("rule_changed_at"))
                if moment is not None)
    start = cron.next_fire(rule, tz, since)
    # A hypothetical first run exposes the window without changing runtime alert eligibility.
    deadline = stale_deadline(rule, tz, last_ok=row.get("last_ok_at"), first_run=since,
                              enabled_at=enabled_at, rule_changed_at=row.get("rule_changed_at"))
    window = deadline - start if deadline is not None and start is not None else STALE_LIMIT
    return int(window.total_seconds())


def _usage_hold(schedule_id: str) -> dict[str, Any] | None:
    """The firing waiting on a usage window, absent once that instant has passed and while the guard is off."""
    from . import usage_windows

    return usage_windows.schedule_hold(schedule_id, now=_utcnow())


def schedule_view(row: Mapping[str, Any], last_run: dict[str, Any] | None = None, *,
                  spent_today: float = 0.0, cost_status: str = "known",
                  default_timeout: int | None = None) -> dict[str, Any]:
    """``default_timeout``: the system default run timeout, for a schedule that follows it."""
    target = {"channel": row["notify_channel"], "chat": row["notify_chat"]} if row.get("notify_channel") else None
    from .schedule_notify import alert_policy
    policy = alert_policy(row)
    return {
        "schedule_id": row["id"], "project_id": row["project_id"], "project_name": row["project_name"],
        "manager_id": row.get("manager_id", "manager"), "manager_name": row.get("manager_name"),
        "template_key": row.get("template_key"), "template_inputs": row.get("template_inputs") or {},
        "template_name": row.get("template_name"),
        "name": row["name"], "cron": row["cron"],
        "kind": row.get("kind", Kind.AGENT.value), "command": row.get("command"),
        "env": dict(row.get("env") or {}), "env_file": row.get("env_file"),
        "success_deadline": row.get("success_deadline"),
        "alert_policy": {key: {"value": value, "default": row.get(column) is None,
                              "source": "default" if row.get(column) is None else "schedule"}
                         for key, column, value in (
                             ("failures_after", "alert_failures_after", policy.failures_after),
                             ("stale_after_seconds", "alert_stale_after_seconds",
                              _stale_after_seconds_view(row, policy.stale_after)),
                             ("overlap_after", "alert_overlap_after", policy.overlap_after))},
        "timezone": row["timezone"], "description": describe(row["cron"], row["timezone"]),
        "requirement": row["requirement"], "work_dir": row["work_dir"], "overlap": row["overlap"],
        "max_parallel_runs": row["max_parallel_runs"],
        "catch_up": row["catch_up"],
        "run_timeout_seconds": _timeout_view(row, default_timeout)[0],
        "run_timeout_effective_seconds": _timeout_view(row, default_timeout)[1],
        "run_budget_usd": row["run_budget_usd"], "profile_overrides": dict(row.get("profile_overrides") or {}),
        "task_limits": {role.value: (row.get("task_limits") or {}).get(role.value) for role in TASK_LIMIT_ROLES},
        "enabled": row["enabled"], "next_fire_at": row["next_fire_at"], "last_fired_at": row["last_fired_at"],
        "last_success_at": row["last_success_at"], "consecutive_failures": row["consecutive_failures"],
        "created_via": row["created_via"], "created_at": row["created_at"], "updated_at": row["updated_at"],
        "gate_command": row.get("gate_command"), "gate_timeout_seconds": row.get("gate_timeout_seconds"),
        "daily_budget_usd": row.get("daily_budget_usd"),
        **({"daily_budget_equivalent_usd": row["daily_budget_equivalent_usd"]}
           if row.get("daily_budget_equivalent_usd") is not None else {}), "notify": row.get("notify") or Notify.FAILURES.value,
        "notify_format": row.get("notify_format") or NotifyFormat.REPORT.value,
        "user_gates": row.get("user_gates", UserGates.OFF.value),
        "active_hours": row.get("active_hours"), "idle_only": bool(row.get("idle_only")),
        "throttle": schedule_throttle.ScheduleThrottle.of(row).view(),
        "notify_target": target, "spent_today_usd": round(spent_today, 6), "cost_status": cost_status,
        "alerts": {"failures_since": row.get("failures_alert_at"), "stale_since": row.get("stale_alert_at"),
                   "deadline_since": row.get("deadline_alert_at"), "overlap_since": row.get("overlap_alert_at")},
        "planner_session": {
            "active": bool(row.get("planner_session_id")),
            "context_tokens": row.get("planner_session_context_tokens"),
            "run_cost_usd": row.get("planner_session_run_cost_usd"),
            **{key: row.get(column) if row.get("planner_session_id") else None for key, column in (
                ("runtime", "planner_session_runtime"), ("profile", "planner_session_profile"),
                ("last_task_id", "planner_session_task_id"), ("last_task_title", "planner_session_task_title"),
                ("updated_at", "planner_session_since"))},
        },
        "last_run": last_run,
        **({"subscription": subscriptions.view(row["subscription"])}
           if row.get("kind") == Kind.SUBSCRIPTION.value and row.get("subscription") else {}),
        **({"usage_hold": usage_hold} if (usage_hold := _usage_hold(row["id"])) else {}),
    }


def local_midnight(now: datetime | None = None) -> datetime:
    """The start of today in the server's zone, where a schedule's day (its daily budget) starts."""
    zone = cron.zone(cron.local_zone_name())
    local = (now or _utcnow()).astimezone(zone)
    return datetime.combine(local.date(), datetime.min.time(), tzinfo=zone)


async def _schedule_answer(schedule_id: str, *, runtime_root: Path | None = None) -> dict[str, Any]:
    row = await _existing(schedule_id)
    view = (await _schedule_views([row], runtime_root=runtime_root))[0]
    if row["kind"] == Kind.SUBSCRIPTION.value and row.get("subscription"):
        # What the dashboard's confirmation shows, read here because the operator's own requests are not asked
        # (``confirm_target`` is their word).
        view["subscription"]["confirmation"] = (
            await subscriptions.confirmation_text(row, now=_utcnow(), action="确认推送目标：")
            if row["notify_channel"] or subscriptions.is_extraction(row["subscription"]) else None)
    return {"schedule": view}


async def _allowlisted_targets() -> list[dict[str, Any]]:
    """The built-in bots' allowlisted direct chats."""
    targets = []
    for row in await db_channel_configs.list_configs():
        channel = row["channel_type"]
        if channel not in SENDER_ID_FORMATS or row["channel_id"] != builtin_channel_id(channel):
            continue
        try:
            chats = sender_ids(channel, (row.get("config") or {}).get(SENDER_ID_FORMATS[channel].field))
        except ValueError:
            continue  # an invalid stored list: the channel does not start either
        label = "Telegram" if channel == "telegram" else "Lark"
        targets += [{"channel": channel, "chat": chat, "label": f"{label} · {chat}",
                     "channel_enabled": bool(row.get("enabled"))} for chat in chats]
    return targets


async def notify_target_kind(channel: str, chat: str) -> str | None:
    """What a schedule's notification target is: ``dm`` (an allowlisted direct chat), ``group`` (a chat bound to a
    Manager), or None for neither (the target is gone)."""
    if any((t["channel"], t["chat"]) == (channel, chat) for t in await _allowlisted_targets()):
        return "dm"
    if any((t["channel"], t["chat"]) == (channel, chat) for t in await notify_targets()):
        return "group"
    return None


async def notify_targets(*, manager_id: str | None = None) -> list[dict[str, Any]]:
    """Built-in bots' allowlisted direct chats and explicitly Manager-bound chats."""
    targets = await _allowlisted_targets()
    offered = {(target["channel"], target["chat"]) for target in targets}
    bindings = await db_chat_bindings.notification_targets()
    for binding in bindings:
        channel, chat = binding["channel_type"], binding["chat_id"]
        if (channel not in SENDER_ID_FORMATS or binding["channel_id"] != builtin_channel_id(channel)
                or (channel, chat) in offered):
            continue
        label = "Telegram" if channel == "telegram" else "Lark"
        targets.append({"channel": channel, "chat": chat,
                        "label": f"{label} · {binding['chat_name'] or chat} (bound to {binding['manager_name']})",
                        "channel_enabled": bool(binding["enabled"])})
    if manager_id is not None:
        owned = {(b["channel_type"], b["chat_id"]) for b in bindings if b["manager_id"] == manager_id}
        targets = [target for target in targets if (target["channel"], target["chat"]) in owned]
    return targets


async def limits() -> dict[str, Any]:
    return {
        "name_max_chars": NAME_MAX_CHARS, "requirement_max_chars": REQUIREMENT_MAX_CHARS,
        "min_interval_seconds": min_interval_seconds(gated=False),
        "min_interval_gated_seconds": min_interval_seconds(gated=True), "default_timezone": cron.local_zone_name(),
        "run_timeout_max_seconds": RUN_TIMEOUT_MAX_SECONDS,
        "run_timeout_default_seconds": await default_run_timeout(), "roles": list(TASK_PROFILE_ROLES),
        "gate_command_max_chars": GATE_COMMAND_MAX_CHARS, "gate_timeout_default_seconds": GATE_TIMEOUT_DEFAULT_SECONDS,
        "gate_timeout_max_seconds": GATE_TIMEOUT_MAX_SECONDS, "max_parallel_runs_limit": MAX_PARALLEL_RUNS_LIMIT,
        "concurrency_max": CONCURRENCY_MAX, "notify_targets": await notify_targets(),
    }


async def update_scheduler_settings(body: Mapping[str, Any]) -> dict[str, Any]:
    """Change the minimum interval and the default run timeout (a number, or null for the built-in); 400 for a bad
    value, with nothing changed."""
    try:
        return await scheduler_settings_module.update(body)
    except ValueError as exc:
        raise RequestError(HTTP_400, str(exc)) from None


# --- Validation ---


def _name(raw: Any) -> str:
    name = raw.strip() if isinstance(raw, str) else ""
    if not name:
        raise ValueError("a schedule name is required")
    if len(name) > NAME_MAX_CHARS:
        raise ValueError(f"a schedule name has at most {NAME_MAX_CHARS} characters")
    return name


def _requirement(raw: Any) -> str:
    text = raw.strip() if isinstance(raw, str) else ""
    if not text:
        raise ValueError("requirement is required: what each run's task should do")
    if len(text) > REQUIREMENT_MAX_CHARS:
        raise ValueError(f"a schedule's requirement has at most {REQUIREMENT_MAX_CHARS} characters, got {len(text)}")
    return text


def _work_dir(raw: Any) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("work_dir must be a string: an absolute directory, or empty for the project's default")
    return resolve_work_dir(raw) if raw.strip() else ""


def _choice(field: str, raw: Any, kind: type[Enum]) -> str:
    try:
        return kind(raw).value
    except ValueError:
        raise ValueError(f"{field} must be one of {', '.join(str(m.value) for m in kind)}") from None


def _timeout(raw: Any) -> dict[str, Any]:
    """``run_timeout_seconds`` as the stored columns: ``"default"`` follows the system default, a number is the
    schedule's own, null is no limit."""
    if raw == TIMEOUT_DEFAULT:
        return {"run_timeout_mode": RunTimeoutMode.INHERIT.value, "run_timeout_seconds": None}
    if raw is None:
        return {"run_timeout_mode": RunTimeoutMode.NONE.value, "run_timeout_seconds": None}
    if isinstance(raw, bool) or not isinstance(raw, int) or not 1 <= raw <= RUN_TIMEOUT_MAX_SECONDS:
        raise ValueError(f"run_timeout_seconds must be a whole number of seconds from 1 to "
                         f"{RUN_TIMEOUT_MAX_SECONDS}, null for no limit, or \"{TIMEOUT_DEFAULT}\" for the system "
                         "default")
    return {"run_timeout_mode": RunTimeoutMode.SECONDS.value, "run_timeout_seconds": raw}


def _max_parallel_runs(raw: Any) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or not 1 <= raw <= MAX_PARALLEL_RUNS_LIMIT:
        raise ValueError(f"max_parallel_runs must be a whole number from 1 to {MAX_PARALLEL_RUNS_LIMIT}: how many "
                         "runs of a parallel schedule may be in progress at once")
    return raw


def _budget(field: str) -> Any:
    return lambda raw: None if raw is None else budget_usd(raw, field=field)


def _gate_command(raw: Any) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("gate_command must be a string: a shell command, or empty for no gate")
    text = raw.strip()
    if len(text) > GATE_COMMAND_MAX_CHARS:
        raise ValueError(f"a gate command has at most {GATE_COMMAND_MAX_CHARS} characters, got {len(text)}")
    return text or None


def _gate_timeout(raw: Any) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or not 1 <= raw <= GATE_TIMEOUT_MAX_SECONDS:
        raise ValueError(f"gate_timeout_seconds must be a whole number of seconds from 1 to "
                         f"{GATE_TIMEOUT_MAX_SECONDS}, or null for {GATE_TIMEOUT_DEFAULT_SECONDS}")
    return raw


def _command(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("command is required: a nonempty shell command")
    text = raw.strip()
    if len(text) > GATE_COMMAND_MAX_CHARS or "\x00" in text:
        raise ValueError(f"command must have at most {GATE_COMMAND_MAX_CHARS} characters and no NUL")
    return text


def _env(raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or len(raw) > 64:
        raise ValueError("env must be an object with at most 64 keys")
    for key, value in raw.items():
        if (not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
                or key.startswith("LOOPER_SCHEDULE_")):
            raise ValueError(f"env key {key!r} must be a variable name outside LOOPER_SCHEDULE_")
        if not isinstance(value, str) or len(value) > 4096 or "\x00" in value:
            raise ValueError(f"env value for {key!r} must be a string of at most 4096 characters without NUL")
    return dict(raw)


def _env_file(raw: Any, *, must_exist: bool = True) -> str | None:
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str) or len(raw) > 1024 or "\x00" in raw:
        raise ValueError("env_file must be a path of at most 1024 characters without NUL")
    path = os.path.expanduser(raw)
    if not os.path.isabs(path):
        raise ValueError("env_file must be an absolute path")
    if must_exist and (not os.path.isfile(path) or not os.access(path, os.R_OK)):
        raise ValueError(f"env_file {raw} is not a readable file")
    return raw


def _success_deadline(raw: Any) -> str | None:
    if raw is not None and (not isinstance(raw, str) or not re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", raw)):
        raise ValueError("success_deadline must be HH:MM (00:00 through 23:59), or null")
    return raw


def _bounded(field: str, low: int, high: int) -> Any:
    def parse(raw: Any) -> int | None:
        if raw is not None and (isinstance(raw, bool) or not isinstance(raw, int) or not low <= raw <= high):
            raise ValueError(f"{field} must be a whole number from {low} to {high}, or null")
        return raw
    return parse


_PARSERS = {
    "name": _name, "requirement": _requirement, "work_dir": _work_dir,
    "overlap": lambda raw: _choice("overlap", raw, Overlap), "max_parallel_runs": _max_parallel_runs,
    "catch_up": lambda raw: _choice("catch_up", raw, CatchUp),
    "run_budget_usd": _budget("run_budget_usd"),
    "gate_command": _gate_command, "gate_timeout_seconds": _gate_timeout,
    "daily_budget_usd": _budget("daily_budget_usd"),
    "daily_budget_equivalent_usd": _budget("daily_budget_equivalent_usd"), "notify": lambda raw: _choice("notify", raw, Notify),
    "notify_format": lambda raw: _choice("notify_format", raw, NotifyFormat),
    "user_gates": lambda raw: _choice("user_gates", raw, UserGates),
    "kind": lambda raw: _choice("kind", raw, Kind), "command": _command, "env": _env,
    "env_file": _env_file, "success_deadline": _success_deadline,
    "alert_failures_after": _bounded("alert_failures_after", 1, 1000),
    "alert_stale_after_seconds": _bounded("alert_stale_after_seconds", 300, 2592000),
    "alert_overlap_after": _bounded("alert_overlap_after", 0, 10000),
    "active_hours": schedule_throttle.active_hours, "idle_only": schedule_throttle.idle_only,
}
_ACCEPTED = (*(name for name in db_schedules.FIELDS
                if name not in ("notify_channel", "notify_chat", "run_timeout_mode")),
             "notify_target", "profile_overrides", "task_limits")


async def _notify_target(raw: Any) -> dict[str, str | None]:
    """``notify_target`` as the stored columns: one of ``notify_targets()``, or none (null)."""
    if raw is None:
        return {"notify_channel": None, "notify_chat": None}
    if not isinstance(raw, dict) or not isinstance(raw.get("channel"), str) or not isinstance(raw.get("chat"), str):
        raise RequestError(HTTP_400, 'notify_target must be {"channel": "telegram" | "lark" | "lark_bot", "chat": "<id>"} or '
                                     "null for the dashboard only")
    allowed = {(target["channel"], target["chat"]) for target in await notify_targets()}
    if (raw["channel"], raw["chat"]) not in allowed:
        raise RequestError(HTTP_400, f"{raw['channel']} chat {raw['chat']!r} is not one the channel allows: add the "
                                     "sender or bind the chat to a Manager in Settings → Channels first")
    return {"notify_channel": raw["channel"], "notify_chat": raw["chat"]}


def _task_limits(raw: Any) -> dict[str, int]:
    """``task_limits`` as role -> limit, the roles it sets: an object of ``worker`` and ``reviewer`` (a role left out
    or null sets none), or null for none."""
    if raw is None:
        return {}
    limits = _concurrency_limits(raw, field="task_limits")
    return {role: limit for role, limit in limits.items() if limit is not None}


async def _fields(data: Mapping[str, Any], *, update: bool, resolve_profiles: bool = True,
                  ) -> tuple[dict[str, Any], dict[str, str] | None, dict[str, int] | None]:
    """The schedule fields in ``data``, validated, and the profile overrides and the task limits when given (each
    replaces the schedule's). Writes can defer resolving profiles until the kind is checked.
    ``enabled`` is the caller's."""
    accepted = (*_ACCEPTED, "manager_id", "enabled") if update else (*_ACCEPTED, "manager_id")
    if "enabled" in data and not update:
        raise RequestError(HTTP_400, "a new schedule is created disabled; enable it with PUT /api/schedules/<id> "
                                     '{"enabled": true}')
    if unknown := [key for key in data if key not in accepted]:
        raise RequestError(HTTP_400, f"unknown field {unknown[0]!r}; a schedule has {', '.join(accepted)}")
    fields: dict[str, Any] = {}
    if not update or "manager_id" in data:
        owner = data.get("manager_id", "manager") if not update else data["manager_id"]
        if not isinstance(owner, str) or not owner.strip():
            raise RequestError(HTTP_400, "manager_id must be a nonempty Manager id")
        fields["manager_id"] = owner.strip()
    try:
        for name, parse in _PARSERS.items():
            if name in data or (not update and name in ("name", "requirement")):
                raw = data.get(name)
                if name == "requirement" and ((update and isinstance(raw, str) and not raw.strip())
                        or (not update and data.get("kind") == Kind.COMMAND.value
                            and (raw is None or isinstance(raw, str) and not raw.strip()))):
                    fields[name] = ""
                else:
                    fields[name] = parse(raw)
        if "run_timeout_seconds" in data or not update:
            default = None if data.get("kind") == Kind.COMMAND.value else TIMEOUT_DEFAULT
            fields.update(_timeout(data.get("run_timeout_seconds", default)))
        if "cron" in data or not update:
            fields["cron"] = data.get("cron")
        if "timezone" in data or not update:
            zone_name = data.get("timezone")
            fields["timezone"] = zone_name if zone_name not in (None, "") else cron.local_zone_name()
    except ValueError as exc:
        raise RequestError(HTTP_400, str(exc)) from None
    from .schedule_templates import selection_patch
    try:
        fields.update(selection_patch(data))
    except ValueError as exc:
        raise RequestError(HTTP_400, str(exc)) from None
    if "notify_target" in data:
        fields.update(await _notify_target(data["notify_target"]))
    task_limits = _task_limits(data["task_limits"]) if "task_limits" in data else None
    profiles = (await _profile_overrides(data["profile_overrides"], roles=(*TASK_PROFILE_ROLES, "processor"))
                if resolve_profiles else data["profile_overrides"]) if "profile_overrides" in data else None
    return fields, profiles, task_limits


def _check_kind_fields(kind: str, merged: Mapping[str, Any]) -> None:
    if kind == Kind.COMMAND.value:
        if merged.get("notify_format", NotifyFormat.REPORT.value) != NotifyFormat.REPORT.value:
            raise RequestError(HTTP_400, "a command schedule supports notify_format = report only")
        if not merged.get("command"):
            raise RequestError(HTTP_400, "command is required: a nonempty shell command")
        for field in ("requirement", "template_key", "template_inputs", "gate_command", "gate_timeout_seconds",
                      "run_budget_usd", "daily_budget_usd", "daily_budget_equivalent_usd", "profile_overrides", "task_limits"):
            if merged.get(field):
                raise RequestError(HTTP_400, f"{field} does not apply to a command schedule")
        if merged.get("user_gates") == UserGates.ON.value:
            raise RequestError(HTTP_400, "user_gates does not apply to a command schedule")
        if merged.get("run_timeout_mode") == RunTimeoutMode.INHERIT.value:
            raise RequestError(HTTP_400, "a command schedule's run_timeout_seconds is a number of seconds "
                                        "or null for no limit")
    elif kind == Kind.SUBSCRIPTION.value:
        if merged.get("notify_format", NotifyFormat.REPORT.value) != NotifyFormat.REPORT.value:
            raise RequestError(HTTP_400, "a subscription supports notify_format = report only")
        for field in ("command", "env", "env_file", "template_key", "template_inputs", "gate_command",
                      "gate_timeout_seconds", "task_limits", "work_dir"):
            if merged.get(field):
                raise RequestError(HTTP_400, f"{field} does not apply to a subscription")
        if merged.get("user_gates") == UserGates.ON.value:
            raise RequestError(HTTP_400, "user_gates does not apply to a subscription")
        if merged.get("overlap") == Overlap.PARALLEL.value:
            raise RequestError(HTTP_400, "a subscription's runs cannot overlap: they would read the same window; "
                                         "overlap is skip or queue")
        if set(merged.get("profile_overrides") or {}) - {"processor"}:
            raise RequestError(HTTP_400, "a subscription chooses the Agent Profile of its processor only")
        if not merged.get("run_budget_usd"):
            raise RequestError(HTTP_400, "run_budget_usd is required: the most one processor run may cost")
        try:
            _requirement(merged.get("requirement"))
        except ValueError as exc:
            raise RequestError(HTTP_400, f"requirement is the processor's instructions: {exc}") from None
    else:
        for field in ("command", "env", "env_file"):
            if merged.get(field):
                raise RequestError(HTTP_400, f"{field} applies to command schedules only")
        if "processor" in (merged.get("profile_overrides") or {}):
            raise RequestError(HTTP_400, "a processor profile applies to subscriptions only")
        try:
            _requirement(merged.get("requirement"))
        except ValueError as exc:
            raise RequestError(HTTP_400, str(exc)) from None


async def _existing_project(project_id: str) -> dict[str, Any]:
    project = await db_projects.get_project(project_id)
    if project is None:
        raise RequestError(HTTP_404, f"project {project_id!r} not found")
    return project


async def _existing(schedule_id: str) -> dict[str, Any]:
    row = await db_schedules.get_schedule(schedule_id)
    if row is None:
        raise RequestError(HTTP_404, f"schedule {schedule_id!r} not found")
    return row


def _name_taken(name: str) -> RequestError:
    return RequestError(HTTP_409, f"this project already has a schedule named {name!r}")


def _check_rule(rule_text: Any, zone_name: Any, now: datetime, *, gated: bool,
                removes_gate: bool = False) -> cron.CronRule:
    try:
        return checked_rule(rule_text, zone_name, now=now, gated=gated)[0]
    except ValueError as exc:
        reason = f"without its gate command, {exc}" if removes_gate else str(exc)
        raise RequestError(HTTP_400, reason) from None


# --- Requests ---


async def _schedule_views(rows: list[dict[str, Any]], *, runtime_root: Path | None = None) -> list[dict[str, Any]]:
    """``schedule_view`` of each row, with its newest run and what it spent today."""
    ids = [row["id"] for row in rows]
    latest = await db_schedules.latest_runs(ids)
    views = dict(zip(latest, await _run_views(list(latest.values()), runtime_root=runtime_root)))
    statuses: dict[str, str] = {}
    spent = await db_schedules.spent_since_each(db_connection.get_pool(), ids, local_midnight(), statuses=statuses)
    default = await default_run_timeout()
    targets = {(target["channel"], target["chat"]) for target in await notify_targets()}
    found = [{**schedule_view(row, views.get(row["id"]), spent_today=spent[row["id"]],
                             cost_status=statuses[row["id"]], default_timeout=default),
              "notify_target_available": not row.get("notify_channel") or
                  (row["notify_channel"], row["notify_chat"]) in targets}
             for row in rows]
    for row, view in zip(rows, found):
        if view.get("subscription"):
            view["subscription"]["config_version"] = await subscriptions.config_version(row)
            view["subscription"]["uncertain_deliveries"] = await db_subs.uncertain_count(
                row["id"], since=_utcnow() - timedelta(days=7))
    return found


async def list_schedules(project_id: str, *, runtime_root: Path | None = None) -> dict[str, Any]:
    """The project's schedules, and the limits a schedule is checked against."""
    await _existing_project(project_id)
    return {"schedules": await _schedule_views(await db_schedules.list_schedules(project_id), runtime_root=runtime_root),
            "limits": await limits()}


async def list_all_schedules(*, runtime_root: Path | None = None) -> dict[str, Any]:
    """Every project's schedules, by project name and then name, the disabled ones too (the Schedules page)."""
    return {"schedules": await _schedule_views(await db_schedules.list_schedules(), runtime_root=runtime_root)}


async def check_private_target(sub: Mapping[str, Any], channel: str | None, chat: str | None, db: Any = None) -> None:
    """``subscriptions.check_private_target`` against the user the subscription's source is bound to, as a refusal
    (400)."""
    try:
        operator = (await db_subs.source_user(db or db_connection.get_pool(), sub["source_id"])
                    if sub.get("source_id") else None)
        subscriptions.check_private_target(sub, channel, chat, operator)
    except ValueError as exc:
        raise RequestError(HTTP_400, str(exc)) from None


async def create_schedule(project_id: str, data: dict[str, Any], *, created_via: str = "dashboard",
                          now: datetime | None = None, runtime_root: Path | None = None,
                          profile_chosen_by: str | None = None) -> dict[str, Any]:
    await _existing_project(project_id)
    stream = await _stream_fields(data, update=False)
    data = {key: value for key, value in data.items() if key != "subscription"}
    fields, profiles, task_limits = await _fields(data, update=False, resolve_profiles=False)
    kind = fields.get("kind", Kind.AGENT.value)
    if stream is not None and kind != Kind.SUBSCRIPTION.value:
        raise RequestError(HTTP_400, "subscription applies to schedules of kind subscription only")
    if stream is None and kind == Kind.SUBSCRIPTION.value:
        raise RequestError(HTTP_400, "a subscription schedule needs its subscription: the stream it reads")
    _check_kind_fields(kind, {**fields, "profile_overrides": profiles,
                             **{key: data[key] for key in ("template_inputs", "task_limits") if key in data}})
    if stream is not None:
        try:
            subscriptions.check_extraction(stream)
            await subscriptions.check_triage_enabled(stream)
        except ValueError as exc:
            raise RequestError(HTTP_400, str(exc)) from None
        await check_private_target(stream, fields.get("notify_channel"), fields.get("notify_chat"))
    profiles = (await _profile_overrides(profiles, roles=(*TASK_PROFILE_ROLES, "processor"))
                if "profile_overrides" in data else None)
    manager_id = fields.pop("manager_id")
    _check_rule(fields["cron"], fields["timezone"], now or _utcnow(),
                gated=bool(fields.get("gate_command")) or kind in _NO_TASK_KINDS)
    fields["cron"] = cron.parse(fields["cron"]).text
    try:
        async with db_connection.transaction() as conn:
            from .schedule_templates import effective_schedule, merge_selection
            try:
                fields.update(merge_selection({}, {**({"template_key": None} if kind in _NO_TASK_KINDS else {}),
                                                  **fields}))
                if kind != Kind.SUBSCRIPTION.value:  # a subscription creates no task: no directory, no template
                    await effective_schedule(conn, {**fields, "manager_id": manager_id, "project_id": project_id,
                                                    "profile_overrides": profiles or {}}, enabled=False)
            except ValueError as exc:
                raise RequestError(HTTP_400, str(exc)) from None
            schedule_id = await db_schedules.create_schedule(conn, project_id=project_id, fields=fields,
                                                             profiles=profiles or {}, task_limits=task_limits,
                                                             created_via=created_via, manager_id=manager_id,
                                                             profile_chosen_by=profile_chosen_by)
            if stream is not None:
                await db_subs.create(conn, schedule_id, stream)
    except ValueError as exc:
        raise RequestError(HTTP_400, str(exc)) from None
    except asyncpg.UniqueViolationError:
        raise _name_taken(fields["name"]) from None
    except asyncpg.ForeignKeyViolationError:  # the project or a profile was removed meanwhile
        raise RequestError(HTTP_400, "the project or an Agent Profile the schedule chose was removed meanwhile") \
            from None
    return await _schedule_answer(schedule_id, runtime_root=runtime_root)


# The schedule fields whose change a push depends on (``subscriptions.config_epoch``).
_EPOCH_FIELDS = ("notify_channel", "notify_chat", "notify", "cron", "timezone", "enabled")

def touches_target(row: Mapping[str, Any], fields: Mapping[str, Any], stream: Mapping[str, Any] | None) -> bool:
    """Whether a change of a subscription schedule changes what it reads (its stream) or where it pushes."""
    return stream is not None or any(name in fields and fields[name] != row[name]
                                     for name in ("notify_channel", "notify_chat"))


def changes_config(row: Mapping[str, Any], fields: Mapping[str, Any], stream: Mapping[str, Any] | None,
                   profiles: Mapping[str, str] | None) -> bool:
    """Whether a change of a subscription schedule changes a value a push depends on (``config_epoch``): a request
    that says what is already so changes nothing."""
    current = row["subscription"]
    return (any(stream[name] != current.get(name) for name in stream or ())
            or any(name in fields and fields[name] != row.get(name) for name in _EPOCH_FIELDS)
            or (profiles is not None and dict(profiles) != dict(row["profile_overrides"])))


# Kinds whose firing creates no task: neither a gate nor a template, and a minimum interval like a gated schedule's.
_NO_TASK_KINDS = (Kind.COMMAND.value, Kind.SUBSCRIPTION.value)


async def _check_processor_runs(schedule_id: str) -> None:
    """Enabling a subscription whose processor cannot run is refused, saying why (409), instead of failing at each fire."""
    from . import processor

    stored = await db_schedules.get_schedule(schedule_id)
    if stored is None or stored["kind"] != Kind.SUBSCRIPTION.value:
        return
    if problem := (await processor.chosen_profile(
            stored["project_id"], schedule_id, use_id=subscriptions.subscription_use_id(stored.get("subscription"))))["problem"]:
        raise RequestError(HTTP_409, f"the subscription's processor cannot run: {problem}")


async def _subscription_changes(conn: asyncpg.Connection, row: Mapping[str, Any], fields: dict[str, Any],
                                stream: Mapping[str, Any] | None, *, enabled: bool | None, now: datetime) -> dict[str, Any]:
    """What a change of a subscription schedule does to its subscription row: the fields of ``stream``, a cursor at
    the new source's end when the source changes, and the push target's confirmation (the module's notes)."""
    changes = dict(stream or {})
    current = row["subscription"]
    if changes.get("output_kind", subscriptions.output_kind(current)) != subscriptions.output_kind(current):
        raise RequestError(HTTP_400, "a subscription's output_kind cannot change; create a new subscription")
    try:
        subscriptions.check_extraction({**current, **changes})
    except ValueError as exc:
        raise RequestError(HTTP_400, str(exc)) from None
    if changes.get("window", current["window"]) == "cursor" and (
            changes.get("source_id", current["source_id"]) != current["source_id"] or current["window"] != "cursor"):
        changes["cursor_seq"] = await db_subs.committed_seq(conn, changes.get("source_id", current["source_id"]))
        changes["cursor_at"] = now
    target = fields.get("notify_channel", row["notify_channel"])
    asked = {**fields, **({"enabled": enabled} if enabled is not None else {})}
    if subscriptions.is_extraction(current):  # it reads the operator's messages, with a target or without
        if subscriptions.needs_confirmation(row, {**asked, **(stream or {})}):
            changes.update(target_confirmed_at=None, target_confirmed_version=None)
        return changes
    if (target is None and current["target_confirmed_at"] is not None) or (
            target is not None and subscriptions.needs_confirmation(row, asked, stream=stream)):
        changes.update(target_confirmed_at=None, target_confirmed_version=None)
    return changes


async def confirm_target(schedule_id: str, *, config_version: str, now: datetime | None = None,
                         runtime_root: Path | None = None, expected_version: str | None = None) -> dict[str, Any]:
    """The operator confirms the push target of a subscription as they were shown it: ``config_version`` is the one
    the schedule's view gave. Refused (409) when the schedule has another now: they confirmed something else."""
    async with db_connection.transaction() as conn:
        row = await db_schedules.lock_schedule(conn, schedule_id)
        if row is None:
            raise RequestError(HTTP_404, f"schedule {schedule_id!r} not found")
        try:
            await db_schedules.check_configuration_version(conn, row, expected_version)
        except db_schedules.ConfigurationChanged as exc:
            raise RequestError(HTTP_409, str(exc)) from None
        if row["kind"] != Kind.SUBSCRIPTION.value:
            raise RequestError(HTTP_400, "only a subscription has a push target to confirm")
        _check_extraction_target(row)
        if not row["notify_channel"] and not subscriptions.is_extraction(row["subscription"]):
            raise RequestError(HTTP_400, "the subscription has no notify_target: its output stays on the dashboard")
        await check_private_target(row["subscription"], row["notify_channel"], row["notify_chat"], conn)
        current = await subscriptions.config_version(row)
        if config_version != current:
            raise RequestError(HTTP_409, "the subscription changed since it was shown (its target, rule, zone, source "
                                         "or processor Profile): read it again and confirm what it is now")
        await db_subs.update(conn, schedule_id, {"target_confirmed_at": now or _utcnow(),
                                                 "target_confirmed_version": current})
        await db_subs.bump_epoch(conn, schedule_id)
    return await _schedule_answer(schedule_id, runtime_root=runtime_root)


def _check_extraction_target(row: Mapping[str, Any]) -> None:
    """An intents subscription is confirmed only with a direct chat as its target (a Lark ``ou_…`` or a positive
    Telegram id): what it finds comes from the operator's direct and @-mentioning messages. A leads one needs none."""
    if subscriptions.output_kind(row.get("subscription")) != "intents":
        return
    chat = row.get("notify_chat") or ""
    direct = (row.get("notify_channel") in ("lark", "lark_bot") and chat.startswith("ou_")) or (
        row.get("notify_channel") == "telegram" and chat.isdigit() and int(chat) > 0)
    if not direct:
        raise RequestError(HTTP_400, "an intents subscription needs a direct chat as its notify_target (a Lark ou_… "
                                     "or a positive Telegram id): intents come from the operator's own messages")


async def reset_cursor(schedule_id: str, after: datetime, *, runtime_root: Path | None = None) -> dict[str, Any]:
    """Move a subscription's cursor to just before the first event its source ingested after ``after``: its next run
    reads exactly the events stored since then. Refused while a run is in progress. Returns the schedule and
    where the cursor is (``cursor``)."""
    async def _validate(conn: Any, row: Mapping[str, Any] | None) -> None:
        if row is None:
            raise RequestError(HTTP_404, f"schedule {schedule_id!r} not found")
        if row["kind"] != Kind.SUBSCRIPTION.value:
            raise RequestError(HTTP_400, "only a subscription has a cursor")
        if row["subscription"]["window"] == "lookback":
            raise RequestError(HTTP_400, "a lookback subscription does not use a cursor")
        if after > _utcnow():
            raise RequestError(HTTP_400, "after is in the future: events not stored yet cannot be skipped")
        if await db_schedules.open_runs(conn, schedule_id):
            raise RequestError(HTTP_409, "a run of the subscription is in progress: reset its cursor when it ends")

    async def _validate_locked(conn: Any) -> None:
        await _validate(conn, await db_schedules.lock_schedule(conn, schedule_id))

    pool = db_connection.get_pool()
    acq = (pool.acquire(timeout=db_connection._acquire_timeout)
           if isinstance(pool, db_connection.asyncpg.Pool) else pool.acquire())
    async with acq as conn:
        await _validate(conn, await db_schedules.get_schedule(schedule_id, pool=conn))
        try:
            cursor = await db_subs.reset_cursor_after(conn, schedule_id, after, before_update=_validate_locked)
        except LookupError:
            raise RequestError(HTTP_404, f"schedule {schedule_id!r} not found") from None
        except db_subs.SourceBusy:
            raise RequestError(HTTP_409, "the source is being read right now: try again in a moment") from None
    return {**await _schedule_answer(schedule_id, runtime_root=runtime_root), "cursor": cursor}


async def _stream_fields(data: Mapping[str, Any], *, update: bool) -> dict[str, Any] | None:
    """The ``subscription`` of a request, validated, or None when it has none; its source must exist."""
    if "subscription" not in data:
        return None
    try:
        stream = subscriptions.parse(data["subscription"], update=update)
    except ValueError as exc:
        raise RequestError(HTTP_400, str(exc)) from None
    if "source_id" in stream and await db_message_stream.get_source(stream["source_id"]) is None:
        known = ", ".join(source["id"] for source in await db_message_stream.list_sources()) or "none"
        raise RequestError(HTTP_400, f"subscription.source_id: no event source {stream['source_id']!r}; known: {known}")
    return stream


async def get_schedule(schedule_id: str, *, runtime_root: Path | None = None) -> dict[str, Any]:
    return await _schedule_answer(schedule_id, runtime_root=runtime_root)


async def update_schedule(schedule_id: str, data: dict[str, Any], *, now: datetime | None = None,
                          runtime_root: Path | None = None, expected_version: str | None = None,
                          confirm_version: str | None = None,
                          profile_chosen_by: str | None = None) -> dict[str, Any]:
    """``_update_schedule``; a save that sets or clears the schedule's profile choices also carries the
    notice of ``processor_provider_notice`` when the provider its next run goes to changed."""
    if not isinstance(data, Mapping) or "profile_overrides" not in data:  # the field replaces every override
        return await _update_schedule(schedule_id, data, now=now, runtime_root=runtime_root,
                                      expected_version=expected_version, confirm_version=confirm_version,
                                      profile_chosen_by=profile_chosen_by)
    from . import processor_provider_notice as provider_notice

    before = await provider_notice.snapshot(schedule_id=schedule_id)
    answer = await _update_schedule(schedule_id, data, now=now, runtime_root=runtime_root,
                                    expected_version=expected_version, confirm_version=confirm_version,
                                    profile_chosen_by=profile_chosen_by)
    return {**answer, **await provider_notice.notices(before, schedule_id=schedule_id)}


async def _check_owner_change_notify_target(
    old_manager_id: str,
    new_manager_id: str,
    channel: str | None,
    chat: str | None,
    *,
    allowlisted: set[tuple[str, str]],
    conn: Any,
) -> None:
    """When transferring a schedule to another Manager, refuse keeping a notify_target bound exclusively to another owner."""
    if not channel or not chat or old_manager_id == new_manager_id:
        return
    if (channel, chat) in allowlisted:
        return
    bindings = await db_chat_bindings.notification_targets(pool=conn)
    matching = [b for b in bindings if b["channel_type"] == channel and b["chat_id"] == chat]
    if matching and not any(b["manager_id"] == new_manager_id for b in matching):
        bound_ids = ", ".join(sorted({b["manager_id"] for b in matching}))
        raise RequestError(
            HTTP_400,
            f"notify_target ({channel} {chat!r}) is bound to {bound_ids}, not {new_manager_id!r}: "
            f"clear notify_target or choose a chat compatible with {new_manager_id!r}",
        )


async def _update_schedule(schedule_id: str, data: dict[str, Any], *, now: datetime | None = None,
                           runtime_root: Path | None = None, expected_version: str | None = None,
                           confirm_version: str | None = None,
                           profile_chosen_by: str | None = None) -> dict[str, Any]:
    """Change the fields given. Enabling sets the next fire time from now (nothing missed before runs), as does a
    new rule or zone on an enabled schedule; disabling clears it. A subscription's push target is confirmed by the
    operator: enabling it, or changing its target, rule or zone, clears the confirmation; a caller that has shown
    them the result passes its ``config_version`` (``confirm_version``) and, if the schedule still has it after the
    change, the target is confirmed."""
    if not data:
        raise RequestError(HTTP_400, "give at least one field to change")
    now = now or _utcnow()
    stream = await _stream_fields(data, update=True)
    data = {key: value for key, value in data.items() if key != "subscription"}
    if not data and stream is None:
        raise RequestError(HTTP_400, "give at least one field to change")
    fields, profiles, task_limits = await _fields(data, update=True, resolve_profiles=False)
    allowlisted_targets: set[tuple[str, str]] = (
        {(t["channel"], t["chat"]) for t in await _allowlisted_targets()} if "manager_id" in fields else set()
    )
    if "kind" in fields:
        stored = await _existing(schedule_id)
        if fields.pop("kind") != stored["kind"]:
            raise RequestError(HTTP_400, "a schedule's kind cannot change; create a new schedule")
        if data == {"kind": stored["kind"]}:
            return await _schedule_answer(schedule_id, runtime_root=runtime_root)
    enabled = data.get("enabled")
    if "enabled" in data and not isinstance(enabled, bool):
        raise RequestError(HTTP_400, "enabled must be true or false")
    if enabled:
        await _check_processor_runs(schedule_id)
    if "profile_overrides" in data:
        if profiles:
            stored = await _existing(schedule_id)
            _check_kind_fields(stored["kind"], {**stored, **fields, "profile_overrides": profiles})
        # Profile lookup borrows its own connection; resolve before holding the schedule's row lock.
        profiles = await _profile_overrides(profiles, roles=(*TASK_PROFILE_ROLES, "processor"))
    try:
        async with db_connection.transaction() as conn:
            row = await db_schedules.lock_schedule(conn, schedule_id)
            if row is None:
                raise RequestError(HTTP_404, f"schedule {schedule_id!r} not found")
            await db_schedules.check_configuration_version(conn, row, expected_version, changes=fields)
            kind = row["kind"]
            if stream is not None and kind != Kind.SUBSCRIPTION.value:
                raise RequestError(HTTP_400, "subscription applies to schedules of kind subscription only")
            _check_kind_fields(kind, {**row, **fields,
                "profile_overrides": profiles if "profile_overrides" in data else row["profile_overrides"],
                **{key: data[key] for key in ("template_inputs", "task_limits") if key in data}})
            rule_text, zone_name = fields.get("cron", row["cron"]), fields.get("timezone", row["timezone"])
            gated = bool(fields.get("gate_command", row["gate_command"])) or kind in _NO_TASK_KINDS
            rule = _check_rule(rule_text, zone_name, now, gated=gated,
                               removes_gate=kind == Kind.AGENT.value and bool(row["gate_command"]) and not gated)
            if "cron" in fields:
                fields["cron"] = rule.text
            from .schedule_templates import effective_schedule, merge_selection, MissingDirectory
            try:
                fields.update(merge_selection(row, {**({"template_key": None} if kind in _NO_TASK_KINDS else {}),
                                                    **fields}))
            except ValueError as exc:
                raise RequestError(HTTP_400, str(exc)) from None
            will_run = row["enabled"] if enabled is None else enabled
            if (stream and any(name in stream and stream[name] != (row.get("subscription") or {}).get(name)
                               for name in ("source_id", "window", "delivery_policy"))
                    and await db_schedules.open_runs(conn, schedule_id)):
                raise RequestError(HTTP_409, "a run of the subscription is in progress: change its source, window or "
                                             "delivery_policy when it ends (its window belongs to the source it started on)")
            if "profile_overrides" in data and kind == Kind.SUBSCRIPTION.value and confirm_version is not None:
                raise RequestError(HTTP_400, "change the processor's Agent Profile in a request of its own: what the "
                                             "operator confirms is the profile that runs")
            if kind == Kind.SUBSCRIPTION.value and touches_target(row, fields, stream):
                # Only a change of what it reads or where it goes is checked: disabling and renaming always work.
                await check_private_target({**row["subscription"], **(stream or {})},
                                           fields.get("notify_channel", row["notify_channel"]),
                                           fields.get("notify_chat", row["notify_chat"]), conn)
            stream_changes = (await _subscription_changes(conn, row, fields, stream, enabled=enabled, now=now)
                              if kind == Kind.SUBSCRIPTION.value else {})
            if "manager_id" in fields and fields["manager_id"] != row["manager_id"]:
                if error := await db_schedules.owner_error(
                    conn, fields["manager_id"], enabled=True,
                    template_key=fields.get("template_key"),
                    creates_tasks=kind != Kind.SUBSCRIPTION.value,
                    project_id=row["project_id"],
                ):
                    raise RequestError(HTTP_400, error)
                await _check_owner_change_notify_target(
                    row["manager_id"],
                    fields["manager_id"],
                    fields.get("notify_channel", row["notify_channel"]),
                    fields.get("notify_chat", row["notify_chat"]),
                    allowlisted=allowlisted_targets,
                    conn=conn,
                )
            if data != {"enabled": False} and kind != Kind.SUBSCRIPTION.value:
                try:
                    await effective_schedule(conn, {**row, **fields,
                        "profile_overrides": profiles if profiles is not None else row["profile_overrides"]},
                        enabled=will_run)
                except ValueError as exc:
                    raise RequestError(HTTP_400 if isinstance(exc, MissingDirectory) else HTTP_409, str(exc)) from None
            if not will_run:
                fields["next_fire_at"] = None
            elif (enabled and not row["enabled"]) or "cron" in fields or "timezone" in fields:
                fields["next_fire_at"] = cron.next_fire(rule, cron.zone(zone_name), now)
            if enabled is not None:
                fields["enabled"] = enabled
            if enabled and not row["enabled"]:
                fields["enabled_at"] = now  # the no-success alert counts from here (``stale_deadline``)
            if (rule.text != row["cron"] or zone_name != row["timezone"]
                    or fields.get("success_deadline", row["success_deadline"]) != row["success_deadline"]):
                fields["rule_changed_at"] = now  # so does it from a new rule, zone or deadline
            from .cost_guard_settings import cached as guard_settings

            await db_schedules.update_schedule(conn, schedule_id, fields, profiles=profiles, task_limits=task_limits,
                                               snooze_days=guard_settings().unanswered.snooze_days,
                                               profile_chosen_by=profile_chosen_by)
            if stream_changes:
                await db_subs.update(conn, schedule_id, stream_changes)
            if kind == Kind.SUBSCRIPTION.value and changes_config(row, fields, stream, profiles):
                await db_subs.bump_epoch(conn, schedule_id)
    except db_schedules.ConfigurationChanged as exc:
        raise RequestError(HTTP_409, str(exc)) from None
    except asyncpg.UniqueViolationError:
        raise _name_taken(fields["name"]) from None
    except asyncpg.ForeignKeyViolationError:
        raise RequestError(HTTP_400, "an Agent Profile the schedule chose was removed meanwhile; choose again") \
            from None
    if confirm_version is not None:
        try:
            return await confirm_target(schedule_id, config_version=confirm_version, now=now, runtime_root=runtime_root)
        except RequestError as exc:  # it changed again meanwhile: saved, and not confirmed
            logger.warning("subscription %s: the change was saved but its target is not confirmed: %s", schedule_id, exc)
    return await _schedule_answer(schedule_id, runtime_root=runtime_root)


async def delete_schedule(schedule_id: str) -> dict[str, Any]:
    """Delete an idle command schedule or an agent schedule; its created tasks stay."""
    async with db_connection.transaction() as conn:
        row = await db_schedules.lock_schedule(conn, schedule_id)
        if row is None:
            raise RequestError(HTTP_404, f"schedule {schedule_id!r} not found")
        # Share the firing lock so a command cannot start between this check and deletion.
        runs = await db_schedules.open_runs(conn, schedule_id)
        if blocks_delete(row, runs):
            raise RequestError(HTTP_409, running_command_delete(runs))
        await db_schedules.delete_schedule(schedule_id, pool=conn)
    return {"deleted": schedule_id}


async def reset_planner_session(schedule_id: str) -> dict[str, Any]:
    """Clear the stored session and its holder; a task already running keeps its own session."""
    cleared = await db_schedules.reset_planner_session(schedule_id)
    if cleared is None:
        raise RequestError(HTTP_404, f"schedule {schedule_id!r} not found")
    return {"cleared": cleared}


async def list_runs(schedule_id: str, query: Mapping[str, str], *, runtime_root: Path | None = None) -> dict[str, Any]:
    """A page of the schedule's runs, newest first: ``limit`` of them, older than the run ``before`` when given,
    without the routine skips when ``skips`` is ``hide``. ``next_before`` continues the list (None at its end), and
    ``routine_skips`` counts those skips over the schedule's whole history, shown or not."""
    raw = query.get("limit") or str(RUNS_DEFAULT)
    if not raw.isdigit() or not 1 <= int(raw) <= RUNS_MAX:
        raise RequestError(HTTP_400, f"limit must be a whole number from 1 to {RUNS_MAX}")
    try:
        skips = _choice("skips", query.get("skips") or SkipRows.SHOW.value, SkipRows)
    except ValueError as exc:
        raise RequestError(HTTP_400, str(exc)) from None
    status = query.get("status")
    statuses = (*db_schedules.OPEN_STATUSES, *db_schedules.SUCCESS, *db_schedules.UNFINISHED, *db_schedules.SKIPPED)
    if status is not None and status not in statuses:
        raise RequestError(HTTP_400, "status must be a schedule run status")
    await _existing(schedule_id)
    before = query.get("before") or None
    if before is not None:
        run = await db_schedules.get_run(before)
        if run is None or run["schedule_id"] != schedule_id:
            raise RequestError(HTTP_400, f"before must be a run of schedule {schedule_id}")
    limit = int(raw)
    rows = await db_schedules.list_runs(schedule_id, limit=limit + 1, before=before,
                                        only=status,
                                        without=ROUTINE_SKIPS if skips == SkipRows.HIDE.value else ())
    page = rows[:limit]
    return {"runs": await _run_views(page, runtime_root=runtime_root),
            "next_before": page[-1]["id"] if len(rows) > limit else None,
            "routine_skips": await db_schedules.run_counts(schedule_id, ROUTINE_SKIPS),
            "stats": await db_schedules.run_stats(schedule_id, _utcnow())}


async def run_log(run_id: str, args: Mapping[str, Any], runtime_root: Path) -> dict[str, Any]:
    """Read a bounded byte page, confined to the schedule log directory; preserve arbitrary output bytes."""
    row = await db_schedules.get_run(run_id)
    if row is None:
        raise RequestError(HTTP_404, f"run {run_id!r} not found")
    if not row.get("log_path"):
        raise RequestError(HTTP_404, "this run has no log")
    path = (runtime_root / row["log_path"]).resolve()
    logs = (runtime_root / "logs" / "schedules").resolve()
    if not path.is_relative_to(logs) or path == logs:
        raise RequestError(HTTP_400, "log_path must be inside logs/schedules")
    if "offset" in args and "tail_lines" in args:
        raise RequestError(HTTP_400, "offset and tail_lines are mutually exclusive")

    def integer(field: str, default: int, low: int, high: int | None = None) -> int:
        value = args.get(field, default)
        if isinstance(value, bool) or not isinstance(value, int) or value < low or high is not None and value > high:
            raise RequestError(HTTP_400, f"{field} must be an integer from {low}" +
                               (f" to {high}" if high is not None else ""))
        return value

    offset = integer("offset", 0, 0)
    limit = integer("limit_bytes", 1024 * 1024, 1, 4 * 1024 * 1024)
    tail = integer("tail_lines", 1, 1, 5000) if "tail_lines" in args else None

    def read() -> tuple[int, int, bytes]:
        with path.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            start = max(0, size - limit) if tail is not None else offset
            if start > size:
                raise RequestError(HTTP_400, "offset exceeds the log size")
            stream.seek(start)
            data = stream.read(min(limit, size - start))
            if os.fstat(stream.fileno()).st_nlink == 0:
                raise FileNotFoundError(path)
            if tail is not None:
                # A trailing newline belongs to the final line, rather than creating an empty extra line.
                lines = data.split(b"\n")
                wanted = tail + 1 if data.endswith(b"\n") else tail
                last = b"\n".join(lines[-wanted:])
                start += len(data) - len(last)
                data = last
            return size, start, data

    complete = row["status"] not in db_schedules.OPEN_STATUSES
    try:
        size, offset, data = await asyncio.to_thread(read)
    except FileNotFoundError:
        if not complete:
            message = "the log has not been written yet"
        elif row.get("log_bytes") == 0:
            message = "the command did not start, so this run has no log"
        else:
            message = "the log was removed by the retention policy"
        raise RequestError(HTTP_404, message) from None
    return {"run_id": run_id, "schedule_id": row["schedule_id"], "size": size, "offset": offset,
            "next_offset": offset + len(data) if offset + len(data) < size else None,
            "data_base64": base64.b64encode(data).decode("ascii"), "complete": complete,
            "truncated": row.get("log_truncated", False)}


def preview(data: Mapping[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """Whether a rule and zone are valid, for a schedule with a gate command when ``gated`` is true, the rule in
    words and its next fire times; an invalid one is answered with ``valid`` false and the reason."""
    rule_text, zone_name, count = data.get("cron"), data.get("timezone"), data.get("count", PREVIEW_COUNT)
    gated = data.get("gated", False)
    if not isinstance(gated, bool):
        raise RequestError(HTTP_400, "gated must be true or false: whether the schedule has a gate command")
    if not isinstance(rule_text, str):
        raise RequestError(HTTP_400, "cron must be a string")
    if zone_name in (None, ""):
        zone_name = cron.local_zone_name()
    elif not isinstance(zone_name, str):
        raise RequestError(HTTP_400, "timezone must be a string: an IANA name")
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= PREVIEW_MAX:
        raise RequestError(HTTP_400, f"count must be a whole number from 1 to {PREVIEW_MAX}")
    now = now or _utcnow()
    answer: dict[str, Any] = {"cron": rule_text, "timezone": zone_name,
                              "min_interval_seconds": min_interval_seconds(gated=gated)}
    try:
        rule, tz = checked_rule(rule_text, zone_name, now=now, gated=gated)
    except ValueError as exc:
        return {**answer, "valid": False, "description": None, "next": [], "error": str(exc)}
    return {**answer, "valid": True, "cron": rule.text, "description": cron.describe(rule, zone_name),
            "next": cron.next_fires(rule, tz, now, count), "error": None}


async def run_now(schedule_id: str, scheduler: Any, *, runtime_root: Path | None = None,
                  expected_version: str | None = None) -> dict[str, Any]:
    """Fire the schedule now (``trigger`` manual), through the same overlap check; its next fire time stays.

    An agent or a command the operator starts is not held for a usage window; the observation still records
    one, and a hold note already left for the schedule's own firing stays. A subscription is held: its
    processor would fail the run, so this returns 409 and leaves the cursor where it is. The notice is the
    same one a firing publishes after it commits. A stale ``expected_version`` is refused before that hold:
    the row is locked and the version checked, and a mismatch is the configuration conflict, with no notice.
    """
    from . import cost_guard
    from .usage_windows import ScheduleDeferred

    try:
        row = await db_schedules.get_schedule(schedule_id)
        if row is not None and row["kind"] == "subscription":
            async with db_connection.transaction() as conn:
                row = await db_schedules.lock_schedule(conn, schedule_id)
                if row is not None:
                    await db_schedules.check_configuration_version(conn, row, expected_version)
            if row is not None and row["kind"] == "subscription":
                found = await cost_guard.schedule_enforced_hold(row)
            else:
                found = None
            if found and found[0] is not None:
                hold, provider_id = found
                notices: list[tuple[str | None, Any]] = []
                await scheduler._usage_block(row, scheduler._clock(), notices)
                if not notices:
                    notices.append((provider_id, hold))
                await scheduler._publish_hold_notices(notices)
                when = hold.until.astimezone().strftime("%H:%M")
                reason = hold.reason.value
                raise ScheduleDeferred(
                    hold.until, reason,
                    text=(f"usage window on hold until {when} ({reason}); "
                          "the subscription runs when it lifts"))
        run_id = await scheduler.run_now(schedule_id, operator=True, **({"expected_version": expected_version}
                                                                      if expected_version is not None else {}))
    except db_schedules.ConfigurationChanged as exc:
        raise RequestError(HTTP_409, str(exc)) from None
    except ScheduleDeferred as exc:
        raise RequestError(HTTP_409, str(exc)) from None
    if run_id is None:
        await _existing(schedule_id)
        raise RequestError(HTTP_409, "the service is draining for an upgrade: run it after the restart")
    row = await db_schedules.get_run(run_id)
    return {"run": (await _run_views([row], runtime_root=runtime_root))[0]}


async def list_notifications(schedule_id: str, query: Mapping[str, str]) -> dict[str, Any]:
    """The schedule's messages, sent or not, newest first."""
    raw = query.get("limit") or str(RUNS_DEFAULT)
    if not raw.isdigit() or not 1 <= int(raw) <= RUNS_MAX:
        raise RequestError(HTTP_400, f"limit must be a whole number from 1 to {RUNS_MAX}")
    await _existing(schedule_id)
    rows = await db_schedules.list_notifications(schedule_id, limit=int(raw))
    return {"notifications": [
        {"notification_id": row["id"], "kind": row["kind"], "run_id": row["run_id"], "channel": row["channel"],
         "chat": row["chat"], "text": row["text"], "status": row["status"], "error": row["error"],
         "created_at": row["created_at"]} for row in rows]}


# The skipped runs the dashboard counts by reason.
SKIPPED_TODAY = ("skipped_gate", "skipped_overlap", "skipped_missed", "skipped_budget", "skipped_busy")


def empty_schedule_overview() -> dict[str, Any]:
    """``schedule_overview``'s shape with nothing in it (a scoped Manager has no schedules)."""
    return {"total": 0, "enabled": 0, "next": [], "failing": [],
            "skipped_today": {status: 0 for status in SKIPPED_TODAY}}


async def schedule_overview(since: datetime) -> dict[str, Any]:
    """The dashboard's schedules: how many there are, the next 5 fires, the failing ones, and the runs skipped
    since ``since`` by reason."""
    summary = await db_schedules.overview(since)
    return {
        "total": summary["total"], "enabled": summary["enabled"],
        "next": [{"schedule_id": row["id"], "name": row["name"], "project_id": row["project_id"],
                  "project_name": row["project_name"], "next_fire_at": row["next_fire_at"],
                  "timezone": row["timezone"]} for row in summary["upcoming"]],
        "failing": [{"schedule_id": row["id"], "name": row["name"], "project_id": row["project_id"],
                     "project_name": row["project_name"], "timezone": row["timezone"],
                     "consecutive_failures": row["consecutive_failures"],
                     "failures_since": row["failures_alert_at"], "stale_since": row["stale_alert_at"],
                     "deadline_since": row["deadline_alert_at"], "overlap_since": row["overlap_alert_at"],
                     "last_success_at": row["last_success_at"], "last_status": row["last_status"]}
                    for row in summary["failing"]],
        "skipped_today": {status: summary["skipped"].get(status, 0) for status in SKIPPED_TODAY},
    }
