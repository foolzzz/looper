"""Provider-limit observations for versions with a verified model-free quota collector."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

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



# 1.5.25 documents the usage command but does not establish that it is model-free.
# No version currently has a verified, isolated collector.
_VERIFIED_COLLECTORS: dict[str, Callable[[str], str | None]] = {}


def run_usage(executable: str, version: str | None) -> str | None:
    collector = _VERIFIED_COLLECTORS.get(version or "")
    return collector(executable) if collector is not None else None


async def observe(provider_id: str, executable: str, *, version: str | None,
                  record_id: int | None = None) -> list[str]:
    """Store quota windows only for an explicitly verified, exact CLI version."""
    if (version or "") not in _VERIFIED_COLLECTORS:
        return []
    from .. import limit_signals
    from ...db import provider_limits

    try:
        if not await limit_signals.enabled():
            return []
        text = await asyncio.to_thread(run_usage, executable, version)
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
