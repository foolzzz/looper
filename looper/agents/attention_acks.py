"""Acknowledging what "needs you" lists ("知道了"): reminder-layer state only.

An acknowledgement hides an item from the pending part of the summary (``agents.attention``: the badge, ``/todo``, the
morning brief, the status card, the idle check) and from a schedule's chat notices, and says so in the summary's
``acknowledged`` list. It never changes the state of the item's source: rejecting an intent, closing a ledger item
or turning off a schedule go through their own operations, and the table never stores a source status.

Each kind has its own rule for when an acknowledged item shows again (``reappears``), judged from the fingerprint
written at acknowledgement time. Gates, confirmations, spend holds, failure holds and task Manager reports cannot be
acknowledged: they wait for a decision, and ``NOT_ACKABLE`` names the operation that answers each.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from ..db import attention_acks as store, schedules as db_schedules
from .ops import ErrorCode, OpError

logger = logging.getLogger(__name__)

ACKABLE = ("schedules", "logins", "intents", "ledger", "deliveries", "reminders", "vault_commits")
# What to do instead, for the kinds that wait for a decision: acknowledging them would hide a blocked task.
NOT_ACKABLE = {
    "gates": "answer the gate (gates.answer, or /gate N <answer> in a chat)",
    "confirmations": "confirm or cancel the operation in the chat that asked (no operation; it expires in 10 minutes)",
    "client_requests": "confirm or decline the API client request (client_requests.confirm or client_requests.decline)",
    "cost": "decide the spend hold (cost_holds.decide)",
    "failure_holds": "release or stop the held task (tasks.hold_release, or stop the task)",
    "task_manager_refs": "mark the report handled (tasks.task_manager_ref_report_resolve)",
    "host_holds": "release the held heavy run (host_admission.release)",
}
_PREFIX_KIND = {"gate": "gates", "confirmation": "confirmations", "client_request": "client_requests",
                "cost": "cost", "failure": "failure_holds",
                "network_pause": "failure_holds", "tm_refs": "task_manager_refs"}
# How long an acknowledgement covers an item that still fails, or a schedule's notices, before the next failure shows.
COVER = timedelta(hours=24)
READ_MAX = 500
KEYS_MAX = 20
RESULT_SHOWN = 20
_ALERT_OF_KIND = {"failures_alert": "failures", "failures_recovered": "failures", "stale_alert": "stale",
                  "stale_recovered": "stale", "deadline_alert": "deadline", "deadline_recovered": "deadline",
                  "overlap_alert": "overlap", "overlap_recovered": "overlap"}


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None if value is None else str(value)


def _detail(item: Mapping[str, Any]) -> str:
    """What a window-style delivery says now: a catch-up gap by its text, a message-stream alert by its states."""
    facts = item["facts"]
    if facts.get("source") == "message_stream":
        return "|".join(str(facts.get(name)) for name in ("kind", "open_state", "recovery_state"))
    return str(item["title"])


def _windowed(item: Mapping[str, Any]) -> bool:
    return item["facts"].get("source") in ("catchup", "message_stream")


def fingerprint(kind: str, item: Mapping[str, Any], *, failed_run: str | None = None) -> dict[str, Any]:
    """What ``item`` looked like when it was acknowledged: only the facts that decide whether it shows again."""
    facts = item["facts"]
    if kind == "schedules":
        return {"alerts": sorted(facts["alerts"]), "failed_run": failed_run}
    if kind == "logins":
        return {"detail": facts.get("detail")}
    if kind == "intents":
        return {"priority": facts.get("priority")}
    if kind == "ledger":
        return {"kind": facts.get("kind"), "due_at": _iso(facts.get("due_at")), "overdue": bool(facts.get("overdue"))}
    if kind == "deliveries":
        return {"detail": _detail(item)} if _windowed(item) else {"reason": facts.get("reason")}
    if kind == "reminders":
        return {"state": facts.get("state")}
    if kind == "vault_commits":
        return {"commit": facts.get("commit"), "reason": facts.get("reason")}
    raise ValueError(f"{kind} cannot be acknowledged")


def reappears(kind: str, ack: Mapping[str, Any], item: Mapping[str, Any], now: datetime, *,
              failed_run: str | None = None) -> bool:
    """Whether an acknowledged item must be listed as pending again (the rule table of the design)."""
    then, facts, aged = ack["fingerprint"], item["facts"], now - ack["acked_at"] >= COVER
    if kind == "schedules":  # a new kind of alert at once; after a day, a failure since the acknowledgement
        return bool(set(facts["alerts"]) - set(then.get("alerts") or ())) or (
            aged and failed_run != then.get("failed_run"))
    if kind == "logins":  # a different failure at once; the same one still failing after a day
        return facts.get("detail") != then.get("detail") or aged
    if kind == "intents":  # urgent at once; otherwise it waits until built, rejected or expired
        return facts.get("priority") == "urgent" and then.get("priority") != "urgent"
    if kind == "ledger":  # overdue, or its due time moved
        return (bool(facts.get("overdue")) and not then.get("overdue")) or _iso(facts.get("due_at")) != then.get("due_at")
    if kind == "deliveries":
        if _windowed(item):
            return _detail(item) != then.get("detail") or aged
        return facts.get("reason") != then.get("reason")  # else it slides out of the 72 h window
    if kind == "reminders":
        return facts.get("state") != then.get("state")
    if kind == "vault_commits":
        return facts.get("commit") != then.get("commit") or facts.get("reason") != then.get("reason")
    return True


async def split(kind: str, items: Sequence[dict[str, Any]], rows: Sequence[Mapping[str, Any]],
                now: datetime) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """``items`` as (pending, acknowledged). An acknowledged item carries ``acknowledged_at`` and ``via``."""
    by_key = {row["item_key"]: row for row in rows}
    if not by_key or kind not in ACKABLE:
        return list(items), []
    failed = {}
    if kind == "schedules":
        covered = [item["key"].removeprefix("schedule:") for item in items if item["key"] in by_key]
        failed = await store.last_failed_runs(covered, db_schedules.FAILURES)
    pending, acknowledged = [], []
    for item in items:
        ack = by_key.get(item["key"])
        run = failed.get(item["key"].removeprefix("schedule:"))
        if ack is None or reappears(kind, ack, item, now, failed_run=run):
            pending.append(item)
        else:
            acknowledged.append({**item, "acknowledged_at": ack["acked_at"], "via": ack["via"]})
    return pending, acknowledged


def _refusal(key: str) -> dict[str, str] | None:
    kind = _PREFIX_KIND.get(key.partition(":")[0])
    return None if kind is None else {"key": key, "kind": kind, "use": NOT_ACKABLE[kind]}


def _validate(keys: Any, filter: Any, expect_count: Any, via: str) -> None:
    if (keys is None) == (filter is None):
        raise OpError(ErrorCode.INVALID, "give either keys or filter")
    if keys is not None and (not isinstance(keys, list) or not 1 <= len(keys) <= KEYS_MAX
                             or not all(isinstance(key, str) and key for key in keys)):
        raise OpError(ErrorCode.INVALID, f"keys must be 1 to {KEYS_MAX} item keys")
    if filter is None:
        return
    kinds = filter.get("kinds") if isinstance(filter, dict) else None
    if not isinstance(kinds, list) or not kinds or not all(kind in ACKABLE for kind in kinds):
        bad = [kind for kind in kinds or () if kind not in ACKABLE]
        raise OpError(ErrorCode.INVALID, "filter.kinds must name the kinds to acknowledge, from: "
                      + ", ".join(ACKABLE) + (f" (not acknowledgeable: {', '.join(map(str, bad))})" if bad else ""))
    older = filter.get("older_than_days")
    if set(filter) - {"kinds", "older_than_days"} or (older is not None and (
            not isinstance(older, int) or isinstance(older, bool) or older < 1)):
        raise OpError(ErrorCode.INVALID, "filter takes kinds and an optional older_than_days (a whole number of days)")
    if (not isinstance(expect_count, int) or isinstance(expect_count, bool) or expect_count < 0):
        raise OpError(ErrorCode.INVALID, "a filter needs expect_count: how many items the operator saw")


async def _read(kinds: Sequence[str], managers: Any) -> dict[str, dict[str, Any]]:
    from . import attention

    return {kind: await attention.read_section(kind, managers, wide=True) for kind in kinds}


async def pending_items(kinds: Sequence[str], *, older_than_days: int | None = None, managers: Any = None,
                        now: datetime | None = None) -> list[tuple[str, dict[str, Any]]]:
    """The pending items of ``kinds`` (older than ``older_than_days`` when given) as a filter selects them, with the
    refusals of ``acknowledge``: an unreadable kind is a conflict, more than ``READ_MAX`` matches must be narrowed.
    Read-only: the Manager's preview and its confirmation page list exactly what an acknowledgement would cover."""
    _validate(None, {"kinds": list(kinds), **({} if older_than_days is None else {"older_than_days": older_than_days})},
              0, "manager")
    sections = await _read(kinds, managers)
    unreadable = [kind for kind, read in sections.items() if read["state"] != "ok"]
    if unreadable:
        raise OpError(ErrorCode.CONFLICT, f"cannot read: {', '.join(unreadable)}")
    if any(read["truncated"] for read in sections.values()):
        raise OpError(ErrorCode.INVALID, f"more than {READ_MAX} items match: narrow it with older_than_days")
    cutoff = None if older_than_days is None else (now or datetime.now(timezone.utc)) - timedelta(days=older_than_days)
    return [(kind, item) for kind, read in sections.items() for item in read["pending"]
            if cutoff is None or (isinstance(item.get("since"), datetime) and item["since"] <= cutoff)]


