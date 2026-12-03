"""The one helper for file IO that is called from async code.

On some machines ``open()`` stalls for 0.2-0.5 s (antivirus and indexer scans),
so file IO on the event loop freezes every agent, channel and HTTP request at
once. Code on the loop uses this module instead of ``open()``/``Path.read_text``
and instead of its own ``asyncio.to_thread``. Two decisions shape it:

a) A dedicated, bounded thread pool, not the loop's default executor.
   ``asyncio.to_thread`` shares the default executor with process start-up work
   and everything else; when ``open()`` is slow, a burst of file calls would
   fill it and starve those callers. File IO therefore runs on its own pool of
   ``DEFAULT_WORKERS`` threads (8: file IO is latency-bound, not CPU-bound, so
   a few more threads than cores hide a stalled ``open()``, while the cap keeps
   a stall from spawning unbounded threads and file handles). When all workers
   are busy, calls QUEUE (the pool's queue is unbounded: callers are already
   awaiting, so refusing would only move the failure) and the queue is COUNTED:
   ``stats()`` reports the current and the maximum queue length since start and
   the total time calls waited for a worker, ready for a periodic summary line.

b) Writes to the SAME path are serialized in call order. A per-path
   ``asyncio.Lock`` (FIFO) is held across the threaded operation, so the order
   in which coroutines reach a write is the order in which the writes happen on
   disk. ``write_*``, ``append_text`` and ``unlink`` take it; the message-bus
   journal and the process-tree records rely on this instead of each building
   their own. The lock map holds weak references: an entry exists only while a
   call holds or awaits the lock, so it cannot grow with the number of paths.
   Paths are compared as absolute normalized strings; symlinks and hard links
   are not resolved (that needs IO), so two names of one file are not ordered
   against each other. The locks belong to one event loop; use one helper
   instance per loop.

Reads do NOT take the lock: ``write_*_atomic`` replaces the file in one
``os.replace``, so a read sees the complete old or the complete new content
(never a mix). A read that must observe every write issued before it passes
``ordered=True`` and queues behind them. A plain read racing an ``append_text``
may see a partial appended record.

Cancellation: a call cancelled while its thread is running does not stop the
thread. A write may therefore still land after the caller was cancelled, and
the path lock stays held until the thread finishes, so a later write never
overlaps it. A call cancelled while still queued for a worker is dropped when
it is unordered; an ordered call has already committed to its slot.

``write_*_atomic`` writes a temporary file in the target's directory, fsyncs
it and ``os.replace``s it over the target; a failure leaves the old content and
removes the temporary file. The directory entry itself is not fsynced.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import threading
import time
import weakref
from concurrent.futures import Future as ConcurrentFuture
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, TypeVar

_T = TypeVar("_T")

DEFAULT_WORKERS = 8
THREAD_NAME_PREFIX = "looper-file-io"

PathLike = str | os.PathLike[str]


@dataclass(frozen=True)
class FileIOStats:
    """Counters since the helper was created. ``queued`` is a live value."""

    workers: int
    calls: int
    queued: int
    max_queued: int
    waited_seconds: float

    def as_dict(self) -> dict[str, float | int]:
        return {
            "workers": self.workers,
            "calls": self.calls,
            "queued": self.queued,
            "max_queued": self.max_queued,
            "waited_seconds": self.waited_seconds,
        }


class FileIO:
    """A bounded file-IO thread pool with per-path ordered writes."""

    def __init__(self, workers: int = DEFAULT_WORKERS, thread_name_prefix: str = THREAD_NAME_PREFIX) -> None:
        if workers < 1:
            raise ValueError("workers must be at least 1")
        self._workers = workers
        self._prefix = thread_name_prefix
        self._pool: ThreadPoolExecutor | None = None
        self._mu = threading.Lock()  # guards the pool, the counters and the lock map
        self._locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        self._calls = 0
        self._inflight = 0  # submitted and not finished (queued + running)
        self._max_queued = 0
        self._waited = 0.0

    # -- accounting ---------------------------------------------------------

    def stats(self) -> FileIOStats:
        with self._mu:
            return FileIOStats(
                workers=self._workers,
                calls=self._calls,
                queued=max(0, self._inflight - self._workers),
                max_queued=self._max_queued,
                waited_seconds=self._waited,
            )

    def close(self) -> None:
        """Stop the pool; queued calls still run. A later call starts a new pool."""
        with self._mu:
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=False)

    # -- plumbing -----------------------------------------------------------

    def _submit(self, fn: Callable[..., _T], args: tuple[Any, ...]) -> "asyncio.Future[_T]":
        submitted = time.monotonic()
        with self._mu:
            if self._pool is None:
                self._pool = ThreadPoolExecutor(max_workers=self._workers, thread_name_prefix=self._prefix)
            pool = self._pool
            self._calls += 1
            self._inflight += 1
            self._max_queued = max(self._max_queued, self._inflight - self._workers)

        def work() -> _T:
            started = time.monotonic()
            with self._mu:
                self._waited += started - submitted
            return fn(*args)

        def finished(_: object) -> None:  # also runs for a call cancelled before it started
            with self._mu:
                self._inflight -= 1

        try:
            cf: ConcurrentFuture[_T] = pool.submit(work)
        except BaseException:
            finished(None)
            raise
        cf.add_done_callback(finished)
        return asyncio.wrap_future(cf)

    def _lock_for(self, path: PathLike) -> asyncio.Lock:
        key = os.path.abspath(os.fspath(path))
        with self._mu:
            lock = self._locks.get(key)
            if lock is None:
                lock = self._locks[key] = asyncio.Lock()
            return lock

    async def run(self, fn: Callable[..., _T], *args: Any) -> _T:
        """Run any blocking filesystem call on the pool (unordered)."""
        return await self._submit(fn, args)

    async def run_ordered(self, path: PathLike, fn: Callable[..., _T], *args: Any) -> _T:
        """Run ``fn`` on the pool holding ``path``'s lock: calls for one path run in call order."""
        lock = self._lock_for(path)
        await lock.acquire()
        try:
            fut = self._submit(fn, args)
        except BaseException:
            lock.release()
            raise
        try:
            return await asyncio.shield(fut)
        finally:
            if fut.done():
                lock.release()
            else:
                # Cancelled while the thread runs: keep the path serialized until it ends.
                fut.add_done_callback(_release_after(lock))

    # -- reads --------------------------------------------------------------

    async def read_bytes(self, path: PathLike, *, ordered: bool = False) -> bytes:
        p = Path(path)
        if ordered:
            return await self.run_ordered(p, p.read_bytes)
        return await self.run(p.read_bytes)

    async def read_text(self, path: PathLike, *, encoding: str = "utf-8", errors: str = "strict", ordered: bool = False) -> str:
        return (await self.read_bytes(path, ordered=ordered)).decode(encoding, errors)

    async def read_json(self, path: PathLike, *, ordered: bool = False) -> Any:
        return json.loads(await self.read_bytes(path, ordered=ordered))

    # -- writes (serialized per path) ---------------------------------------

    async def write_bytes_atomic(self, path: PathLike, data: bytes, *, mode: int | None = None, parents: bool = False) -> None:
        """Replace ``path`` with ``data`` all at once.

        ``mode`` defaults to the existing file's mode, else 0o644. ``parents``
        creates missing parent directories.
        """
        p = Path(path)
        payload = bytes(data)
        await self.run_ordered(p, _write_atomic, p, payload, mode, parents)

    async def write_text_atomic(
        self, path: PathLike, text: str, *, encoding: str = "utf-8", mode: int | None = None, parents: bool = False
    ) -> None:
        await self.write_bytes_atomic(path, text.encode(encoding), mode=mode, parents=parents)

    async def write_json_atomic(
        self, path: PathLike, value: Any, *, indent: int | None = None, mode: int | None = None, parents: bool = False
    ) -> None:
        # Serialized on the caller's side before queueing: a later mutation of ``value``
        # cannot tear what is written, and a TypeError surfaces before anything is touched.
        data = json.dumps(value, ensure_ascii=False, indent=indent).encode("utf-8")
        await self.write_bytes_atomic(path, data, mode=mode, parents=parents)

    async def append_text(
        self, path: PathLike, text: str, *, encoding: str = "utf-8", fsync: bool = False, parents: bool = False
    ) -> None:
        """Append ``text`` (no newline translation); ``fsync`` makes it durable before returning."""
        p = Path(path)
        await self.run_ordered(p, _append, p, text.encode(encoding), fsync, parents)

    async def unlink(self, path: PathLike, *, missing_ok: bool = True) -> None:
        p = Path(path)
        await self.run_ordered(p, p.unlink, missing_ok)


def _release_after(lock: asyncio.Lock) -> Callable[["asyncio.Future[Any]"], None]:
    def release(fut: "asyncio.Future[Any]") -> None:
        if not fut.cancelled():
            fut.exception()  # mark retrieved: nobody awaits a cancelled caller's result
        lock.release()

    return release


def _write_atomic(path: Path, data: bytes, mode: int | None, parents: bool) -> None:
    if parents:
        path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        try:
            mode = os.stat(path).st_mode & 0o7777
        except FileNotFoundError:
            mode = 0o644
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), mode)
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _append(path: Path, data: bytes, fsync: bool, parents: bool) -> None:
    if parents:
        path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "ab") as f:
        f.write(data)
        f.flush()
        if fsync:
            os.fsync(f.fileno())


_default = FileIO()

# The process-wide helper. Call sites import these names.
stats = _default.stats
run = _default.run
run_ordered = _default.run_ordered
read_bytes = _default.read_bytes
read_text = _default.read_text
read_json = _default.read_json
write_bytes_atomic = _default.write_bytes_atomic
write_text_atomic = _default.write_text_atomic
write_json_atomic = _default.write_json_atomic
append_text = _default.append_text
unlink = _default.unlink
