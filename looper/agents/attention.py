"""What needs the operator ("needs you"): one read-only summary, gathered by code from what Looper already keeps.
It calls no model and stores nothing.

On by default (``attention.enabled``: an absent row inherits on; an explicit ``false`` turns it off). While it is off,
``attention.summary`` (``POST /api/v1/attention/summary``) answers ``conflict``, the dashboard shows no page for it,
and ``/todo`` is an ordinary message: no prompt, tool list or command line changes either way.

The sections, in this order (``KINDS``):

- ``gates``: user gates waiting for the operator's answer (``gate_service.list_gates``, ``waiting_on=user``);
- ``confirmations``: a Manager's operation waiting for the operator's word in a chat
  (``card_actions.pending_confirmations``: durable card rows while cards are on, otherwise Manager memory);
- ``client_requests``: pending API client requests waiting for the operator's confirmation
  (``db.client_requests.pending_summary``), left out when empty;
- ``schedules``: failing schedules, as the dashboard's Schedules card lists them (``db.schedules.failing``);
- ``logins``: a runtime login an Agent Profile uses, or the Claude Code CLI or login, failing, as the HTTP server's
  status checks report them now (``use_status_checks``);
- ``intents``: intents waiting to be built or rejected, while intents are on;
- ``ledger``: the ledger's own open items that wait for the user (a to-do, a decision to confirm, anything overdue),
  while the ledger is on;
- ``deliveries``: messages of the last ``DELIVERY_WINDOW`` that may not have arrived (``uncertain``: never sent
  again, so the operator checks), persisted dropped Lark catch-up windows, and the stored notice that message leads
  or intents started paid extraction because their switch defaults to on (``message_parts.default_on_notice``);
- ``cost``: pending spend holds, while the cost guard enforces limits;
- ``failure_holds``: environment and breaker holds, while failure handling is in act mode;
- ``reminders``: terminal not-delivered reminders, until cancelled or seven days after settlement;
- ``vault_commits``: owned vault commits whose fast-forward merge needs the operator;
- ``task_manager_refs``: a task Manager turn changed a branch or tag other than the task branch, until its report is
  resolved.

A section is ``ok`` (read; possibly empty), ``error`` (its source could not be read: never shown as empty) or
``unknown`` (this caller cannot read it, e.g. ``logins`` without a status reader). A feature that is off leaves its
section out. Each section lists at most ``SHOWN`` items and counts them all.

``/todo`` in a chat answers the same summary in code, only in the operator's own turns (``operator_identity``).
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ..db import attention as store, attention_acks as db_acks, client_requests as db_client_requests, ledger as db_ledger, schedules as db_schedules, tasks as db_tasks
from ..db import system_settings as db_settings
from ..db import reminders as db_reminders
from . import attention_acks, card_actions, client_requests, gate_routing, gate_service, leads_model, operator_identity
from .message import MessageEnvelope, is_lark, parse_channel_id
from .log_redaction import redact_diagnostic
from .ops import OpError

logger = logging.getLogger(__name__)

ENABLED_KEY = "attention.enabled"
DEFAULT_ENABLED = True
KINDS = ("gates", "confirmations", "client_requests", "schedules", "logins", "intents", "ledger", "deliveries", "cost", "failure_holds", "reminders", "vault_commits", "task_manager_refs", "host_holds")
SHOWN = 20
READ_MAX = attention_acks.READ_MAX  # items read before the acknowledged ones are split off
DELIVERY_WINDOW = timedelta(hours=72)
# The checks the dashboard's banner shows as a login that fails (web/src/components/claude-check-banner.tsx).
LOGIN_CHECKS = ("codex_login", "coco_login", "grok_login", "cursor_login", "agy_login", "ttadk")

StatusChecks = Callable[[], Awaitable[Sequence[Mapping[str, Any]]]]
CatchupChecks = Callable[[], Sequence[Mapping[str, Any]]]


class NotRead(Enum):
    """Why a reader gave no items: its feature is off (the section is left out), or this caller cannot read it
    (the section is ``unknown``)."""

    OFF = "off"
    UNKNOWN = "unknown"


Read = tuple[list[dict[str, Any]], int] | NotRead
_status_checks: StatusChecks | None = None
_catchup_checks: CatchupChecks | None = None


def is_enabled_value(raw: str | None) -> bool:
    """Resolve a stored ``attention.enabled`` value: absent inherits ``DEFAULT_ENABLED`` (on)."""
    return DEFAULT_ENABLED if raw is None else raw == "true"


async def enabled() -> bool:
    """Whether the summary is on (on by default; an explicit ``false`` turns it off)."""
    return is_enabled_value((await db_settings.get_settings([ENABLED_KEY])).get(ENABLED_KEY))


async def update(value: bool | None) -> dict[str, bool]:
    """Persist the operator's choice; null removes the row and restores the default (on)."""
    if value is not None and not isinstance(value, bool):
        raise ValueError("enabled must be true, false or null")
    await db_settings.put_settings({ENABLED_KEY: None if value is None else str(value).lower()})
    effective = DEFAULT_ENABLED if value is None else value
    logger.info("attention setting updated enabled=%s reset=%s", effective, value is None)
    return {"enabled": await enabled()}


def use_status_checks(read: StatusChecks | None, *, owner: StatusChecks | None = None,
                      catchup: CatchupChecks | None = None) -> None:
    """Where ``logins`` is read from: the HTTP server's startup checks with the logins read now, set while it runs
    (``AgentHTTPServer.start``). None: ``logins`` is ``unknown``; with ``owner``, only if ``owner`` is the reader
    (a server that stops clears its own, never a newer one's). ``catchup`` reads only the registry's cached windows."""
    global _status_checks, _catchup_checks
    if owner is None or _status_checks == owner:
        _status_checks = read
        _catchup_checks = catchup


def _item(key: str, title: str, *, context: str = "", since: datetime | None = None, href: str | None = None,
          ref: str | None = None, **facts: Any) -> dict[str, Any]:
    """One thing that waits: what it is (``title``), where it belongs (``context``: a task, a project), since when,
    where the dashboard shows it (``href``), what a chat calls it (``ref``) and the kind's own ``facts``."""
    facts = {name: redact_diagnostic(value) if name in ("detail", "fix") and isinstance(value, str) else value
             for name, value in facts.items()}
    return {"key": key, "title": title, "context": context, "since": since, "href": href, "ref": ref, "facts": facts}


