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
removes the temporary file. The directory entry itself is not fsynced. Replacing
an existing file keeps its permission bits AND its owner and group: when the
owner differs from the process's and ``fchown`` is refused, the write fails with
``FilePermissionError`` (the old content stays) instead of silently handing the
file to another user.

Reads are bounded: ``read_*`` take ``max_bytes`` (default ``DEFAULT_MAX_READ_BYTES``,
``None`` disables it) and raise ``FileTooLargeError`` instead of loading a huge
file into memory.

Errors are typed at the helper boundary: an ``OSError`` raised on the pool is
re-raised as ``FileNotFound``, ``FilePermissionError``, ``FileTooLargeError`` or
``FileIOFailure`` (all ``FileIOError``). The first two also subclass the builtin
``FileNotFoundError`` / ``PermissionError``, so existing ``except`` clauses keep
working; the original exception is the ``__cause__``. Non-OS errors pass through.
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

# A read larger than this raises FileTooLargeError. 64 MiB is far above any state,
# journal or config file Looper reads on the loop, and small enough that a stray
# huge file cannot take the process's memory.
DEFAULT_MAX_READ_BYTES = 64 * 1024 * 1024

PathLike = str | os.PathLike[str]


class FileIOError(OSError):
    """Base of the helper's typed errors. ``path`` is the file concerned, if known."""

    path: str | None = None


class FileNotFound(FileIOError, FileNotFoundError):
    """The file (or a parent directory) does not exist."""


class FilePermissionError(FileIOError, PermissionError):
    """Access was denied, or the file's owner could not be preserved."""


class FileTooLargeError(FileIOError):
    """A read exceeded ``max_bytes``."""

    def __init__(self, path: str, size: int | None, limit: int) -> None:
        shown = f"{size} bytes" if size is not None else f"more than {limit} bytes"
        super().__init__(f"{path}: {shown} exceeds the read limit of {limit} bytes")
        self.path = path
        self.size = size
        self.limit = limit


class FileIOFailure(FileIOError):
    """Any other I/O failure (disk full, device error, ...)."""


def _typed(exc: OSError) -> OSError:
    if isinstance(exc, FileIOError):
        return exc
    if isinstance(exc, FileNotFoundError):
        cls: type[FileIOError] = FileNotFound
    elif isinstance(exc, PermissionError):
        cls = FilePermissionError
    else:
        cls = FileIOFailure
    new = cls(*exc.args)
    if exc.filename is not None:  # assigning None would change str() to "[Errno None] ..."
        new.filename = exc.filename
        new.path = os.fspath(exc.filename)
    if exc.filename2 is not None:
        new.filename2 = exc.filename2
    return new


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
            try:
                return fn(*args)
            except OSError as exc:
                typed = _typed(exc)
                if typed is exc:
                    raise
                raise typed from exc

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

    async def read_bytes(self, path: PathLike, *, ordered: bool = False, max_bytes: int | None = DEFAULT_MAX_READ_BYTES) -> bytes:
        p = Path(path)
        if ordered:
            return await self.run_ordered(p, _read_bounded, p, max_bytes)
        return await self.run(_read_bounded, p, max_bytes)

    async def read_text(
        self,
        path: PathLike,
        *,
        encoding: str = "utf-8",
        errors: str = "strict",
        ordered: bool = False,
        max_bytes: int | None = DEFAULT_MAX_READ_BYTES,
    ) -> str:
        return (await self.read_bytes(path, ordered=ordered, max_bytes=max_bytes)).decode(encoding, errors)

    async def read_json(self, path: PathLike, *, ordered: bool = False, max_bytes: int | None = DEFAULT_MAX_READ_BYTES) -> Any:
        return json.loads(await self.read_bytes(path, ordered=ordered, max_bytes=max_bytes))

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
        await self.append_bytes(path, text.encode(encoding), fsync=fsync, parents=parents)

    async def append_bytes(self, path: PathLike, data: bytes, *, fsync: bool = False, parents: bool = False) -> None:
        """Append raw bytes in call order, preserving line endings and malformed output."""
        p = Path(path)
        await self.run_ordered(p, _append, p, bytes(data), fsync, parents)

    async def unlink(self, path: PathLike, *, missing_ok: bool = True) -> None:
        p = Path(path)
        await self.run_ordered(p, p.unlink, missing_ok)


def _release_after(lock: asyncio.Lock) -> Callable[["asyncio.Future[Any]"], None]:
    def release(fut: "asyncio.Future[Any]") -> None:
        if not fut.cancelled():
            fut.exception()  # mark retrieved: nobody awaits a cancelled caller's result
        lock.release()

    return release


def _read_bounded(path: Path, max_bytes: int | None) -> bytes:
    with open(path, "rb") as f:
        if max_bytes is None:
            return f.read()
        size = os.fstat(f.fileno()).st_size
        if size > max_bytes:
            raise FileTooLargeError(str(path), size, max_bytes)
        data = f.read(max_bytes + 1)  # the file may have grown since fstat
        if len(data) > max_bytes:
            raise FileTooLargeError(str(path), None, max_bytes)
        return data


def _write_atomic(path: Path, data: bytes, mode: int | None, parents: bool) -> None:
    if parents:
        path.parent.mkdir(parents=True, exist_ok=True)
    owner: tuple[int, int] | None = None
    try:
        existing = os.stat(path)
        owner = (existing.st_uid, existing.st_gid)
        if mode is None:
            mode = existing.st_mode & 0o7777
    except FileNotFoundError:
        if mode is None:
            mode = 0o644
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), mode)
            if owner is not None:
                made = os.fstat(f.fileno())
                if (made.st_uid, made.st_gid) != owner:
                    try:
                        os.fchown(f.fileno(), *owner)
                    except PermissionError as exc:
                        raise PermissionError(
                            exc.errno, f"cannot keep the owner of {path} (uid {owner[0]}, gid {owner[1]}) when replacing it", str(path)
                        ) from exc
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
append_bytes = _default.append_bytes
unlink = _default.unlink
