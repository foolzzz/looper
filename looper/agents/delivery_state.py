"""Typed delivery of a long step body. Code decides the state; the model does not."""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

TRIGGER_CHARS = 1000
PART_CHARS = 4000
MAX_PARTS = 10
MAX_CHARS = PART_CHARS * MAX_PARTS
TELEGRAM_LIMIT = 4096

_STATES = ("delivered_full", "delivered_partial", "delivery_failed", "not_applicable")
_DELIVERED_SECTION = re.compile(r"^## Delivered\n.*?(?=\n+(?=^## )|\Z)", re.MULTILINE | re.DOTALL)
# Same cut as task_notice.lead: the first section ends at the next heading.
_NEXT_SECTION = re.compile(r"\n+(?=#{1,6} )")


class DeliveryState(StrEnum):
    DELIVERED_FULL = "delivered_full"
    DELIVERED_PARTIAL = "delivered_partial"
    DELIVERY_FAILED = "delivery_failed"
    NOT_APPLICABLE = "not_applicable"


class PartOutcome(StrEnum):
    SUPERSEDED = "superseded"
    SENT = "sent"
    FAILED = "failed"
    UNCERTAIN = "uncertain"
    REPLACED = "replaced"


@dataclass(frozen=True)
class DeliveryRecord:
    """One row of ``tasks.delivery``. Null in the column means an old row."""

    state: DeliveryState
    parts_sent: int
    parts_total: int
    chars_sent: int
    chars_total: int
    failed_part: int | None
    run_no: int
    uncertain: bool = False
    body_sha256: str = ""
    inflight: str | None = None
    failed_message: str | None = None
    operator_notified: bool = False
    notice_sent: bool = False
    attempts: int = 0
    notice_parts_sent: int = 0
    opening_parts: tuple[str, ...] = ()
    replaced: bool = False

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "state": self.state.value,
            "parts_sent": self.parts_sent,
            "parts_total": self.parts_total,
            "chars_sent": self.chars_sent,
            "chars_total": self.chars_total,
            "failed_part": self.failed_part,
            "run_no": self.run_no,
        }
        if self.uncertain:
            payload["uncertain"] = True
        if self.body_sha256:
            payload["body_sha256"] = self.body_sha256
        if self.inflight:
            payload["inflight"] = self.inflight
        if self.failed_message:
            payload["failed_message"] = self.failed_message
        if self.operator_notified:
            payload["operator_notified"] = True
        if self.notice_sent:
            payload["notice_sent"] = True
        if self.attempts:
            payload["attempts"] = self.attempts
        if self.notice_parts_sent:
            payload["notice_parts_sent"] = self.notice_parts_sent
        if self.opening_parts:
            payload["opening_parts"] = list(self.opening_parts)
        if self.replaced:
            payload["replaced"] = True
        return payload

    @classmethod
    def from_json(cls, raw: Any) -> DeliveryRecord | None:
        if isinstance(raw, str):
            import json
            try:
                raw = json.loads(raw)
            except ValueError:
                return None
        if not isinstance(raw, dict):
            return None
        state = raw.get("state")
        if state not in _STATES:
            return None
        failed = raw.get("failed_part")
        try:
            return cls(
                DeliveryState(state),
                int(raw["parts_sent"]),
                int(raw["parts_total"]),
                int(raw["chars_sent"]),
                int(raw["chars_total"]),
                None if failed is None else int(failed),
                int(raw["run_no"]),
                bool(raw.get("uncertain")),
                str(raw.get("body_sha256") or ""),
                raw.get("inflight") if isinstance(raw.get("inflight"), str) and raw.get("inflight") else None,
                raw.get("failed_message") if isinstance(raw.get("failed_message"), str) else None,
                bool(raw.get("operator_notified")),
                bool(raw.get("notice_sent")),
                int(raw.get("attempts") or 0),
                int(raw.get("notice_parts_sent") or 0),
                tuple(raw.get("opening_parts") or ()),
                bool(raw.get("replaced")),
            )
        except (KeyError, TypeError, ValueError):
            return None


def opens_body(summary: str) -> bool:
    """The body channel runs only when the stored summary is longer than 1,000 characters."""
    return len(summary) > TRIGGER_CHARS


def parts_total_for(body: str) -> int:
    if not body:
        return 0
    return math.ceil(len(body) / PART_CHARS)


def body_digest(body: str) -> str:
    """Identity of the body this run is delivering. A new run delivers again even when this matches."""
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _open_fence(text: str) -> str | None:
    """The opening line of a code fence that ``text`` has not closed, else None."""
    fence: str | None = None
    for line in text.split("\n"):
        if line.lstrip().startswith("```"):
            fence = None if fence is not None else line.strip()
    return fence