async def keyed_items(keys: Sequence[str], managers: Any = None) -> tuple[list[tuple[str, dict[str, Any]]],
                                                                         list[dict[str, str]], list[str]]:
    """What ``acknowledge(keys=...)`` would resolve: (the listed items, the keys that cannot be acknowledged with
    the operation to use instead, the keys no section lists). Read-only."""
    _validate(list(keys), None, None, "manager")
    keys = list(dict.fromkeys(keys))
    refused = [r for key in keys if (r := _refusal(key)) is not None]
    wanted = {key for key in keys if _refusal(key) is None}
    sections = await _read(ACKABLE, managers)
    chosen = [(kind, item) for kind, read in sections.items() if read["state"] == "ok"
              for item in (*read["pending"], *read["acknowledged"]) if item["key"] in wanted]
    found = {item["key"] for _, item in chosen}
    return chosen, refused, [key for key in keys if key in wanted and key not in found]


async def acknowledge(*, keys: list[str] | None = None, filter: dict[str, Any] | None = None,
                      expect_count: int | None = None, via: str, operator: str, managers: Any = None,
                      now: datetime | None = None) -> dict[str, Any]:
    """Acknowledge the items named by ``keys``, or the pending items of the filter's kinds (older than
    ``older_than_days`` when given). A filter is applied only if its count is ``expect_count`` (a conflict
    otherwise, nothing written): the operator saw that many. Answers the batch, what it covered, the keys that cannot
    be acknowledged with the operation to use instead, and the keys no section lists."""
    from . import attention

    _validate(keys, filter, expect_count, via)
    now = now or datetime.now(timezone.utc)
    refused = []
    if keys is not None:
        keys = list(dict.fromkeys(keys))
        refused = [r for key in keys if (r := _refusal(key)) is not None]
        wanted = {key for key in keys if _refusal(key) is None}
        sections = await _read(ACKABLE, managers)
        chosen = [(kind, item) for kind, read in sections.items() if read["state"] == "ok"
                  for item in (*read["pending"], *read["acknowledged"]) if item["key"] in wanted]
        missing = [key for key in keys if key in wanted and key not in {item["key"] for _, item in chosen}]
    else:
        sections = await _read(filter["kinds"], managers)
        cutoff = None if filter.get("older_than_days") is None else now - timedelta(days=filter["older_than_days"])
        unreadable = [kind for kind, read in sections.items() if read["state"] != "ok"]
        if unreadable:
            raise OpError(ErrorCode.CONFLICT, f"cannot read: {', '.join(unreadable)}")
        if any(read["truncated"] for read in sections.values()):
            raise OpError(ErrorCode.INVALID, f"more than {READ_MAX} items match: narrow it with older_than_days")
        chosen = [(kind, item) for kind, read in sections.items() for item in read["pending"]
                  if cutoff is None or (isinstance(item.get("since"), datetime) and item["since"] <= cutoff)]
        missing = []
        if expect_count is not None and expect_count != len(chosen):
            raise OpError(ErrorCode.CONFLICT, f"{len(chosen)} items match now, not {expect_count}: read the list again")
    batch = uuid.uuid4().hex
    failed = {}
    wanted_schedules = [item["key"].removeprefix("schedule:") for kind, item in chosen if kind == "schedules"]
    if wanted_schedules:
        failed = await store.last_failed_runs(wanted_schedules, db_schedules.FAILURES)
    rows = [{"item_key": item["key"], "kind": kind,
             "fingerprint": fingerprint(kind, item, failed_run=failed.get(item["key"].removeprefix("schedule:"))),
             "title": attention._plain(item["title"])[:attention.TEXT_MAX_CHARS], "acked_at": now,
             "operator": operator, "via": via, "batch_id": batch, "filter": filter} for kind, item in chosen]
    if rows:
        await store.upsert(rows)
    logger.info("needs-you: acknowledged %d items via %s batch=%s", len(rows), via, batch)
    return {"batch_id": batch if rows else None, "count": len(rows),
            "acknowledged": [{"key": row["item_key"], "kind": row["kind"], "title": row["title"]}
                             for row in rows[:RESULT_SHOWN]],
            "not_ackable": refused, "not_found": missing}


