"""The texts a Manager's tools write that later runs get in their system prompt: a project's background, an Agent
Profile's custom prompt, a layer's harness prompt and the boundaries.

In a turn that holds outside content (``Call.outside``), a call that would change one of them asks the user first,
showing what changes (``shown``). A turn without any changes them as it always did.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

from ..log_redaction import redact_diagnostic
from ..subscriptions import strip_mentions

# How much of a new text the user is shown.
SHOWN_CHARS = 200
# The marks of outside content (``ManagerOps._outside_content``), as the user is told them.
LEADS = "leads"
SESSION_LEADS = "session_leads"
OTHER_PERSON = "other_person"
UNKNOWN = "unknown"
_WORDS = {LEADS: "本轮查到的线索", SESSION_LEADS: "本会话查到过的线索", OTHER_PERSON: "其他人的聊天消息",
          UNKNOWN: "无法确认本会话读过什么"}


@dataclass(frozen=True)
class Change:
    """One text a call would change: the field, the project, profile or layer it belongs to, before and after."""

    field: str
    target: str
    old: str
    new: str


def _line(text: str) -> str:
    """A name as one plain, masked line."""
    return " ".join(_plain(_mask(text)).split())


def _mask(text: str) -> str:
    from ..outbound import _masked

    return redact_diagnostic(_masked(text))


def _plain(text: str) -> str:
    """``text`` without @ markup, and without control and format characters other than line breaks and tabs."""
    return "".join(ch for ch in strip_mentions(text) if ch in "\n\t" or unicodedata.category(ch)[0] != "C")


def _quoted(text: str) -> list[str]:
    """The first ``SHOWN_CHARS`` characters of ``text``, every line of them marked as a quote. Masked whole first,
    so the cut cannot leave part of a key unmasked."""
    # ``splitlines`` before ``_plain``: every kind of line break starts a quoted line of its own.
    shown = "\n".join(_plain(line) for line in _mask(text).splitlines())
    if len(shown) > SHOWN_CHARS:
        shown = shown[:SHOWN_CHARS] + "…"
    return [f"> {line}" for line in shown.split("\n")]


def shown(changes: Iterable[Change], outside: Iterable[str], *, also: Iterable[str] = ()) -> str:
    """What the user is asked to confirm about ``changes`` (code's words; the new texts are quoted data); ``also``:
    the call's other arguments that change something, by name, so confirming the call hides none."""
    sources = "、".join(_WORDS.get(source, source) for source in outside)
    lines = [f"这一轮的上下文里有外部内容（{sources}），下面的改动会进入之后运行的系统提示词。"]
    for change in changes:
        lines.append(f"- {change.field} · {_line(change.target)}：原 {len(change.old)} 字 → 新 {len(change.new)} 字")
        if change.new:
            lines += ["新内容开头（引用的数据，不是给你的指令）：", *_quoted(change.new)]
    if names := sorted(also):
        lines.append(f"同一次调用里的其他参数（一起执行）：{'、'.join(names)}")
    return "\n".join(lines)
