"""One fenced controller and independent, replayable file subscriptions."""

import asyncio
import base64
import errno
import logging
import os
import signal
import socket
from pathlib import Path

from . import CHUNK, SOCKET, SOCKET_PATH_MAX, STDERR, STDIN, STDOUT, EndReason
from .protocol import (MAX_FRAME_BYTES, MAX_STDIN_BYTES, PROTOCOL_VERSIONS, ErrorCode,
                       KeeperError, KeeperSignal, Stream, decode_data, encode, negotiate, read_frame)

logger = logging.getLogger(__name__)

_SOCKET_PROBE_TIMEOUT_SEC = 0.2
_SOCKET_BACKLOG = 128


def _is_socket_live(path: Path) -> bool:
    """Return True if a live keeper is currently listening on ``path``."""
    if not os.path.lexists(path):
        return False
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.settimeout(_SOCKET_PROBE_TIMEOUT_SEC)
        probe.connect(os.fsencode(path))
        return True
    except (ConnectionRefusedError, FileNotFoundError):
        return False
    except (TimeoutError, BlockingIOError):
        return True
    except OSError as exc:
        if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINPROGRESS):
            return True
        return False
    finally:
        probe.close()


def _temp_socket_path(path: Path) -> Path:
    """Sibling temporary socket path ``<sock_path>.tmp.<pid>`` within ``SOCKET_PATH_MAX``."""
    candidate = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    if len(os.fsencode(candidate)) <= SOCKET_PATH_MAX:
        return candidate
    short = path.with_name(f".k{os.getpid()}")
    if len(os.fsencode(short)) <= SOCKET_PATH_MAX:
        return short
    raise OSError("socket path too long")


def _bind_socket_atomically(path: Path) -> socket.socket:
    """Bind a private ``0600`` sibling socket, check liveness, and publish via ``os.replace``."""
    if len(os.fsencode(path)) > SOCKET_PATH_MAX:
        raise OSError("socket path too long")
    tmp_path = _temp_socket_path(path)
    tmp_path.unlink(missing_ok=True)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.bind(os.fsencode(tmp_path))
        os.chmod(tmp_path, 0o600)
        sock.listen(_SOCKET_BACKLOG)
        sock.setblocking(False)
        if _is_socket_live(path):
            raise OSError(errno.EADDRINUSE, "live keeper already listening on socket", str(path))
        os.replace(tmp_path, path)
    except BaseException:
        sock.close()
        tmp_path.unlink(missing_ok=True)
        raise
    return sock


def _unlink_quiet(path: Path) -> None:
    path.unlink(missing_ok=True)


