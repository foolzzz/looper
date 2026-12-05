"""The most model requests one turn (or one one-shot run) may make on the DSH runner, the Pi runner and the API runtime.

It is the role's ``max_turns`` setting (``role_configs.max_turns``): the value when it is above 0, else
``DEFAULT_REQUEST_CAP``. Claude Code applies the same setting as ``--max-turns`` and has no limit while it is 0.
A turn that reaches the limit ends with the ``max_requests`` outcome (the bridge's ``error_max_turns``).
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_REQUEST_CAP = 10_000
MAX_TURNS_LIMIT = 100_000


class MaxTurnsError(ValueError):
    """A value that is not a valid ``max_turns``."""


def check_max_turns(value: Any) -> int:
    """A role's ``max_turns``: a whole number from 0 (not set) to ``MAX_TURNS_LIMIT``; a bool or a string is refused."""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_TURNS_LIMIT:
        raise MaxTurnsError(f"max_turns must be a whole number from 0 (not set) to {MAX_TURNS_LIMIT}; got {value!r}")
    return value


def request_cap(max_turns: Any) -> int:
    """The per-turn model-request limit for a role's ``max_turns``: the value if set, else the default. A stored
    value that is not valid counts as not set."""
    try:
        value = check_max_turns(max_turns or 0)
    except MaxTurnsError:
        logger.warning("ignoring an invalid max_turns: %r", max_turns)
        return DEFAULT_REQUEST_CAP
    return value if value > 0 else DEFAULT_REQUEST_CAP


async def load_request_cap(role: str) -> int:
    """The limit of ``role``'s next turn, read now; the default when the setting cannot be read."""
    from ..db import role_configs

    try:
        config = await role_configs.get_config(role)
    except Exception:
        logger.warning("cannot read the %s role's max_turns; using the default request limit", role, exc_info=True)
        return DEFAULT_REQUEST_CAP
    return request_cap((config or {}).get("max_turns"))
