"""Which model-visible or paid parts of message leads and intents are present now, and why an absent one is absent.

Leads and intents are on by default, but each part appears only when its precondition holds, so an installation that
reads no messages sees nothing of them: the Manager's input has neither contract nor tool, and nothing is extracted.
Each state is read again on every use (the next Manager turn, the next settings read), so a change shows at once.

- ``RECOGNITION``: the recognition contract and tool. Needs a confirmed intents subscription on a source that ingests:
  preview refuses every request without a confirmed intents subscription (it supplies the project and processor
  Profile), and a tool that can only answer "confirm a subscription first" teaches the model to reach for it where it
  cannot run.
- ``EXTRACTION``: the background, paid run. Needs a confirmed subscription (a run enforces this itself, as
  ``skipped_gate``); this state is what the settings show.
- ``LEADS``: the leads contract and search tool. Needs a message source and some lead to search (a stored lead stays
  searchable after its source stops ingesting). A source without leads shows nothing: a search that can only answer
  "nothing" teaches the model to look where nothing is, and it appears on the first turn after a lead is stored.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from . import leads_model

logger = logging.getLogger(__name__)


class Part(StrEnum):
    RECOGNITION = "recognition"
    EXTRACTION = "extraction"
    LEADS = "leads"


class Reason(StrEnum):
    PRESENT = "present"
    SWITCH_OFF = "switch_off"
    NO_MESSAGE_SOURCE = "no_message_source"
    NO_CONFIRMED_SUBSCRIPTION = "no_confirmed_subscription"
    NO_LEADS = "no_leads"
    UNREADABLE = "unreadable"  # a setting or table could not be read: the part counts as absent


@dataclass(frozen=True)
class PartState:
    part: Part
    reason: Reason

    @property
    def present(self) -> bool:
        return self.reason is Reason.PRESENT

    def view(self) -> dict[str, Any]:
        return {"part": self.part.value, "present": self.present, "reason": self.reason.value}


_USABLE_SOURCE = "SELECT EXISTS(SELECT 1 FROM event_sources WHERE ingest_mode <> 'off')"
# Recognition reads messages now through a confirmed intents subscription, as preview does, so it needs one on a
# source that ingests (a bridge or a collector; ``off`` yields none).
_RECOGNIZABLE = ("SELECT EXISTS(SELECT 1 FROM subscriptions b JOIN event_sources e ON e.id = b.source_id "
                 "WHERE b.output_kind = 'intents' AND b.target_confirmed_at IS NOT NULL AND e.ingest_mode <> 'off')")
# A stored lead outlives its source's ingestion: searching it needs only that the source was set up.
_ANY_SOURCE = "SELECT EXISTS(SELECT 1 FROM event_sources)"
_CONFIRMED = ("SELECT EXISTS(SELECT 1 FROM subscriptions b JOIN schedules s ON s.id = b.schedule_id "
              "WHERE b.output_kind IN ('leads', 'intents') AND b.target_confirmed_at IS NOT NULL AND s.enabled)")
_LEADS = "SELECT EXISTS(SELECT 1 FROM message_leads)"


def _pool(db: Any) -> Any:
    from ..db import connection

    return db if db is not None else connection.get_pool()


async def recognition_state(db: Any = None) -> PartState:
    try:
        if not (await leads_model.intents_enabled(db) and await leads_model.on_request_enabled(db)):
            return PartState(Part.RECOGNITION, Reason.SWITCH_OFF)
        pool = _pool(db)
        if not await pool.fetchval(_USABLE_SOURCE):
            return PartState(Part.RECOGNITION, Reason.NO_MESSAGE_SOURCE)
        if not await pool.fetchval(_RECOGNIZABLE):
            return PartState(Part.RECOGNITION, Reason.NO_CONFIRMED_SUBSCRIPTION)
    except Exception:
        logger.debug("could not read the recognition gate; recognition counts as absent", exc_info=True)
        return PartState(Part.RECOGNITION, Reason.UNREADABLE)
    return PartState(Part.RECOGNITION, Reason.PRESENT)


async def extraction_state(db: Any = None) -> PartState:
    try:
        if not (await leads_model.leads_enabled(db) or await leads_model.intents_enabled(db)):
            return PartState(Part.EXTRACTION, Reason.SWITCH_OFF)
        if not await _pool(db).fetchval(_CONFIRMED):
            return PartState(Part.EXTRACTION, Reason.NO_CONFIRMED_SUBSCRIPTION)
    except Exception:
        logger.debug("could not read the extraction gate; extraction counts as absent", exc_info=True)
        return PartState(Part.EXTRACTION, Reason.UNREADABLE)
    return PartState(Part.EXTRACTION, Reason.PRESENT)


async def leads_state(db: Any = None) -> PartState:
    try:
        if not await leads_model.leads_enabled(db):
            return PartState(Part.LEADS, Reason.SWITCH_OFF)
        pool = _pool(db)
        if not await pool.fetchval(_ANY_SOURCE):
            return PartState(Part.LEADS, Reason.NO_MESSAGE_SOURCE)
        if not await pool.fetchval(_LEADS):
            return PartState(Part.LEADS, Reason.NO_LEADS)
    except Exception:
        logger.debug("could not read the leads gate; leads count as absent", exc_info=True)
        return PartState(Part.LEADS, Reason.UNREADABLE)
    return PartState(Part.LEADS, Reason.PRESENT)


async def states(db: Any = None) -> list[PartState]:
    return [await recognition_state(db), await extraction_state(db), await leads_state(db)]


async def views(db: Any = None) -> list[dict[str, Any]]:
    return [state.view() for state in await states(db)]


_DEFAULT_ON_KEYS = {"leads": leads_model.LEADS_ENABLED_KEY, "intents": leads_model.INTENTS_ENABLED_KEY}
_NAMES = {"leads": "消息线索", "intents": "意图识别"}
# The durable notice of each kind, one row per kind: the Needs-you summary lists it (deliveries) until acknowledged.
NOTICE_PREFIX = "message_default_on_notice:"
OFF_COMMANDS = {"leads": "loopercli leads settings-put --no-enabled",
                "intents": "loopercli intents settings-put --no-enabled"}
RECOGNITION_OFF_COMMAND = "loopercli intent-recognitions settings-put --no-enabled"
RECOGNITION_CAP_COMMAND = "loopercli intent-recognitions settings-put --daily-cap-usd 0"


def _usd(value: Any) -> str:
    return f"${float(value):g}"


async def default_on_notice_text(kind: str, schedule: Mapping[str, Any], db: Any = None) -> str:
    """What the operator is told: what now spends, this subscription's own daily budget, the on-request recognition
    cap, and how to turn each off."""
    name, label = _NAMES[kind], schedule.get("name") or schedule["id"]
    budget = schedule.get("daily_budget_usd")
    per_day = (f"订阅『{label}』每天最多花 {_usd(budget)}（它的每日预算；每个同类订阅各按自己的每日预算）"
               if budget is not None else f"订阅『{label}』没有设每日预算")
    cap = await leads_model.on_request_daily_cap(db)
    return (f"{name}的开关没有存过值，升级后默认开启：已确认的{name}订阅现在开始运行并产生模型花费。{per_day}；"
            f"按需识别每 24 小时最多花 {_usd(cap)}（intents.on_request.daily_cap_usd）。"
            f"关闭{name}：{OFF_COMMANDS[kind]}；关闭按需识别：{RECOGNITION_OFF_COMMAND}，"
            f"或把它的上限设为 0：{RECOGNITION_CAP_COMMAND}。")


async def _write_notice(db: Any, kind: str, value: str) -> bool:
    """Store the kind's notice unless it is stored already: True when this call stored it."""
    return await _pool(db).fetchval(
        "INSERT INTO system_settings (key, value) VALUES ($1, $2) ON CONFLICT (key) DO NOTHING RETURNING true",
        NOTICE_PREFIX + kind, value) is True


