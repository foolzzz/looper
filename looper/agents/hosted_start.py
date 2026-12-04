"""Starting a hosted run (``runtime.hosted_run``) without file IO on the event loop, and without leaking it.

``hosted_run`` reads the prompt file and, for a consult, prepares the fork's directory; some runtimes also register a
gateway grant. It therefore runs on the file-IO pool. A pool thread cannot be stopped: a caller cancelled while the
thread runs would drop the handle it returns, leaving the grant (and, later, the fork directory) behind. This
function waits the thread out on cancellation and ends the handle it made before the cancellation propagates, so the
caller's own cleanup (which runs after this raises) sees the finished state.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from typing import Any

from . import file_io

logger = logging.getLogger(__name__)

_releasing: set[asyncio.Task[None]] = set()  # strong references: a release outlives a second cancel of its caller


async def _release(work: "asyncio.Future[Any]") -> None:
    try:
        handle = await work
    except BaseException:
        return  # the runtime refused or failed: it cleaned up what it had made
    try:
        await handle.end()
    except Exception:
        logger.warning("could not end a hosted run started by a cancelled caller", exc_info=True)


async def start(runtime: Any, *args: Any, **kwargs: Any) -> Any:
    """``runtime.hosted_run(*args, **kwargs)`` on the file-IO pool; the handle is ended if the caller is cancelled."""
    work = asyncio.ensure_future(file_io.run(functools.partial(runtime.hosted_run, *args, **kwargs)))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        release = asyncio.ensure_future(_release(work))
        _releasing.add(release)
        release.add_done_callback(_releasing.discard)
        await asyncio.shield(release)
        raise