async def reject_intents(*, filter: dict[str, Any], expect_count: int, reason: str | None = None, via: str = "dashboard",
                         managers: Any = None, now: datetime | None = None) -> dict[str, Any]:
    """Reject the pending intents the filter selects (the same filter, count check and limits as ``acknowledge``;
    ``filter.kinds`` must be ``["intents"]``). Each one goes through ``intents.reject``, the intents' own operation and
    state; this module stores nothing. Intents the operator already acknowledged are not pending and are left alone.
    One that was handled in the meantime is reported in ``skipped``, not an error."""
    from . import attention, intents, leads_model

    _validate(None, filter, expect_count, via)
    if filter["kinds"] != ["intents"]:
        raise OpError(ErrorCode.INVALID, "this rejects intents only: filter.kinds must be [\"intents\"]")
    now = now or datetime.now(timezone.utc)
    read = (await _read(["intents"], managers))["intents"]
    if read["state"] != "ok":
        raise OpError(ErrorCode.CONFLICT, "intents cannot be read now (is intent recognition on?)")
    if read["truncated"]:
        raise OpError(ErrorCode.INVALID, f"more than {READ_MAX} intents match: narrow it with older_than_days")
    cutoff = None if filter.get("older_than_days") is None else now - timedelta(days=filter["older_than_days"])
    chosen = [item for item in read["pending"]
              if cutoff is None or (isinstance(item.get("since"), datetime) and item["since"] <= cutoff)]
    if expect_count != len(chosen):
        raise OpError(ErrorCode.CONFLICT, f"{len(chosen)} intents match now, not {expect_count}: read the list again")
    rejected, skipped = [], []
    for item in chosen:
        try:
            await intents.reject(leads_model.parse_intent_id(item["key"].removeprefix("intent:")), via=via,
                                 reason=reason, now=now)
        except intents.IntentRefused as exc:
            skipped.append({"key": item["key"], "state": str(exc.state or "unknown")})
        else:
            rejected.append({"key": item["key"], "title": attention._plain(item["title"])})
    logger.info("needs-you: rejected %d intents (%d skipped) via %s", len(rejected), len(skipped), via)
    return {"count": len(rejected), "rejected": rejected[:RESULT_SHOWN], "skipped": skipped[:RESULT_SHOWN]}