def body_slices(body: str) -> list[str]:
    """Exact ``PART_CHARS`` windows (the last shorter), at most 10 parts and 40,000 characters.

    The prefix is applied later and is outside this budget. A newline-preferring cut can leave the next window
    longer than ``PART_CHARS`` and add a part, so the count stays these exact windows and newline preference is
    not applied. When a window ends inside a code fence, the fence is closed and the next window reopens it, as
    ``split_message`` does, but only when the prefix plus those markers still fit ``TELEGRAM_LIMIT``. Otherwise
    the exact window is sent unchanged.
    """
    capped = body[:MAX_CHARS]
    raw = [capped[i:i + PART_CHARS] for i in range(0, len(capped), PART_CHARS)]
    count = len(raw)
    if count < 2:
        return raw
    out = list(raw)
    for index in range(count - 1):
        opener = _open_fence(capped[: (index + 1) * PART_CHARS])
        if opener is None:
            continue
        closer = "\n```"
        reopen = opener + "\n"
        grown = out[index] + closer
        nxt = reopen + out[index + 1]
        prefix_here = len(f"({index + 1}/{count}) ")
        prefix_next = len(f"({index + 2}/{count}) ")
        if prefix_here + len(grown) <= TELEGRAM_LIMIT and prefix_next + len(nxt) <= TELEGRAM_LIMIT:
            out[index] = grown
            out[index + 1] = nxt
    return out


def prefixed(index: int, count: int, slice_text: str) -> str:
    """``(i/n)`` is generated by code. ``count`` is the number of slices actually sent."""
    return f"({index}/{count}) {slice_text}"


def idempotency_key(task_id: str, run_no: int, part: int | str) -> str:
    """Task, run number, and part index. A succeeded part is never sent again under the same key."""
    return f"body:{task_id}:{run_no}:{part}"


def code_line(record: DeliveryRecord) -> str:
    """The trailing delivery line, written from the typed state."""
    if record.state is DeliveryState.DELIVERED_FULL:
        return f"Delivered {record.chars_sent} characters in {record.parts_sent} parts."
    if record.state is DeliveryState.DELIVERED_PARTIAL:
        return f"Sent {record.chars_sent} of {record.chars_total} characters. The rest is on the task page."
    return ""


def fact_line(record: DeliveryRecord) -> str:
    """One line of what was actually handed to the user, from the typed state."""
    if record.state is DeliveryState.DELIVERED_FULL:
        return code_line(record)
    if record.state is DeliveryState.DELIVERED_PARTIAL:
        return (
            f"Sent {record.parts_sent} of {record.parts_total} parts "
            f"({record.chars_sent} of {record.chars_total} characters). The rest is on the task page."
        )
    if record.state is DeliveryState.DELIVERY_FAILED:
        which = record.failed_message or (f"part:{record.failed_part}" if record.failed_part else "unconfirmed")
        return (
            f"Sent {record.parts_sent} of {record.parts_total} parts "
            f"({record.chars_sent} of {record.chars_total} characters). Delivery stopped at {which}. "
            "The rest is on the task page."
        )
    return ""


def delivery_statement(record: DeliveryRecord) -> str:
    """The whole ``## Delivered`` body when the send was not complete. Code writes it; the model does not."""
    if record.state is DeliveryState.DELIVERED_FULL:
        return ""
    return fact_line(record)


def _first_section(text: str) -> tuple[str, str]:
    match = _NEXT_SECTION.search(text)
    if match is None:
        return text, ""
    return text[:match.start()], text[match.start():]


def _append_fact(text: str, fact: str) -> str:
    """Put ``fact`` at the end of the first section, so a direct-message lead and a group summary both show it."""
    if not fact:
        return text
    stripped = (text or "").strip()
    if not stripped:
        return fact
    head, tail = _first_section(stripped)
    if fact in head:
        return stripped
    head = f"{head.rstrip()}\n{fact}" if head.strip() else fact
    return f"{head}{tail}"


def user_visible(text: str, record: DeliveryRecord) -> str:
    """The summary the user is shown.

    A full delivery keeps the model's ``## Delivered`` text and adds one fact line. Any other body-channel state
    replaces that section with the statement generated from the typed record. Other sections are not edited.
    ``not_applicable`` leaves the text unchanged.
    """
    if record.state is DeliveryState.NOT_APPLICABLE:
        return text or ""
    source = text or ""
    if record.state is not DeliveryState.DELIVERED_FULL:
        statement = delivery_statement(record)
        block = f"## Delivered\n{statement}" if statement else ""
        if block:
            if _DELIVERED_SECTION.search(source):
                source = _DELIVERED_SECTION.sub(block, source).strip()
                source = re.sub(r"\n{3,}", "\n\n", source)
            else:
                source = f"{source.rstrip()}\n\n{block}".strip() if source.strip() else block
    return _append_fact(source, fact_line(record))


def failure_reason(record: DeliveryRecord) -> str:
    if record.failed_message:
        return f"Long body delivery failed at {record.failed_message}; the task is not complete"
    if record.failed_part:
        return f"Long body delivery failed at part {record.failed_part}; the task is not complete"
    if record.uncertain:
        return "Long body delivery is unconfirmed; the task is not complete"
    return "Long body delivery did not finish; the task is not complete"
