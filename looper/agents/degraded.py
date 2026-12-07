"""The typed degraded state a ``looper serve`` keeps while PostgreSQL cannot be reached at startup.

When the start-up database check fails, serve does not exit: it starts a small HTTP listener backed by the
state this module describes, keeps answering the liveness route, and retries the database with capped
exponential backoff. The state never carries a connection URL or credentials.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

REASON = "database_unreachable"
# Shown verbatim by `looper service status` and `loopercli system health`.
HINT = "the database is not reachable — is its container or server running?"
HEALTH_PATH = "/api/v1/system/health"
BACKOFF_BASE_SECONDS = 1.0
BACKOFF_FACTOR = 2.0
BACKOFF_CAP_SECONDS = 60.0
SUMMARY_INTERVAL_SECONDS = 600.0


def backoff_delay(attempt: int) -> float:
    """The wait before database retry ``attempt`` (1-based): 1, 2, 4, 8, ... capped at 60 s."""
    if attempt < 1:
        raise ValueError("attempt is 1-based")
    return min(BACKOFF_CAP_SECONDS, BACKOFF_BASE_SECONDS * BACKOFF_FACTOR ** (attempt - 1))


@dataclass
class DatabaseDegraded:
    """One degraded episode: what the HTTP layer reports while the database retry loop runs."""

    since: datetime
    clock: Callable[[], float] = time.monotonic
    attempts: int = 0
    last_error_class: str = ""
    _last_summary_at: float | None = field(default=None, init=False, repr=False)
    _started_monotonic: float | None = field(default=None, init=False, repr=False)

    @classmethod
    def begin(cls, *, now: datetime | None = None,
              clock: Callable[[], float] = time.monotonic,
              cause: str = "") -> "DatabaseDegraded":
        started = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        state = cls(since=started, clock=clock)
        state._started_monotonic = clock()
        logger.warning("degraded: database unreachable since %s; %s", started.isoformat(), HINT)
        if cause:
            # The original failure once, redacted: exception class and a phrase with no password, host or URL.
            logger.warning("degraded: first connection failure: %s", cause)
        return state

    def record_failure(self, error_class: str, *, cause: str = "",
                       now_monotonic: float | None = None) -> None:
        """Count one failed retry; log once when the error class changes, plus a summary line at most once per ten
        minutes, never one line per retry. ``cause`` is the redacted phrase from ``self_check``."""
        previous_class = self.last_error_class
        self.attempts += 1
        self.last_error_class = error_class
        moment = self.clock() if now_monotonic is None else now_monotonic
        if self._started_monotonic is None:
            self._started_monotonic = moment
        if previous_class and previous_class != error_class:
            logger.warning("degraded: database failure changed to %s", cause or error_class)
        if self._last_summary_at is None:
            self._last_summary_at = moment
            return
        if moment - self._last_summary_at >= SUMMARY_INTERVAL_SECONDS:
            self._last_summary_at = moment
            logger.warning(
                "degraded: database still unreachable for %d s after %d attempt(s); last error %s",
                int(moment - self._started_monotonic), self.attempts, error_class)

    def recovered(self, *, now: datetime | None = None) -> int:
        """Log the single recovery line and return the episode's length in seconds."""
        moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        seconds = self.duration_seconds(now=moment)
        logger.warning("recovered after %d s and %d database attempt(s)", seconds, self.attempts)
        return seconds

    def duration_seconds(self, *, now: datetime | None = None) -> int:
        moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        return max(0, int((moment - self.since).total_seconds()))

    def health_body(self, *, now: datetime | None = None) -> dict[str, Any]:
        """The liveness response while degraded; no URL, host or credential appears in it."""
        return {
            "state": "degraded",
            "reason": REASON,
            "since": self.since.isoformat(),
            "attempts": self.attempts,
            "last_error_class": self.last_error_class or None,
        }


def _format_duration(seconds: int) -> str:
    """A compact, unambiguous episode length: ``37s``, ``5m03s`` or ``1h02m09s``."""
    minutes, sec = divmod(max(0, seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h{minutes:02d}m{sec:02d}s"
    if minutes:
        return f"{minutes}m{sec:02d}s"
    return f"{sec}s"


def is_degraded_health(body: Any) -> bool:
    """Whether a health response is the typed degraded body rather than the normal liveness projection."""
    return isinstance(body, Mapping) and body.get("state") == "degraded" and body.get("reason") == REASON


def describe_degraded_health(body: Mapping[str, Any], *, now: datetime | None = None) -> list[str]:
    """The operator-facing lines the service status and the CLI print from a degraded health body.

    No URL, host or credential: only the typed reason, the episode length, retry count and error class.
    """
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    since = datetime.fromisoformat(body["since"])
    duration = _format_duration(int((moment - since).total_seconds()))
    attempts = body.get("attempts", 0)
    last_error = body.get("last_error_class")
    return [
        f"degraded ({body.get('reason', REASON)}) for {duration}, since {body['since']}",
        f"{attempts} database connection attempt(s)" + (f"; last error {last_error}" if last_error else ""),
        HINT,
    ]