async def undo(*, keys: list[str] | None = None, batch_id: str | None = None, now: datetime | None = None,
               latest: bool = False) -> dict[str, Any]:
    """Show the matching acknowledged items again: those of ``keys``, of ``batch_id``, or of the latest batch."""
    if latest and keys is None and batch_id is None:
        batch_id = await store.latest_batch()
        if batch_id is None:
            raise OpError(ErrorCode.NOT_FOUND, "no active acknowledgement matches")
    if (keys is None) == (batch_id is None) or (keys is not None and (
            not isinstance(keys, list) or not 1 <= len(keys) <= KEYS_MAX)):
        raise OpError(ErrorCode.INVALID, f"give either 1 to {KEYS_MAX} keys or a batch_id")
    undone = await store.undo(keys=keys, batch_id=batch_id, now=now or datetime.now(timezone.utc))
    if not undone:
        raise OpError(ErrorCode.NOT_FOUND, "no active acknowledgement matches")
    return {"count": len(undone), "undone": [{"key": row["item_key"], "kind": row["kind"], "title": row["title"]}
                                             for row in undone[:RESULT_SHOWN]]}


def current_alerts(schedule: Mapping[str, Any]) -> list[str]:
    """The alert kinds a schedule row carries now, as the Needs-you list names them."""
    from . import attention
    from .unanswered_pushes import PauseReason

    alerts = [name for name, column in attention._SCHEDULE_ALERTS if schedule.get(column) is not None]
    if schedule.get("pause_reason") == PauseReason.UNANSWERED:
        alerts.append(PauseReason.UNANSWERED.value)
    return alerts


