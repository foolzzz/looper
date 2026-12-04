"""Which model-visible or paid parts of message leads and intents are present now, and why an absent one is absent.

Leads and intents are on by default, but each part appears only when its precondition holds, so an installation that
reads no messages sees nothing of them: the Manager's input has neither contract nor tool, and nothing is extracted.
Each state is read again on every use (the next Manager turn, the next settings read), so a change shows at once.

- ``RECOGNITION``: the recognition contract and tool. Needs a usable message source. It must not need a confirmed
  subscription: the first subscription is proposed through recognition in the chat.
- ``EXTRACTION``: the background, paid run. Needs a confirmed subscription (a run enforces this itself, as
  ``skipped_gate``); this state is what the settings show.
- ``LEADS``: the leads contract and search tool. Needs a message source and some lead to search (a stored lead stays
  searchable after its source stops ingesting). A source without leads shows nothing: a search that can only answer
  "nothing" teaches the model to look where nothing is, and it appears on the first turn after a lead is stored.
"""

from __future__ import annotations

import logging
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


# Recognition reads messages now, so it needs a source that ingests (a bridge or a collector); ``off`` yields none.
_USABLE_SOURCE = "SELECT EXISTS(SELECT 1 FROM event_sources WHERE ingest_mode <> 'off')"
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
        if not await _pool(db).fetchval(_USABLE_SOURCE):
            return PartState(Part.RECOGNITION, Reason.NO_MESSAGE_SOURCE)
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


async def announce_default_on(kind: str, db: Any = None) -> None:
    """Tell the operator once per kind, at the first extraction run, that it runs only because the switch has no stored
    value (an install that confirmed a subscription before the switches defaulted to on). Best effort: never raises,
    and a run does not wait on a failed send."""
    key = _DEFAULT_ON_KEYS.get(kind)
    if key is None:
        return
    try:
        from ..db import system_settings
        from . import admission_notices

        if key in await system_settings.get_settings([key], pool=db):
            return
        command = f"loopercli {'leads' if kind == 'leads' else 'intents'} settings-put --no-enabled"
        await admission_notices.operator_notice(
            f"message_default_on_notice:{kind}",
            f"{'消息线索' if kind == 'leads' else '意图识别'}的开关没有存过值，升级后默认开启，已确认的订阅现在开始运行并产生模型花费。"
            f"要关闭：{command}")
    except Exception:
        logger.warning("could not announce the default-on %s run", kind, exc_info=True)
