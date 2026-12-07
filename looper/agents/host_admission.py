"""Host-level admission for heavy work: keep Worker/Reviewer starts, acceptance checks and wait commands off an
overloaded machine.

It deliberately sits *before* the account slot (``admission.slot``) and never gates a Manager or Planner turn, a
consult, the processor or the routing loop: those must keep making decisions and draining messages even when the
host cannot start another heavy process. An unstarted run that waits here does not hold a service drain
(``waiting``), so stopping the service takes effect immediately.

Three modes, default off (``engine.host_admission.mode``):

- ``off``: no host signal is read and nothing is written; every entry point is byte-identical to before;
- ``observe``: each entry reads the signals once, records what it *would* hold (a counter plus one log line) and
  starts at once — nothing is ever delayed;
- ``enforce``: heavy work queues here. Background work gives up after a bounded wait with the typed
  ``host_overloaded`` reason; a user task is never failed automatically — after the attention window it asks for the
  operator, who can release it manually.

The verdict is a pure function of the host signals, the lane and the current count, so the thresholds (including
their hysteresis) are tested without any process or clock.
"""

from __future__ import annotations

import asyncio
import logging
import os
import platform
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum

from .lanes import Lane
from .overload_recovery import load_per_cpu
from .proc_tree import spawns_fenced

logger = logging.getLogger(__name__)

SETTING_KEY = "engine.host_admission.mode"
# Same cadence as the control-plane recovery loop: load averages move slowly, so a 15 s recheck is enough.
CHECK_INTERVAL_SECONDS = 15.0
# A background waiter gains one priority step every 5 minutes, mirroring account admission's aging.
AGING_SECONDS = 300.0
# Background/scheduled work stops waiting and fails with a typed reason after 30 minutes.
BACKGROUND_MAX_WAIT_SECONDS = 1800.0
# A user task is never failed: after 10 minutes it asks for the operator, who can still release it.
USER_ATTENTION_SECONDS = 600.0
# Only one heavy start per check interval; the load average lags, so admitting a crowd at once would overshoot.
ADMIT_ONE_PER_INTERVAL = True


class Mode(StrEnum):
    OFF = "off"
    OBSERVE = "observe"
    ENFORCE = "enforce"


class HoldReason(StrEnum):
    LOAD = "load"
    MEMORY = "memory"
    VM_MEMORY = "vm_memory"
    FENCED = "fenced"
    CONCURRENCY = "concurrency"


@dataclass(frozen=True)
class Signals:
    """One reading of the host. ``available_memory_ratio`` is None on a platform whose memory signal cannot be read,
    in which case memory never holds."""

    load_per_cpu: float
    available_memory_ratio: float | None
    fenced: bool
    # Optional container-VM readings (None = source not configured or unknown); they never hold on their own.
    vm_available_ratio: float | None = None
    vm_swap_free_ratio: float | None = None


@dataclass(frozen=True)
class Hold:
    reason: HoldReason


# A shared sentinel: the verdict admits the run.
ADMIT = object()

HostVerdict = object | Hold

# (hold threshold, resume threshold) per lane. Resume is lower than hold: hysteresis stops flapping at the boundary.
_LOAD_THRESHOLDS: dict[Lane, tuple[float, float]] = {
    Lane.INTERACTIVE: (1.0, 0.8),
    Lane.USER_TASK: (1.0, 0.8),
    Lane.RECOVERY: (1.0, 0.8),
    Lane.BACKGROUND: (0.8, 0.6),
}
# Fraction of memory still available; hold below the first value, only resume above the second.
_MEMORY_THRESHOLDS: dict[Lane, tuple[float, float]] = {
    Lane.INTERACTIVE: (0.10, 0.15),
    Lane.USER_TASK: (0.10, 0.15),
    Lane.RECOVERY: (0.10, 0.15),
    Lane.BACKGROUND: (0.15, 0.20),
}
# Same shape for the optional container-VM source: hold below the first value, resume above the second.
_VM_MEMORY_THRESHOLDS: dict[Lane, tuple[float, float]] = {
    Lane.INTERACTIVE: (0.10, 0.15),
    Lane.USER_TASK: (0.10, 0.15),
    Lane.RECOVERY: (0.10, 0.15),
    Lane.BACKGROUND: (0.15, 0.20),
}
_VM_SWAP_THRESHOLDS: dict[Lane, tuple[float, float]] = {
    Lane.INTERACTIVE: (0.05, 0.10),
    Lane.USER_TASK: (0.05, 0.10),
    Lane.RECOVERY: (0.05, 0.10),
    Lane.BACKGROUND: (0.10, 0.15),
}


