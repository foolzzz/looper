"""A small file kept open, so that checking it again costs a ``pread`` and not an ``open``.

On some hosts the first ``open()`` of a request is far slower than reading an already open descriptor (a file
scanner hooks opens), and a status poll that checks a few small files pays for it every time. ``HeldFile`` keeps
one read-only descriptor per file and re-reads the *whole current content* on every call, so a change of any kind
is seen at once: no timestamp or size is ever trusted, and callers may reuse parsed values only when the returned
bytes are identical to the ones they parsed. A replaced file (``os.replace``, delete and recreate) is recognised
because the path no longer names the descriptor's inode, and while the old descriptor is held that inode cannot be
reused. Anything unusual raises ``Unusable``: the caller then takes its ordinary, uncached read.

Memory only, per process: nothing here is written, shared or logged.
"""

from __future__ import annotations

import os
import stat
import threading
from collections.abc import Callable
from pathlib import Path


class Unusable(Exception):
    """The held read can't answer; read the file the ordinary way."""


class HeldFile:
    def __init__(self, path: Path, *, limit: int, accept: Callable[[os.stat_result], bool] | None = None) -> None:
        self._path = path
        self._limit = limit
        self._accept = accept
        self._lock = threading.Lock()
        self._fd: int | None = None

    def read(self) -> bytes | None:
        """The file's current content; None when it does not exist. Raises ``Unusable`` for anything else odd."""
        with self._lock:
            try:
                try:
                    named = os.lstat(self._path)
                except FileNotFoundError:
                    self._close()
                    return None
                if self._fd is not None:
                    held = os.fstat(self._fd)
                    if (held.st_dev, held.st_ino) != (named.st_dev, named.st_ino):
                        self._close()
                if self._fd is None:
                    self._fd = os.open(self._path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
                info = os.fstat(self._fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_size > self._limit
                        or (self._accept is not None and not self._accept(info))):
                    raise Unusable
                data = b""
                while len(data) <= self._limit:
                    chunk = os.pread(self._fd, self._limit + 1 - len(data), len(data))
                    if not chunk:
                        return data
                    data += chunk
                raise Unusable
            except Unusable:
                self._close()
                raise
            except OSError as exc:
                self._close()
                raise Unusable from exc

    def drop(self) -> None:
        """Forget the descriptor now (a write by this process, a sign-out); the next read opens afresh."""
        with self._lock:
            self._close()

    def close(self) -> None:
        """Release the descriptor for good; a later read would simply open it again."""
        self.drop()

    def __del__(self) -> None:
        # A throwaway owner must not pin a descriptor for the life of the process.
        fd, self._fd = getattr(self, "_fd", None), None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def _close(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
