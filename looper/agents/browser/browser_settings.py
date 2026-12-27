"""The browser/computer-use switches: system settings ``browser.*``, all off by default.

Only the lowercase string ``"true"`` is on; no row, or any other value, is off. Until ``chat_settings.load`` reads
the rows the switches are off. A failed read is logged, forces every in-memory switch off, and still propagates.
``load`` runs at startup and again when other settings are saved or a configuration import is applied, so a failed
re-read at runtime turns the in-memory switches off while the stored rows are left unchanged and may stay on.
The values are kept in memory. This module owns the settings only; no tool, prompt or process consumes them yet.

``browser.retention_days`` is the audit/screenshot retention horizon. A missing row, a value that is not a
positive whole number of ASCII digits, or a value above :data:`MAX_RETENTION_DAYS` falls back to
:data:`DEFAULT_RETENTION_DAYS`.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

logger = logging.getLogger(__name__)

ENABLED_KEY = "browser.enabled"
USER_CHROME_KEY = "browser.user_chrome"
DESKTOP_KEY = "browser.desktop"
ANNOTATIONS_ENABLED_KEY = "browser.annotations.enabled"
DESKTOP_BACKGROUND_V2_KEY = "browser.desktop.background_v2.enabled"
EMBEDDED_KEY = "browser.embedded.enabled"
RETENTION_DAYS_KEY = "browser.retention_days"
DEFAULT_RETENTION_DAYS = 7
MAX_RETENTION_DAYS = 3650  # ten years, the same ceiling as schedule-run retention

_FIELDS = ("enabled", "user_chrome", "desktop", "embedded", "annotations", "desktop_background_v2", "retention_days")
_BOOL_FIELDS = ("enabled", "user_chrome", "desktop", "embedded", "annotations", "desktop_background_v2")
_KEY_FOR_FIELD = {
    "enabled": ENABLED_KEY,
    "user_chrome": USER_CHROME_KEY,
    "desktop": DESKTOP_KEY,
    "embedded": EMBEDDED_KEY,
    "annotations": ANNOTATIONS_ENABLED_KEY,
    "desktop_background_v2": DESKTOP_BACKGROUND_V2_KEY,
    "retention_days": RETENTION_DAYS_KEY,
}

_enabled = False
_user_chrome = False
_desktop = False
_annotations_enabled = False
_desktop_background_v2 = False
_embedded = False
_retention_days = DEFAULT_RETENTION_DAYS
_generation = 0  # counts the times the master switch was turned off: state queued before that is stale


def enabled() -> bool:
    return _enabled


def user_chrome_enabled() -> bool:
    return _user_chrome


def desktop_enabled() -> bool:
    return _desktop


def annotations_enabled() -> bool:
    return _annotations_enabled


def set_annotations_enabled(value: bool) -> None:
    """Apply the page annotations switch in memory only."""
    global _annotations_enabled
    _annotations_enabled = bool(value)


def desktop_background_v2_enabled() -> bool:
    return _desktop_background_v2


def set_desktop_background_v2_enabled(value: bool) -> None:
    """Apply the Mode C background v2 switch in memory (default off)."""
    global _desktop_background_v2
    _desktop_background_v2 = bool(value)


def embedded_enabled() -> bool:
    return _embedded


def set_embedded_enabled(value: bool) -> None:
    """Apply the embedded browser v1 switch in memory only."""
    global _embedded
    _embedded = bool(value)


def retention_days() -> int:
    return _retention_days


def generation() -> int:
    return _generation


def set_enabled(value: bool) -> None:
    """Apply the master switch in memory only (``apply_stored`` and ``update`` use it; tests set it directly)."""
    global _enabled, _generation
    if _enabled and not value:
        _generation += 1
    _enabled = value


def _stored_switch(value: str | None) -> bool:
    """Only the exact string ``"true"`` is on; a missing row or any other value is off."""
    return value == "true"


def _parse_retention_days(raw: str | None) -> int:
    """A whole number of ASCII digits ``0``-``9``, from 1 to :data:`MAX_RETENTION_DAYS`.

    Surrounding whitespace is ignored. A sign, an underscore, a non-ASCII digit, a value above the maximum,
    or any other shape is the default.
    """
    if raw is None:
        return DEFAULT_RETENTION_DAYS
    text = raw.strip()
    parsed: int | None = None
    if text and all("0" <= char <= "9" for char in text):
        try:
            parsed = int(text, 10)
        except (ValueError, TypeError):
            parsed = None
    if parsed is None or not 1 <= parsed <= MAX_RETENTION_DAYS:
        logger.warning(
            "Ignoring invalid %s %r; using the default %d (want 1 to %d)",
            RETENTION_DAYS_KEY,
            raw,
            DEFAULT_RETENTION_DAYS,
            MAX_RETENTION_DAYS,
        )
        return DEFAULT_RETENTION_DAYS
    return parsed


def apply_stored(stored: Mapping[str, str]) -> None:
    """Apply the rows read from ``system_settings``; absent keys and unknown values stay off/default."""
    global _user_chrome, _desktop, _annotations_enabled, _desktop_background_v2, _embedded, _retention_days
    set_enabled(_stored_switch(stored.get(ENABLED_KEY)))
    _user_chrome = _stored_switch(stored.get(USER_CHROME_KEY))
    _desktop = _stored_switch(stored.get(DESKTOP_KEY))
    _annotations_enabled = _stored_switch(stored.get(ANNOTATIONS_ENABLED_KEY))
    _desktop_background_v2 = _stored_switch(stored.get(DESKTOP_BACKGROUND_V2_KEY))
    _embedded = _stored_switch(stored.get(EMBEDDED_KEY))
    _retention_days = _parse_retention_days(stored.get(RETENTION_DAYS_KEY))


def note_unreadable(exc: BaseException) -> None:
    """A failed read turns every in-memory switch off and leaves the stored rows unchanged.

    The caller still raises ``exc``.
    """
    logger.warning("Could not read browser settings; leaving them off", exc_info=exc)
    apply_stored({})


def view() -> dict[str, Any]:
    return {
        "enabled": _enabled,
        "user_chrome": _user_chrome,
        "desktop": _desktop,
        "embedded": _embedded,
        "annotations": _annotations_enabled,
        "desktop_background_v2": _desktop_background_v2,
        "retention_days": _retention_days,
    }


async def update(changes: Mapping[str, Any]) -> dict[str, Any]:
    """Persist the operator's changes and apply them in memory. Null deletes that key's row (its built-in default).

    The whole input is validated before anything is written, so a rejected change leaves both the rows and the
    in-memory state untouched.
    """
    if not changes:
        raise ValueError(
            f"give at least one of {', '.join(_FIELDS)} (null: the default)"
        )
    unknown = [key for key in changes if key not in _KEY_FOR_FIELD]
    if unknown:
        raise ValueError(
            f"unknown setting {unknown[0]!r}; the browser settings are {', '.join(_FIELDS)}"
        )
    for field in _BOOL_FIELDS:
        if (
            field in changes
            and changes[field] is not None
            and not isinstance(changes[field], bool)
        ):
            raise ValueError(f"{field} must be true, false or null")
    if "retention_days" in changes:
        retention = changes["retention_days"]
        if retention is not None and (
            type(retention) is not int or not 1 <= retention <= MAX_RETENTION_DAYS
        ):
            raise ValueError(
                "retention_days must be a whole number of days from 1 to "
                f"{MAX_RETENTION_DAYS} or null"
            )

    from ...db import system_settings as db_settings

    rows: dict[str, str | None] = {}
    for field, value in changes.items():
        if field == "retention_days":
            rows[_KEY_FOR_FIELD[field]] = None if value is None else str(value)
        else:
            rows[_KEY_FOR_FIELD[field]] = (
                None if value is None else ("true" if value else "false")
            )
    await db_settings.put_settings(rows)

    global _user_chrome, _desktop, _embedded, _annotations_enabled, _desktop_background_v2, _retention_days
    if "enabled" in changes:
        set_enabled(False if changes["enabled"] is None else changes["enabled"])
    if "user_chrome" in changes:
        _user_chrome = (
            False if changes["user_chrome"] is None else changes["user_chrome"]
        )
    if "desktop" in changes:
        _desktop = False if changes["desktop"] is None else changes["desktop"]
    if "embedded" in changes:
        _embedded = False if changes["embedded"] is None else changes["embedded"]
    if "annotations" in changes:
        _annotations_enabled = (
            False if changes["annotations"] is None else changes["annotations"]
        )
    if "desktop_background_v2" in changes:
        _desktop_background_v2 = (
            False
            if changes["desktop_background_v2"] is None
            else changes["desktop_background_v2"]
        )
    if "retention_days" in changes:
        _retention_days = (
            DEFAULT_RETENTION_DAYS
            if changes["retention_days"] is None
            else changes["retention_days"]
        )
    return view()
