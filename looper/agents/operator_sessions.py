"""Names and limits of an operator's named dashboard sessions.

``normalize_name`` is the one place a name is checked. A name is shown and compared; it never reaches a prompt, a
``Channel:`` line or a routing key.
"""

from __future__ import annotations

import unicodedata
from enum import StrEnum

MAX_ACTIVE_OPERATOR_SESSIONS = 20
MAX_NAME_LENGTH = 40
RESERVED_NAMES = frozenset({"main", "主会话"})


class OperatorSessionError(StrEnum):
    """The ``details.reason`` of a refused session operation."""

    NAME_EMPTY = "name_empty"
    NAME_TOO_LONG = "name_too_long"
    NAME_INVALID_CHARACTER = "name_invalid_character"
    NAME_RESERVED = "name_reserved"
    NAME_TAKEN = "name_taken"
    PROFILE_NOT_FOUND = "profile_not_found"
    SESSION_NOT_FOUND = "session_not_found"
    ACTIVE_LIMIT_REACHED = "active_limit_reached"
    ALREADY_ARCHIVED = "already_archived"
    ALREADY_ACTIVE = "already_active"
    SESSION_ARCHIVED = "session_archived"


class InvalidName(ValueError):
    """A name the rules refuse; ``reason`` is the typed code."""

    def __init__(self, reason: OperatorSessionError) -> None:
        super().__init__(reason.value)
        self.reason = reason


def normalize_name(raw: str) -> tuple[str, str]:
    """``(name, name_key)``: the NFC-normalized, stripped name and its case-folded comparison key.

    Checked in this order: empty, longer than 40 code points, any character of a ``C*`` Unicode category (control,
    format such as zero-width and bidi overrides, surrogate, private use, unassigned) or a line or paragraph
    separator (``Zl``, ``Zp``: U+2028 and U+2029 show as line breaks), then the reserved names."""
    name = unicodedata.normalize("NFC", raw).strip()
    if not name:
        raise InvalidName(OperatorSessionError.NAME_EMPTY)
    if len(name) > MAX_NAME_LENGTH:
        raise InvalidName(OperatorSessionError.NAME_TOO_LONG)
    if any(unicodedata.category(char).startswith("C") or unicodedata.category(char) in ("Zl", "Zp")
           for char in name):
        raise InvalidName(OperatorSessionError.NAME_INVALID_CHARACTER)
    key = name.casefold()
    if key in RESERVED_NAMES:
        raise InvalidName(OperatorSessionError.NAME_RESERVED)
    return name, key