async def schedule_covers(schedule_id: str, kind: str, now: datetime, current_alerts: Collection[str] | None = None) -> bool:
    """Whether a notice of ``kind`` (a ``schedule_notify.Kind`` value) of this schedule stays on the console: it is
    acknowledged, not undone, within ``COVER`` of it, and the notice is a failure message or an alert kind the
    acknowledgement already named. Any other notice (a new kind of alert) is sent: the item shows again too."""
    try:
        ack = await store.active_for_schedule(schedule_id)
    except Exception:
        logger.warning("needs-you: cannot read the acknowledgement of schedule %s; its notice goes out", schedule_id,
                       exc_info=True)
        return False
    if ack is None or now - ack["acked_at"] >= COVER:
        return False
    if current_alerts is not None and set(current_alerts) - set(ack["fingerprint"].get("alerts") or ()):
        return False  # a new kind of alert: the item is pending again (``reappears``), so its messages go out too
    return kind == "run" or _ALERT_OF_KIND.get(kind) in (ack["fingerprint"].get("alerts") or ())


async def housekeeping(now: datetime) -> int:
    """Note what the sources no longer list, then delete what was undone or gone for 30 days. A kind that cannot be
    read now is left as it was: an unreadable source does not mean the item is gone."""
    from . import attention

    rows = await store.active()
    for kind in {row["kind"] for row in rows}:
        read = await attention.read_section(kind, None, wide=True)
        if read["state"] == "ok" and not read["truncated"]:
            await store.sweep(kind, [item["key"] for item in (*read["pending"], *read["acknowledged"])], now)
    return await store.purge(now)
