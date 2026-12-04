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


_VM_MEMINFO = "MemTotal: 1000 kB\nMemAvailable: {avail} kB\nSwapTotal: {swap_total} kB\nSwapFree: {swap_free} kB\n"


def test_vm_signal_is_parsed_and_unknown_when_fields_are_missing():
    text = _VM_MEMINFO.format(avail=80, swap_total=200, swap_free=50)
    assert ha.vm_ratios_from_meminfo(text) == (0.08, 0.25)
    assert ha.vm_ratios_from_meminfo(_VM_MEMINFO.format(avail=80, swap_total=0, swap_free=0)) == (0.08, None)
    assert ha.vm_ratios_from_meminfo("garbage") == (None, None)


def test_vm_signal_verdict_and_hysteresis():
    def vm(avail, swap=None):
        return Signals(load_per_cpu=0.0, available_memory_ratio=0.9, fenced=False,
                       vm_available_ratio=avail, vm_swap_free_ratio=swap)

    assert verdict(vm(0.09), Lane.USER_TASK, 0, ncpu=NCPU) == Hold(HoldReason.VM_MEMORY)
    assert verdict(vm(0.12), Lane.USER_TASK, 0, ncpu=NCPU) is ADMIT
    assert verdict(vm(0.12), Lane.BACKGROUND, 0, ncpu=NCPU) == Hold(HoldReason.VM_MEMORY)
    # Hysteresis: once held, 12% is still a hold, 16% resumes.
    assert verdict(vm(0.12), Lane.USER_TASK, 0, already_held=True, ncpu=NCPU) == Hold(HoldReason.VM_MEMORY)
    assert verdict(vm(0.16), Lane.USER_TASK, 0, already_held=True, ncpu=NCPU) is ADMIT
    # Exhausted swap holds even while memory looks fine; unknown (None) never holds.
    assert verdict(vm(0.5, 0.02), Lane.USER_TASK, 0, ncpu=NCPU) == Hold(HoldReason.VM_MEMORY)
    assert verdict(vm(None, None), Lane.BACKGROUND, 0, ncpu=NCPU) is ADMIT


def test_vm_source_refreshes_in_background_and_failure_is_unknown():
    calls: list[str] = []
    now = [0.0]
    texts = iter([_VM_MEMINFO.format(avail=100, swap_total=100, swap_free=100), OSError("boom")])

    async def reader(container: str) -> str:
        calls.append(container)
        item = next(texts)
        if isinstance(item, Exception):
            raise item
        return item

    source = ha.VmMemorySource("db-container", reader=reader, clock=lambda: now[0])

    async def run():
        assert await source.read() == (None, None)  # nothing cached yet: unknown, refresh started
        await source.wait_refresh()
        assert await source.read() == (0.1, 1.0)
        now[0] = 29.0
        assert await source.read() == (0.1, 1.0)  # fresh: no new read
        assert calls == ["db-container"]
        now[0] = 31.0
        assert await source.read() == (0.1, 1.0)  # due: old value served, refresh in the background
        await source.wait_refresh()
        assert len(calls) == 2
        assert await source.read() == (None, None)  # the failed refresh left an unknown reading

    asyncio.run(run())


def test_vm_source_stale_reading_is_unknown_and_one_refresh_in_flight():
    now = [0.0]
    release = asyncio.Event
    calls = []

    async def run():
        gate = release()

        async def reader(_c: str) -> str:
            calls.append(1)
            await gate.wait()
            return _VM_MEMINFO.format(avail=100, swap_total=100, swap_free=100)

        source = ha.VmMemorySource("c", reader=reader, clock=lambda: now[0])
        await source.read()
        await source.read()
        await source.read()
        await asyncio.sleep(0)
        assert len(calls) == 1  # one in flight however many starts ask
        gate.set()
        await source.wait_refresh()
        assert await source.read() == (0.1, 1.0)
        now[0] = 61.0  # older than twice the cache window and the refresh is not done: unknown
        gate.clear()
        assert await source.read() == (None, None)

    asyncio.run(run())


def test_vm_source_is_off_unless_configured(monkeypatch):
    monkeypatch.delenv(ha.VM_CONTAINER_ENV, raising=False)
    assert ha.vm_source_from_env() is None
    monkeypatch.setenv(ha.VM_CONTAINER_ENV, "  ")
    assert ha.vm_source_from_env() is None
    monkeypatch.setenv(ha.VM_CONTAINER_ENV, "some-db")
    assert ha.vm_source_from_env().container == "some-db"


def test_observe_counts_a_vm_hold_with_a_fake_reader_and_never_delays(monkeypatch):
    async def reader(_container: str) -> str:
        return _VM_MEMINFO.format(avail=20, swap_total=100, swap_free=100)

    async def host_memory():
        return 0.9

    monkeypatch.setattr(ha, "load_per_cpu", lambda: 0.0)
    monkeypatch.setattr(ha, "spawns_fenced", lambda: False)
    monkeypatch.setattr(ha, "read_available_memory_ratio", host_memory)

    async def run():
        source = ha.VmMemorySource("c", reader=reader)
        gate = HostGate(mode=Mode.OBSERVE, ncpu=NCPU, vm_source=source)
        await source.read()
        await source.wait_refresh()
        async with gate.slot("o1", Lane.USER_TASK):
            pass
        assert gate.snapshot()["would_hold"] == {"vm_memory": 1}
        # Without the source configured the same host never holds.
        plain = HostGate(mode=Mode.OBSERVE, ncpu=NCPU)
        async with plain.slot("o2", Lane.USER_TASK):
            pass
        assert plain.snapshot()["would_hold"] == {}

    asyncio.run(run())


@pytest.mark.parametrize("mode", [Mode.OBSERVE, Mode.ENFORCE])
def test_a_slow_vm_reader_never_delays_a_start(monkeypatch, mode):
    async def host_memory():
        return 0.9

    monkeypatch.setattr(ha, "load_per_cpu", lambda: 0.0)
    monkeypatch.setattr(ha, "spawns_fenced", lambda: False)
    monkeypatch.setattr(ha, "read_available_memory_ratio", host_memory)

    async def run():
        started = asyncio.Event()

        async def slow_reader(_c: str) -> str:
            started.set()
            await asyncio.sleep(30)
            return _VM_MEMINFO.format(avail=100, swap_total=100, swap_free=100)

        source = ha.VmMemorySource("c", reader=slow_reader)
        gate = HostGate(mode=mode, ncpu=NCPU, vm_source=source, check_interval=0.05)
        await asyncio.wait_for(_enter(gate), timeout=2)  # cold cache, reader blocked: the start still goes
        await asyncio.wait_for(started.wait(), timeout=2)  # the reader runs in the background
        await asyncio.wait_for(_enter(gate), timeout=2)  # still blocked, still no wait
        source._refresh_task.cancel()

    async def _enter(gate):
        async with gate.slot("o", Lane.USER_TASK):
            pass

    asyncio.run(run())
