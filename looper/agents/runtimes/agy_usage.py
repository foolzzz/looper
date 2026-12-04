"""Quota windows from ``agy usage --json``, as provider limit observations (``limit_signals``).

The account's quota groups have a weekly and a five-hour remaining share, each with a reset time (seen in agy
1.5.22's output). The exact JSON was not recorded, so this module parses ONE documented shape and nothing else:

    {"groups": [{"name": "Gemini",
                 "five_hour": {"remaining_percent": 91, "resets_at": "2026-12-03T20:00:00Z"},
                 "weekly":    {"remaining_percent": 60, "resets_at": "2026-12-07T00:00:00Z"}}]}

ASSUMPTION, to be confirmed against the real output in the real-path evaluation: group and window names, the key
spellings and the ISO-8601 reset. Anything else (not JSON, another shape, a missing or out-of-range number) yields no
observation for that window and one debug line, never a made-up value. A window whose reset is missing or unreadable
is kept without a reset.

The command is polled at most once per ``POLL_INTERVAL_SEC`` per process, whatever the number of runs or profiles.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import subprocess
import threading
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

POLL_INTERVAL_SEC = 60.0
TIMEOUT_SEC = 10.0
SOURCE = "agy_usage"
# Window key in the output -> (suffix of Looper's window name, minutes).
WINDOWS = {"five_hour": ("5h", 300), "weekly": ("weekly", 7 * 24 * 60)}
_SLUG = re.compile(r"[^a-z0-9]+")
_MAX_GROUP_SLUG = 24


def _slug(name: Any) -> str:
    return _SLUG.sub("_", name.lower()).strip("_")[:_MAX_GROUP_SLUG] if isinstance(name, str) else ""


def _reset(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return at.astimezone(timezone.utc) if at.tzinfo is not None else None


def _remaining(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value) if 0 <= value <= 100 else None


def parse(text: str, *, now: datetime | None = None) -> list[tuple[str, dict[str, Any]]]:
    """The valid windows of ``agy usage --json`` output as ``(window name, fields)`` for ``db.provider_limits.upsert``.
    ``utilization`` is the used share (1 - remaining); a window that cannot be read is left out."""
    now = now or datetime.now(timezone.utc)
    try:
        document = json.loads(text)
    except (ValueError, TypeError):
        logger.debug("agy usage: the output is not JSON; no limit signal")
        return []
    groups = document.get("groups") if isinstance(document, Mapping) else None
    if not isinstance(groups, list):
        logger.debug("agy usage: no 'groups' list in the output; no limit signal")
        return []
    found: dict[str, dict[str, Any]] = {}
    for group in groups:
        slug = _slug(group.get("name")) if isinstance(group, Mapping) else ""
        if not slug:
            logger.debug("agy usage: a group without a usable name was ignored")
            continue
        for key, (suffix, minutes) in WINDOWS.items():
            raw = group.get(key)
            remaining = _remaining(raw.get("remaining_percent")) if isinstance(raw, Mapping) else None
            if remaining is None:
                logger.debug("agy usage: group %s has no readable %s remaining share; no signal for it", slug, key)
                continue
            used = 100.0 - remaining
            fields: dict[str, Any] = {"status": "rejected" if used >= 100 else "warning" if used >= 90 else "allowed",
                                      "source": SOURCE, "observed_at": now, "utilization": used / 100,
                                      "window_minutes": minutes}
            reset = _reset(raw.get("resets_at"))
            if reset is not None and reset > now:
                fields["resets_at"] = reset
            found[f"agy_{slug}_{suffix}"] = fields
    if not found:
        logger.debug("agy usage: no readable window in the output; no limit signal")
    return list(found.items())


_lock = threading.Lock()
_last_poll: float | None = None


def _due() -> bool:
    """Claim the poll slot: True for the one caller per interval (a failed poll also spends it)."""
    global _last_poll
    with _lock:
        now = time.monotonic()
        if _last_poll is not None and now - _last_poll < POLL_INTERVAL_SEC:
            return False
        _last_poll = now
        return True


def forget_polls() -> None:
    global _last_poll
    with _lock:
        _last_poll = None


def run_usage(executable: str) -> str | None:
    """The output of ``<executable> usage --json`` (an absolute path); None when it did not run or exited non-zero."""
    from .agy import _base_env
    from . import agy_login

    if not os.path.isabs(executable):
        logger.debug("agy usage: the executable is not an absolute path; no limit signal")
        return None
    try:
        done = subprocess.run([executable, "usage", "--json"], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=TIMEOUT_SEC, check=False, env=_base_env(),
                              cwd=agy_login.NEUTRAL_CWD)
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        logger.debug("agy usage: did not run (%s); no limit signal", type(exc).__name__)
        return None
    if done.returncode != 0:
        logger.debug("agy usage: exited %s; no limit signal", done.returncode)
        return None
    return done.stdout


async def observe(provider_id: str, executable: str, record_id: int | None = None) -> list[str]:
    """Poll ``agy usage --json`` if this process has not in the last minute and collection is on, and store the
    windows. Returns the names written. Never raises: this is observation only."""
    from .. import limit_signals
    from ...db import provider_limits

    try:
        if not await limit_signals.enabled() or not _due():
            return []
        text = await asyncio.to_thread(run_usage, executable)
        windows = parse(text) if text is not None else []
        try:
            for name, fields in windows:
                await provider_limits.upsert(provider_id, name, {**fields, "record_id": record_id})
        finally:
            from .. import admission

            if windows and admission.enabled():
                await admission.observed(provider_id, windows, record_id)
        return [name for name, _ in windows]
    except Exception:
        logger.debug("agy usage: could not store the limit signal", exc_info=True)
        return []
