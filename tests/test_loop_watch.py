"""The server watchdog distinguishes a blocked loop from an unscheduled process."""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
import time

import pytest

from looper.agents.loop_watch import LoopWatch, LoopWatchConfig


def test_blocking_callback_reports_its_stack_and_recovery(caplog):
    caplog.set_level(logging.WARNING)

    def blocking_callback():
        time.sleep(1.5)

    async def run():
        watch = LoopWatch()
        watch.start()
        try:
            asyncio.get_running_loop().call_soon(blocking_callback)
            await asyncio.sleep(1.85)
            summary = watch.take_summary()
            assert summary.loop_stalls == 1
            assert summary.loop_max_stall_ms >= 1400
            assert watch.take_summary().loop_stalls == 0
        finally:
            await watch.stop()
        assert not watch._thread.is_alive()

    asyncio.run(run())
    stacks = [record.message for record in caplog.records if "loop thread stack:" in record.message]
    assert len(stacks) == 1
    assert "blocking_callback" in stacks[0]
    assert len([record for record in caplog.records if "event loop was blocked for" in record.message]) == 1


def test_awaiting_sleep_does_not_report_a_block(caplog):
    caplog.set_level(logging.WARNING)

    async def run():
        watch = LoopWatch()
        watch.start()
        try:
            for _ in range(6):
                await asyncio.sleep(0.25)
            assert watch.take_summary().loop_stalls == 0
        finally:
            await watch.stop()

    asyncio.run(run())
    assert not caplog.records


def test_watchdog_oversleep_suppresses_the_same_loop_interval(monkeypatch):
    now = [100.0]
    messages = []
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)

    async def run():
        watch = LoopWatch(clock=lambda: now[0], log=lambda fmt, *args: messages.append(fmt % args))
        watch._watch_interval = 0.25  # this test steps the observer in 0.25 s
        watch.start()
        try:
            now[0] += 3.0
            watch._check()
            now[0] += 0.25
            watch._check()
            watch._beat = now[0]
            now[0] += 0.25
            watch._check()
            summary = watch.take_summary()
            assert summary.process_stalls == 1
            assert summary.loop_stalls == 0
        finally:
            await watch.stop()

    asyncio.run(run())
    assert messages == [
        "the server process was not scheduled for 2.8 s (machine overloaded or swapping); not an event-loop block"
    ]


def test_escalations_only_log_changed_innermost_frames_and_reset_summary(monkeypatch):
    now = [100.0]
    messages = []
    frame = [sys._getframe()]
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)

    def other_frame():
        return sys._getframe()

    async def run():
        watch = LoopWatch(clock=lambda: now[0], frames=lambda: {threading.get_ident(): frame[0]},
                          log=lambda fmt, *args: messages.append(fmt % args))
        watch._watch_interval = 0.25  # this test steps the observer in 0.25 s
        watch.start()
        try:
            for tick in range(1, 66):
                now[0] = 100.0 + tick * 0.25
                if tick == 60:
                    frame[0] = other_frame()
                watch._check()
            assert len([message for message in messages if "loop thread stack:" in message]) == 2
            watch._beat = now[0]
            now[0] += 0.25
            watch._check()
            assert "event loop was blocked for 16.2 s" == messages[-1]
            summary = watch.take_summary()
            assert summary.loop_stalls == 1
            assert summary.loop_max_stall_ms == 16250
            assert summary.process_stalls == 0
            assert watch.take_summary().loop_max_stall_ms == 0
        finally:
            await watch.stop()

    asyncio.run(run())


def test_query_stall_reading_survives_heartbeat_and_summary_reset(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)

    async def run():
        watch = LoopWatch(clock=lambda: now[0], log=lambda *args: None)
        watch.start()
        try:
            now[0] = 106.0
            # The lease callback can run before the watchdog resumes.
            assert watch.stall_seconds_between(100.0, 106.0) == 6.0
            watch._check()
            await asyncio.sleep(0)  # Update the heartbeat after resuming.
            watch.take_summary()
            assert watch.stall_seconds_between(100.0, 106.0) >= 5.0
            assert watch.stall_seconds_between(106.0, 106.5) == 0.0
        finally:
            await watch.stop()
    asyncio.run(run())


def _summary_lines(messages):
    return [message for message in messages if message.startswith("loop blocks ")]


