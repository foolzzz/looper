"""What the operator reads before confirming a request an API client made (``db.client_requests``).

``render`` is the one function that turns a stored request into text: the confirmation's impact, a listing and every
later surface use it. The first line is Looper's own words. Everything the client wrote is shown as data under a
mark that says nobody checked it: names and short values as one plain line, long or multi-line text quoted line by
line, so that it cannot pass for Looper's words or add lines of its own.
"""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Mapping
from typing import Any

UNTRUSTED_MARK = "以下内容由客户端提交，Looper 没有核实"
NAME_MAX_CHARS = 80  # a name or short value, as one line
IMPACT_LINE_MAX_CHARS = 200
IMPACT_MAX_LINES = 10
QUOTE_MAX_LINES = 40
QUOTE_MAX_CHARS = 4000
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


def render(row: Mapping[str, Any], *, summary: str | None = None) -> list[str]:
    """The lines that show ``row`` to the operator."""
    name = one_line(row["client_name"]).replace("「", "").replace("」", "")  # a name cannot close its own quotes
    lines = [f"API client「{name}」请求：{one_line(summary or row['operation_id'])}",
             UNTRUSTED_MARK]
    quoted_lines = quoted_chars = 0
    omitted = 0
    for key, value in (row.get("arguments") or {}).items():
        text = _shown(value)
        if "\n" not in text and not any(mark in text for mark in _LINE_BREAKS) and len(text) <= NAME_MAX_CHARS \
                and not isinstance(value, (Mapping, list, tuple)):
            lines.append(f"{one_line(key)}: {one_line(text)}")
            continue
        lines.append(f"{one_line(key)}:")
        for line in _quoted(text):
            if quoted_lines >= QUOTE_MAX_LINES or quoted_chars + len(line) > QUOTE_MAX_CHARS:
                omitted += len(line)
                continue
            quoted_lines += 1
            quoted_chars += len(line)
            lines.append(line)
    if omitted:
        lines.append(f"另有 {omitted} 字未显示：`loopercli client-requests list --request-id {row['id']} --json`")
    if row.get("impact"):
        impact = [one_line(line, IMPACT_LINE_MAX_CHARS) for line in str(row["impact"]).splitlines()]
        impact = [line for line in impact if line]
        lines.append("影响说明（Looper 写，其中的名字来自客户端）：")
        lines.extend(f"  {line}" for line in impact[:IMPACT_MAX_LINES])
        if len(impact) > IMPACT_MAX_LINES:
            lines.append(f"  … 另有 {len(impact) - IMPACT_MAX_LINES} 行")
    return lines
