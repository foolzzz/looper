"""What the operator reads before confirming a request an API client made (``db.client_requests``).

``render`` is the one function that turns a stored request into text: the confirmation's impact, a listing and every
later surface use it. The first line is Looper's own words. Everything the client wrote is shown as data under a
mark that says nobody checked it: names and short values as one plain line, long or multi-line text quoted line by
line, so that it cannot pass for Looper's words or add lines of its own.
"""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Collection, Mapping
from typing import Any

UNTRUSTED_MARK = "以下内容由客户端提交，Looper 没有核实"
NAME_MAX_CHARS = 80  # a name or short value, as one line
IMPACT_LINE_MAX_CHARS = 200
IMPACT_MAX_LINES = 10
QUOTE_MAX_LINES = 40
QUOTE_MAX_CHARS = 4000
QUOTE_MIN_LINES = 4  # the least a long field is shown, whatever its share
QUOTE_MIN_CHARS = 400
_LINE_BREAKS = "  \x85\r"


def one_line(text: Any, limit: int = NAME_MAX_CHARS) -> str:
    """``text`` as one plain line: control and format characters dropped, whitespace merged, at most ``limit``."""
    raw = str(text if text is not None else "")
    for mark in _LINE_BREAKS:
        raw = raw.replace(mark, "\n")
    line = " ".join("".join(ch for ch in raw if unicodedata.category(ch) not in ("Cc", "Cf") or ch in "\n\t").split())
    return line if len(line) <= limit else line[:limit - 1] + "…"


def _quoted(text: str) -> list[str]:
    """``text`` as quoted data lines: control characters other than newline and tab and format characters dropped."""
    for mark in _LINE_BREAKS:
        text = text.replace(mark, "\n")
    kept = "".join(ch for ch in text if ch in "\n\t" or unicodedata.category(ch) not in ("Cc", "Cf"))
    return [f"> {line}" for line in kept.split("\n")]


def _shown(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def invisible_in(value: Any) -> bool:
    """Whether a string in ``value`` (a key or a value, at any depth) carries a control or format character (bidi
    controls, zero-width characters, escape codes); newline, carriage return and tab are ordinary text."""
    if isinstance(value, str):
        return any(unicodedata.category(ch) in ("Cc", "Cf") and ch not in "\n\r\t" for ch in value)
    if isinstance(value, Mapping):
        return any(invisible_in(k) or invisible_in(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(invisible_in(v) for v in value)
    return False


def render(row: Mapping[str, Any], *, summary: str | None = None, first: Collection[str] = ()) -> list[str]:
    """The lines that show ``row`` to the operator. Each long field has its own share of the quote budget (one named
    in ``first``, the fields the operation's rule is about, gets double and comes first), so one long field cannot push
    another's value out; a field that is cut says so, and the closing line names every cut field."""
    name = one_line(row["client_name"]).replace("「", "").replace("」", "")  # a name cannot close its own quotes
    lines = [f"API client「{name}」请求：{one_line(summary or row['operation_id'])}",
             UNTRUSTED_MARK]
    items = sorted((row.get("arguments") or {}).items(), key=lambda item: item[0] not in first)
    short: list[tuple[str, str]] = []
    long: list[tuple[str, str]] = []
    for key, value in items:
        text = _shown(value)
        if "\n" not in text and not any(mark in text for mark in _LINE_BREAKS) and len(text) <= NAME_MAX_CHARS \
                and not isinstance(value, (Mapping, list, tuple)):
            short.append((key, text))
        else:
            long.append((key, text))
    weight = {key: 2 if key in first else 1 for key, _ in long}
    total = sum(weight.values()) or 1
    cut: list[str] = []
    for key, text in short:
        lines.append(f"{one_line(key)}: {one_line(text)}")
    for key, text in long:
        max_lines = max(QUOTE_MIN_LINES, QUOTE_MAX_LINES * weight[key] // total)
        max_chars = max(QUOTE_MIN_CHARS, QUOTE_MAX_CHARS * weight[key] // total)
        lines.append(f"{one_line(key)}:")
        used_lines = used_chars = omitted = 0
        for line in _quoted(text):
            if used_lines >= max_lines or used_chars + len(line) > max_chars:
                omitted += len(line)
                continue
            used_lines += 1
            used_chars += len(line)
            lines.append(line)
        if omitted:
            cut.append(one_line(key))
            lines.append(f"（{one_line(key)} 另有 {omitted} 字未显示）")
    if cut:
        lines.append(f"被截断的字段：{', '.join(cut)}；全文：`loopercli client-requests list --request-id {row['id']} --json`")
    if row.get("impact"):
        impact = [one_line(line, IMPACT_LINE_MAX_CHARS) for line in str(row["impact"]).splitlines()]
        impact = [line for line in impact if line]
        made = row.get("created_at")
        lines.append("影响说明（Looper 写，其中的名字来自客户端"
                     + (f"；生成于 {made.isoformat() if hasattr(made, 'isoformat') else made}，确认时不重算）：" if made
                        else "）："))
        lines.extend(f"  {line}" for line in impact[:IMPACT_MAX_LINES])
        if len(impact) > IMPACT_MAX_LINES:
            lines.append(f"  … 另有 {len(impact) - IMPACT_MAX_LINES} 行")
    return lines
