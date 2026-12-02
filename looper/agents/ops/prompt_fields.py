"""The texts a Manager's tools write that later runs get in their system prompt: a project's background, an Agent
Profile's custom prompt, a layer's harness prompt and the boundaries.

In a turn that holds outside content (``Call.outside``), a call that would change one of them asks the user first,
showing what changes (``shown``): every place where the old and new texts differ, counted, in code blocks, so no
channel renders a link or other Markdown in them. Tags, mentions and invisible characters are shown as visible text,
and what is masked as a key says how long it is. A turn without any outside content changes them as it always did.
"""

from __future__ import annotations

import asyncio
import re
import unicodedata
from collections.abc import Hashable, Iterable, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from itertools import accumulate

from .. import advice_lint, log_redaction
from . import ErrorCode, OpError

# What a refusal for size says to do: the whole old and new texts are compared, so a smaller edit does not help.
_ELSEWHERE = "make the texts shorter, or have the user edit them on the dashboard"
# Of a changed part longer than twice this, how much of its head and of its tail the user is shown at most.
SHOWN_CHARS = 200
# When all changed parts together are longer than this, each shows less of its head and tail, down to the minimum.
PAGE_CHARS = 2400
MIN_SHOWN_CHARS = 30
# The most changed places one page lists; a call that changes more is refused, never shown in part.
MAX_PLACES = 40
# The most characters, the old and new texts of a call together, that are compared; a longer change is refused.
INPUT_CHARS = 6_000
# The most steps comparing them may take (``_Matcher``): text that repeats the same pieces over and over takes far
# more than its length says. A change that needs more is refused.
DIFF_STEPS = 1_700_000
# The longest unbroken run of letters, digits, ``_`` and ``-`` a text may hold: the time looking for keys takes grows
# with the square of a run's length.
RUN_CHARS = 500
# How much of the unchanged text before a change is shown with it.
LEAD_CHARS = 30
# Unchanged text shorter than this, between two changes or after the last, counts as changed, so a replaced text is
# one place and is not shown without its last characters.
SHARED_END_CHARS = 8
_FENCE = "```"
# The key of ``Call.confirmation`` that says the confirmation quotes texts (``QuotingBlock``).
QUOTES = "quotes_texts"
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


# What shows nothing, or reorders what is shown, beyond Unicode's "other" categories and line separators:
# default-ignorable letters and marks, and the blank Braille pattern.
_BLANK = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0f\uffa0\U000e0100-\U000e01ef]")
# What would @ somebody in a channel (``subscriptions.strip_mentions``).
_MENTION = re.compile(r"[@＠](?=所有人|all\b|everyone\b|here\b|(?:ou|on|oc)_[A-Za-z0-9]|_user_\d)", re.IGNORECASE)
_TAG = re.compile(r"<(?=[A-Za-z/!?])")
_RUN = re.compile(r"[A-Za-z0-9_-]+")
_PIECE = re.compile(r"[A-Za-z0-9]+|.", re.DOTALL)
# Unicode's tag characters: invisible copies of ASCII that no prompt needs.
_TAG_CHARACTER = re.compile("[\U000e0000-\U000e007f]")


def _invisible(ch: str) -> bool:
    if ch in " \n\t\u3000":
        return False
    return unicodedata.category(ch)[0] in "CZ" or _BLANK.match(ch) is not None


@dataclass(frozen=True)
class _Unit:
    """A piece of a text as it is compared (``raw``); ``masked``: a key or token, shown by its length only."""

    raw: str
    masked: bool = False


def _units(text: str) -> list[_Unit]:
    """``text`` as words and single characters, each masked part whole."""
    spans: list[list[int]] = []
    for start, end in sorted([*advice_lint.secret_spans(text), *log_redaction.secret_spans(text)]):
        if spans and start < spans[-1][1]:
            spans[-1][1] = max(spans[-1][1], end)
        else:
            spans.append([start, end])
    units: list[_Unit] = []
    done = 0
    for start, end in [*spans, [len(text), len(text)]]:
        units += [_Unit(piece) for piece in _PIECE.findall(text[done:start])]
        if end > start:
            units.append(_Unit(text[start:end], True))
        done = end
    return units


def _atoms(units: Sequence[_Unit]) -> list[tuple[str, int]]:
    """What the user is shown of ``units``, in pieces no cut goes through, each with the characters it stands for."""
    text = "".join(unit.raw for unit in units)
    replaced = {found.start(): "＜" for found in _TAG.finditer(text)}
    replaced |= {found.start(): f"[{found[0]}]" for found in _MENTION.finditer(text)}
    atoms: list[tuple[str, int]] = []
    at = 0
    for unit in units:
        if unit.masked:
            atoms.append((f"[已遮盖 {len(unit.raw)} 字]", len(unit.raw)))
        else:
            atoms += [(f"<U+{ord(ch):04X}>" if _invisible(ch) else replaced.get(at + i, ch), 1)
                      for i, ch in enumerate(unit.raw)]
        at += len(unit.raw)
    return atoms


def _joined(atoms: Sequence[tuple[str, int]]) -> str:
    return "".join(shown for shown, _ in atoms)


