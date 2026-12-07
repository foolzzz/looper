"""The typed degraded state: capped backoff, one WARNING per state change and a throttled summary."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import pytest

from looper.agents.degraded import (
    BACKOFF_CAP_SECONDS,
    HINT,
    REASON,
    SUMMARY_INTERVAL_SECONDS,
    DatabaseDegraded,
    backoff_delay,
    describe_degraded_health,
    is_degraded_health,
)

SINCE = datetime(2030, 1, 1, tzinfo=timezone.utc)


def test_backoff_doubles_until_the_cap() -> None:
    assert [backoff_delay(attempt) for attempt in range(1, 8)] == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0]
    assert backoff_delay(20) == BACKOFF_CAP_SECONDS == 60.0
    with pytest.raises(ValueError):
        backoff_delay(0)


def test_begin_logs_one_warning_with_the_hint_and_no_connection_detail(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="looper.agents.degraded"):
        state = DatabaseDegraded.begin(now=SINCE, clock=lambda: 0.0)
    message = next(record.getMessage() for record in caplog.records if record.levelno == logging.WARNING)
    assert message.startswith("degraded: database unreachable since 2030-01-01T00:00:00+00:00")
    assert HINT in message
    assert "postgresql" not in message.lower() and "password" not in message.lower()
    assert state.attempts == 0


def test_failures_stay_silent_until_the_ten_minute_summary(caplog: pytest.LogCaptureFixture) -> None:
    moments = iter([0.0, 1.0, 2.0, 599.0, 600.0, 1199.0, 1200.0])
    state = DatabaseDegraded(since=SINCE, clock=lambda: next(moments))
    with caplog.at_level(logging.WARNING, logger="looper.agents.degraded"):
        # A stable error class: only the ten-minute summary emits, never a class-change line.
        for _attempt in range(1, 8):
            state.record_failure("ConnectError")
    summaries = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    # The first failure arms the throttle without a line; one summary each time another ten minutes pass.
    assert len(summaries) == 2
    assert summaries[0].startswith("degraded: database still unreachable for 600 s after 5 attempt(s)")
    assert summaries[1].startswith("degraded: database still unreachable for 1200 s after 7 attempt(s)")
    assert state.attempts == 7 and state.last_error_class == "ConnectError"
    assert SUMMARY_INTERVAL_SECONDS == 600


def test_recovery_logs_one_line_with_the_episode_length(caplog: pytest.LogCaptureFixture) -> None:
    state = DatabaseDegraded(since=SINCE)
    state.record_failure("ConnectError", now_monotonic=0.0)
    state.record_failure("ConnectError", now_monotonic=1.0)
    with caplog.at_level(logging.WARNING, logger="looper.agents.degraded"):
        seconds = state.recovered(now=SINCE + timedelta(seconds=93))
    assert seconds == 93
    lines = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert lines == ["recovered after 93 s and 2 database attempt(s)"]


def test_health_body_carries_only_the_typed_fields() -> None:
    state = DatabaseDegraded(since=SINCE)
    state.record_failure("PostgresConnectionError", now_monotonic=0.0)
    body = state.health_body(now=SINCE + timedelta(seconds=12))
    assert body == {
        "state": "degraded",
        "reason": REASON,
        "since": "2030-01-01T00:00:00+00:00",
        "attempts": 1,
        "last_error_class": "PostgresConnectionError",
    }
    serialized = repr(body)
    assert "postgresql://" not in serialized and "password" not in serialized.lower()


def test_health_body_before_the_first_retry_has_a_null_error_class() -> None:
    state = DatabaseDegraded(since=SINCE)
    assert state.health_body()["last_error_class"] is None
    assert state.duration_seconds(now=SINCE) == 0


def test_describe_degraded_health_prints_the_duration_attempts_hint_and_no_connection_detail() -> None:
    state = DatabaseDegraded(since=SINCE)
    state.record_failure("PostgresConnectionError", now_monotonic=0.0)
    state.record_failure("TimeoutError", now_monotonic=1.0)
    body = state.health_body(now=SINCE + timedelta(seconds=3729))
    assert is_degraded_health(body)
    lines = describe_degraded_health(body, now=SINCE + timedelta(seconds=3729))
    assert lines == [
        "degraded (database_unreachable) for 1h02m09s, since 2030-01-01T00:00:00+00:00",
        "2 database connection attempt(s); last error TimeoutError",
        HINT,
    ]
    assert all("postgresql" not in line.lower() and "password" not in line.lower() for line in lines)


def test_describe_degraded_health_without_a_retry_error() -> None:
    state = DatabaseDegraded(since=SINCE)
    lines = describe_degraded_health(state.health_body(now=SINCE + timedelta(seconds=63)),
                                     now=SINCE + timedelta(seconds=63))
    assert lines[0].startswith("degraded (database_unreachable) for 1m03s, since ")
    assert lines[1] == "0 database connection attempt(s)"


def test_is_degraded_health_rejects_other_bodies() -> None:
    assert not is_degraded_health({"status": "ok", "result": {}})
    assert not is_degraded_health({"state": "degraded"})  # missing the typed reason
    assert not is_degraded_health(None)
    assert is_degraded_health(DatabaseDegraded(since=SINCE).health_body())
