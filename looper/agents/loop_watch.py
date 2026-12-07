"""Diagnose event-loop blocks independently of the event loop itself."""

from __future__ import annotations

import asyncio
import logging
import math
import sys
import threading
import time
import traceback
from collections import Counter, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from os.path import basename
from types import FrameType

from .supervisor import cancel_tasks

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LoopSummary:
    loop_stalls: int = 0
    loop_max_stall_ms: int = 0
    process_stalls: int = 0


# Bounds of the two thresholds. The count threshold cannot go below what the heartbeat can resolve.
MIN_COUNT_SECONDS = 0.1
MAX_STACK_SECONDS = 5.0  # the later stack samples are at 5 s and 15 s
SUMMARY_SECONDS = 60.0
_SUMMARY_TOP = 3  # innermost-frame categories named in one summary line
_CATEGORY_WIDTH = 48


@dataclass(frozen=True)
class LoopWatchConfig:
    """The event-loop watchdog's two thresholds, in seconds.

    A block of at least ``count_seconds`` is counted (no stack) and reported in a summary line once a minute;
    a block of at least ``stack_seconds`` also logs the loop thread's stack.
    """

    stack_seconds: float = 1.0
    count_seconds: float = 0.25

    def __post_init__(self) -> None:
        for name, value in (("stack_seconds", self.stack_seconds), ("count_seconds", self.count_seconds)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"{name} must be a finite number of seconds")
        if not MIN_COUNT_SECONDS <= self.count_seconds <= self.stack_seconds <= MAX_STACK_SECONDS:
            raise ValueError(f"need {MIN_COUNT_SECONDS} <= count_seconds <= stack_seconds <= {MAX_STACK_SECONDS}")