def test_sub_second_block_is_counted_and_summarised_without_a_stack(caplog):
    caplog.set_level(logging.WARNING)

    def blocking_callback():
        time.sleep(0.3)

    async def run():
        watch = LoopWatch(summary_seconds=0.5)
        watch.start()
        try:
            asyncio.get_running_loop().call_soon(blocking_callback)
            await asyncio.sleep(1.0)
            assert watch.take_summary().loop_stalls == 0  # below the stack threshold: not a stack-level stall
        finally:
            await watch.stop()

    asyncio.run(run())
    messages = [record.message for record in caplog.records]
    lines = _summary_lines(messages)
    assert lines, messages
    # A scheduling hiccup on a loaded runner may add a block; the injected one is always there.
    assert int(lines[0].split("count=")[1].split()[0]) >= 1 and "top=" in lines[0]
    assert int(lines[0].split("max_ms=")[1].split()[0]) >= 250
    assert not [message for message in messages if "loop thread stack:" in message or "was blocked for" in message]


def test_block_above_the_stack_threshold_is_stack_logged_and_counted(caplog):
    caplog.set_level(logging.WARNING)

    def blocking_callback():
        time.sleep(1.2)

    async def run():
        watch = LoopWatch(summary_seconds=0.5)
        watch.start()
        try:
            asyncio.get_running_loop().call_soon(blocking_callback)
            await asyncio.sleep(1.8)
        finally:
            await watch.stop()

    asyncio.run(run())
    messages = [record.message for record in caplog.records]
    stacks = [message for message in messages if "loop thread stack:" in message]
    assert len(stacks) == 1 and "blocking_callback" in stacks[0]
    assert _summary_lines(messages)


def _drive(watch, now, *, gap, beats=1):
    """A loop beat after ``gap`` seconds while the observer thread kept running."""
    for _ in range(beats):
        now[0] += gap
        watch._last_wake = now[0]
        watch._beat_once()


def _advance(watch, now, seconds, *, loop_running):
    """Move the fake clock in observer steps; the loop beats once per step only when it is running."""
    step = watch._watch_interval
    for _ in range(round(seconds / step)):
        now[0] += step
        if loop_running:
            watch._beat_once()
        watch._check()


def test_custom_thresholds_apply(monkeypatch):
    now = [100.0]
    messages = []
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)

    async def run():
        config = LoopWatchConfig(stack_seconds=3.0, count_seconds=0.6)
        watch = LoopWatch(config, clock=lambda: now[0], log=lambda fmt, *args: messages.append(fmt % args))
        watch.start()
        try:
            _drive(watch, now, gap=0.3)  # the default would count this; the custom threshold does not
            _drive(watch, now, gap=0.7)
            _advance(watch, now, 60, loop_running=True)
            assert len(_summary_lines(messages)) == 1 and "count=1 " in messages[-1]
            # 2 s: past the default stack threshold, below the configured one.
            _advance(watch, now, 2.0, loop_running=False)
            assert not [m for m in messages if "loop thread stack:" in m]
            _advance(watch, now, 1.5, loop_running=False)
            assert len([m for m in messages if "loop thread stack:" in m]) == 1
        finally:
            await watch.stop()

    asyncio.run(run())


def test_a_quiet_minute_writes_no_summary_line(monkeypatch):
    now = [100.0]
    messages = []
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)

    async def run():
        watch = LoopWatch(clock=lambda: now[0], log=lambda fmt, *args: messages.append(fmt % args))
        watch.start()
        try:
            for index in range(2500):
                now[0] += 0.05
                watch._beat_once()  # normal wakes, well under the count threshold
                if index % 2 == 0:
                    watch._check()
        finally:
            await watch.stop()

    asyncio.run(run())
    assert now[0] > 200 and messages == []  # more than three summary periods


def test_summary_line_is_bounded_and_resets(monkeypatch):
    now = [100.0]
    messages = []
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)

    async def run():
        watch = LoopWatch(clock=lambda: now[0], log=lambda fmt, *args: messages.append(fmt % args))
        watch.start()
        try:
            for index in range(40):
                watch._sample = (now[0], f"module_{index}_" + "x" * 200 + ".py:function")
                _drive(watch, now, gap=0.4)
            _drive(watch, now, gap=0.9)
            _advance(watch, now, 60, loop_running=True)
            assert len(messages) == 1 and len(messages[0]) < 300
            assert "count=41 " in messages[0] and "max_ms=900 " in messages[0]
            assert messages[0].count("=") <= 4 + 3  # window, count, max_ms, top, and three categories
            _advance(watch, now, 60, loop_running=True)
            assert len(messages) == 1  # the counters were reset
        finally:
            await watch.stop()

    asyncio.run(run())


