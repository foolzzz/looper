"""Prompt-cache TTL lifecycle policy for idle high-context resident sessions.

When a resident session holds a large prompt context (>= 200k tokens) backed by a
1-hour prompt cache, waking it after cache expiry forces full uncached re-prefill.
Proactively compacting (or rolling over via a bounded Continuation snapshot) at 90%
of the TTL (minute 54) while at least 2 minutes of warm cache remain preserves cache
savings and immediately releases resident memory.

Sessions using short 5-minute ephemeral caches (detected via Anthropic
``cache_creation.ephemeral_5m_input_tokens`` or ``cache_creation_tokens > cache_creation_1h_tokens``)
are explicitly excluded from 54-minute proactive compaction.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

FIVE_MINUTE_CACHE_TTL_SECONDS = 300.0
ONE_HOUR_CACHE_TTL_SECONDS = 3600.0
MIN_PROACTIVE_CACHE_TTL_SECONDS = 1800.0  # skip short 5m caches; only compact 1h-class caches
COMPACT_WINDOW_RATIO = 0.90  # 54 minutes for a 1-hour prompt cache TTL
MIN_REMAINING_TTL_SECONDS = 120.0  # require >= 2 minutes of warm cache remaining
PROACTIVE_COMPACT_MIN_TOKENS = 200_000


def _positive_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        n = int(value)
        return n if n > 0 else 0
    except (TypeError, ValueError):
        return 0


def observe_cache_ttl_seconds(
    turn_usage: Any,
    result_event: Mapping[str, Any] | None = None,
    *,
    previous_ttl_seconds: float | None = None,
) -> float | None:
    """Infer a session's effective prompt-cache TTL (300s vs 3600s) from turn usage.

    Matches Anthropic prompt-cache semantics: any 5-minute ephemeral cache write bounds the
    active prefix lifetime to 300s; pure 1-hour writes establish a 3600s lifetime; pure
    cache reads preserve the previously observed TTL.
    """
    usage_dict = result_event.get("usage") if isinstance(result_event, Mapping) else None
    split = usage_dict.get("cache_creation") if isinstance(usage_dict, Mapping) else None
    if isinstance(split, Mapping):
        ephemeral_5m = _positive_int(split.get("ephemeral_5m_input_tokens"))
        ephemeral_1h = _positive_int(split.get("ephemeral_1h_input_tokens"))
        if ephemeral_5m > 0:
            return FIVE_MINUTE_CACHE_TTL_SECONDS
        if ephemeral_1h > 0:
            return ONE_HOUR_CACHE_TTL_SECONDS

    if turn_usage is not None:
        created = getattr(turn_usage, "cache_creation_tokens", None)
        created_1h = getattr(turn_usage, "cache_creation_1h_tokens", None)
        created_n = _positive_int(created)
        created_1h_n = _positive_int(created_1h)
        if created_n > 0 and created_1h is not None:
            if created_n > created_1h_n:
                return FIVE_MINUTE_CACHE_TTL_SECONDS
            if created_1h_n > 0:
                return ONE_HOUR_CACHE_TTL_SECONDS
        elif created_1h_n > 0:
            return ONE_HOUR_CACHE_TTL_SECONDS

    return previous_ttl_seconds


def should_proactively_compact_idle_cache(
    *,
    idle_seconds: float,
    last_input_tokens: int,
    cache_ttl_seconds: float = ONE_HOUR_CACHE_TTL_SECONDS,
    already_compacted: bool = False,
) -> bool:
    """Return True iff an idle resident session sits inside its proactive cache-compaction window."""
    if already_compacted:
        return False
    if last_input_tokens < PROACTIVE_COMPACT_MIN_TOKENS:
        return False
    if cache_ttl_seconds < MIN_PROACTIVE_CACHE_TTL_SECONDS:
        return False
    if cache_ttl_seconds <= MIN_REMAINING_TTL_SECONDS:
        return False
    window_start = cache_ttl_seconds * COMPACT_WINDOW_RATIO
    window_end = cache_ttl_seconds - MIN_REMAINING_TTL_SECONDS
    if window_end < window_start:
        return False
    return window_start <= idle_seconds <= window_end
