"""Start a child process without forking on the event-loop thread.

``asyncio.create_subprocess_exec`` runs ``subprocess.Popen`` on the loop thread. Popen forks, execs and then reads
the error pipe until the child has exec'd, which stalls the whole loop for as long as the machine takes to do that
(seconds when it is busy). ``start`` runs Popen on a thread of its own and, back on the loop, wraps the child's
pipes with the public ``loop.connect_read_pipe`` / ``connect_write_pipe`` into the same streams asyncio hands out.
The returned ``ThreadedProcess`` has the interface of ``asyncio.subprocess.Process`` that callers use: ``pid``,
``returncode``, ``stdin`` / ``stdout`` / ``stderr``, ``wait``, ``communicate``, ``kill``, ``terminate`` and
``send_signal``. The same thread then blocks in ``Popen.wait`` (one thread per live child, like asyncio's own
child watcher on this platform), so a child is always reaped, also when its starter was cancelled.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess
import threading
from collections.abc import Callable
from typing import Any

_LIMIT = 2**16  # asyncio.subprocess's default stream limit
# One fork at a time. A descriptor passed to one child is inheritable only inside that Popen; another
# spawn forking in the same window would inherit it too.
_popen_lock = threading.Lock()


def _publish(loop: asyncio.AbstractEventLoop, future: asyncio.Future[Any], value: Any = None,
             error: BaseException | None = None) -> None:
    """Complete ``future`` from a worker thread; a closed loop or a cancelled future is ignored."""
    def complete() -> None:
        if future.done():
            return
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(value)

    with contextlib.suppress(RuntimeError):  # the loop is closed: nobody is left to tell
        loop.call_soon_threadsafe(complete)


def _run(argv: tuple[str, ...], kwargs: dict[str, Any], before_fork: Callable[[], None] | None,
         loop: asyncio.AbstractEventLoop, started: asyncio.Future[subprocess.Popen[bytes]],
         exited: asyncio.Future[int]) -> None:
    """Thread body: fork/exec, hand the Popen to the loop, then reap it."""
    try:
        if before_fork is not None:
            before_fork()  # worker thread, right before the fork: narrows the window; end_owned waits for _spawning
        with _popen_lock:
            popen = subprocess.Popen(argv, **kwargs)
    except BaseException as exc:  # noqa: BLE001 - every failure is the caller's, on the loop
        _publish(loop, started, error=exc)
        return
    _publish(loop, started, popen)
    _publish(loop, exited, popen.wait())


def _discard_late(popen: subprocess.Popen[bytes], wrapped: dict[int, asyncio.BaseTransport] | None = None) -> None:
    """End a child nobody will adopt (its starter was cancelled or could not finish wrapping it).

    A pipe that already has a transport is closed through that transport (it is registered with the selector);
    only the pipes not wrapped yet are closed as raw files."""
    wrapped = wrapped or {}
    for fd, stream in ((0, popen.stdin), (1, popen.stdout), (2, popen.stderr)):
        if fd in wrapped:
            with contextlib.suppress(Exception):
                wrapped[fd].close()
        elif stream is not None:
            with contextlib.suppress(Exception):
                stream.close()
    with contextlib.suppress(OSError):
        os.killpg(popen.pid, signal.SIGKILL)  # a session leader: its group is its own
    with contextlib.suppress(OSError):
        popen.kill()  # the thread that started it is blocked in wait() and reaps it


def _refuse_text_or_buffered(kwargs: dict[str, Any]) -> None:
    """Refuse what asyncio's ``loop.subprocess_exec`` refuses: the pipes are wrapped as unbuffered byte streams."""
    if kwargs.get("universal_newlines"):
        raise ValueError("universal_newlines must be False")
    if kwargs.get("shell"):
        raise ValueError("shell must be False")
    if kwargs.get("bufsize", 0) != 0:
        raise ValueError("bufsize must be 0")
    if kwargs.get("text"):
        raise ValueError("text must be False")
    if kwargs.get("encoding") is not None:
        raise ValueError("encoding must be None")
    if kwargs.get("errors") is not None:
        raise ValueError("errors must be None")


class _Pipe(asyncio.StreamReaderProtocol):
    """The stream protocol of one pipe; tells the process when the pipe has disconnected."""

    def __init__(self, reader: asyncio.StreamReader, lost: Callable[[], None],
                 loop: asyncio.AbstractEventLoop) -> None:
        super().__init__(reader, loop=loop)
        self._lost = lost

    def connection_lost(self, exc: Exception | None) -> None:
        try:
            super().connection_lost(exc)
        finally:
            self._lost()


class _ExitProtocol:
    """What ``Process._transport.get_protocol()`` hands out: callers that need the raw exit (before the pipes
    disconnect) wrap ``process_exited``; it is called once, when the child has been reaped."""

    def process_exited(self) -> None:
        pass


class _Transport:
    """The two ``Process._transport`` methods that keeper and runner code use, over our pipe transports."""

    def __init__(self) -> None:
        self.protocol = _ExitProtocol()
        self.pipes: dict[int, asyncio.BaseTransport] = {}

    def get_protocol(self) -> _ExitProtocol:
        return self.protocol

    def get_pipe_transport(self, fd: int) -> asyncio.BaseTransport | None:
        return self.pipes.get(fd)


