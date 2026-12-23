"""Prompt-cache TTL lifecycle policy for idle high-context resident sessions.

When a resident session holds a large prompt context (>= 200k tokens) backed by a
1-hour prompt cache, waking it after cache expiry forces full uncached re-prefill.
Proactively compacting (or rolling over via a bounded Continuation snapshot) at 90%
of the TTL (minute 54) while at least 2 minutes of warm cache remain preserves cache
savings and immediately releases resident memory.
"""

from __future__ import annotations

ONE_HOUR_CACHE_TTL_SECONDS = 3600.0
COMPACT_WINDOW_RATIO = 0.90  # 54 minutes for a 1-hour prompt cache TTL
MIN_REMAINING_TTL_SECONDS = 120.0  # require >= 2 minutes of warm cache remaining
PROACTIVE_COMPACT_MIN_TOKENS = 200_000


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
    if cache_ttl_seconds <= MIN_REMAINING_TTL_SECONDS:
        return False
    window_start = cache_ttl_seconds * COMPACT_WINDOW_RATIO
    window_end = cache_ttl_seconds - MIN_REMAINING_TTL_SECONDS
    if window_end < window_start:
        return False
    return window_start <= idle_seconds <= window_end
