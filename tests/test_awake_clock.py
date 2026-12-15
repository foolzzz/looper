"""Tests for awake-only monotonic clock, SleepAwareDeadline, and Worker clock integration."""

from __future__ import annotations

import math
import sys
import time
from types import SimpleNamespace

import pytest

from looper.agents import awake_clock
from looper.agents.tiers import worker


def test_awake_monotonic_is_monotonic_and_positive() -> None:
    t1 = awake_clock.awake_monotonic()
    time.sleep(0.01)
    t2 = awake_clock.awake_monotonic()
    assert t1 > 0.0
    assert t2 >= t1


def test_darwin_uses_clock_uptime_raw_and_pauses_on_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    # Simulated awake clock frozen at 100.0s across a simulated sleep, then resumes at 100.5s.
    readings = iter([100_000_000_000, 100_000_000_000, 100_500_000_000])

    def fake_clock(clock_id: int) -> int:
        calls.append(clock_id)
        return next(readings)

    monkeypatch.setattr(awake_clock.sys, "platform", "darwin")
    monkeypatch.setattr(awake_clock, "_darwin_clock_gettime_nsec_np", lambda: fake_clock)

    assert awake_clock.awake_monotonic() == pytest.approx(100.0)
    # During sleep, awake clock does not advance.
    assert awake_clock.awake_monotonic() == pytest.approx(100.0)
    assert awake_clock.awake_monotonic() == pytest.approx(100.5)
    assert calls == [awake_clock.CLOCK_UPTIME_RAW] * 3
    assert awake_clock.CLOCK_UPTIME_RAW == 8


def test_non_darwin_falls_back_to_time_monotonic(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(awake_clock.sys, "platform", "linux")
    monkeypatch.setattr(awake_clock.time, "monotonic", lambda: 42.25)
    assert awake_clock.awake_monotonic() == pytest.approx(42.25)


@pytest.mark.parametrize("broken_fn", [
    None,
    lambda _cid: 0,
    lambda _cid: (_ for _ in ()).throw(OSError("unavailable")),
])
def test_darwin_falls_back_when_clock_gettime_unavailable(monkeypatch: pytest.MonkeyPatch, broken_fn) -> None:
    monkeypatch.setattr(awake_clock.sys, "platform", "darwin")
    monkeypatch.setattr(awake_clock, "_darwin_clock_gettime_nsec_np", lambda: broken_fn)
    monkeypatch.setattr(awake_clock.time, "monotonic", lambda: 77.5)
    assert awake_clock.awake_monotonic() == pytest.approx(77.5)


def test_sleep_aware_deadline_tracks_awake_time_only() -> None:
    awake = [1000.0]
    deadline = awake_clock.SleepAwareDeadline(30.0, clock=lambda: awake[0])

    assert deadline.timeout_seconds == 30.0
    assert deadline.elapsed() == pytest.approx(0.0)
    assert deadline.remaining() == pytest.approx(30.0)
    assert not deadline.expired()

    # 10 awake seconds pass.
    awake[0] += 10.0
    assert deadline.elapsed() == pytest.approx(10.0)
    assert deadline.remaining() == pytest.approx(20.0)
    assert not deadline.expired()

    # Host sleeps for hours: awake clock does not move -> remaining budget is untouched.
    assert deadline.remaining() == pytest.approx(20.0)
    assert not deadline.expired()

    # 20 more awake seconds pass -> expires cleanly.
    awake[0] += 20.0
    assert deadline.elapsed() == pytest.approx(30.0)
    assert deadline.remaining() == pytest.approx(0.0)
    assert deadline.expired()

    # Past deadline, remaining stays clamped at 0.0.
    awake[0] += 5.0
    assert deadline.elapsed() == pytest.approx(35.0)
    assert deadline.remaining() == pytest.approx(0.0)
    assert deadline.expired()


def test_sleep_aware_deadline_edge_cases() -> None:
    now = [50.0]
    zero = awake_clock.SleepAwareDeadline(0.0, clock=lambda: now[0])
    assert zero.remaining() == 0.0
    assert zero.expired()

    negative = awake_clock.SleepAwareDeadline(-5.0, clock=lambda: now[0])
    assert negative.timeout_seconds == 0.0
    assert negative.remaining() == 0.0
    assert negative.expired()

    infinite = awake_clock.SleepAwareDeadline(float("inf"), clock=lambda: now[0])
    assert math.isinf(infinite.remaining())
    assert not infinite.expired()

    with pytest.raises(ValueError, match="NaN"):
        awake_clock.SleepAwareDeadline(float("nan"), clock=lambda: now[0])


def test_worker_awake_monotonic_preserves_monkeypatches(monkeypatch: pytest.MonkeyPatch) -> None:
    # Default delegates to awake_monotonic.
    monkeypatch.setattr(worker, "awake_monotonic", lambda: 123.4)
    assert worker._awake_monotonic() == pytest.approx(123.4)

    # Monkeypatching worker.time.monotonic is respected.
    with monkeypatch.context() as patch:
        patch.setattr(worker.time, "monotonic", lambda: 555.0)
        assert worker._awake_monotonic() == pytest.approx(555.0)

    # Monkeypatching worker.time with SimpleNamespace is respected.
    with monkeypatch.context() as patch:
        patch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: 888.0))
        assert worker._awake_monotonic() == pytest.approx(888.0)


@pytest.mark.darwin_kernel
@pytest.mark.skipif(sys.platform != "darwin", reason="macOS native CLOCK_UPTIME_RAW check")
def test_darwin_native_clock_loader_resolves() -> None:
    fn = awake_clock._darwin_clock_gettime_nsec_np()
    assert fn is not None
    assert int(fn(awake_clock.CLOCK_UPTIME_RAW)) > 0