def _task_name(row: Mapping[str, Any], task_id: str) -> str:
    return db_tasks.task_name(title=row.get("title"), goal_id=row.get("goal_id"), requirement=row.get("requirement"),
                              task_id=task_id)


def _gate_item(row: Mapping[str, Any]) -> dict[str, Any]:
    return _item(f"gate:{row['gate']['step_id']}", row["gate"]["topic"],
                 context=row["task"]["name"], since=row["gate"]["opened_at"],
                 href=f"#tasks/{row['task']['task_id']}?gate={row['gate']['step']}",
                 step=row["gate"]["step"], questions=row["agenda_open"])


async def _work_items_enabled() -> bool:
    try:
        from . import work_items as work_items_service
        return await work_items_service.enabled()
    except Exception:
        return False


async def _covered_work_item_sources() -> set[tuple[str, str]]:
    try:
        from ..db import work_items as db_work_items
        return await db_work_items.active_needs_you_sources()
    except Exception:
        logger.debug("attention: failed to load covered work_item sources", exc_info=True)
        return set()


def _work_item_attention_item(row: Mapping[str, Any]) -> dict[str, Any]:
    since_raw = row.get("needs_you_since") or row.get("updated_at")
    since = None
    if isinstance(since_raw, datetime):
        since = since_raw
    elif isinstance(since_raw, str) and since_raw:
        try:
            since = datetime.fromisoformat(since_raw)
        except ValueError:
            since = None
    return _item(
        f"work_item:{row['item_id']}",
        str(row["title"]),
        context=str(row.get("manager_id") or "manager"),
        since=since,
        href=f"#work?item={row['item_id']}",
        ref=str(row["item_id"]),
        status=str(row["status"]),
        priority=str(row.get("priority") or "normal"),
        source_kind=row.get("source_kind"),
        source_ref=row.get("source_ref"),
        asks_count=len(row.get("asks") or []),
    )


async def _work_items_section() -> dict[str, Any] | None:
    if not await _work_items_enabled():
        return None
    try:
        from ..db import work_items as db_work_items
        listed = await db_work_items.list_items(needs_you_only=True, limit=SHOWN)
        items = [_work_item_attention_item(row) for row in listed["items"]]
        return {
            "kind": "work_items",
            "state": "ok",
            "count": int(listed["total"]),
            "items": items[:SHOWN],
            "error": None,
            "acknowledged_count": 0,
            "acknowledged": [],
        }
    except Exception as exc:
        logger.exception("needs-you: could not read work_items")
        return {
            "kind": "work_items",
            "state": "error",
            "count": 0,
            "items": [],
            "error": f"{type(exc).__name__}: {exc}"[:300],
            "acknowledged_count": 0,
            "acknowledged": [],
        }


async def _gates(_: Any) -> Read:
    listed = await gate_service.list_gates({"state": "open", "waiting_on": "user", "limit": str(SHOWN)})
    rows = [row for row in listed["gates"] if row.get("task", {}).get("status") != "stopped"]
    if await _work_items_enabled():
        covered = await _covered_work_item_sources()
        rows = [row for row in rows if ("user_gate", str(row["gate"]["step_id"])) not in covered]
    dropped = len(listed["gates"]) - len(rows)
    return [_gate_item(row) for row in rows], max(0, listed["total"] - dropped)


async def _confirmation_items(managers: Any) -> list[dict[str, Any]] | None:
    waiting = await card_actions.pending_confirmations(managers)
    if waiting is None:
        return None
    now = datetime.now(timezone.utc)
    items = []
    names = {agent.agent_id: getattr(agent, "name", None) or agent.agent_id
             for agent in managers.agents()} if managers is not None else {}
    for row in waiting:
        manager_id = row["manager_id"]
        items.append(_item(
            f"confirmation:{row['confirmation_id']}", row["impact"] or row["tool"],
            context=names.get(manager_id, manager_id), since=now - timedelta(seconds=row["waited_seconds"]),
            href=_chat_href(manager_id, row["chat"]) if row["channel"] == "web" else None,
            ref=row["confirmation_id"], tool=row["tool"], channel=row["channel"],
            expires_in_seconds=row["expires_in_seconds"]))
    items.sort(key=lambda item: item["since"])
    return items


async def _confirmations(managers: Any) -> Read:
    items = await _confirmation_items(managers)
    if items is None:
        return NotRead.UNKNOWN
    return items[:SHOWN], len(items)


def _client_request_item(row: Mapping[str, Any], now: datetime) -> dict[str, Any]:
    """One pending API client confirm request, rendered through the single untrusted-input renderer."""
    title = client_requests.render(row)[0]
    client_name = client_requests.one_line(row["client_name"])
    expires_at = row["expires_at"]
    expires_in = max(0, int((expires_at - now).total_seconds())) if isinstance(expires_at, datetime) else 0
    return _item(
        f"client_request:{row['id']}", title, context=client_name, since=row["created_at"], href=None,
        ref=row["id"], operation=row["operation_id"], client_name=client_name,
        expires_at=expires_at, expires_in_seconds=expires_in,
    )


async def _client_requests(_: Any) -> Read:
    rows, total = await db_client_requests.pending_summary(limit=SHOWN)
    if not total:
        return NotRead.OFF
    now = datetime.now(timezone.utc)
    return [_client_request_item(row, now) for row in rows], total


def _chat_href(manager_id: str, conversation: str | None) -> str:
    """The dashboard Work workbench's Manager view."""
    return "#work/manager"


_SCHEDULE_ALERTS = (("failures", "failures_alert_at"), ("stale", "stale_alert_at"),
                    ("deadline", "deadline_alert_at"), ("overlap", "overlap_alert_at"))


