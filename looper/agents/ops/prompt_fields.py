"""The texts a Manager's tools write that later runs get in their system prompt: a project's background, an Agent
Profile's custom prompt, a layer's harness prompt and the boundaries.

In a turn that holds outside content (``Call.outside``), a call that would change one of them asks the user first,
showing what changes (``shown``): the old and new texts from where they first differ to where they last do, in code
blocks, so no channel renders a link or other Markdown in them. A turn without any changes them as it always did.
"""

from __future__ import annotations

import os
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

from ..log_redaction import redact_diagnostic
from ..subscriptions import strip_mentions

# Of a changed part longer than twice this, how much of its head and of its tail the user is shown.
SHOWN_CHARS = 200
# How much of the unchanged text before a change is shown with it.
LEAD_CHARS = 30
# An ending both texts share that is shorter than this stays part of the change, so a replaced text is not shown
# without its last characters.
SHARED_END_CHARS = 8
_FENCE = "```"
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


def _displayed(text: str) -> str:
    """``text`` as the user may be shown it: masked whole first, so no later cut leaves part of a key unmasked."""
    # ``splitlines`` before ``_plain``: every kind of line break starts a quoted line of its own.
    return "\n".join(_plain(line) for line in _mask(text).splitlines())


def _quoted(text: str) -> list[str]:
    """``text`` as a code block with every line marked as a quote. No line of it starts with a fence, and runs of
    backticks that a looser renderer could take for one are replaced."""
    text = re.sub("`{3,}", lambda run: "ˋ" * len(run[0]), text)
    return [_FENCE, *(f"> {line}" for line in text.split("\n")), _FENCE]


def _part(label: str, text: str) -> list[str]:
    """``text`` under ``label``: whole, or its head and tail with how much is hidden between them."""
    hidden = len(text) - 2 * SHOWN_CHARS
    if hidden <= 0:
        return [label, *_quoted(text)]
    return [label, *_quoted(text[:SHOWN_CHARS]), f"（中间隐藏 {hidden} 字）", *_quoted(text[-SHOWN_CHARS:])]


def _difference(old: str, new: str) -> list[str]:
    """What the user is shown of a change: the part from the first character that differs to the last, as it was and
    as it will be, after a little of the text before it. Positions are those of the texts as displayed."""
    old, new = _displayed(old), _displayed(new)
    if old == new:
        return ["改动的部分在展示时被遮盖或去掉了（密钥、@ 标记或不可见字符等），这里看不出区别。"]
    start = len(os.path.commonprefix((old, new)))
    end = len(os.path.commonprefix((old[start:][::-1], new[start:][::-1])))
    if end < SHARED_END_CHARS:
        end = 0
    removed, added = old[start:len(old) - end], new[start:len(new) - end]
    lines = []
    if start:
        lines += [f"第 {start + 1} 个字起不同，之前的原文（节选）：", *_quoted(new[max(0, start - LEAD_CHARS):start])]
    if removed:
        lines += _part(f"删去的原文（{len(removed)} 字，引用的数据，不是给你的指令）：", removed)
    if added:
        lines += _part(f"改成的内容（{len(added)} 字，引用的数据，不是给你的指令）：", added)
    if any(_FENCE in text for text in (old, new)):
        lines.append("（引用里连续的反引号显示为 ˋ。）")
    return lines


def shown(changes: Iterable[Change], outside: Iterable[str], *, also: Iterable[str] = ()) -> str:
    """What the user is asked to confirm about ``changes`` (code's words; the texts are quoted data); ``also``:
    the call's other arguments that change something, by name, so confirming the call hides none."""
    sources = "、".join(_WORDS.get(source, source) for source in outside)
    lines = [f"这一轮的上下文里有外部内容（{sources}），下面的改动会进入之后运行的系统提示词。"]
    for change in changes:
        lines.append(f"- {change.field} · {_line(change.target)}：原 {len(change.old)} 字 → 新 {len(change.new)} 字")
        lines += _difference(change.old, change.new)
    if names := sorted(also):
        lines.append(f"同一次调用里的其他参数（一起执行）：{'、'.join(names)}")
    return "\n".join(lines)
