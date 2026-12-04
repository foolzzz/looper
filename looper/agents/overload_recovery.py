"""After the control plane gave up its lock because the host was too slow to confirm it, the next start must not
pile the interrupted work back onto the same host at once.

``write`` records, in a small file in the runtime root (not in the database: the exit happens when the database
cannot be trusted), that the previous server exited with ``LossKind.UNCONFIRMED``. The next start reads it once
(``read``). While the host's 1-minute load average per CPU stays at or above ``OVERLOADED_LOAD_PER_CPU``, it
delays resuming the interrupted tasks (``wait_for_recovery``), for at most ``MAX_DELAY_SECONDS``, then tells each
task what was delayed (``note_delay``).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

FILE = "control-plane-exit.json"
# Measured signal: the 1-minute load average divided by the CPU count. At or above 1.0 the run queue is longer
# than the machine can serve, which is where lock health queries began to time out.
OVERLOADED_LOAD_PER_CPU = 1.0
CHECK_INTERVAL_SECONDS = 15.0
# The delay is bounded: a host that never recovers must not keep interrupted work stopped for ever.
MAX_DELAY_SECONDS = 600.0
# A record older than this is not about the exit that led to this start.
STALE_SECONDS = 3600.0


@dataclass(frozen=True)
class ExitRecord:
    kind: str
    at: float  # wall clock, seconds since the epoch
    load_per_cpu: float
    streams_paused_seconds: float = 0.0  # how long run output was not consumed before the exit


def load_per_cpu() -> float:
    """The host's 1-minute load average per CPU (0.0 where the platform has no load average)."""
    try:
        return os.getloadavg()[0] / (os.cpu_count() or 1)
    except OSError:
        return 0.0


def write(runtime_root: Path, kind: str, *, streams_paused_seconds: float = 0.0, now: Callable[[], float] = time.time,
          load: Callable[[], float] = load_per_cpu) -> None:
    """Record the typed exit reason for the next start; a failure is logged, never raised (the server is exiting)."""
    record = {"kind": kind, "at": now(), "load_per_cpu": round(load(), 2),
              "streams_paused_seconds": round(streams_paused_seconds, 1)}
    path = runtime_root / FILE
    try:
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(record), encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        logger.exception("could not record the control plane exit reason")


def read(runtime_root: Path, *, now: Callable[[], float] = time.time) -> ExitRecord | None:
    """The previous server's recorded exit, consumed (the file is removed); None when there is none or it is stale."""
    path = runtime_root / FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        record = ExitRecord(str(raw["kind"]), float(raw["at"]), float(raw["load_per_cpu"]),
                            float(raw.get("streams_paused_seconds", 0.0)))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError):
        logger.warning("ignoring an unreadable control plane exit record")
        record = None
    try:
        path.unlink()
    except OSError:
        pass
    if record is None or now() - record.at > STALE_SECONDS:
        return None
    return record


async def wait_for_recovery(*, load: Callable[[], float] = load_per_cpu,
                            sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
                            clock: Callable[[], float] = time.monotonic) -> tuple[float, bool]:
    """Wait while the host is overloaded, at most ``MAX_DELAY_SECONDS``: (seconds waited, whether it recovered)."""
    started = clock()
    while load() >= OVERLOADED_LOAD_PER_CPU:
        if clock() - started >= MAX_DELAY_SECONDS:
            return clock() - started, False
        await sleep(CHECK_INTERVAL_SECONDS)
    return clock() - started, True


def delay_note(steps: list[str], waited: float, recovered: bool, streams_paused_seconds: float = 0.0) -> str:
    """The sentence an interrupted task's activity shows."""
    listed = ", ".join(steps) if steps else "none was running"
    state = "has recovered" if recovered else "is still overloaded"
    paused = (f" Run output was not read (paused, so no event is dropped) for {streams_paused_seconds:.0f} s "
              "before the exit." if streams_paused_seconds > 0 else "")
    if waited <= 0:
        return (f"The service exited because the host was overloaded and {state}; "
                f"the interrupted steps were resumed at once: {listed}.{paused}")
    return (f"The service exited because the host was overloaded and {state}; "
            f"these steps were delayed by {waited:.0f} s: {listed}.{paused}")