def _schedule_items(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    from .unanswered_pushes import PauseReason

    items = []
    for row in rows:
        alerts = [name for name, column in _SCHEDULE_ALERTS if row[column] is not None]
        moments = [row[column] for _, column in _SCHEDULE_ALERTS if row[column] is not None]
        if row.get("pause_reason") == PauseReason.UNANSWERED:
            alerts.append(PauseReason.UNANSWERED.value)
            if row.get("paused_at") is not None:
                moments.append(row["paused_at"])
        since = min(moments) if moments else None
        items.append(_item(f"schedule:{row['id']}", row["name"], context=row["project_name"], since=since,
                           href=f"#schedules/{row['id']}", failures=row["consecutive_failures"], alerts=alerts,
                           last_status=row["last_status"], last_ok_at=row.get("last_ok_at")))
    return items


async def _schedules(_: Any, limit: int = SHOWN) -> Read:
    items = _schedule_items(await db_schedules.failing())
    return items[:limit], len(items)


def _login_failing(checks: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [check for check in checks
            if (str(check.get("id", "")).startswith("claude_") or check.get("id") in LOGIN_CHECKS)
            and check.get("status") == "fail"]


def _login_items(checks: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [_item(f"login:{check['id']}", str(check.get("label") or check["id"]), href="#settings/runtimes",
                  detail=str(check.get("detail") or ""), fix=str(check.get("fix") or ""))
            for check in _login_failing(checks)]


async def _logins(_: Any, limit: int = SHOWN) -> Read:
    if _status_checks is None:
        return NotRead.UNKNOWN
    items = _login_items(await _status_checks())
    return items[:limit], len(items)


def _intent_item(row: Mapping[str, Any]) -> dict[str, Any]:
    return _item(f"intent:{row['id']}", row["title"], context=row["type_name"], since=row["created_at"],
                 href="#intents", ref=leads_model.format_intent_id(row["id"]), priority=row["priority"],
                 confidence=row["confidence"], expires_at=row["expires_at"])


async def _intents(_: Any, limit: int = SHOWN) -> Read:
    if not await leads_model.intents_enabled():
        return NotRead.OFF
    rules_on = await leads_model.rules_enabled()
    rows, count = (await store.pending_intents(limit, rules_on=True) if rules_on
                   else await store.pending_intents(limit))
    return [_intent_item(row) for row in rows], count


def _ledger_item(row: Mapping[str, Any]) -> dict[str, Any]:
    return _item(f"ledger:{row['id']}", row["title"], since=row["created_at"], ref=db_ledger.format_id(row["id"]),
                 kind=row["kind"], due_at=row["due_at"], overdue=row["overdue"])


async def _ledger(_: Any, limit: int = SHOWN) -> Read:
    if not await db_ledger.enabled():
        return NotRead.OFF
    rows, count = await store.ledger_waiting(limit)
    if await _work_items_enabled():
        covered = await _covered_work_item_sources()
        filtered = [row for row in rows if ("ledger", db_ledger.format_id(row["id"])) not in covered]
        dropped = len(rows) - len(filtered)
        rows = filtered
        count = max(0, count - dropped)
    return [_ledger_item(row) for row in rows], count


def _channel_type(channel: str | None) -> str | None:
    """``lark`` for ``channel-lark`` or ``channel-lark-2``; a channel type stays as it is."""
    parsed = parse_channel_id(channel)
    return parsed.channel_type if parsed is not None else channel


_DELIVERY_HREF = {"subscription": "#schedules/{ref}", "intent": "#intents", "task_end": "#tasks/{ref}",
                  "intent_rule": "#intents", "result_file": "#tasks/{ref}"}


def _delivery_item(row: Mapping[str, Any]) -> dict[str, Any]:
    if row["source"] == "answer_send":
        state = "发送结果未知" if row["reason"] == "uncertain" else "发送失败"
        return _item(f"delivery:answer_send:{row['key']}",
                     f"{row['channel']} · {row['ref']} · {state} · {row['title']}", since=row["at"],
                     source="answer_send", channel=_channel_type(row["channel"]), chat=row["ref"],
                     state=row["reason"], reason=row["reason"])
    if row["source"] == "intent_rule":
        task = row["ref"] if row["ref"] and row["ref"].startswith("task-") else None
        return _item(f"delivery:intent_rule:{row['key']}", row["title"], since=row["at"],
                     href=f"#tasks/{task}" if task else "#intents", ref=task,
                     source="intent_rule", channel=_channel_type(row["channel"]), reason=row.get("reason"))
    title = _task_name(row, row["ref"]) if row["source"] in ("task_end", "result_file") else row["title"]
    if row["source"] == "result_file":
        if row.get("reason") == "permission_missing":
            title += "（缺少机器人文件上传权限 im:resource）"
        elif row.get("reason") == "failed":
            title += "（结果文件发送失败，摘要已送达）"
    elif row.get("reason") == "final_notice_retry_exhausted":
        title += "（最终状态通知重试已耗尽）"
    return _item(f"delivery:{row['source']}:{row['key']}",
                 title, since=row["at"],
                 href=_DELIVERY_HREF[row["source"]].format(ref=row["ref"]),
                 ref=leads_model.format_intent_id(int(row["ref"])) if row["source"] == "intent" else None,
                 source=row["source"], channel=_channel_type(row["channel"]),
                 **({"reason": row["reason"]} if row.get("reason") else {}))


async def _default_on_items() -> list[dict[str, Any]]:
    """The stored notices that leads or intents spend because their switch defaults to on; until acknowledged."""
    from . import message_parts

    return [_item(f"message_default_on:{row['kind']}", f"{row['name']}默认开启，已开始付费抽取", since=row["since"],
                  href=f"#schedules/{row['schedule_id']}" if row["schedule_id"] else None,
                  source="message_default_on", reason="default_on", fix=row["text"])
            for row in await message_parts.notices()]


async def _deliveries(_: Any, limit: int = SHOWN) -> Read:
    since = datetime.now(timezone.utc) - DELIVERY_WINDOW
    rows, count = (await store.uncertain_deliveries(since, limit, rules_on=True)
                   if await leads_model.rules_enabled() else await store.uncertain_deliveries(since, limit))
    catchup = await _catchup_items()
    notices = await _default_on_items()
    source_items, source_count = await _source_stream_items(limit)
    return ([*catchup, *notices, *source_items, *(_delivery_item(row) for row in rows)][:limit],
            count + len(catchup) + len(notices) + source_count)


def _reminder_item(row: Mapping[str, Any]) -> dict[str, Any]:
    state = row["status"]
    label = {"uncertain": "可能未送达", "failed": "发送失败", "missed": "已错过"}[state]
    local = row["due_at"].astimezone(ZoneInfo(row["timezone"]))
    return _item(f"reminder:{row['id']}", row["text"], since=row["settled_at"], href="#work/manager", ref=f"#{row['id']}",
                 context=f"原定 {local:%Y-%m-%d %H:%M} {row['timezone']}；{state}：{label}",
                 due_at=row["due_at"], timezone=row["timezone"], state=state)


async def _reminders(_: Any, limit: int = SHOWN) -> Read:
    rows = await db_reminders.needing_attention(now=datetime.now(timezone.utc))
    return [_reminder_item(row) for row in rows[:limit]], len(rows)


async def _earliest_reminders(_: Any) -> dict[str, Any] | None:
    rows = await db_reminders.needing_attention(now=datetime.now(timezone.utc))
    return _reminder_item(rows[0]) if rows else None


async def _source_stream_items(limit: int = SHOWN) -> tuple[list[dict[str, Any]], int]:
    from .message_stream_alerts import attention_items

    return await attention_items(limit, since=datetime.now(timezone.utc) - DELIVERY_WINDOW)


async def settle_catchup_checks(checks: list[dict[str, str]]) -> list[dict[str, str]]:
    """The self-check rows with each catch-up row the operator acknowledged in Needs you shown as ``ok``: it
    stops failing under the same rule that lists the item again (its text changed, or a day passed)."""
    failing = [check for check in checks if check.get("status") == "fail"
               and str(check.get("id", "")).startswith("lark_catchup:")]
    if not failing:
        return checks
    try:
        acks = {row["item_key"]: row for row in await db_acks.active(kinds=["deliveries"])}
    except Exception:
        logger.exception("self-check: could not read the acknowledgements; catch-up rows stay failing")
        return checks
    now = datetime.now(timezone.utc)
    settled = {check["id"] for check in failing if check["id"] in acks and not attention_acks.reappears(
        "deliveries", acks[check["id"]], {"facts": {"source": "catchup"}, "title": check["detail"]}, now)}
    return [{**check, "status": "ok", "detail": f"{check['detail']}; acknowledged"} if check.get("id") in settled
            else check for check in checks]


async def _catchup_items() -> list[dict[str, Any]]:
    if _catchup_checks is None:
        return []
    return [_item(check["id"], str(check["detail"]), context=str(check["label"]), href="#settings/channels",
                  source="catchup", channel="lark", state="dropped", fix=str(check["fix"]))
            for check in _catchup_checks()
            if str(check.get("id", "")).startswith("lark_catchup:") and check.get("status") == "fail"]


def _cost_item(row: Mapping[str, Any]) -> dict[str, Any]:
    if row.get("reason") == "unanswered":
        name = _plain(row.get("schedule_name") or row["scope_ref"])
        return _item(f"cost:{row['id']}", f"『{name}』{row['pushes']} 条推送没人回", context=row["scope_ref"],
                     since=row["created_at"], href="#settings/cost", ref=f"C-{row['id']}",
                     reason="unanswered", pushes=row["pushes"])
    label = ("任务花费" if row["scope"] == "task" else f"{_plain(row['scope_ref'])} 当天花费"
             if row["scope"] == "role_day" else "全局当天花费")
    return _item(f"cost:{row['id']}", f"{label}等你决定", context=row["scope_ref"], since=row["created_at"],
                 href="#settings/cost", ref=f"C-{row['id']}", currency=row["currency"],
                 limit_usd=row["limit_usd"], spent_usd=row["spent_usd"])


async def _cost(_: Any) -> Read:
    from . import cost_holds as service

    if not service.needs_service():
        return NotRead.OFF
    from ..db import cost_holds

    rows = await cost_holds.list_pending()
    return [_cost_item(row) for row in rows[:SHOWN]], len(rows)


async def _earliest_cost(_: Any) -> dict[str, Any] | None:
    read = await _cost(None)
    return _oldest(read[0]) if isinstance(read, tuple) else None


async def _vault_commits(_: Any, limit: int = SHOWN) -> Read:
    from . import vault_commit_attention

    rows = await vault_commit_attention.pending()
    if not rows:
        return NotRead.OFF
    items = [_item(row["key"], "知识库提交需确认" if row.get("orphaned") else "知识库提交受阻",
                   context=Path(row["repo"]).name if row.get("repo") else (row.get("candidate") or "vault"),
                   since=row["since"], branch=row["branch"], worktree=row["worktree"], reason=row["reason"],
                   commit=row["commit"])
             for row in rows]
    return items[:limit], len(items)


async def _earliest_vault_commits(_: Any) -> dict[str, Any] | None:
    read = await _vault_commits(None)
    return _oldest(read[0]) if isinstance(read, tuple) else None


async def _task_manager_refs(_: Any) -> Read:
    from . import task_manager_ref_attention

    rows = await task_manager_ref_attention.pending()
    if not rows:
        return NotRead.OFF
    items = [_item(f"tm_refs:{row['id']}", _REF_REFUSALS.get(row["reason"], _TITLES["task_manager_refs"]),
                   context=_task_name(row, row["task_id"]), since=row["since"], href=f"#tasks/{row['task_id']}",
                   refs=row["refs"], count=len(row["refs"]), **({"reason": row["reason"]} if row["reason"] else {}))
             for row in rows]
    return items[:SHOWN], len(items)


async def _earliest_task_manager_refs(_: Any) -> dict[str, Any] | None:
    read = await _task_manager_refs(None)
    return _oldest(read[0]) if isinstance(read, tuple) else None


def _oldest(items: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """The earliest item by ``since``; the first when none is dated (logins have no clock)."""
    dated = [item for item in items if isinstance(item.get("since"), datetime)]
    if dated:
        return dict(min(dated, key=lambda item: item["since"]))
    return dict(items[0]) if items else None


async def _earliest_gates(_: Any) -> dict[str, Any] | None:
    from ..db import user_gates as db_user_gates

    # The list page is newest-opened first and capped. The card's earliest is the oldest user-waiting gate.
    rows = await db_user_gates.list_gates(state="open")
    waiting = [gate_service._listed_view(row) for row in rows]
    waiting = [
        row for row in waiting
        if row["gate"]["waiting_on"] == "user" and row.get("task", {}).get("status") != "stopped"
    ]
    if await _work_items_enabled():
        covered = await _covered_work_item_sources()
        waiting = [row for row in waiting if ("user_gate", str(row["gate"]["step_id"])) not in covered]
    return _oldest([_gate_item(row) for row in waiting])


async def _earliest_confirmations(managers: Any) -> dict[str, Any] | None:
    items = await _confirmation_items(managers)
    return _oldest(items) if items is not None else None


async def _earliest_client_requests(_: Any) -> dict[str, Any] | None:
    row = await db_client_requests.earliest_pending()
    return None if row is None else _client_request_item(row, datetime.now(timezone.utc))


async def _earliest_schedules(_: Any) -> dict[str, Any] | None:
    return _oldest(_schedule_items(await db_schedules.failing()))


async def _earliest_logins(_: Any) -> dict[str, Any] | None:
    if _status_checks is None:
        return None
    return _oldest(_login_items(await _status_checks()))


async def _earliest_intents(_: Any) -> dict[str, Any] | None:
    if not await leads_model.intents_enabled():
        return None
    rules_on = await leads_model.rules_enabled()
    row = (await store.earliest_pending_intent(rules_on=True) if rules_on
           else await store.earliest_pending_intent())
    return None if row is None else _intent_item(row)


async def _earliest_ledger(_: Any) -> dict[str, Any] | None:
    if not await db_ledger.enabled():
        return None
    row = await store.earliest_ledger_item()
    return None if row is None else _ledger_item(row)


async def _earliest_deliveries(_: Any) -> dict[str, Any] | None:
    from .message_stream_alerts import earliest_active

    since = datetime.now(timezone.utc) - DELIVERY_WINDOW
    row = (await store.earliest_uncertain_delivery(since, rules_on=True)
           if await leads_model.rules_enabled() else await store.earliest_uncertain_delivery(since))
    source = await earliest_active(since=since)
    return _oldest([*([] if row is None else [_delivery_item(row)]), *await _catchup_items(),
                    *await _default_on_items(), *([] if source is None else [source])])


async def _failure_holds(_: Any) -> Read:
    from . import failures, network_pause_settings
    from ..db import network_pauses, step_failures
    typing_on = await failures.typing_mode() is failures.FailureTyping.ACT
    network_on = (await network_pause_settings.load()).enabled
    if not typing_on and not network_on:
        return NotRead.OFF
    rows = ([row for row in await step_failures.list_holds() if row["kind"] in ("environment", "breaker")]
            if typing_on else [])
    items = [_item(f"failure:{row['failure_id']}", f"{row['step_key'] or row['step_id']}：{row['cause']}",
                   context=row["task_id"], since=row["created_at"], href=f"#tasks/{row['task_id']}",
                   failure_id=row["failure_id"], step_id=row["step_id"], kind=row["kind"], streak=row["streak"])
             for row in rows]
    if network_on:
        items.extend(_item(f"network_pause:{row['task_id']}", '网络恢复等待已到上限', context=row['task_id'],
                           since=row['started_at'], href=f"#tasks/{row['task_id']}", kind='network',
                           reason=row['reason']) for row in await network_pauses.needs_attention())
    return items[:SHOWN], len(items)


async def _earliest_failure_holds(_: Any) -> dict[str, Any] | None:
    read = await _failure_holds(None)
    return _oldest(read[0]) if isinstance(read, tuple) else None


async def _host_holds(_: Any) -> Read:
    from . import host_admission

    if not host_admission.enabled():
        return NotRead.OFF
    items = []
    for entry in host_admission.attention_items():
        task_id = entry.get("task_id")
        items.append(_item(
            f"host_hold:{entry['owner']}", "重活等待宿主机恢复",
            context=task_id or entry["owner"], since=entry["since"],
            href=f"#tasks/{task_id}" if task_id else None,
            ref=entry["owner"], reason=entry["reason"],
            step_id=entry.get("step_id")))
    return items[:SHOWN], len(items)


async def _earliest_host_holds(_: Any) -> dict[str, Any] | None:
    read = await _host_holds(None)
    return _oldest(read[0]) if isinstance(read, tuple) else None


_READERS = {"gates": _gates, "confirmations": _confirmations, "client_requests": _client_requests,
            "schedules": _schedules, "logins": _logins,
            "intents": _intents, "ledger": _ledger, "deliveries": _deliveries, "cost": _cost,
            "failure_holds": _failure_holds, "reminders": _reminders, "vault_commits": _vault_commits,
            "task_manager_refs": _task_manager_refs, "host_holds": _host_holds}
_EARLIEST = {"gates": _earliest_gates, "confirmations": _earliest_confirmations,
             "client_requests": _earliest_client_requests, "schedules": _earliest_schedules,
             "logins": _earliest_logins, "intents": _earliest_intents, "ledger": _earliest_ledger,
             "deliveries": _earliest_deliveries, "cost": _earliest_cost,
             "failure_holds": _earliest_failure_holds, "reminders": _earliest_reminders,
             "vault_commits": _earliest_vault_commits, "task_manager_refs": _earliest_task_manager_refs,
             "host_holds": _earliest_host_holds}


async def _active_acks(kinds: Sequence[str] | None = None) -> list[dict[str, Any]]:
    """The acknowledgements in force. A table that cannot be read hides nothing: the summary lists everything."""
    try:
        return await db_acks.active(kinds=kinds)
    except Exception:
        logger.exception("needs-you: could not read the acknowledgements; listing every item")
        return []


async def read_section(kind: str, managers: Any = None, *, wide: bool = False, rows: Sequence[Mapping[str, Any]] | None = None,
                       now: datetime | None = None) -> dict[str, Any]:
    """One section read and split into what is pending and what the operator acknowledged.

    ``state`` is ``ok``, ``error``, ``unknown`` or ``off`` (the feature is off: the section is left out). ``count`` is
    the pending count, from the source's own count less the acknowledged items read, so it stays right beyond
    ``SHOWN``. A kind with acknowledgements (or ``wide``) is read up to ``READ_MAX`` items before it is split;
    ``truncated`` says the source holds more than were read. Without acknowledgements a kind is read exactly as it
    was before they existed."""
    now = now or datetime.now(timezone.utc)
    ackable = kind in attention_acks.ACKABLE
    if ackable and rows is None:
        rows = await _active_acks([kind])
    rows = [row for row in rows or () if row["kind"] == kind]
    try:
        read = await (_READERS[kind](managers, attention_acks.READ_MAX if wide or rows else SHOWN) if ackable
                      else _READERS[kind](managers))
        if isinstance(read, tuple):
            items, count = read
            pending, acknowledged = await attention_acks.split(kind, items, rows, now)
    except Exception as exc:
        logger.exception("needs-you: could not read %s", kind)
        return {"state": "error", "count": 0, "pending": [], "acknowledged": [], "truncated": False,
                "error": f"{type(exc).__name__}: {exc}"[:300]}
    if read is NotRead.OFF:
        return {"state": "off", "count": 0, "pending": [], "acknowledged": [], "truncated": False, "error": None}
    if read is NotRead.UNKNOWN:
        return {"state": "unknown", "count": 0, "pending": [], "acknowledged": [], "truncated": False, "error": None}
    return {"state": "ok", "count": count - len(acknowledged), "pending": pending, "acknowledged": acknowledged,
            "truncated": count > len(items), "error": None}


async def earliest(kind: str, *, managers: Any = None) -> dict[str, Any] | None:
    """The oldest item of one kind, from its own read.

    ``collect`` keeps at most ``SHOWN`` items and several kinds are ordered by urgency, so the oldest can be
    missing from that list. This does not change the list ``/todo`` shows. An acknowledged item is not pending, so
    it is not the oldest; a kind with acknowledgements reads up to ``READ_MAX`` items to find the oldest pending one.
    """
    reader = _EARLIEST.get(kind)
    if reader is None:
        return None
    if kind in attention_acks.ACKABLE and (rows := await _active_acks([kind])):
        read = await read_section(kind, managers, rows=rows)
        return _oldest(read["pending"]) if read["state"] == "ok" else None
    return await reader(managers)


async def collect(*, managers: Any = None) -> dict[str, Any]:
    """The summary now: every section in ``KINDS`` order (a feature that is off leaves its own out) and ``total``,
    the count of what the readable sections hold that is still pending. Confirmations use durable cards when
    enabled, supplemented by the Manager fleet's memory; without either source the section is ``unknown``. Each
    section also says how many items the operator acknowledged and lists up to ``SHOWN`` of them."""
    sections = []
    now = datetime.now(timezone.utc)
    rows = await _active_acks()
    for kind in KINDS:
        read = await read_section(kind, managers, rows=rows, now=now)
        if read["state"] == "off":
            continue
        if read["state"] != "ok":
            sections.append({"kind": kind, "state": read["state"], "count": 0, "items": [], "error": read["error"],
                             "acknowledged_count": 0, "acknowledged": []})
            continue
        sections.append({"kind": kind, "state": "ok", "count": read["count"], "items": read["pending"][:SHOWN],
                         "error": None, "acknowledged_count": len(read["acknowledged"]),
                         "acknowledged": read["acknowledged"][:SHOWN]})
    wi_section = await _work_items_section()
    if wi_section is not None:
        sections.append(wi_section)
    return {"read_at": now, "total": sum(s["count"] for s in sections if s["state"] == "ok"), "sections": sections}


# --- /todo: the summary in a chat, written by code -------------------------------------------------------------

# "/todo" and Telegram's "/todo@bot"; "/todo 知道了 <分类>" acknowledges a category, "/todo 撤销" undoes the last batch.
_COMMAND = re.compile(r"^/todo(?:@\w+)?$", re.IGNORECASE)
_ACK_COMMAND = re.compile(r"^/todo(?:@\w+)?\s+知道了\s+(\S.*)$", re.IGNORECASE)
_UNDO_COMMAND = re.compile(r"^/todo(?:@\w+)?\s+撤销$", re.IGNORECASE)
FORBIDDEN = "「需要你处理」只给你本人看：在你和机器人的私聊或控制台里发 /todo。"
NOTHING = "现在没有需要你处理的事。"
_TITLES = {"gates": "等你回复的关卡", "confirmations": "等你确认的操作",
           "client_requests": "API 客户端待确认请求", "schedules": "失败的定时任务",
           "logins": "登录失效", "intents": "待处理的意图", "ledger": "账本里等你的事",
           "deliveries": "可能没送到的消息", "cost": "花费等你决定",
           "failure_holds": "运行失败等你处理", "reminders": "未确认送达的提醒", "vault_commits": "知识库提交受阻",
           "task_manager_refs": "任务管家改了别的分支或标签", "host_holds": "重活在等宿主机恢复",
           "work_items": "等你拍板的事项"}
# A task Manager turn refused for the repository's git directory, by ``RepositoryRefused`` reason.
_REF_REFUSALS = {"ref_symlink": "任务管家这一轮被拒绝：仓库的 git 目录里有符号链接",
                 "ref_hardlink": "任务管家这一轮被拒绝：仓库的 git 目录里有硬链接文件",
                 "ref_symref_target": "任务管家这一轮被拒绝：仓库的 git 目录里有不被接受的符号引用",
                 "ref_unchecked": "任务管家这一轮被拒绝：仓库的 git 目录无法完整检查",
                 "repository_extension": "任务管家这一轮被拒绝：仓库配置里有不被接受的仓库格式扩展"}
_CHANNELS = {"web": "控制台聊天", "lark": "飞书", "lark_bot": "飞书", "telegram": "Telegram"}
_ALERTS = {"failures": "连续失败告警", "stale": "太久没成功", "deadline": "没在截止时间前成功", "overlap": "运行重叠",
           "unanswered": "没人回，已自动暂停"}
_LEDGER_KINDS = {"pending": "待办", "decision": "待确认的决定", "work_item": "在做的事"}
_DELIVERY_SOURCES = {"subscription": "订阅推送", "intent": "意图消息", "task_end": "任务结束通知", "catchup": "飞书消息补收失败",
                     "intent_rule": "规则执行通知", "message_stream": "消息流采集/对账需处理",
                     "answer_send": "回复投递", "result_file": "结果文件投递"}
_HINTS = {"gates": "发 /gates 看编号，再用 /gate N <回答> 回答。",
          "confirmations": "在提问的那个聊天里回复「确认」，或回复别的放弃。",
          "client_requests": "用 loopercli client-requests list 查看详情，loopercli client-requests confirm --request-id {ref} 确认，或 decline 拒绝。",
          "cost": "回复「继续 {ref} <新上限美元>」提高上限并继续，或「停 {ref}」。",
          "intents": "回复「建 {ref}」建任务，「驳回 {ref}」驳回。",
          "reminders": "回复「取消提醒 {ref}」移除此项；重新安排时取消旧提醒，再设置新提醒。",
          "task_manager_refs": "先在任务页的对话里看恢复命令；处理完后在控制台「需要你处理」页点「标为已处理」，或调 tasks.task_manager_ref_report_resolve。Looper 不会自动恢复。"}


def is_command(text: str) -> bool:
    text = text.strip()
    return any(pattern.match(text) for pattern in (_COMMAND, _ACK_COMMAND, _UNDO_COMMAND))


def _ago(moment: Any, now: datetime) -> str:
    if not isinstance(moment, datetime):
        return ""
    seconds = max(0.0, (now - moment).total_seconds())
    if seconds < 3600:
        return f"{int(seconds // 60)} 分钟"
    return f"{int(seconds // 3600)} 小时" if seconds < 172_800 else f"{int(seconds // 86_400)} 天"


# The most characters of a title or its context a chat line keeps.
TEXT_MAX_CHARS = 120


def _plain(text: Any) -> str:
    """Text others wrote (a gate's topic, an intent's or a ledger item's title, a task, project or schedule name) as
    one plain line: control and format characters dropped, whitespace and line breaks merged, at most
    ``TEXT_MAX_CHARS``. The /todo reply is stored in the chat's history, which a new Manager session reads back."""
    line = " ".join("".join(ch for ch in str(text or "") if unicodedata.category(ch) not in ("Cc", "Cf")
                            or ch in "\n\t").split())
    return line if len(line) <= TEXT_MAX_CHARS else line[:TEXT_MAX_CHARS - 1] + "…"


def _line(kind: str, item: Mapping[str, Any], now: datetime) -> str:
    facts = item["facts"]
    title, context, waited = _plain(item["title"]), _plain(item["context"]), _ago(item["since"], now)
    if kind == "failure_holds":
        if facts.get('kind') == 'network':
            return f"- 【{context}】{title}：{_plain(facts['reason'])}。可停止任务，或恢复连接后重启任务。"
        return f"- 【{context}】{title}（连续失败 {facts['streak']} 次），在任务页选择重试、交给 Planner 或停止。"
    if kind == "gates":
        return f"- 【{context}】{facts['step']} {title}" + (f"（已等 {waited}）" if waited else "")
    if kind == "confirmations":
        where = _CHANNELS.get(facts["channel"] or "", facts["channel"] or "聊天")
        return f"- {title}（{where}，{max(1, facts['expires_in_seconds'] // 60)} 分钟内有效）"
    if kind == "client_requests":
        remaining = max(1, int(facts.get("expires_in_seconds") or 0) // 60)
        hours, mins = divmod(remaining, 60)
        ttl = f"{hours} 小时 {mins} 分钟" if hours and mins else (f"{hours} 小时" if hours else f"{mins} 分钟")
        return f"- {item['ref']} {title}（{ttl}内有效）"
    if kind == "schedules":
        alerts = "、".join(_ALERTS[name] for name in facts["alerts"])
        failures = f"连续失败 {facts['failures']} 次" if facts["failures"] else ""
        return f"- {title}（{context}；{'，'.join(part for part in (failures, alerts) if part) or '失败'}）"
    if kind == "logins":
        return f"- {title}：{facts['detail']}" + (f"。修复：{facts['fix']}" if facts["fix"] else "")
    if kind == "intents":
        return f"- {item['ref']} {title}（{context}" + ("，紧急" if facts["priority"] == "urgent" else "") + "）"
    if kind == "cost":
        if facts.get("reason") == "unanswered":
            return f"- {item['ref']} {title}"
        money = "等价花费" if facts["currency"] == "equivalent_usd" else "真钱"
        return f"- {item['ref']} {title}（{context}；{money} ${facts['spent_usd']:.2f} / 上限 ${facts['limit_usd']:.2f}）"
    if kind == "ledger":
        label = "已过期" if facts["overdue"] else _LEDGER_KINDS[facts["kind"]]
        return f"- {item['ref']} {title}（{label}）"
    if kind == "reminders":
        return f"- 提醒 {item['ref']} {title}（{context}）"
    if kind == "task_manager_refs" and facts.get("reason") in _REF_REFUSALS:
        return f"- 【{context}】{_REF_REFUSALS[facts['reason']]}：{_plain(facts['refs'][0])}"
    if kind == "task_manager_refs":
        return f"- 【{context}】{facts['count']} 个分支或标签被改：" + "、".join(_plain(name) for name in facts["refs"][:5])
    if kind == "vault_commits":
        if not facts.get("branch"):
            return f"- {context}：{_plain(facts['reason'])}（提交 {_plain(facts['commit'])}）"
        return f"- {context}：{_plain(facts['reason'])}；保留分支 {_plain(facts['branch'])}，工作区 {_plain(facts['worktree'])}"
    if kind == "host_holds":
        return (f"- 【{context}】{title}（原因 {_plain(facts['reason'])}"
                + (f"，已等 {waited}" if waited else "")
                + "）；可用 host_admission.release 立即放行")
    if kind == "work_items":
        return f"- {item['ref']} {title}" + (f"（已等 {waited}）" if waited else "")
    if kind == "deliveries" and facts["source"] == "catchup":
        return f"- {_DELIVERY_SOURCES['catchup']}：{title}。{_plain(facts['fix'])}"
    if kind == "deliveries" and facts["source"] == "message_stream":
        return f"- {_DELIVERY_SOURCES['message_stream']}：{title}。{_plain(facts['fix'])}"
    where = _CHANNELS.get(facts["channel"] or "", facts["channel"] or "")
    return (f"- {_DELIVERY_SOURCES[facts['source']]}：{title}" + (f"（{item['ref']}）" if item["ref"] else "")
            + (f"，{where}" if where else "") + (f"，{waited}前" if waited else ""))


def summary_text(summary: Mapping[str, Any]) -> str:
    """The summary as a chat message: each section with something in it, or that could not be read. It says
    nothing waits only when every section was read and is empty."""
    now = datetime.now(timezone.utc)
    parts, unread = [], []
    for section in summary["sections"]:
        kind = section["kind"]
        if section["state"] == "error":
            unread.append(f"{_TITLES[kind]}：没能读取（{section['error']}）")
        elif section["state"] == "unknown":
            unread.append(f"{_TITLES[kind]}：这里读不到")
        elif section["state"] == "ok" and section["count"]:
            lines = [f"{_TITLES[kind]} {section['count']}：", *(_line(kind, item, now) for item in section["items"])]
            if section["count"] > len(section["items"]):
                lines.append(f"- 另有 {section['count'] - len(section['items'])} 项，见控制台「Needs you」页")
            if kind == "cost" and section["items"][0]["facts"].get("reason") == "unanswered":
                hint = f"回复「继续 {section['items'][0]['ref']}」继续推，或「停 {section['items'][0]['ref']}」暂停。"
            else:
                hint = _HINTS[kind].format(ref=section["items"][0]["ref"]) if kind in _HINTS else ""
            parts.append("\n".join(lines) + (f"\n\n{hint}" if hint else ""))
    # The one line acknowledgements add; with none the text is exactly what it was.
    acknowledged = sum(section.get("acknowledged_count", 0) for section in summary["sections"]
                       if section["state"] == "ok")
    tail = [f"另有 {acknowledged} 项已确认（在 Needs you 页或用 /todo 撤销 可撤回）"] if acknowledged else []
    if not parts and not unread:
        return "\n\n".join([NOTHING, *tail])
    head = (f"需要你处理（{summary['total']} 项）：" if parts
            else "读到的来源里没有需要你处理的事，但下面这些没读到，不能说没有：")
    return "\n\n".join([head, *parts, *unread, *tail])


async def command_reply(envelope: MessageEnvelope, *, managers: Any = None) -> str:
    """The reply to ``/todo``: the summary in the operator's own turn, a refusal in any other."""
    channel = envelope.source.channel or envelope.source.agent_id or ""
    context = envelope.payload.get("channel_context")
    context = context if isinstance(context, dict) else {}
    group = gate_routing._group(channel, context) if is_lark(channel) or channel == "telegram" else False
    sender = context.get("sender_id") or context.get("user_id")
    client = context.get("client")
    operator = await operator_identity.operator_sender_id(envelope.source.agent_id) if channel != "web" else None
    if not operator_identity.is_operator(channel=channel, group=group, sender=str(sender) if sender else None,
                                        client_id=client.get("id") if isinstance(client, dict) else None,
                                        operator_id=operator):
        return FORBIDDEN
    text = str(envelope.payload.get("text") or "").strip()
    if _UNDO_COMMAND.match(text):
        return await _undo_reply()
    if (command := _ACK_COMMAND.match(text)) is not None:
        return await _ack_reply(command.group(1), managers)
    return summary_text(await collect(managers=managers))


def _kind_named(name: str) -> str | None:
    """The section a category word names: its key (``schedules``) or its title in the list (``失败的定时任务``)."""
    name = " ".join(name.split())
    for kind in KINDS:
        if name in (kind, _TITLES[kind]):
            return kind
    return None


_SEEN_COUNT = re.compile(r"^(.*\S)\s+(\d+)$")


async def _ack_reply(name: str, managers: Any) -> str:
    """``/todo 知道了 <分类> <N>``: acknowledge the category's pending items if there are N of them now. Without N it only
    lists them and asks for the count, so an item that arrived after the operator last looked is never acknowledged."""
    seen = None
    if (counted := _SEEN_COUNT.match(name)) is not None:
        name, seen = counted.group(1), int(counted.group(2))
    kind = _kind_named(name)
    ackable = "、".join(_TITLES[k] for k in attention_acks.ACKABLE)
    if kind is None:
        return f"没有「{_plain(name)}」这个分类。可以「知道了」的分类：{ackable}。"
    if kind not in attention_acks.ACKABLE:
        return f"「{_TITLES[kind]}」不能「知道了」，它在等你决定：{attention_acks.NOT_ACKABLE[kind]}。"
    if seen is None:
        read = await read_section(kind, managers, wide=True)
        if read["state"] != "ok":
            return f"没能读取「{_TITLES[kind]}」，稍后再试。"
        if not read["pending"]:
            return f"「{_TITLES[kind]}」里没有待处理的项。"
        pending = read["pending"]
        lines = [f"「{_TITLES[kind]}」现在有 {read['count']} 项待处理：",
                 *(f"- {_plain(item['title'])}" for item in pending[:SHOWN])]
        if len(pending) > SHOWN:
            lines.append(f"- 另有 {len(pending) - SHOWN} 项")
        return "\n".join([*lines, "", f"确认请发 /todo 知道了 {name} {read['count']}（数字是你看到的项数，对不上会拒绝）。"])
    try:
        done = await attention_acks.acknowledge(filter={"kinds": [kind]}, expect_count=seen, via="todo",
                                                operator="operator", managers=managers)
    except OpError as exc:
        return f"没能「知道了」：{exc}"
    if not done["count"]:
        return f"「{_TITLES[kind]}」里没有待处理的项。"
    lines = [f"已确认「{_TITLES[kind]}」{done['count']} 项：", *(f"- {row['title']}" for row in done["acknowledged"])]
    if done["count"] > len(done["acknowledged"]):
        lines.append(f"- 另有 {done['count'] - len(done['acknowledged'])} 项")
    return "\n".join([*lines, "", "它们不再算待处理；发 /todo 撤销 可撤回这一批。"])


async def _undo_reply() -> str:
    try:
        done = await attention_acks.undo(latest=True)
    except OpError:
        return "没有可撤销的确认。"
    lines = [f"已撤销 {done['count']} 项确认，它们重新算待处理：", *(f"- {row['title']}" for row in done["undone"])]
    return "\n".join(lines)