async def default_on_notice(kind: str, schedule: Mapping[str, Any], db: Any = None) -> bool:
    """Whether a paid ``kind`` run may call its processor, as far as the default-on notice goes.

    A run that extracts only because the switch has no stored value (an install that confirmed a subscription before
    the switches defaulted to on) first stores the kind's notice, once per kind, in the database: the Needs-you
    summary lists it whether or not a dashboard chat is set. Only a stored notice lets the run spend; when it cannot
    be stored the run extracts nothing (False) and the next run tries again. A stored switch value needs no notice.
    The dashboard chat, when one is set, also gets the text once; that send is best effort."""
    key = _DEFAULT_ON_KEYS.get(kind)
    if key is None:
        return True
    try:
        from ..db import system_settings

        if key in await system_settings.get_settings([key], pool=db):
            return True
        text = await default_on_notice_text(kind, schedule, db)
        stored = await _write_notice(db, kind, json.dumps(
            {"kind": kind, "schedule_id": schedule["id"], "text": text}, ensure_ascii=False))
    except Exception:
        logger.error("could not store the default-on %s notice; this run extracts nothing", kind, exc_info=True)
        return False
    if stored:
        logger.warning("default-on %s extraction starts: %s", kind, text)
        from . import admission_notices

        await admission_notices.operator_notice(f"message_default_on_sent:{kind}", text)
    return True


async def notices(db: Any = None) -> list[dict[str, Any]]:
    """The stored default-on notices, oldest first: kind, schedule id, text and when it was stored."""
    rows = await _pool(db).fetch("SELECT key, value, updated_at FROM system_settings WHERE starts_with(key, $1) "
                                 "ORDER BY updated_at, key", NOTICE_PREFIX)
    found = []
    for row in rows:
        value = json.loads(row["value"])
        if value.get("kind") in _NAMES:
            found.append({"kind": value["kind"], "name": _NAMES[value["kind"]], "schedule_id": value.get("schedule_id"),
                          "text": value.get("text") or "", "since": row["updated_at"]})
    return found
