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
* the SDK runner channel: its queue grows only by the rest of the model request under way, because the runner turn
  authorizes no new model request while the gate is closed (``RunnerTurn.authorize``). The Codex app-server channel
  reads through ``iter_lines``. The DSH SDK path's reader thread keeps reading, so its queue grows with what that
  process writes during the pause (held in memory, not lost).

Readers that hand events over through an in-memory queue (the SDK runner channel, the Codex app-server channel,
the DSH SDK path) are not paused where they read; the gate holds their writer instead. Every write of run output
goes through ``durable`` (``ClaudeRunRecorder.persist`` and its heartbeat and usage checkpoint, the one funnel
every runtime's consumer calls), which waits for the gate before writing, so a consumer stops taking events from
its queue while the gate is closed. A write already under way when the gate closes fails on its ended or
read-only connection; ``durable`` runs it again once the gate opens (same row key, so it is stored once).
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")

_paused_since: float | None = None
_total_paused = 0.0
_pauses = 0  # how many times the gate has closed: a write that saw this change was under way when it closed
_waiters: list[asyncio.Future[None]] = []


def paused() -> bool:
    return _paused_since is not None


def pause() -> None:
    global _paused_since, _pauses
    if _paused_since is None:
        _paused_since = time.monotonic()
        _pauses += 1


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


def current_pause_seconds() -> float:
    """How long the pause in progress has lasted so far; 0 while the gate is open."""
    return time.monotonic() - _paused_since if _paused_since is not None else 0.0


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


async def durable(write: Callable[[], Awaitable[T]], *,
                  stored_if: type[BaseException] | tuple[type[BaseException], ...] = ()) -> T | None:
    """Run ``write`` (a database write of run output) once the gate is open.

    A write that fails while the gate is closed, or after it closed while the write was under way, failed because
    the degraded state began (its connection was ended or is read-only): it runs again once the gate opens, as
    often as that happens. Any other failure is raised. On a retry, ``stored_if`` (a unique-key conflict of the
    same row) means the earlier attempt reached the server before its connection was ended, so the row is stored
    and ``None`` is returned. The caller is held meanwhile, so what it writes after this stays in order.
    """
    retried = False
    while True:
        await wait_open()
        closes = _pauses
        try:
            return await write()
        except stored_if:
            if retried:
                return None
            raise
        except Exception as exc:
            if _paused_since is None and _pauses == closes:
                raise
            logger.info("a run output write failed as the control plane degraded (%s); retrying once writes "
                        "are allowed again", type(exc).__name__)
            retried = True


def reset() -> None:
    """Forget all state (tests)."""
    global _paused_since, _total_paused, _pauses
    _paused_since, _total_paused, _pauses = None, 0.0, 0
    resume()
    _total_paused = 0.0