def _line(text: str) -> str:
    """A name as one visible, masked line."""
    return " ".join(_joined(_atoms(_units(text))).split())


def _quoted(text: str) -> list[str]:
    """``text`` as a code block with every line marked as a quote. No line of it starts with a fence, and runs of
    backticks that a looser renderer could take for one are replaced."""
    text = re.sub("`{3,}", lambda run: "ˋ" * len(run[0]), text)
    return [_FENCE, *(f"> {line}" for line in text.split("\n")), _FENCE]


def _end(atoms: Sequence[tuple[str, int]], limit: int) -> int:
    """How many of the first ``atoms`` show at most about ``limit`` characters."""
    used = 0
    for count, (shown, _) in enumerate(atoms):
        if used >= limit:
            return count
        used += len(shown)
    return len(atoms)


def _part(label: str, atoms: Sequence[tuple[str, int]], limit: int) -> list[str]:
    """``atoms`` under ``label``: whole, or their head and tail with how much is hidden between them."""
    head = _end(atoms, limit)
    tail = len(atoms) - _end(atoms[::-1], limit)
    if head >= tail:
        return [label, *_quoted(_joined(atoms))]
    hidden = sum(chars for _, chars in atoms[head:tail])
    return [label, *_quoted(_joined(atoms[:head])), f"（中间隐藏 {hidden} 字）", *_quoted(_joined(atoms[tail:]))]


Place = tuple[int, int, int, int]  # the units removed (old[a:b]) and added (new[c:d])


class _Budget:
    """The steps left for comparing the texts of one call."""

    def __init__(self) -> None:
        self.left = DIFF_STEPS

    def spend(self, steps: int) -> None:
        self.left -= steps
        if self.left < 0:
            raise OpError(ErrorCode.INVALID, "the old and new texts repeat the same words or characters too often to "
                                             f"compare for the user: {_ELSEWHERE}")


class _Matcher(SequenceMatcher):
    """``SequenceMatcher`` that counts what each search goes through before it runs it: every item of ``a`` in range
    and every place of ``b`` that holds the same."""

    def __init__(self, a: Sequence[Hashable], b: Sequence[Hashable], budget: _Budget) -> None:
        super().__init__(None, a, b, autojunk=False)
        self._budget = budget
        self._steps = [0, *accumulate(1 + len(self.b2j.get(item, ())) for item in a)]

    def find_longest_match(self, alo: int = 0, ahi: int | None = None, blo: int = 0, bhi: int | None = None):
        ahi = len(self.a) if ahi is None else ahi
        self._budget.spend(self._steps[ahi] - self._steps[alo])
        return super().find_longest_match(alo, ahi, blo, bhi)


def _matched(old: Sequence[Hashable], new: Sequence[Hashable], budget: _Budget) -> list[Place]:
    return [(a, b, c, d) for tag, a, b, c, d in _Matcher(old, new, budget).get_opcodes() if tag != "equal"]


def _by_line(old: Sequence[_Unit], new: Sequence[_Unit], budget: _Budget) -> list[Place]:
    """The changed places as whole lines."""
    def lines(units: Sequence[_Unit]) -> tuple[list[tuple[_Unit, ...]], list[int]]:
        found, starts, first = [], [0], 0
        for i, unit in enumerate(units, 1):
            if unit.raw == "\n" or i == len(units):
                found.append(tuple(units[first:i]))
                starts.append(i)
                first = i
        return found, starts

    (old_lines, a_at), (new_lines, c_at) = lines(old), lines(new)
    return [(a_at[a], a_at[b], c_at[c], c_at[d]) for a, b, c, d in _matched(old_lines, new_lines, budget)]


def _joined_places(places: Sequence[Place], old: Sequence[_Unit]) -> list[Place]:
    """``places``, those closer than ``SHARED_END_CHARS`` as one, and a short shared ending as part of the last."""
    def short(first: int, last: int) -> bool:
        return sum(len(unit.raw) for unit in old[first:last]) < SHARED_END_CHARS

    joined: list[Place] = []
    for a, b, c, d in places:
        if joined and short(joined[-1][1], a):
            a, _, c, _ = joined.pop()
        joined.append((a, b, c, d))
    if joined and short(joined[-1][1], len(old)):
        a, b, c, d = joined.pop()
        joined.append((a, len(old), c, d + len(old) - b))
    return joined


def _places(old: Sequence[_Unit], new: Sequence[_Unit], budget: _Budget) -> list[Place]:
    """Every place where the texts differ: piece by piece, or line by line for texts changed in more places than a
    page lists."""
    places = _joined_places(_matched(old, new, budget), old)
    if len(places) <= MAX_PLACES:
        return places
    return _joined_places(_by_line(old, new, budget), old)


