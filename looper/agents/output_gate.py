"""Run output is not consumed while the control plane cannot confirm its lock.

A degraded lease refuses database writes (``connection.set_read_only``). The consumers of a run's output
(``claude_cli.iter_lines``, which every runtime's event loop reads through, and the keeper client's dispatcher)
persist what they read, and a refused write is logged and dropped, so an event read in that state would be lost
while the run went on. The gate makes them stop reading instead: not reading is not losing, and the pressure goes
back to the producer.

Where the output waits meanwhile, and how much fits:
* a directly started child: the OS pipe (64 KiB) plus the event loop's ``StreamReader`` buffer (2 x its limit);
  when both are full the child blocks in ``write`` until the gate opens. Nothing is dropped.
* a kept run: the keeper process appends everything the child writes to its own log file and the child never
  waits for the server. The client queues at most 64 frames (each at most ``MAX_STREAM_BYTES``); beyond that it
  records only the byte range and re-reads it from the keeper's log after the gate opens. The log is capped
  (``DEFAULT_STDOUT_LIMIT_BYTES``, 512 MiB); past the cap the keeper hands over live chunks through a 64-entry
  queue and blocks the child's pump when it is full. So memory in the server is bounded per run, and no run's
  output is lost however long the degraded state lasts.
"""
from __future__ import annotations

import asyncio
import time

_paused_since: float | None = None
_total_paused = 0.0
_waiters: list[asyncio.Future[None]] = []


def paused() -> bool:
    return _paused_since is not None


def pause() -> None:
    global _paused_since
    if _paused_since is None:
        _paused_since = time.monotonic()


def resume() -> None:
    global _paused_since, _total_paused
    if _paused_since is not None:
        _total_paused += time.monotonic() - _paused_since
        _paused_since = None
    waiters, _waiters[:] = list(_waiters), []
    for waiter in waiters:
        if not waiter.done():
            waiter.set_result(None)


def paused_seconds() -> float:
    """How long output consumption was paused in this process, the pause in progress included."""
    return _total_paused + (time.monotonic() - _paused_since if _paused_since is not None else 0.0)


async def wait_open() -> None:
    """Return at once while the gate is open; otherwise wait until it opens."""
    while _paused_since is not None:
        waiter = asyncio.get_running_loop().create_future()
        _waiters.append(waiter)
        try:
            await waiter
        finally:
            if waiter in _waiters:
                _waiters.remove(waiter)


def reset() -> None:
    """Forget all state (tests)."""
    global _paused_since, _total_paused
    _paused_since, _total_paused = None, 0.0
    resume()
    _total_paused = 0.0