class KeeperServer:
    def __init__(self, keeper):
        self.keeper = keeper
        self.path = keeper.run_dir / SOCKET
        self.controller = None
        self.highest_epoch = -1
        self.connections = set()
        self.stdin_lock = asyncio.Lock()
        self.listener = None

    async def start(self):
        sock = await asyncio.to_thread(_bind_socket_atomically, self.path)
        try:
            self.listener = await asyncio.start_unix_server(self._accept, sock=sock, limit=MAX_FRAME_BYTES)
        except BaseException:
            sock.close()
            await asyncio.to_thread(_unlink_quiet, self.path)
            raise
        self.keeper._write_state(socket=str(self.path))

    async def _accept(self, reader, writer):
        connection = _Connection(self, reader, writer)
        self.connections.add(connection)
        try:
            await connection.run()
        finally:
            self.connections.discard(connection)
            connection.closed.set()

    async def feed_stdout(self, offset, data):
        connection = self.controller
        if connection is None or Stream.STDOUT not in connection.subscriptions:
            return
        put = asyncio.create_task(connection.live_stdout.put((offset, data)))
        closed = asyncio.create_task(connection.closed.wait())
        try:
            await asyncio.wait((put, closed), return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (put, closed):
                task.cancel()
            await asyncio.gather(put, closed, return_exceptions=True)

    async def finish(self):
        async def deliver():
            while self.controller is not None:
                connection = self.controller
                try:
                    await connection.notify("child/exited", self.exit_status())
                    # Include a child/end reply and subscriptions accepted before shutdown.
                    await connection.idle.wait()
                    await asyncio.gather(*connection.subscriptions.values(), return_exceptions=True)
                except (ConnectionError, OSError):
                    if self.controller is connection:
                        break
                if self.controller is connection:
                    break
        try:
            await asyncio.wait_for(deliver(), 10)
        except (TimeoutError, ConnectionError, OSError):
            pass
        connection = self.controller
        if connection is not None:
            connection.closing_offsets = {"stdout_offset": self.keeper.offsets[STDOUT],
                                          "stderr_offset": self.keeper.offsets[STDERR]}

    def exit_status(self):
        state = self.keeper.state
        return {"exit_code": state["exit_code"], "signal": state["signal"], "at": state["ended_at"]}

    async def close(self):
        if self.listener is not None:
            self.listener.close()
        for connection in tuple(self.connections):
            if not connection.task.cancelling():
                connection.task.cancel()
        await asyncio.gather(*(c.closed.wait() for c in tuple(self.connections)))
        if self.listener is not None:
            # Python 3.12.1+ waits for active connections as well as the listener.
            await self.listener.wait_closed()
            self.path.unlink(missing_ok=True)


class _Connection:
    def __init__(self, server, reader, writer):
        self.server, self.reader, self.writer = server, reader, writer
        self.task = asyncio.current_task()
        self.initialized, self.epoch = False, None
        self.subscriptions = {}
        self.live_stdout = asyncio.Queue(maxsize=64)
        self.closing_offsets = None
        self.requests = set()
        self.closed, self.idle = asyncio.Event(), asyncio.Event()
        self.idle.set()

    async def send(self, message):
        self.writer.write(encode({"jsonrpc": "2.0", **message}))
        await self.writer.drain()

    async def notify(self, method, params):
        await self.send({"method": method, "params": params})

    def check_controller(self):
        if not self.initialized:
            raise KeeperError(ErrorCode.NOT_INITIALIZED, "initialize first")
        if self.server.controller is not self:
            raise KeeperError(ErrorCode.NOT_CONTROLLER, "connection is not the controller")

    async def run(self):
        try:
            while not self.writer.is_closing():
                try:
                    message = await read_frame(self.reader)
                except KeeperError as exc:
                    await self.reject(None, exc)
                    if exc.code == ErrorCode.FRAME_TOO_LARGE:
                        # Let the rejection reach a sender still flushing this frame.
                        try:
                            async with asyncio.timeout(1):
                                discarded = 0
                                while discarded < 2 * MAX_FRAME_BYTES:
                                    chunk = await self.reader.read(CHUNK)
                                    discarded += len(chunk)
                                    if not chunk or b"\n" in chunk:
                                        break
                        except TimeoutError:
                            pass
                        break
                    continue
                # Keep reading control requests and EOF while stdin is backpressured.
                self.idle.clear()
                self.requests.add(asyncio.create_task(self.respond(message)))
        except (EOFError, ConnectionError, OSError):
            pass
        except Exception:
            logger.exception("keeper control connection failed")
            try:
                await self.reject(None, KeeperError(ErrorCode.INTERNAL, "internal error"))
            except (ConnectionError, OSError):
                pass
        finally:
            if self.server.controller is self:
                self.server.controller = None
                if self.server.keeper.child is not None and self.server.keeper.child.returncode is None:
                    self.server.keeper.controller_detached()
            tasks = [*self.requests, *self.subscriptions.values()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.idle.set()
            if self.closing_offsets is not None and not self.writer.is_closing():
                # Producers have stopped; close below bounds this final frame's flush.
                try:
                    self.writer.write(encode({"jsonrpc": "2.0", "method": "keeper/closing",
                                              "params": self.closing_offsets}))
                except (ConnectionError, OSError):
                    pass
            self.writer.close()
            try:
                await asyncio.wait_for(self.writer.wait_closed(), 1)
            except (TimeoutError, ConnectionError, OSError):
                self.writer.transport.abort()
            except asyncio.CancelledError:
                self.writer.transport.abort()
                raise

    async def reject(self, request_id, exc):
        error = {"code": exc.code, "message": exc.message}
        if exc.data is not None:
            error["data"] = exc.data
        await self.send({"id": request_id, "error": error})

    async def respond(self, message):
        request_id = None
        try:
            try:
                if self.writer.is_closing():
                    return
                if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
                        or type(message.get("id")) is not int or not isinstance(message.get("method"), str)):
                    raise KeeperError(ErrorCode.INVALID_REQUEST, "invalid request")
                request_id = message["id"]
                params = message.get("params")
                if not isinstance(params, dict):
                    raise KeeperError(ErrorCode.INVALID_PARAMS, "params must be an object")
                result = await self.dispatch(message["method"], params)
                await self.send({"id": request_id, "result": result})
            except KeeperError as exc:
                await self.reject(request_id, exc)
                if exc.code in (ErrorCode.FRAME_TOO_LARGE, ErrorCode.VERSION_MISMATCH,
                                ErrorCode.STALE_CONTROLLER):
                    self.writer.close()
                    self.task.cancel()
        except (ConnectionError, OSError):
            self.task.cancel()
        except Exception:
            logger.exception("keeper control request failed")
            try:
                await self.reject(request_id, KeeperError(ErrorCode.INTERNAL, "internal error"))
            except (ConnectionError, OSError):
                pass
            finally:
                self.task.cancel()
        finally:
            self.requests.discard(asyncio.current_task())
            if not self.requests:
                self.idle.set()

    async def dispatch(self, method, params):
        keeper = self.server.keeper
        if method == "initialize":
            if self.initialized:
                raise KeeperError(ErrorCode.INVALID_REQUEST, "already initialized")
            controller, offered = params.get("controller"), params.get("protocol_versions")
            if (set(params) != {"controller", "protocol_versions"} or not isinstance(controller, dict)
                    or set(controller) != {"looper_version", "epoch"}
                    or not isinstance(controller["looper_version"], str)
                    or type(controller["epoch"]) is not int or controller["epoch"] < 0
                    or not isinstance(offered, list) or any(not isinstance(v, str) for v in offered)):
                raise KeeperError(ErrorCode.INVALID_PARAMS, "invalid initialize parameters")
            version = negotiate(offered)
            if version is None:
                raise KeeperError(ErrorCode.VERSION_MISMATCH, "no common protocol version",
                                  {"supported": PROTOCOL_VERSIONS})
            await keeper.ready.wait()
            if self.initialized:
                raise KeeperError(ErrorCode.INVALID_REQUEST, "already initialized")
            epoch = controller["epoch"]
            if epoch < self.server.highest_epoch:
                raise KeeperError(ErrorCode.STALE_CONTROLLER, "stale controller", {"epoch": self.server.highest_epoch})
            previous = self.server.controller
            self.initialized, self.epoch = True, epoch
            self.server.controller, self.server.highest_epoch = self, epoch
            keeper._write_state(controller_epoch=epoch)
            keeper.controller_attached()
            if previous is not None:
                previous.writer.write(encode({"jsonrpc": "2.0", "method": "controller/replaced", "params": {"epoch": epoch}}))
                previous.writer.close()
                previous.task.cancel()
            state = keeper.state
            return {"protocol_version": version,
                    "keeper": {"version": state["keeper_version"], "pid": state["keeper_pid"], "started": state["keeper_started"]},
                    "child": {"pid": state["child_pid"], "started": state["child_started"], "state": state["state"],
                              "exit_code": state["exit_code"], "signal": state["signal"]},
                    "offsets": {"stdout": keeper.offsets[STDOUT], "stderr": keeper.offsets[STDERR], "stdin": keeper.offsets[STDIN]},
                    "stdin_closed": keeper.stdin_closed}
        self.check_controller()
        try:
            if method == "stream/subscribe":
                self.keys(params, "stream", "from_offset")
                stream, offset = Stream(params["stream"]), self.offset(params["from_offset"])
                if stream in self.subscriptions:
                    raise KeeperError(ErrorCode.INVALID_REQUEST, "stream already subscribed")
                if stream is Stream.STDOUT and keeper.state["stdout_truncated"]:
                    raise KeeperError(ErrorCode.INVALID_REQUEST, "stdout log truncated; replay unavailable")
                length = keeper.offsets[f"{stream}.log"]
                if offset > length:
                    raise KeeperError(ErrorCode.INVALID_PARAMS, "offset past stream length", {"length": length})
                # Task starts only after the response has been queued by respond().
                self.subscriptions[stream] = asyncio.create_task(self.tail(stream, offset))
            elif method == "stdin/write":
                self.keys(params, "data", "expect_offset")
                data, offset = decode_data(params["data"], MAX_STDIN_BYTES), self.offset(params["expect_offset"])
                async with self.server.stdin_lock:
                    self.check_controller()
                    if keeper.stdin_closed or keeper.child is None or keeper.child.returncode is not None:
                        raise KeeperError(ErrorCode.CHILD_EXITED, "child stdin closed")
                    actual = keeper.offsets[STDIN]
                    if offset != actual:
                        raise KeeperError(ErrorCode.OFFSET_MISMATCH, "stdin offset mismatch", {"actual": actual})
                    keeper.append_stdin(data)
                    return {"offset": keeper.offsets[STDIN]}
            elif method == "stdin/close":
                self.keys(params)
                async with self.server.stdin_lock:
                    self.check_controller()
                    keeper.stdin_closed = True
                    keeper._stdin_ready.set()
            elif method == "child/signal":
                self.keys(params, "signal")
                sig = KeeperSignal(params["signal"])
                if keeper.child is not None and keeper.child.returncode is None:
                    try:
                        os.killpg(keeper.child.pid, getattr(signal, f"SIG{sig}"))
                    except ProcessLookupError:
                        pass
            elif method == "child/end":
                self.keys(params)
                keeper.request_end(EndReason.ENDED)
                await keeper.finished.wait()
                return {k: keeper.state[k] for k in ("exit_code", "signal")}
            else:
                raise KeeperError(ErrorCode.METHOD_NOT_FOUND, "unknown method")
        except (ValueError, TypeError):
            raise KeeperError(ErrorCode.INVALID_PARAMS, "invalid parameters") from None
        return {}

    @staticmethod
    def keys(params, *names):
        if set(params) != set(names):
            raise KeeperError(ErrorCode.INVALID_PARAMS, "unexpected or missing parameters")

    @staticmethod
    def offset(value):
        if type(value) is not int or value < 0:
            raise KeeperError(ErrorCode.INVALID_PARAMS, "offset must be a nonnegative integer")
        return value

    async def tail(self, stream, offset):
        keeper = self.server.keeper
        name = f"{stream}.log"
        try:
            with (keeper.run_dir / name).open("rb", buffering=0) as source:
                source.seek(offset)
                while True:
                    async with keeper.conditions[name]:
                        await keeper.conditions[name].wait_for(lambda: keeper.offsets[name] > offset or name in keeper.eof)
                        if stream is Stream.STDOUT and offset >= keeper.stdout_limit_bytes:
                            data = None
                        else:
                            data = source.read(CHUNK)
                        final = name in keeper.eof
                    live = data is None and offset < keeper.offsets[name]
                    if live:
                        queued_offset, data = await self.live_stdout.get()
                        if queued_offset != offset:
                            raise OSError("noncontiguous live stdout")
                    if data:
                        await self.notify("stream/data", {"stream": stream, "offset": offset, "data": base64.b64encode(data).decode("ascii"),
                                                          **({"replayable": False} if live else {})})
                        offset += len(data)
                    elif final:
                        await self.notify("stream/eof", {"stream": stream, "offset": offset})
                        return
        except (ConnectionError, OSError):
            self.writer.close()
