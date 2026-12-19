"""One SQLite connection and serial I/O thread per durable channel inbox."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from functools import partial, wraps
from pathlib import Path
from typing import Awaitable, Callable, Concatenate, ParamSpec, TypeVar

P = ParamSpec("P")
T = TypeVar("T")
S = TypeVar("S", bound="SQLiteInbox")


def serialized(method: Callable[Concatenate[S, P], T]) -> Callable[Concatenate[S, P], Awaitable[T]]:
    # Submit eagerly so a synchronous stop-signal hook can queue its checkpoint
    # before a later polling response, then let async shutdown await that future.
    @wraps(method)
    def call(self: S, *args: P.args, **kwargs: P.kwargs) -> Awaitable[T]:
        return asyncio.get_running_loop().run_in_executor(
            self._executor, partial(method, self, *args, **kwargs))
    return call


class SQLiteInbox:
    def __init__(self) -> None:
        super().__init__()
        self._closed = False
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="channel-inbox")

    @classmethod
    async def open(cls: type[S], path: Path) -> S:
        inbox = cls()
        try:
            await asyncio.get_running_loop().run_in_executor(inbox._executor, inbox._open_and_configure, path)
        except BaseException:
            await inbox.close()
            raise
        return inbox

    def _open_and_configure(self, path: Path) -> None:
        self._open(path)
        self._configure_connection()

    def _configure_connection(self) -> None:
        if db := getattr(self, "_db", None):
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("PRAGMA synchronous = NORMAL")
            db.execute("PRAGMA busy_timeout = 5000")

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            # Also drains writes whose callers were cancelled. Connection affinity
            # applies to close as well as queries and commits.
            await asyncio.shield(asyncio.get_running_loop().run_in_executor(self._executor, self._close))
        finally:
            self._executor.shutdown(wait=False)

    def flush(self) -> None:
        """Wait for queued commits from a synchronous shutdown-signal hook.

        SQLite still runs on its owning thread. Async shutdown must await the
        writes instead, so only the synchronous hook needs this blocking fence.
        """
        self._executor.submit(lambda: None).result()

    def _close(self) -> None:
        if db := getattr(self, "_db", None):
            db.close()
