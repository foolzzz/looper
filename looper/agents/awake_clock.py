"""Awake-only monotonic clock and sleep-aware deadlines.

On macOS, ``CLOCK_UPTIME_RAW`` (clock id ``8`` via ``clock_gettime_nsec_np``)
advances strictly while the machine is awake and pauses across system sleep or
lid-close without NTP adjustments. On Linux (where ``time.monotonic`` uses
``CLOCK_MONOTONIC`` and pauses during suspend) or whenever the Darwin native
call is unavailable, this module falls back cleanly to ``time.monotonic()``.
"""

from __future__ import annotations

import ctypes
import math
import sys
import time
from collections.abc import Callable
from functools import lru_cache
from typing import Any

# Darwin <time.h>: CLOCK_UPTIME_RAW = 8 (pauses during macOS sleep/lid-close).
CLOCK_UPTIME_RAW = 8
_NS_PER_SEC = 1_000_000_000.0


@lru_cache(maxsize=1)
def _darwin_clock_gettime_nsec_np() -> Any | None:
    """Resolve Darwin's ``clock_gettime_nsec_np`` once; None when unavailable."""
    for lib_path in ("/usr/lib/libSystem.B.dylib", None):
        try:
            libc = ctypes.CDLL(lib_path)
            fn = libc.clock_gettime_nsec_np
        except (OSError, AttributeError):
            continue
        fn.argtypes = [ctypes.c_int]
        fn.restype = ctypes.c_uint64
        return fn
    return None


def awake_monotonic() -> float:
    """Monotonic seconds that advance only while the host is awake."""
    if sys.platform == "darwin":
        fn = _darwin_clock_gettime_nsec_np()
        if fn is not None:
            try:
                ns = int(fn(CLOCK_UPTIME_RAW))
            except (OSError, ValueError, TypeError):
                ns = 0
            if ns > 0:
                return ns / _NS_PER_SEC
    return time.monotonic()


class SleepAwareDeadline:
    """A deadline measured in awake-only time so host sleep does not trigger false timeouts."""

    def __init__(
        self,
        timeout_seconds: float,
        *,
        clock: Callable[[], float] = awake_monotonic,
    ) -> None:
        timeout = float(timeout_seconds)
        if math.isnan(timeout):
            raise ValueError("timeout_seconds must not be NaN")
        self._clock = clock
        self._timeout = max(0.0, timeout)
        self._started = float(self._clock())
        self._deadline = self._started + self._timeout

    @property
    def timeout_seconds(self) -> float:
        return self._timeout

    @property
    def started(self) -> float:
        return self._started

    @property
    def deadline(self) -> float:
        return self._deadline

    def elapsed(self) -> float:
        """Awake seconds elapsed since this deadline was created."""
        return max(0.0, float(self._clock()) - self._started)

    def remaining(self) -> float:
        """Awake seconds remaining until expiry (never negative)."""
        return max(0.0, self._deadline - float(self._clock()))

    def expired(self) -> bool:
        """Whether the awake timeout budget has been exhausted."""
        return float(self._clock()) >= self._deadline
