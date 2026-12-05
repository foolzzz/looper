"""The operator-only cap on how many Managers can be enabled at once (``manager.limit.enabled_max``).

One row of ``system_settings`` stores the cap as a decimal integer in a typed range. An unset, missing or
unreadable row keeps the built-in default of 8, which is the limit every check enforced before the setting
existed, so an installation without the row behaves byte-for-byte as before. The value is read at the point of
each check, so a change applies without a restart. Lowering it below the number of Managers currently enabled
never stops a running Manager: only new enables are refused until the count is back under the limit.
"""

from __future__ import annotations

import logging
from typing import Any

from ..db import system_settings
from . import manager_limit_alerts

logger = logging.getLogger(__name__)

KEY = "manager.limit.enabled_max"
DEFAULT_LIMIT = 8
MIN_LIMIT = 1
MAX_LIMIT = 32
RANGE_MESSAGE = "limit must be an integer from 1 to 32"


def _parse(raw: str | None) -> int | None:
    """The integer the row stores, or None when the row is absent, not an integer or outside the typed range.

    A stored value can only have been written by :func:`update`, but a row another tool edited or a restored
    database must never make a limit check fail: the caller treats None as the built-in default.
    """
    if raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    if not MIN_LIMIT <= value <= MAX_LIMIT:
        return None
    return value


async def get_limit(conn: Any = None) -> int:
    """The cap every Manager limit check reads. A missing or unreadable row is the built-in default, never an error.

    A check already inside a transaction passes its connection so the read joins that transaction instead of
    taking another connection from the pool.
    """
    try:
        if conn is None:
            raw = (await system_settings.get_settings([KEY])).get(KEY)
        else:
            # A preview on a database not migrated yet has no system_settings table; querying it inside the
            # caller's transaction would abort that transaction, so answer the built-in default instead.
            if not await conn.fetchval("SELECT to_regclass('system_settings') IS NOT NULL"):
                return DEFAULT_LIMIT
            raw = (await system_settings.get_settings([KEY], pool=conn)).get(KEY)
    except Exception:
        logger.exception("could not read the Manager limit setting; using the built-in %d", DEFAULT_LIMIT)
        return DEFAULT_LIMIT
    value = _parse(raw)
    if value is None and raw is not None:
        logger.warning("the stored Manager limit %r is unusable; using the built-in %d", raw, DEFAULT_LIMIT)
    return DEFAULT_LIMIT if value is None else value


async def view() -> dict[str, Any]:
    """The setting for the operator's API: the effective limit, where it came from and the built-in fallback."""
    try:
        raw = (await system_settings.get_settings([KEY])).get(KEY)
    except Exception:
        logger.exception("could not read the Manager limit setting; using the built-in %d", DEFAULT_LIMIT)
        raw = None
    value = _parse(raw)
    if value is None:
        return {"limit": DEFAULT_LIMIT, "source": "built-in", "built_in": DEFAULT_LIMIT}
    return {"limit": value, "source": "setting", "built_in": DEFAULT_LIMIT}


async def update(value: int | None) -> dict[str, Any]:
    """Store the cap (``None`` removes the row and restores the built-in default); an out-of-range or non-integer
    value is refused before anything is written."""
    if value is not None and (isinstance(value, bool) or not isinstance(value, int)
                              or not MIN_LIMIT <= value <= MAX_LIMIT):
        raise ValueError(RANGE_MESSAGE)
    await system_settings.put_settings({KEY: None if value is None else str(value)})
    return await view()


def reset_alerts_for_tests() -> None:
    manager_limit_alerts.reset()