def test_a_gap_over_a_process_stall_is_not_counted(monkeypatch):
    now = [100.0]
    messages = []
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)

    async def run():
        watch = LoopWatch(clock=lambda: now[0], log=lambda fmt, *args: messages.append(fmt % args))
        watch.start()
        try:
            now[0] += 3.0
            watch._check()  # the observer itself was not scheduled
            now[0] += 0.1
            watch._beat_once()
            now[0] += 60
            watch._check()
            assert _summary_lines(messages) == []
        finally:
            await watch.stop()

    asyncio.run(run())


@pytest.mark.parametrize("kwargs", [
    {"count_seconds": 0.5, "stack_seconds": 0.25},
    {"count_seconds": 0.01},
    {"stack_seconds": 6.0},
    {"stack_seconds": float("nan")},
    {"count_seconds": float("inf"), "stack_seconds": 2.0},
    {"count_seconds": True},
    {"stack_seconds": "1"},
])
def test_bad_thresholds_are_refused(kwargs):
    with pytest.raises(ValueError):
        LoopWatchConfig(**kwargs)


def test_serve_builds_the_watchdog_from_the_ops_thresholds(monkeypatch, tmp_path):
    from dataclasses import replace

    from looper.agents import serve
    from looper.agents.runtimes import ADAPTERS
    from looper.ops_config import OpsConfig

    seen = []

    class Stop(Exception):
        pass

    class Recorder:
        def __init__(self, config):
            seen.append(config)

        def start(self):
            pass

        async def stop(self):
            pass

    async def stop_early(**kwargs):
        raise Stop

    monkeypatch.setattr(serve, "LoopWatch", Recorder)
    monkeypatch.setattr(serve, "_run_agent_system_watched", stop_early)
    ops = replace(OpsConfig(runtime_root=tmp_path, path=tmp_path / "ops/server.toml"),
                  loop_stack_seconds=2.5, loop_count_seconds=0.4, pi_runtime="cli", dsh_runtime="cli")
    # Startup must not swap the process-wide runtime adapters (a leaked unavailable dsh adapter broke other tests).
    monkeypatch.setitem(ADAPTERS, "pi", ADAPTERS["pi"])
    monkeypatch.setitem(ADAPTERS, "dsh", ADAPTERS["dsh"])
    with pytest.raises(Stop):
        asyncio.run(serve._run_agent_system(ops=ops, runtime_root=tmp_path, work_dir=tmp_path, claude_bin="claude",
                                           skip_backup=True))
    assert seen == [LoopWatchConfig(stack_seconds=2.5, count_seconds=0.4)]


def test_a_short_process_pause_is_not_counted_but_a_loop_block_is(monkeypatch):
    now = [100.0]
    messages = []
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)

    async def run():
        watch = LoopWatch(clock=lambda: now[0], log=lambda fmt, *args: messages.append(fmt % args))
        watch.start()
        try:
            # The whole process was not scheduled for 0.5 s; the observer wakes first, then the loop.
            now[0] += 0.5
            watch._check()
            watch._beat_once()
            # Same pause, the loop's beat runs before the observer does.
            now[0] += 0.5
            watch._beat_once()
            watch._check()
            _advance(watch, now, 60, loop_running=True)
            assert _summary_lines(messages) == []
            # The loop thread alone blocked for 0.5 s while the observer kept ticking.
            _advance(watch, now, 0.5, loop_running=False)
            _drive(watch, now, gap=0.05)
            _advance(watch, now, 60, loop_running=True)
            lines = _summary_lines(messages)
            assert len(lines) == 1 and "count=1 " in lines[0]
            assert "was not scheduled" not in " ".join(messages)  # below 1 s: not logged as a process stall
        finally:
            await watch.stop()

    asyncio.run(run())


def test_the_blocking_frame_is_sampled_while_a_short_block_is_under_way(monkeypatch):
    now = [100.0]
    messages = []
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)

    def sample_me():
        return sys._getframe()

    async def run():
        frame = sample_me()
        watch = LoopWatch(clock=lambda: now[0], frames=lambda: {threading.get_ident(): frame},
                          log=lambda fmt, *args: messages.append(fmt % args))
        watch.start()
        try:
            _advance(watch, now, 0.375, loop_running=False)  # a 0.3 s block seen on observer ticks
            _drive(watch, now, gap=0.0)
            _advance(watch, now, 60, loop_running=True)
            lines = _summary_lines(messages)
            assert len(lines) == 1 and "top=test_loop_watch.py:sample_me=1" in lines[0]
        finally:
            await watch.stop()

    asyncio.run(run())