def concurrency_limit(lane: Lane, ncpu: int) -> int:
    """How many heavy runs may run at once on this host for the lane."""
    if lane is Lane.BACKGROUND:
        return max(2, ncpu // 4)
    return max(2, ncpu // 2)


def verdict(signals: Signals, lane: Lane, active_heavy: int, *, already_held: bool = False,
            ncpu: int | None = None) -> HostVerdict:
    """The pure admission decision. When ``already_held`` the lower resume thresholds apply (hysteresis).

    The control-plane fence always wins: while the lock is lost or uncertain, no heavy process may start.
    """
    if signals.fenced:
        return Hold(HoldReason.FENCED)
    ncpu = ncpu or (os.cpu_count() or 1)
    hold_load, resume_load = _LOAD_THRESHOLDS[lane]
    if signals.load_per_cpu >= (resume_load if already_held else hold_load):
        return Hold(HoldReason.LOAD)
    if signals.available_memory_ratio is not None:
        hold_mem, resume_mem = _MEMORY_THRESHOLDS[lane]
        if signals.available_memory_ratio < (resume_mem if already_held else hold_mem):
            return Hold(HoldReason.MEMORY)
    for value, table in ((signals.vm_available_ratio, _VM_MEMORY_THRESHOLDS),
                         (signals.vm_swap_free_ratio, _VM_SWAP_THRESHOLDS)):
        if value is not None:
            hold_vm, resume_vm = table[lane]
            if value < (resume_vm if already_held else hold_vm):
                return Hold(HoldReason.VM_MEMORY)
    if active_heavy >= concurrency_limit(lane, ncpu):
        return Hold(HoldReason.CONCURRENCY)
    return ADMIT


def memory_ratio_from_meminfo(text: str) -> float | None:
    """Linux ``/proc/meminfo``: MemAvailable as a fraction of MemTotal; None when a field is missing or invalid."""
    values: dict[str, int] = {}
    for line in text.splitlines():
        name, _, rest = line.partition(":")
        rest = rest.strip().split()
        if rest and rest[0].isdigit():
            values[name] = int(rest[0])  # kB
    total = values.get("MemTotal")
    available = values.get("MemAvailable")
    if not total or available is None:
        return None
    return max(0.0, min(1.0, available / total))


def memory_ratio_from_sysctl_level(level: int) -> float | None:
    """macOS ``kern.memorystatus_level`` is a 0-100 availability percentage (100 = plenty of free memory)."""
    if not 0 <= level <= 100:
        return None
    return level / 100.0


def vm_ratios_from_meminfo(text: str) -> tuple[float | None, float | None]:
    """(MemAvailable/MemTotal, SwapFree/SwapTotal) from a ``/proc/meminfo`` text; a missing field or no swap is None."""
    values: dict[str, int] = {}
    for line in text.splitlines():
        name, _, rest = line.partition(":")
        rest = rest.strip().split()
        if rest and rest[0].isdigit():
            values[name] = int(rest[0])
    memory = memory_ratio_from_meminfo(text)
    swap_total, swap_free = values.get("SwapTotal"), values.get("SwapFree")
    swap = None if not swap_total or swap_free is None else max(0.0, min(1.0, swap_free / swap_total))
    return memory, swap


VM_CONTAINER_ENV = "LOOPER_HOST_ADMISSION_VM_CONTAINER"
VM_CACHE_SECONDS = 30.0
VM_READ_TIMEOUT_SECONDS = 5.0


async def _docker_meminfo(container: str) -> str:
    """``/proc/meminfo`` as seen from inside a running container, which is the container VM's own view."""
    process = await asyncio.create_subprocess_exec(
        "docker", "exec", container, "cat", "/proc/meminfo",
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        async with asyncio.timeout(VM_READ_TIMEOUT_SECONDS):
            stdout, _ = await process.communicate()
    except BaseException:
        if process.returncode is None:
            process.kill()
            await process.wait()
        raise
    if process.returncode != 0:
        raise OSError(f"docker exec exited {process.returncode}")
    return stdout.decode()


class VmMemorySource:
    """Optional, default-off container-VM memory reader.

    The reading is refreshed by a bounded background task (one in flight, started lazily, re-run once the cached
    value is ``cache_seconds`` old); ``read`` only looks at the cache and never waits for the reader. A missing,
    failed or stale (older than twice ``cache_seconds``) reading is "unknown" (both None), never an error."""

    def __init__(self, container: str, *, reader: Callable[[str], Awaitable[str]] = _docker_meminfo,
                 clock: Callable[[], float] = time.monotonic, cache_seconds: float = VM_CACHE_SECONDS) -> None:
        self.container = container
        self._reader = reader
        self._clock = clock
        self._cache_seconds = cache_seconds
        self._cached: tuple[float, tuple[float | None, float | None]] | None = None
        self._refresh_task: asyncio.Task[None] | None = None

    def cached(self) -> tuple[float | None, float | None]:
        """The cached reading, or (None, None) when there is none or it is stale; never waits."""
        if self._cached is None or self._clock() - self._cached[0] >= 2 * self._cache_seconds:
            return (None, None)
        return self._cached[1]

    async def read(self) -> tuple[float | None, float | None]:
        """Return the cache at once; start a background refresh when the cache is missing or due."""
        if (self._cached is None or self._clock() - self._cached[0] >= self._cache_seconds) and (
                self._refresh_task is None or self._refresh_task.done()):
            self._refresh_task = asyncio.ensure_future(self._refresh())
        return self.cached()

    async def wait_refresh(self) -> None:
        """Wait for the refresh in flight, if any (tests and shutdown only; the start path never calls this)."""
        task = self._refresh_task
        if task is not None:
            await asyncio.shield(task)

    async def _refresh(self) -> None:
        try:
            ratios = vm_ratios_from_meminfo(await self._reader(self.container))
        except Exception:  # unknown, including a timeout
            logger.warning("could not read the container VM memory signal", exc_info=True)
            ratios = (None, None)
        self._cached = (self._clock(), ratios)


def vm_source_from_env() -> VmMemorySource | None:
    name = os.environ.get(VM_CONTAINER_ENV, "").strip()
    return VmMemorySource(name) if name else None


async def read_available_memory_ratio(*, runner: Callable[[], Awaitable[str]] | None = None) -> float | None:
    """Read the platform memory signal off the event loop; None where the platform exposes none or the read fails.

    ``runner`` overrides the subprocess used on macOS (tests inject it); the Linux path only reads ``/proc/meminfo``.
    """
    system = platform.system()
    try:
        if system == "Linux":
            def _read() -> str:
                with open("/proc/meminfo", encoding="utf-8") as handle:
                    return handle.read()

            return memory_ratio_from_meminfo(await asyncio.to_thread(_read))
        if system == "Darwin":
            async def _sysctl() -> str:
                if runner is not None:
                    return await runner()
                process = await asyncio.create_subprocess_exec(
                    "sysctl", "-n", "kern.memorystatus_level",
                    stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL)
                stdout, _ = await process.communicate()
                return stdout.decode().strip()

            raw = await _sysctl()
            return memory_ratio_from_sysctl_level(int(raw)) if raw.lstrip("-").isdigit() else None
    except (OSError, ValueError):
        logger.warning("could not read the host memory signal", exc_info=True)
    return None


class HostAdmissionExpired(RuntimeError):
    """A background waiter reached its bounded wait without the host recovering."""

    def __init__(self, reason: HoldReason) -> None:
        super().__init__(f"the host stayed overloaded ({reason.value}); the heavy run gave up its wait")
        self.reason = reason


@dataclass
class _Waiter:
    owner: str
    lane: Lane
    arrived: float
    on_wait: Callable[[str], Awaitable[None]] | None
    on_attention: Callable[[HoldReason], Awaitable[None]] | None
    draining: Callable[[], bool] | None
    context: dict | None = None
    held: bool = False
    attention_told: bool = False
    last_message: str | None = None
    granted: bool = False


class HostGate:
    """The in-process gate. One per server; all state is in memory (the host signals are not durable facts).

    The timing bounds are constructor parameters so tests can shrink the 15 s cadence and the long waits without
    monkeypatching module constants; production uses the module-level defaults.
    """

    def __init__(self, *, mode: Mode = Mode.OFF, ncpu: int | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 signal_reader: Callable[[], Awaitable[Signals]] | None = None,
                 vm_source: VmMemorySource | None = None,
                 check_interval: float = CHECK_INTERVAL_SECONDS,
                 aging_seconds: float = AGING_SECONDS,
                 background_max_wait: float = BACKGROUND_MAX_WAIT_SECONDS,
                 user_attention_after: float = USER_ATTENTION_SECONDS) -> None:
        self._mode = mode
        self._ncpu = ncpu or (os.cpu_count() or 1)
        self._clock = clock
        self._signal_reader = signal_reader
        self._vm_source = vm_source
        self._check_interval = check_interval
        self._aging_seconds = aging_seconds
        self._background_max_wait = background_max_wait
        self._user_attention_after = user_attention_after
        self._cond = asyncio.Condition()
        self.waiters: list[_Waiter] = []
        self.running: set[str] = set()
        self._last_admit_at: float | None = None
        # Observation counters: would-hold counts drive the observe-mode calibration before enforcing.
        self._would_hold: dict[str, int] = {}
        self._expired = 0
        self._attention = 0
        # User-task waiters that have waited long enough to ask for the operator
        # (owner -> reason, wall-clock moment the ask was raised, caller context).
        self._attention_items: dict[str, tuple[HoldReason, datetime, dict]] = {}

    def _effective_lane(self, lane: Lane, waited_seconds: float) -> Lane:
        """Background waiters age toward user-task priority, exactly like account admission."""
        if lane is Lane.BACKGROUND:
            return Lane(max(Lane.USER_TASK, lane - int(max(0.0, waited_seconds) // self._aging_seconds)))
        return lane

    # --- mode / configuration -------------------------------------------------------------------------------
    @property
    def mode(self) -> Mode:
        return self._mode

    async def set_mode(self, mode: Mode) -> None:
        async with self._cond:
            self._mode = mode
            self._cond.notify_all()

    def configure_vm_source(self, source: VmMemorySource | None) -> None:
        self._vm_source = source

    def configure_signals(self, reader: Callable[[], Awaitable[Signals]] | None) -> None:
        self._signal_reader = reader

    async def _read_signals(self) -> Signals:
        if self._signal_reader is not None:
            return await self._signal_reader()
        memory = await read_available_memory_ratio()
        vm_available = vm_swap = None
        if self._vm_source is not None:
            vm_available, vm_swap = await self._vm_source.read()
        return Signals(load_per_cpu=load_per_cpu(), available_memory_ratio=memory, fenced=spawns_fenced(),
                       vm_available_ratio=vm_available, vm_swap_free_ratio=vm_swap)

    # --- observation ----------------------------------------------------------------------------------------
    def _count_would_hold(self, reason: HoldReason, lane: Lane) -> None:
        key = reason.value
        self._would_hold[key] = self._would_hold.get(key, 0) + 1

    async def _observe(self, owner: str, lane: Lane) -> None:
        """Observe mode: read once, count and log what enforce mode would hold, then let the run start at once."""
        try:
            signals = await self._read_signals()
            result = verdict(signals, lane, len(self.running), ncpu=self._ncpu)
            if isinstance(result, Hold):
                self._count_would_hold(result.reason, lane)
                logger.info(
                    "host admission observe: would hold %s lane=%s reason=%s load_per_cpu=%.2f mem=%s vm_mem=%s "
                    "vm_swap=%s fenced=%s",
                    owner, lane.name.lower(), result.reason.value, signals.load_per_cpu,
                    "n/a" if signals.available_memory_ratio is None else f"{signals.available_memory_ratio:.2f}",
                    "n/a" if signals.vm_available_ratio is None else f"{signals.vm_available_ratio:.2f}",
                    "n/a" if signals.vm_swap_free_ratio is None else f"{signals.vm_swap_free_ratio:.2f}",
                    signals.fenced)
        except Exception:
            # Observation must never change the run's path; a failed reading is logged only.
            logger.exception("host admission observe: could not read the host signals")

    # --- the entry point ------------------------------------------------------------------------------------
    @asynccontextmanager
    async def slot(self, owner: str, lane: Lane, *,
                   on_wait: Callable[[str], Awaitable[None]] | None = None,
                   on_attention: Callable[[HoldReason], Awaitable[None]] | None = None,
                   draining: Callable[[], bool] | None = None,
                   context: dict | None = None):
        if self._mode is Mode.OFF:
            yield
            return
        if self._mode is Mode.OBSERVE:
            await self._observe(owner, lane)
            yield
            return
        await self._wait(owner, lane, on_wait, on_attention, draining, context)
        try:
            yield
        finally:
            async with self._cond:
                self.running.discard(owner)
                self._cond.notify_all()

    async def _wait(self, owner: str, lane: Lane, on_wait, on_attention, draining, context) -> None:
        waiter: _Waiter | None = None
        try:
            async with self._cond:
                waiter = _Waiter(owner, lane, self._clock(),
                                 on_wait, on_attention, draining, context)
                self.waiters.append(waiter)
            while not waiter.granted:
                # Signals do blocking/threaded reads; take them outside the condition so other waiters can move.
                signals = await self._read_signals()
                async with self._cond:
                    if waiter.granted:
                        break
                    now = self._clock()
                    waited = now - waiter.arrived
                    if lane is Lane.BACKGROUND and waited >= self._background_max_wait:
                        self.waiters.remove(waiter)
                        self._attention_items.pop(owner, None)
                        self._expired += 1
                        reason = self._current_reason(signals, waiter)
                        self._cond.notify_all()
                        raise HostAdmissionExpired(reason)
                    if lane is not Lane.BACKGROUND and waited >= self._user_attention_after \
                            and not waiter.attention_told:
                        waiter.attention_told = True
                        self._attention += 1
                        reason = self._current_reason(signals, waiter)
                        self._attention_items[owner] = (
                            reason, datetime.now(timezone.utc), dict(waiter.context or {}))
                        if on_attention is not None:
                            asyncio.create_task(_safe_callback(on_attention, reason))
                    self._pump(signals, now)
                    if waiter.granted:
                        break
                try:
                    async with self._cond:
                        # A grant (or an operator release) that landed while the lock was free must not cost a full
                        # interval: re-check before sleeping. asyncio.timeout avoids wait_for's 3.11 race where a
                        # cancellation arriving with a condition notification can be swallowed.
                        if waiter.granted:
                            break
                        async with asyncio.timeout(self._check_interval):
                            await self._cond.wait()
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            # A stop while waiting takes effect at once: leave no waiter or running slot behind.
            async with self._cond:
                if waiter is not None and waiter in self.waiters:
                    self.waiters.remove(waiter)
                self._attention_items.pop(owner, None)
                self.running.discard(owner)
                self._cond.notify_all()
            raise

    def _current_reason(self, signals: Signals, waiter: _Waiter) -> HoldReason:
        result = verdict(signals, waiter.lane, len(self.running),
                         already_held=waiter.held, ncpu=self._ncpu)
        return result.reason if isinstance(result, Hold) else HoldReason.LOAD

    def _pump(self, signals: Signals, now: float) -> None:
        """Grant at most one eligible waiter per check interval, oldest/highest-priority first."""
        pending = [w for w in self.waiters if not w.granted]
        if not pending:
            return
        # A drain in progress never starts new heavy work; the waiters stay but do not hold the drain.
        eligible = [w for w in pending if not (w.draining and w.draining())]
        if not eligible:
            return
        if ADMIT_ONE_PER_INTERVAL and self._last_admit_at is not None \
                and now - self._last_admit_at < self._check_interval:
            return
        eligible.sort(key=lambda w: (self._effective_lane(w.lane, now - w.arrived).value, w.arrived))
        for waiter in eligible:
            result = verdict(signals, waiter.lane, len(self.running),
                             already_held=waiter.held, ncpu=self._ncpu)
            if isinstance(result, Hold):
                if not waiter.held:
                    waiter.held = True
                    self._notify(waiter, result.reason)
                continue
            waiter.held = False
            if not ADMIT_ONE_PER_INTERVAL or self._last_admit_at is None \
                    or now - self._last_admit_at >= self._check_interval:
                self._grant(waiter, now)
                return

    def _grant(self, waiter: _Waiter, now: float) -> None:
        waiter.granted = True
        self.waiters.remove(waiter)
        self._attention_items.pop(waiter.owner, None)
        self.running.add(waiter.owner)
        self._last_admit_at = now
        self._cond.notify_all()

    def _notify(self, waiter: _Waiter, reason: HoldReason) -> None:
        if waiter.on_wait is None:
            return
        message = (f"Waits for the host to recover (reason={reason.value}, "
                   f"{len(self.running)} heavy runs active)")
        if message != waiter.last_message:
            waiter.last_message = message
            asyncio.create_task(_safe_callback(waiter.on_wait, message))

    async def release(self, owner: str) -> bool:
        """Operator override: admit one waiting owner immediately, bypassing the signals. False if it is not waiting."""
        async with self._cond:
            waiter = next((w for w in self.waiters if w.owner == owner and not w.granted), None)
            if waiter is None:
                return False
            self._grant(waiter, self._clock())
            return True

    def waiting(self, owner: str) -> bool:
        """An unstarted run waiting for the host does not hold a service drain."""
        return any(w.owner == owner and not w.granted for w in self.waiters)

    def attention_items(self) -> list[dict]:
        """The user-task waiters that have asked for the operator; empty when the gate is off or none is waiting."""
        return [{"owner": owner, "reason": reason.value, "since": since, **context}
                for owner, (reason, since, context)
                in sorted(self._attention_items.items(), key=lambda item: item[1][1])]

    def snapshot(self) -> dict:
        waiting_by_lane = {lane.name.lower(): 0 for lane in Lane}
        for waiter in self.waiters:
            waiting_by_lane[waiter.lane.name.lower()] += 1
        return {
            "mode": self._mode.value,
            "ncpu": self._ncpu,
            "running": len(self.running),
            "waiting": waiting_by_lane,
            "would_hold": dict(self._would_hold),
            "expired": self._expired,
            "attention": self._attention,
            "thresholds": {
                "load": {lane.name.lower(): _LOAD_THRESHOLDS[lane] for lane in Lane},
                "memory": {lane.name.lower(): _MEMORY_THRESHOLDS[lane] for lane in Lane},
                "concurrency": {lane.name.lower(): concurrency_limit(lane, self._ncpu) for lane in Lane},
            },
        }


async def _safe_callback(callback: Callable[..., Awaitable[None]], *args) -> None:
    try:
        await callback(*args)
    except Exception:
        logger.exception("host admission callback failed")


_gate = HostGate()


def enabled() -> bool:
    return _gate.mode is not Mode.OFF


def mode() -> Mode:
    return _gate.mode


async def initialize() -> None:
    from ..db import system_settings

    _gate.configure_vm_source(vm_source_from_env())

    try:
        raw = (await system_settings.get_settings([SETTING_KEY])).get(SETTING_KEY)
    except Exception:
        logger.exception("could not load the host admission setting; staying off")
        await _gate.set_mode(Mode.OFF)
        return
    try:
        await _gate.set_mode(Mode.OFF if raw is None else Mode(raw))
    except ValueError:
        logger.warning("unknown host admission mode %r; staying off", raw)
        await _gate.set_mode(Mode.OFF)


async def set_mode(value: Mode) -> None:
    await _gate.set_mode(value)


def configure_signals(reader: Callable[[], Awaitable[Signals]] | None) -> None:
    _gate.configure_signals(reader)


def reset_for_tests(mode: Mode = Mode.OFF, *, ncpu: int | None = None,
                    clock: Callable[[], float] = time.monotonic,
                    signal_reader: Callable[[], Awaitable[Signals]] | None = None,
                    vm_source: VmMemorySource | None = None,
                    check_interval: float = CHECK_INTERVAL_SECONDS,
                    aging_seconds: float = AGING_SECONDS,
                    background_max_wait: float = BACKGROUND_MAX_WAIT_SECONDS,
                    user_attention_after: float = USER_ATTENTION_SECONDS) -> None:
    """Replace the process gate with a fresh one; module-level wrappers always reach the current instance."""
    global _gate
    _gate = HostGate(mode=mode, ncpu=ncpu, clock=clock, signal_reader=signal_reader,
                     vm_source=vm_source, check_interval=check_interval, aging_seconds=aging_seconds,
                     background_max_wait=background_max_wait,
                     user_attention_after=user_attention_after)


@asynccontextmanager
async def slot(owner: str, lane: Lane, *, on_wait=None, on_attention=None, draining=None, context=None):
    async with _gate.slot(owner, lane, on_wait=on_wait, on_attention=on_attention,
                          draining=draining, context=context):
        yield


async def release(owner: str) -> bool:
    return await _gate.release(owner)


def waiting(owner: str) -> bool:
    return _gate.waiting(owner)


def attention_items() -> list[dict]:
    return _gate.attention_items()


def snapshot() -> dict:
    return _gate.snapshot()