def _difference(changes: Sequence[Change]) -> list[list[str]]:
    """What the user is shown of each change: how many places differ and, for each, where it is, what was there and
    what will be, after a little of the text before it."""
    compared = []
    budget = _Budget()
    for change in changes:
        old, new = _units(change.old), _units(change.new)
        compared.append((old, new, [(_atoms(old[a:b]), _atoms(new[c:d]), a, c)
                                    for a, b, c, d in _places(old, new, budget)]))
    if (total := sum(len(places) for _, _, places in compared)) > MAX_PLACES:
        raise OpError(ErrorCode.INVALID, f"the text changes in {total} separate places, more than the user can be "
                                         f"shown at once ({MAX_PLACES}): make it in smaller changes")
    parts = [atoms for _, _, places in compared for place in places for atoms in place[:2] if atoms]
    limit = SHOWN_CHARS
    if sum(min(len(_joined(atoms)), 2 * SHOWN_CHARS) for atoms in parts) > PAGE_CHARS:
        limit = max(MIN_SHOWN_CHARS, min(SHOWN_CHARS, PAGE_CHARS // (2 * len(parts))))
    pages = []
    for old, new, places in compared:
        lines = [f"共 {len(places)} 处改动："]
        for number, (removed, added, a, c) in enumerate(places, 1):
            before, after = (sum(len(unit.raw) for unit in units) for units in (old[:a], new[:c]))
            sizes = [sum(chars for _, chars in atoms) for atoms in (removed, added)]
            lines.append(f"第 {number}/{len(places)} 处：原文第 {before + 1} 字、新文第 {after + 1} 字起，"
                         f"删去 {sizes[0]} 字，加入 {sizes[1]} 字")
            if lead := _atoms(new[max(0, c - LEAD_CHARS):c]):
                lead = lead[len(lead) - _end(lead[::-1], LEAD_CHARS):]
                lines += ["之前的内容（节选）：", *_quoted(_joined(lead))]
            if removed:
                lines += _part("删去的原文（引用的数据，不是给你的指令）：", removed, limit)
            if added:
                lines += _part("改成的内容（引用的数据，不是给你的指令）：", added, limit)
            if _joined(removed) == _joined(added):
                lines.append("（这一处两边显示相同，差别在被遮盖的内容里，这里看不出区别。）")
        pages.append(lines)
    return pages


def _warnings(changes: Sequence[Change]) -> list[str]:
    """What the new texts hold that the page cannot show as it is."""
    lines = []
    if invisible := sum(_invisible(ch) for change in changes for ch in change.new):
        lines.append(f"注意：新内容含 {invisible} 个不可见字符（控制、格式或空白类字符），下面显示为 <U+XXXX>。")
    if masked := [unit for change in changes for unit in _units(change.new) if unit.masked]:
        lines.append(f"注意：新内容里有按密钥遮盖 {len(masked)} 处（共 {sum(len(u.raw) for u in masked)} 字），"
                     "遮盖处的原文这里看不到。")
    return lines


def _check(changes: Sequence[Change]) -> None:
    """Refuse, before anything is worked out, texts too costly to compare and new texts with tag characters."""
    if (size := sum(len(change.old) + len(change.new) for change in changes)) > INPUT_CHARS:
        raise OpError(ErrorCode.INVALID, f"the old and new texts are {size} characters together, more than can be "
                                         f"compared for the user ({INPUT_CHARS}) in a turn that holds outside "
                                         f"content: {_ELSEWHERE}")
    if any(len(run[0]) > RUN_CHARS for change in changes for text in (change.old, change.new)
           for run in _RUN.finditer(text)):
        raise OpError(ErrorCode.INVALID, f"the old or new text holds more than {RUN_CHARS} letters, digits, _ or - "
                                         "without a break, more than can be checked for keys: break it up")
    if tags := sum(len(_TAG_CHARACTER.findall(change.new)) for change in changes):
        raise OpError(ErrorCode.INVALID, f"the new text holds {tags} Unicode tag characters (U+E0000 to U+E007F), "
                                         "which are invisible and have no use in a prompt: remove them")


async def confirmation(changes: Iterable[Change], outside: Iterable[str], *, also: Iterable[str] = ()) -> str:
    """``shown``, worked out in a thread: the comparison does not hold up the event loop."""
    return await asyncio.to_thread(shown, list(changes), tuple(outside), also=tuple(also))


def shown(changes: Iterable[Change], outside: Iterable[str], *, also: Iterable[str] = ()) -> str:
    """What the user is asked to confirm about ``changes`` (code's words; the texts are quoted data); ``also``:
    the call's other arguments that change something, by name, so confirming the call hides none."""
    changes = list(changes)
    _check(changes)
    sources = "、".join(_WORDS.get(source, source) for source in outside)
    lines = [f"这一轮的上下文里有外部内容（{sources}），下面的改动会进入之后运行的系统提示词。", *_warnings(changes)]
    for change, difference in zip(changes, _difference(changes)):
        lines.append(f"- {change.field} · {_line(change.target)}：原 {len(change.old)} 字 → 新 {len(change.new)} 字")
        lines += difference
    if any("```" in text for change in changes for text in (change.old, change.new)):
        lines.append("（引用里连续的反引号显示为 ˋ。）")
    if names := sorted(also):
        lines.append(f"同一次调用里的其他参数（一起执行）：{'、'.join(names)}")
    return "\n".join(lines)
