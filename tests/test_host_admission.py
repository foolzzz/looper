"""Pure host-admission decisions: the D4 signal x lane table, hysteresis, one-admit-per-interval and the platform
memory readers. Nothing here starts a process or touches the database."""
from __future__ import annotations

import asyncio
import platform

import pytest

from looper.agents import host_admission as ha
from looper.agents.host_admission import (
    ADMIT,
    Hold,
    HoldReason,
    HostGate,
    Mode,
    Signals,
    memory_ratio_from_meminfo,
    memory_ratio_from_sysctl_level,
    verdict,
)
from looper.agents.lanes import Lane

NCPU = 8


def _signals(*, load=0.1, memory=0.5, fenced=False) -> Signals:
    return Signals(load_per_cpu=load, available_memory_ratio=memory, fenced=fenced)


def test_verdict_table():
    # The control-plane fence wins over every other signal on every lane.
    for lane in Lane:
        assert verdict(_signals(fenced=True), lane, 0, ncpu=NCPU) == Hold(HoldReason.FENCED)

    # Load thresholds: background holds at 0.8, the other lanes only at 1.0.
    assert verdict(_signals(load=0.8, memory=0.9), Lane.BACKGROUND, 0, ncpu=NCPU) == Hold(HoldReason.LOAD)
    assert verdict(_signals(load=0.8, memory=0.9), Lane.USER_TASK, 0, ncpu=NCPU) is ADMIT
    assert verdict(_signals(load=1.0, memory=0.9), Lane.USER_TASK, 0, ncpu=NCPU) == Hold(HoldReason.LOAD)
    assert verdict(_signals(load=1.0, memory=0.9), Lane.INTERACTIVE, 0, ncpu=NCPU) == Hold(HoldReason.LOAD)
    assert verdict(_signals(load=1.0, memory=0.9), Lane.RECOVERY, 0, ncpu=NCPU) == Hold(HoldReason.LOAD)
    # Just under the hold threshold still admits.
    assert verdict(_signals(load=0.79, memory=0.9), Lane.BACKGROUND, 0, ncpu=NCPU) is ADMIT
    assert verdict(_signals(load=0.99, memory=0.9), Lane.USER_TASK, 0, ncpu=NCPU) is ADMIT

    # Memory thresholds: background holds under 15% available, the other lanes under 10%.
    assert verdict(_signals(load=0, memory=0.14), Lane.BACKGROUND, 0, ncpu=NCPU) == Hold(HoldReason.MEMORY)
    assert verdict(_signals(load=0, memory=0.14), Lane.USER_TASK, 0, ncpu=NCPU) is ADMIT
    assert verdict(_signals(load=0, memory=0.09), Lane.USER_TASK, 0, ncpu=NCPU) == Hold(HoldReason.MEMORY)
    # A platform without a memory signal never holds on memory.
    no_memory = Signals(load_per_cpu=0.0, available_memory_ratio=None, fenced=False)
    assert verdict(no_memory, Lane.BACKGROUND, 0, ncpu=NCPU) is ADMIT

    # Concurrency: with 8 CPUs the background cap is 2 and the other lanes' cap is 4.
    assert verdict(_signals(), Lane.BACKGROUND, 1, ncpu=NCPU) is ADMIT
    assert verdict(_signals(), Lane.BACKGROUND, 2, ncpu=NCPU) == Hold(HoldReason.CONCURRENCY)
    assert verdict(_signals(), Lane.USER_TASK, 3, ncpu=NCPU) is ADMIT
    assert verdict(_signals(), Lane.USER_TASK, 4, ncpu=NCPU) == Hold(HoldReason.CONCURRENCY)
    # A two-core host still allows at least two concurrent heavy runs.
    assert ha.concurrency_limit(Lane.BACKGROUND, 2) == 2
    assert ha.concurrency_limit(Lane.USER_TASK, 2) == 2