class ThreadedProcess(asyncio.subprocess.Process):
    """A child started by ``start``. Subclasses ``asyncio.subprocess.Process`` only so that ``isinstance`` checks
    keep holding; nothing of its transport-based implementation is used (``__init__`` does not call super)."""

    def __init__(self, popen: subprocess.Popen[bytes], exited: asyncio.Future[int],
                 loop: asyncio.AbstractEventLoop) -> None:
        self._popen = popen
        self._loop = loop
        self._returncode: int | None = None
        # The exit plus one per pipe: all counted before the first await, so an early exit cannot finish ``wait``.
        self._pending = 1 + sum(pipe is not None for pipe in (popen.stdin, popen.stdout, popen.stderr))
        self._done: asyncio.Future[int] = loop.create_future()
        self._transport = _Transport()  # type: ignore[assignment]
        self.stdin: asyncio.StreamWriter | None = None  # type: ignore[assignment]
        self.stdout: asyncio.StreamReader | None = None  # type: ignore[assignment]
        self.stderr: asyncio.StreamReader | None = None  # type: ignore[assignment]
        exited.add_done_callback(self._on_exit)

    @property
    def pid(self) -> int:  # type: ignore[override]
        return self._popen.pid

    @property
    def returncode(self) -> int | None:  # type: ignore[override]
        return self._returncode

    def _settled(self) -> None:
        self._pending -= 1
        if self._pending == 0 and not self._done.done():
            self._done.set_result(self._returncode if self._returncode is not None else 0)

    def _on_exit(self, exited: asyncio.Future[int]) -> None:
        if exited.cancelled():
            return
        self._returncode = exited.result()
        try:
            self._transport.protocol.process_exited()  # type: ignore[attr-defined]
        finally:
            self._settled()

    async def _attach(self, limit: int) -> None:
        loop, popen = self._loop, self._popen
        pipes = self._transport.pipes  # type: ignore[attr-defined]
        for fd, name, pipe in ((1, "stdout", popen.stdout), (2, "stderr", popen.stderr)):
            if pipe is None:
                continue
            reader = asyncio.StreamReader(limit=limit, loop=loop)
            pipes[fd], _ = await loop.connect_read_pipe(lambda reader=reader: _Pipe(reader, self._settled, loop), pipe)
            setattr(self, name, reader)
        if popen.stdin is not None:
            protocol = _Pipe(asyncio.StreamReader(limit=limit, loop=loop), self._settled, loop)
            transport, _ = await loop.connect_write_pipe(lambda: protocol, popen.stdin)
            pipes[0] = transport
            self.stdin = asyncio.StreamWriter(transport, protocol, None, loop)

    async def wait(self) -> int:
        """Like asyncio's ``Process.wait`` (``BaseSubprocessTransport._wait``): return at once when the exit was
        already seen; a wait that began before the exit returns once the pipes of ours have disconnected too."""
        if self._returncode is not None:
            return self._returncode
        return await asyncio.shield(self._done)

    def send_signal(self, sig: int) -> None:
        # asyncio raises ProcessLookupError only once the exit was seen and every pipe has disconnected; between
        # the exit and then the signal goes to Popen, which does nothing for a child it has already reaped.
        if self._done.done():
            raise ProcessLookupError()
        self._popen.send_signal(sig)

    def terminate(self) -> None:
        self.send_signal(signal.SIGTERM)

    def kill(self) -> None:
        self.send_signal(signal.SIGKILL)

    async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:  # noqa: A002
        async def feed() -> None:
            writer = self.stdin
            if writer is None:
                return
            try:
                if input:
                    writer.write(input)
                    await writer.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    writer.close()

        async def read(reader: asyncio.StreamReader | None) -> bytes:
            return b"" if reader is None else await reader.read()

        _, out, err = await asyncio.gather(feed(), read(self.stdout), read(self.stderr))
        await self.wait()
        return out, err


async def start(*argv: str, limit: int = _LIMIT, before_fork: Callable[[], None] | None = None,
                **kwargs: Any) -> ThreadedProcess:
    """``asyncio.create_subprocess_exec(*argv, **kwargs)`` with Popen run off the loop thread.

    ``stdin`` / ``stdout`` / ``stderr`` take what asyncio takes (``PIPE``, ``DEVNULL``, ``STDOUT``, ``None``, a
    descriptor or file); the other keyword arguments go to ``Popen`` unchanged, and what asyncio refuses (text mode,
    a buffer, a shell) is refused here with the same ``ValueError``. An ``OSError`` from the exec is raised here.
    ``before_fork`` runs on the worker thread right before Popen; what it raises is raised here, and nothing is
    started.

    A cancel takes effect only once Popen has returned, as when the fork ran on the loop thread: the child is killed
    (its thread reaps it) before the cancel reaches the caller, so the caller's own cleanup never overlaps the fork,
    and a loop that ends right after the cancel still waits for it.
    """
    _refuse_text_or_buffered(kwargs)
    loop = asyncio.get_running_loop()
    kwargs["bufsize"] = 0  # raw pipe files: nothing may sit in a buffer the loop cannot see
    started: asyncio.Future[subprocess.Popen[bytes]] = loop.create_future()
    exited: asyncio.Future[int] = loop.create_future()
    threading.Thread(target=_run, args=(argv, kwargs, before_fork, loop, started, exited), name="proc-spawn",
                     daemon=True).start()
    try:
        popen = await asyncio.shield(started)
    except asyncio.CancelledError:
        while not started.done():  # Popen is bounded; another cancel meanwhile changes nothing
            try:
                await asyncio.wait((started,))
            except asyncio.CancelledError:
                pass
        if not started.cancelled() and started.exception() is None:  # an exec error gives way to the cancel
            _discard_late(started.result())
        raise
    process = ThreadedProcess(popen, exited, loop)
    try:
        await process._attach(limit)
    except BaseException:
        _discard_late(popen, process._transport.pipes)  # type: ignore[attr-defined]
        raise
    return process
