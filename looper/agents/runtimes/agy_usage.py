"""Provider-limit observations for versions with a verified model-free quota collector."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

SOURCE = "agy_usage"
# Legacy window key in early documented shape -> (suffix of Looper's window name, minutes).
WINDOWS = {"five_hour": ("5h", 300), "weekly": ("weekly", 7 * 24 * 60)}
# Bucket window field in agy 1.5.29 ``agy usage --json`` output -> (suffix, minutes).
BUCKET_WINDOWS = {"5h": ("5h", 300), "weekly": ("weekly", 7 * 24 * 60)}
_SLUG = re.compile(r"[^a-z0-9]+")
# Max window name: "agy_" (4) + 24 + "_weekly" (7) = 35 <= 40 (limit_signals._NAME).
_MAX_GROUP_SLUG = 24
_VERSION_RE = re.compile(r"(?:^|\s)v?(\d+\.\d+\.\d+[^\s,()]*)")
_USAGE_TIMEOUT_SEC = 15
MIN_OBSERVE_INTERVAL_SEC = 60.0

_clock: Callable[[], float] = time.monotonic
_last_observed: dict[str, float] = {}
_in_flight: dict[str, asyncio.Task[list[str]]] = {}
_tasks: set[asyncio.Task[list[str]]] = set()


def _slug(name: Any) -> str:
    return _SLUG.sub("_", name.lower()).strip("_")[:_MAX_GROUP_SLUG].rstrip("_") if isinstance(name, str) else ""


def _extract_version(version: str | None) -> str:
    if not isinstance(version, str):
        return ""
    match = _VERSION_RE.search(version.strip())
    return match.group(1) if match else ""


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


def _remaining_fraction(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value) if 0.0 <= value <= 1.0 else None


def _check_model_free(document: Mapping[str, Any]) -> bool:
    """Reject any payload whose status, turn count or token counters indicate a model call or failure."""
    if "status" in document and document["status"] != "SUCCESS":
        logger.warning("agy usage: status is %r (expected 'SUCCESS'); ignoring output", document["status"])
        return False
    if "num_turns" in document:
        turns = document["num_turns"]
        if isinstance(turns, bool) or not isinstance(turns, (int, float)) or not math.isfinite(turns) or turns != 0:
            logger.warning("agy usage: non-zero num_turns (%r) violates model-free invariant; rejecting output", turns)
            return False
    if "usage" in document and document["usage"] is not None:
        usage = document["usage"]
        if not isinstance(usage, Mapping):
            logger.warning("agy usage: unexpected usage payload violates model-free invariant; rejecting output")
            return False
        for key, value in usage.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value != 0:
                logger.warning(
                    "agy usage: non-zero usage counter %s=%r violates model-free invariant; rejecting output",
                    key, value,
                )
                return False
    return True


def _build_fields(*, used: float, minutes: int, reset: datetime | None, now: datetime) -> dict[str, Any]:
    clamped = max(0.0, min(1.0, used))
    return {
        "status": "rejected" if clamped >= 1.0 else "warning" if clamped >= 0.9 else "allowed",
        "source": SOURCE,
        "observed_at": now,
        "utilization": clamped,
        "window_minutes": minutes,
        "resets_at": reset if (reset is not None and reset > now) else None,
    }


def window_quota_group(window_name: str) -> str:
    """Map a parsed Agy window name to its quota group (``gemini``, ``3p`` or ``all``)."""
    lowered = (window_name or "").lower()
    if lowered.startswith(("agy_gemini", "agy_gemma")):
        return "gemini"
    if "claude" in lowered or "gpt" in lowered or "3p" in lowered:
        return "3p"
    return "all"


def _parse_command_groups(command: Any, *, now: datetime) -> dict[str, dict[str, Any]]:
    if not isinstance(command, Mapping) or command.get("name") != "usage":
        logger.debug("agy usage: unexpected command payload; no limit signal")
        return {}
    data = command.get("data")
    groups = data.get("groups") if isinstance(data, Mapping) else None
    if not isinstance(groups, list):
        logger.debug("agy usage: no 'command.data.groups' list in the output; no limit signal")
        return {}
    found: dict[str, dict[str, Any]] = {}
    for group in groups:
        slug = _slug(group.get("name")) if isinstance(group, Mapping) else ""
        if not slug:
            logger.debug("agy usage: a group without a usable name was ignored")
            continue
        buckets = group.get("buckets")
        if not isinstance(buckets, list):
            logger.debug("agy usage: group %s has no 'buckets' list; no signal for it", slug)
            continue
        for bucket in buckets:
            if not isinstance(bucket, Mapping):
                logger.debug("agy usage: group %s has a non-mapping bucket; ignored", slug)
                continue
            if bucket.get("disabled") is True:
                logger.debug("agy usage: group %s has a disabled bucket; ignored", slug)
                continue
            window_key = bucket.get("window")
            spec = BUCKET_WINDOWS.get(window_key) if isinstance(window_key, str) else None
            if spec is None:
                logger.debug("agy usage: group %s has unsupported bucket window %r; ignored", slug, window_key)
                continue
            suffix, minutes = spec
            remaining = _remaining_fraction(bucket.get("remaining_fraction"))
            if remaining is None:
                logger.debug(
                    "agy usage: group %s has no readable %s remaining_fraction; no signal for it",
                    slug, window_key,
                )
                continue
            found[f"agy_{slug}_{suffix}"] = _build_fields(
                used=1.0 - remaining,
                minutes=minutes,
                reset=_reset(bucket.get("reset_time")),
                now=now,
            )
    return found


def _parse_legacy_groups(groups: Any, *, now: datetime) -> dict[str, dict[str, Any]]:
    if not isinstance(groups, list):
        logger.debug("agy usage: no 'groups' list in the output; no limit signal")
        return {}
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
            found[f"agy_{slug}_{suffix}"] = _build_fields(
                used=(100.0 - remaining) / 100.0,
                minutes=minutes,
                reset=_reset(raw.get("resets_at")),
                now=now,
            )
    return found


def parse(text: str, *, now: datetime | None = None) -> list[tuple[str, dict[str, Any]]]:
    """The valid windows of ``agy usage --json`` output as ``(window name, fields)`` for ``db.provider_limits.upsert``.
    ``utilization`` is the used share (1 - remaining); a window that cannot be read is left out."""
    now = now or datetime.now(timezone.utc)
    try:
        document = json.loads(text)
    except (ValueError, TypeError):
        logger.debug("agy usage: the output is not JSON; no limit signal")
        return []
    if not isinstance(document, Mapping):
        logger.debug("agy usage: top-level JSON is not an object; no limit signal")
        return []
    if not _check_model_free(document):
        return []
    if "command" in document:
        found = _parse_command_groups(document.get("command"), now=now)
    else:
        found = _parse_legacy_groups(document.get("groups"), now=now)
    if not found:
        logger.debug("agy usage: no readable window in the output; no limit signal")
    return list(found.items())


_EXACT_SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def _verified_semver(version: str | None) -> tuple[int, int, int] | None:
    extracted = _extract_version(version)
    match = _EXACT_SEMVER.fullmatch(extracted)
    if not match:
        return None
    parsed = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    # 1.5.25 did not establish model-free usage; 1.5.29+ and 1.6.x+ were empirically verified
    # to exit 0 with num_turns=0 and zero tokens via ``agy usage --json`` (enforced at runtime
    # by ``_check_model_free``).
    if parsed[0] == 1 and (parsed[1], parsed[2]) >= (5, 29):
        return parsed
    return None


def _collect_v1_5_29(executable: str) -> str | None:
    """Run ``agy usage --json`` for verified agy 1.5.29+ (model-free, no --gemini-dir/--log-file flags)."""
    if not executable or not os.path.isabs(executable):
        logger.debug("agy usage: refusing non-absolute executable path")
        return None
    from . import agy

    try:
        with tempfile.TemporaryDirectory(prefix="looper-agy-usage-") as directory:
            done = subprocess.run(
                [executable, "usage", "--json"],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=_USAGE_TIMEOUT_SEC,
                check=False,
                env=agy._base_env(),
                cwd=directory,
            )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.debug("agy usage: collector failed to run (%s)", type(exc).__name__)
        return None
    if done.returncode != 0:
        logger.debug("agy usage: collector exited with status %d", done.returncode)
        return None
    return done.stdout if done.stdout else None


# 1.5.25 documents the usage command but does not establish that it is model-free.
# 1.5.29 and 1.5.30+ were empirically verified: ``agy usage --json`` exits 0 with num_turns=0 and zero tokens.
_VERIFIED_COLLECTORS: dict[str, Callable[[str], str | None]] = {
    "1.5.29": _collect_v1_5_29,
    "1.5.30": _collect_v1_5_29,
}


def has_verified_collector(version: str | None) -> bool:
    extracted = _extract_version(version)
    return extracted in _VERIFIED_COLLECTORS or _verified_semver(version) is not None


def _within_interval(provider_id: str) -> bool:
    last = _last_observed.get(provider_id)
    return last is not None and (_clock() - last) < MIN_OBSERVE_INTERVAL_SEC


def reset_state() -> None:
    """Clear debounce timestamps and cancel tracked background tasks (for tests)."""
    _last_observed.clear()
    for task in tuple(_tasks):
        if not task.done():
            task.cancel()
    _tasks.clear()
    _in_flight.clear()


async def drain() -> None:
    """Await all currently scheduled background quota observations."""
    pending = tuple(_tasks)
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


def run_usage(executable: str, version: str | None) -> str | None:
    extracted = _extract_version(version)
    collector = _VERIFIED_COLLECTORS.get(extracted)
    if collector is None and _verified_semver(version) is not None:
        collector = _collect_v1_5_29
    return collector(executable) if collector is not None else None


async def observe(
    provider_id: str,
    executable: str,
    *,
    version: str | None,
    record_id: int | None = None,
    force: bool = False,
) -> list[str]:
    """Store quota windows only for an explicitly verified, exact CLI version."""
    if not has_verified_collector(version):
        return []
    if not force and _within_interval(provider_id):
        return []
    from .. import limit_signals
    from ...db import provider_limits

    try:
        if not await limit_signals.enabled():
            return []
        if not force and _within_interval(provider_id):
            return []
        _last_observed[provider_id] = _clock()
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


def schedule_observe(
    provider_id: str,
    executable: str,
    *,
    version: str | None,
    record_id: int | None = None,
    force: bool = False,
) -> asyncio.Task[list[str]] | None:
    """Schedule ``observe`` in the background so a slow or failing collector never delays a turn."""
    if not executable or not has_verified_collector(version):
        return None
    if not force and (provider_id in _in_flight or _within_interval(provider_id)):
        return None
    task: asyncio.Task[list[str]] = asyncio.create_task(
        observe(provider_id, executable, version=version, record_id=record_id, force=force)
    )
    _tasks.add(task)
    _in_flight[provider_id] = task

    def _cleanup(done: asyncio.Task[list[str]]) -> None:
        _tasks.discard(done)
        if _in_flight.get(provider_id) is done:
            _in_flight.pop(provider_id, None)
        if not done.cancelled():
            exc = done.exception()
            if exc is not None:
                logger.debug("agy usage: background observation failed", exc_info=exc)

    task.add_done_callback(_cleanup)
    return task