def test_hysteresis():
    # Once held, the lower resume threshold applies, so a reading sitting between resume and hold cannot flap.
    user_mid = _signals(load=0.9, memory=0.9)
    assert verdict(user_mid, Lane.USER_TASK, 0, already_held=False, ncpu=NCPU) is ADMIT
    assert verdict(user_mid, Lane.USER_TASK, 0, already_held=True, ncpu=NCPU) == Hold(HoldReason.LOAD)
    assert verdict(_signals(load=0.7, memory=0.9), Lane.USER_TASK, 0,
                   already_held=True, ncpu=NCPU) is ADMIT

    background_mid = _signals(load=0.7, memory=0.9)
    assert verdict(background_mid, Lane.BACKGROUND, 0, already_held=False, ncpu=NCPU) is ADMIT
    assert verdict(background_mid, Lane.BACKGROUND, 0, already_held=True, ncpu=NCPU) == Hold(HoldReason.LOAD)
    assert verdict(_signals(load=0.5, memory=0.9), Lane.BACKGROUND, 0,
                   already_held=True, ncpu=NCPU) is ADMIT

    # Memory has its own hysteresis band: 12% available admits a fresh user run but keeps a held one waiting.
    memory_mid = _signals(load=0, memory=0.12)
    assert verdict(memory_mid, Lane.USER_TASK, 0, already_held=False, ncpu=NCPU) is ADMIT
    assert verdict(memory_mid, Lane.USER_TASK, 0, already_held=True, ncpu=NCPU) == Hold(HoldReason.MEMORY)
    assert verdict(_signals(load=0, memory=0.16), Lane.USER_TASK, 0,
                   already_held=True, ncpu=NCPU) is ADMIT


def test_one_admit_per_interval():
    async def run():
        gate = HostGate(mode=Mode.ENFORCE, ncpu=NCPU, check_interval=0.05,
                        signal_reader=lambda: _async(_signals()))
        entered = []

        async def worker(owner):
            async with gate.slot(owner, Lane.USER_TASK):
                entered.append(owner)
                await asyncio.sleep(0.12)  # hold the slot across more than one check interval

        first = asyncio.create_task(worker("one"))
        second = asyncio.create_task(worker("two"))
        await _until(lambda: len(entered) == 1, "the first worker enters")
        # The crowd is not admitted together: the second worker waits for the next check interval.
        assert gate.snapshot()["waiting"]["user_task"] == 1
        await _until(lambda: len(entered) == 2, "the second worker is admitted after the interval")
        await asyncio.gather(first, second)
        assert sorted(entered) == ["one", "two"]

    asyncio.run(run())


def test_observe_never_waits_and_counts_would_holds():
    async def run():
        reads = 0

        async def reader():
            nonlocal reads
            reads += 1
            return _signals(load=5.0, memory=0.01)  # every signal would hold in enforce mode

        gate = HostGate(mode=Mode.OBSERVE, ncpu=NCPU, check_interval=0.05, signal_reader=reader)
        entered = asyncio.Event()

        async def enter():
            async with gate.slot("observe-one", Lane.BACKGROUND):
                entered.set()

        # Bounded entry: if observe mode ever waited like enforce, this fails fast instead of hanging the suite.
        await asyncio.wait_for(enter(), timeout=0.5)
        assert entered.is_set()  # observe mode never delays, regardless of the signals
        assert reads == 1
        snapshot = gate.snapshot()
        assert snapshot["mode"] == "observe"
        assert sum(snapshot["would_hold"].values()) == 1
        assert snapshot["running"] == 0  # nothing was queued or kept in the gate

    asyncio.run(run())


def test_memory_signal_per_platform(monkeypatch, tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(
        "MemTotal:       1000000 kB\n"
        "MemFree:         100000 kB\n"
        "MemAvailable:    250000 kB\n")
    assert memory_ratio_from_meminfo(meminfo.read_text()) == pytest.approx(0.25)
    assert memory_ratio_from_meminfo("MemTotal: 1000 kB\n") is None
    assert memory_ratio_from_meminfo("MemAvailable: 100 kB\n") is None

    assert memory_ratio_from_sysctl_level(100) == 1.0
    assert memory_ratio_from_sysctl_level(0) == 0.0
    assert memory_ratio_from_sysctl_level(42) == pytest.approx(0.42)
    assert memory_ratio_from_sysctl_level(-1) is None
    assert memory_ratio_from_sysctl_level(101) is None

    async def run():
        # Linux: MemAvailable/MemTotal read off the event loop.
        monkeypatch.setattr(platform, "system", lambda: "Linux")
        real_open = open

        def fake_open(path, *args, **kwargs):
            if path == "/proc/meminfo":
                return real_open(meminfo, *args, **kwargs)
            return real_open(path, *args, **kwargs)

        monkeypatch.setattr("builtins.open", fake_open)
        assert await ha.read_available_memory_ratio() == pytest.approx(0.25)

        # macOS: kern.memorystatus_level is a 0-100 percentage supplied by the sysctl runner.
        monkeypatch.setattr(platform, "system", lambda: "Darwin")

        async def runner():
            return "42"

        assert await ha.read_available_memory_ratio(runner=runner) == pytest.approx(0.42)

        async def garbage():
            return "not a number"

        assert await ha.read_available_memory_ratio(runner=garbage) is None

    asyncio.run(run())


async def _async(value):
    return value


async def _until(check, what, timeout=2.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not check():
        assert loop.time() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.01)