class LoopWatch:
    """A heartbeat task and a daemon observer; start and stop on the loop thread."""

    _INTERVAL = 0.25  # observer tick ceiling; the tick is shorter when the count threshold is small

    def __init__(self, config: LoopWatchConfig = LoopWatchConfig(), *, clock: Callable[[], float] = time.monotonic,
                 frames: Callable[[], Mapping[int, FrameType]] = sys._current_frames,
                 log: Callable[..., None] = logger.warning, summary_seconds: float = SUMMARY_SECONDS) -> None:
        self._config = config
        self._stack_at = (config.stack_seconds, 5.0, 15.0)
        # The heartbeat must wake several times within the count threshold to see a block that long.
        self._beat_interval = min(self._INTERVAL, max(0.02, config.count_seconds / 5))
        # The observer ticks at half the count threshold so it can take a frame sample while a block is under way.
        self._watch_interval = min(self._INTERVAL, config.count_seconds / 2)
        # An observer wake later than this means the whole process was not scheduled (or held the GIL throughout).
        self._pause_seconds = config.count_seconds / 2
        self._summary_seconds = summary_seconds
        self._clock, self._frames, self._log = clock, frames, log
        self._stalls: deque[tuple[float, float]] = deque(maxlen=128)
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._task: asyncio.Task[None] | None = None
        self._loop_thread_id: int | None = None
        self._beat = self._last_wake = self._process_resumed = 0.0
        self._observed_beat = 0.0
        self._stall_start: float | None = None
        self._stack_stage = 0
        self._last_frame: tuple[object, int] | None = None
        self._loop_stalls = self._loop_max_stall_ms = self._process_stalls = 0
        # Blocks of at least ``count_seconds``, for the per-minute summary line.
        self._blocks = self._blocks_max_ms = 0
        self._block_categories: Counter[str] = Counter()
        self._sample: tuple[float, str] | None = None  # (heartbeat time, innermost frame) of the block in progress
        self._summary_at = 0.0

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("the event-loop watchdog has already started")
        loop = asyncio.get_running_loop()
        self._loop_thread_id = threading.get_ident()
        self._beat = self._observed_beat = self._last_wake = self._summary_at = self._clock()
        self._task = loop.create_task(self._heartbeat(), name="looper-loop-heartbeat")
        self._thread = threading.Thread(target=self._watch, name="looper-loop-watch", daemon=True)
        self._thread.start()

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            await cancel_tasks([self._task], raise_errors=True)
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=0.5)

    async def _heartbeat(self) -> None:
        while True:
            self._beat_once()
            await asyncio.sleep(self._beat_interval)

    def _beat_once(self) -> None:
        now = self._clock()
        previous = self._beat
        if now - previous > 1.0:
            with self._lock:
                self._stalls.append((previous, now))
        self._beat = now
        gap = now - previous
        # A gap that overlaps a time the whole process was not scheduled is not a loop block: either the observer
        # already noticed its own late wake, or it is still late now (this beat can run before the observer does).
        observer_late = now - self._last_wake - self._watch_interval > self._pause_seconds
        if gap >= self._config.count_seconds and self._process_resumed <= previous and not observer_late:
            sample = self._sample
            category = sample[1] if sample is not None and sample[0] == previous else "unknown"
            with self._lock:
                self._blocks += 1
                self._blocks_max_ms = max(self._blocks_max_ms, int(gap * 1000))
                self._block_categories[category] += 1

    def _flush_blocks(self, now: float) -> None:
        """One bounded line for the blocks counted since the last one; nothing when there were none."""
        with self._lock:
            count, longest, categories = self._blocks, self._blocks_max_ms, self._block_categories
            window = now - self._summary_at
            self._blocks = self._blocks_max_ms = 0
            self._block_categories = Counter()
            self._summary_at = now
        if not count:
            return
        top = ", ".join(f"{name[:_CATEGORY_WIDTH]}={n}" for name, n in categories.most_common(_SUMMARY_TOP))
        self._log("loop blocks window=%ds count=%d max_ms=%d top=%s", round(window), count, longest, top)

    def _watch(self) -> None:
        while not self._stop.wait(self._watch_interval):
            self._check()

    def _check(self) -> None:
        now = self._clock()
        if now - self._summary_at >= self._summary_seconds:
            self._flush_blocks(now)
        oversleep = now - self._last_wake - self._watch_interval
        self._last_wake = now
        if self._pause_seconds < oversleep <= 1.0:
            # A short pause is not logged, but the gaps it overlaps are not loop blocks.
            self._process_resumed = now
        beat = self._beat
        if oversleep > 1.0:
            with self._lock:
                self._process_stalls += 1
                self._stalls.append((now - oversleep, now))
            self._log("the server process was not scheduled for %.1f s "
                      "(machine overloaded or swapping); not an event-loop block", oversleep)
            # A stale heartbeat cannot identify which thread was blocked while
            # neither thread ran. Diagnose only time after the process resumed.
            self._process_resumed = now
            self._observed_beat = beat
            self._clear_stall()
            return

        if beat != self._observed_beat:
            if self._stall_start is not None:
                duration = beat - self._stall_start
                self._record_max(duration)
                self._log("event loop was blocked for %.1f s", duration)
                self._clear_stall()
            self._observed_beat = beat

        began = max(beat, self._process_resumed)
        duration = now - began
        # Sample as soon as a block is under way (half the count threshold, longer than any idle gap between beats),
        # so the frame is still the blocking one when a 0.25-0.5 s block ends.
        if duration >= self._config.count_seconds / 2 and (self._sample is None or self._sample[0] != beat):
            self._sample = (beat, self._innermost_category())
        if duration <= self._config.stack_seconds:
            return
        if self._stall_start is None:
            self._stall_start = began
            with self._lock:
                self._loop_stalls += 1
        self._record_max(duration)
        if self._stack_stage >= len(self._stack_at) or duration < self._stack_at[self._stack_stage]:
            return
        self._stack_stage += 1
        frame = self._frames().get(self._loop_thread_id)
        try:
            identity = (frame.f_code, frame.f_lineno) if frame is not None else None
            if self._stack_stage > 1 and identity == self._last_frame:
                return
            self._last_frame = identity
            stack = ("".join(traceback.format_stack(frame, limit=40)) if frame is not None
                     else "<loop thread stack unavailable>")
            self._log("event loop blocked for %.1f s so far; loop thread stack:\n%s", duration, stack)
        finally:
            del frame  # Do not retain a running thread's frames between samples.

    def _innermost_category(self) -> str:
        """``file.py:function`` of the loop thread's innermost frame: a cheap hint at what blocked it."""
        frame = self._frames().get(self._loop_thread_id)
        try:
            return f"{basename(frame.f_code.co_filename)}:{frame.f_code.co_name}" if frame is not None else "unknown"
        finally:
            del frame

    def _clear_stall(self) -> None:
        self._stall_start = None
        self._stack_stage = 0
        self._last_frame = None

    def _record_max(self, duration: float) -> None:
        with self._lock:
            self._loop_max_stall_ms = max(self._loop_max_stall_ms, int(duration * 1000))

    def stall_seconds_between(self, started: float, ended: float) -> float:
        """Largest overlapping stall, independent of summary consumption.

        Include stale heartbeats/observer wakes: a query can resume before
        either watchdog callback after the whole process was suspended.
        """
        with self._lock:
            intervals = [*self._stalls, (self._beat, ended), (self._last_wake, ended)]
        return max((max(0.0, min(end, ended) - max(begin, started))
                    for begin, end in intervals if end - begin > 1.0), default=0.0)

    def take_summary(self) -> LoopSummary:
        with self._lock:
            result = LoopSummary(self._loop_stalls, self._loop_max_stall_ms, self._process_stalls)
            self._loop_stalls = self._loop_max_stall_ms = self._process_stalls = 0
            return result
