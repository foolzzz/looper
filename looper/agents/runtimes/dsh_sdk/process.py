"""One ``dsh --profile sdk`` process and its stdio JSON-RPC session.

States are ``starting``, ``ready``, ``running``, ``stopping``, ``ended`` and
``failed``. Stderr is appended to the session log and is not framed. Any
stdout line that is not a JSON-RPC frame ends the process with
``protocol_violation``. No host handler is registered: a request the server
sends is answered with JSON-RPC ``-32601`` and a log line.
"""

from __future__ import annotations

import logging
import os
import queue
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, IO

from . import lifecycle, protocol
from ..dsh_sdk_composition import GATEWAY_FD_ENV
from .errors import ProcessFailed, ProtocolViolation, SdkError

logger = logging.getLogger(__name__)


class ProcessState(str, Enum):
    STARTING = "starting"
    READY = "ready"
    RUNNING = "running"
    STOPPING = "stopping"
    ENDED = "ended"
    FAILED = "failed"


class ResourceClass(str, Enum):
    """Which ceiling a session counts against.

    ``resident`` is a process that stays up between turns. ``worker`` is every
    other session, including a transport session that has no role. The two
    counts are separate.
    """

    RESIDENT = "resident"
    WORKER = "worker"


@dataclass(frozen=True)
class ServerInfo:
    """The identity the server returned from ``initialize``."""

    name: str
    version: str


@dataclass(frozen=True)
class PromptAnswer:
    """The enqueue receipt and the assistant text observed before the session went idle."""

    message_id: str
    text: str


@dataclass(frozen=True)
class ShutdownBudget:
    """How long the shutdown request and the following stdin EOF may take.

    What is still running is then ended as a process tree: SIGTERM, then
    SIGKILL after three seconds.
    """

    response_s: float = 5.0
    eof_s: float = 2.0


def _secret_channel(secret: bytes) -> int:
    """A pipe holding ``secret`` with its write end closed; returns the read end (the caller closes it)."""
    if not 0 < len(secret) <= 4096:
        raise ValueError("a channel secret is 1 to 4096 bytes")
    read_end, write_end = os.pipe()
    try:
        os.write(write_end, secret)  # an empty pipe takes 4 KiB at once, so this never blocks
    except BaseException:
        os.close(read_end)
        raise
    finally:
        os.close(write_end)
    return read_end


class SdkProcess:
    """The child and its framed stdio. Its pid and start time are recorded for the next startup sweep."""

    def __init__(
        self,
        *,
        session_id: str,
        argv: Sequence[str],
        cwd: Path,
        env: Mapping[str, str],
        stderr_path: Path,
        runtime_root: Path,
        resource_class: ResourceClass,
        secret: bytes | None = None,
    ) -> None:
        self.session_id = session_id
        self.argv = list(argv)
        self.cwd = cwd
        self.stderr_path = stderr_path
        self.runtime_root = runtime_root
        self.resource_class = resource_class
        self.born = time.monotonic()
        self.server_info: ServerInfo | None = None
        self.error: BaseException | None = None
        self._waiting = False
        # Called on the reader thread with every notification, before it is queued. A host that streams the
        # session (the Worker run) sets it; it must not block and its failures never reach the protocol.
        self.on_note: Callable[[dict[str, Any]], None] | None = None
        self._state = ProcessState.STARTING
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._pending: dict[Any, queue.Queue[Any]] = {}
        self._notes: queue.Queue[dict[str, Any]] = queue.Queue()
        self._next_id = 1
        self._shutting_down = False
        self._stderr: IO[str] | None = None
        self._reader: threading.Thread | None = None
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        self._stderr = open(stderr_path, "a", encoding="utf-8")  # noqa: SIM115 — closed in close()
        os.chmod(stderr_path, 0o600)
        child_env = dict(env)
        channel = _secret_channel(secret) if secret is not None else None
        pass_fds: tuple[int, ...] = ()
        if channel is not None:
            # The token travels on an inherited pipe whose write end is already closed: the child reads it to EOF
            # and closes the descriptor. It is in no environment block and no file.
            child_env[GATEWAY_FD_ENV] = str(channel)
            pass_fds = (channel,)
        try:
            self.proc = subprocess.Popen(
                list(argv),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=self._stderr,
                cwd=str(cwd),
                env=child_env,
                start_new_session=True,
                pass_fds=pass_fds,
            )
        except Exception:
            self._stderr.close()
            self._stderr = None
            raise
        finally:
            if channel is not None:
                os.close(channel)  # the parent's copy: the child has its own
        self.pid = self.proc.pid
        try:
            lifecycle.remember(runtime_root, self.pid)
        except Exception:
            try:
                lifecycle.end_tree(
                    self.proc, label=f"dsh sdk {session_id} record failed"
                )
            finally:
                self._close_stderr()
            raise
        assert self.proc.stdout is not None
        self._reader = threading.Thread(
            target=self._read, name=f"dsh-sdk-{session_id}", daemon=True
        )
        self._reader.start()
        logger.info("dsh sdk session %s starting pid=%s", session_id, self.pid)

    @property
    def state(self) -> ProcessState:
        with self._lock:
            return self._state

    @property
    def waiting(self) -> bool:
        """True while a resident is blocked on other work and must not be reclaimed."""
        with self._lock:
            return self._waiting

    def set_waiting(self, waiting: bool) -> None:
        with self._lock:
            self._waiting = waiting

    def _set_state(self, state: ProcessState) -> None:
        with self._lock:
            if self._state in (
                ProcessState.ENDED,
                ProcessState.FAILED,
            ) and state not in (
                ProcessState.ENDED,
                ProcessState.FAILED,
            ):
                return
            self._state = state
        logger.info("dsh sdk session %s %s", self.session_id, state.value)

    def initialize(self, params: Mapping[str, Any], *, timeout: float) -> ServerInfo:
        result = self.request("initialize", params, timeout=timeout)
        info = result.get("serverInfo") if isinstance(result, dict) else None
        if (
            not isinstance(info, dict)
            or not isinstance(info.get("name"), str)
            or not isinstance(info.get("version"), str)
            or not info["name"]
            or not info["version"]
        ):
            self.fail(ProtocolViolation("initialize result has no serverInfo"))
            raise self.error  # type: ignore[misc]
        self.server_info = ServerInfo(info["name"], info["version"])
        self._set_state(ProcessState.READY)
        return self.server_info

    def claim_turn(self) -> None:
        """Move ``ready`` to ``running``.

        The session manager calls this while it holds the pool lock, so an idle
        scan cannot observe ``ready`` and then stop a turn that has started.
        """
        with self._lock:
            if self._state is not ProcessState.READY:
                raise SdkError(
                    f"session {self.session_id} is {self._state.value}, not ready"
                )
            self._state = ProcessState.RUNNING
        logger.info(
            "dsh sdk session %s %s", self.session_id, ProcessState.RUNNING.value
        )

    def prompt(
        self, text: str, *, timeout: float, claimed: bool = False
    ) -> PromptAnswer:
        if not claimed:
            self.claim_turn()
        elif self.state is not ProcessState.RUNNING:
            raise SdkError(
                f"session {self.session_id} is {self.state.value}, not ready"
            )
        try:
            result = self.request(
                "session/prompt",
                {
                    "sessionId": self.session_id,
                    "contentBlocks": [{"type": "text", "text": text}],
                },
                timeout=timeout,
            )
        except Exception:
            self.fail(self.error or ProcessFailed("prompt was not accepted"))
            raise
        if (
            not isinstance(result, dict)
            or not isinstance(result.get("messageId"), str)
            or not result["messageId"]
        ):
            self.fail(ProtocolViolation("session/prompt result has no messageId"))
            raise self.error  # type: ignore[misc]
        answer = self._wait_until_idle(timeout=timeout)
        self._set_state(ProcessState.READY)
        return PromptAnswer(result["messageId"], answer)

    def request(
        self, method: str, params: Mapping[str, Any] | None = None, *, timeout: float
    ) -> Any:
        self._raise_if_failed()
        with self._lock:
            request_id = self._next_id
            self._next_id += 1
            waiter: queue.Queue[Any] = queue.Queue(maxsize=1)
            self._pending[request_id] = waiter
        frame: dict[str, Any] = {
            "jsonrpc": protocol.JSONRPC,
            "id": request_id,
            "method": method,
        }
        if params is not None:
            frame["params"] = dict(params)
        try:
            self._send(frame)
        except Exception as exc:
            with self._lock:
                self._pending.pop(request_id, None)
            self.fail(exc if isinstance(exc, SdkError) else ProcessFailed(str(exc)))
            raise self.error from exc
        try:
            item = waiter.get(timeout=timeout)
        except queue.Empty as exc:
            with self._lock:
                self._pending.pop(request_id, None)
            raise SdkError(f"{method} timed out") from exc
        if isinstance(item, BaseException):
            raise item
        if not isinstance(item, dict):
            raise ProtocolViolation(f"{method} response is not an object")
        if "error" in item:
            payload = (
                item["error"]
                if isinstance(item["error"], dict)
                else {"message": str(item["error"])}
            )
            from .errors import SdkError as _Sdk

            raise _Sdk(str(payload.get("message") or "rpc error"))
        return item.get("result")

    def shutdown(self, budget: ShutdownBudget | None = None) -> None:
        """Snapshot the tree, then ``shutdown``, then stdin EOF, then end that tree.

        The snapshot is taken before the process is asked to exit. A descendant
        that left its group is still ended after the process exits on its own.
        What is still running gets SIGTERM, then SIGKILL after three seconds.
        """
        budget = budget or ShutdownBudget()
        if (
            self.state in (ProcessState.ENDED, ProcessState.FAILED)
            and self.proc.poll() is not None
        ):
            lifecycle.end_tree(self.proc, label=f"dsh sdk {self.session_id}")
            return
        known = lifecycle.snapshot(self.proc.pid)
        self._shutting_down = True
        self._set_state(ProcessState.STOPPING)
        try:
            self.request("shutdown", None, timeout=budget.response_s)
        except Exception:
            logger.info(
                "dsh sdk session %s shutdown request did not complete", self.session_id
            )
        self._close_stdin()
        try:
            self.proc.wait(timeout=budget.eof_s)
        except subprocess.TimeoutExpired:
            lifecycle.end_tree(
                self.proc, label=f"dsh sdk {self.session_id}", known=known
            )
        self._set_state(
            ProcessState.ENDED if self.error is None else ProcessState.FAILED
        )
        lifecycle.end_tree(self.proc, label=f"dsh sdk {self.session_id}", known=known)
        self._join_reader()

    def fail(self, exc: BaseException) -> None:
        """Record ``exc`` and end the process tree. Idempotent."""
        with self._lock:
            already = self.error is not None or self._state in (
                ProcessState.FAILED,
                ProcessState.ENDED,
            )
            if self.error is None:
                self.error = exc
            self._state = ProcessState.FAILED
            waiters = list(self._pending.values())
            self._pending.clear()
        if not already:
            logger.info(
                "dsh sdk session %s failed: %s", self.session_id, type(exc).__name__
            )
        for waiter in waiters:
            waiter.put(exc)
        self._close_stdin()
        lifecycle.end_tree(self.proc, label=f"dsh sdk {self.session_id}")

    def close(self) -> None:
        if self.state not in (ProcessState.ENDED, ProcessState.FAILED):
            try:
                self.shutdown(ShutdownBudget(response_s=1.0, eof_s=0.5))
            except Exception:
                self.fail(ProcessFailed("close failed"))
        else:
            lifecycle.end_tree(self.proc, label=f"dsh sdk {self.session_id}")
        self._close_stderr()
        self._join_reader()

    def _wait_until_idle(self, *, timeout: float) -> str:
        deadline = time.monotonic() + timeout
        parts: list[str] = []
        while time.monotonic() < deadline:
            self._raise_if_failed()
            remaining = deadline - time.monotonic()
            try:
                note = self._notes.get(timeout=min(0.05, max(0.0, remaining)))
            except queue.Empty:
                if self.proc.poll() is not None:
                    self.fail(
                        ProcessFailed(
                            f"process exited {self.proc.returncode} during the turn"
                        )
                    )
                    raise self.error  # type: ignore[misc]
                continue
            if note.get("method") == "session.event":
                params = note.get("params")
                if isinstance(params, dict) and params.get("sessionId") in (
                    None,
                    self.session_id,
                ):
                    parts.append(protocol.assistant_text(params.get("event")))
            if note.get("method") == "session.status":
                params = note.get("params")
                if (
                    isinstance(params, dict)
                    and params.get("status") == "idle"
                    and params.get("sessionId") == self.session_id
                ):
                    return "".join(parts)
        self.fail(SdkError("prompt timed out before the session was idle"))
        raise self.error  # type: ignore[misc]

    def _read(self) -> None:
        assert self.proc.stdout is not None
        try:
            for raw in iter(self.proc.stdout.readline, b""):
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                try:
                    frame = protocol.parse_frame(line)
                except ProtocolViolation as exc:
                    self.fail(exc)
                    return
                self._dispatch(frame)
        finally:
            if (
                not self._shutting_down
                and self.error is None
                and self.state
                not in (
                    ProcessState.ENDED,
                    ProcessState.FAILED,
                    ProcessState.STOPPING,
                )
            ):
                code = self.proc.poll()
                self.fail(ProcessFailed(f"stdout closed (exit {code})"))

    def _dispatch(self, frame: dict[str, Any]) -> None:
        kind = protocol.kind(frame)
        if kind == "request":
            # No host handler is registered. Every server request is refused by the composition's one function:
            # it bounds and escapes the text the process controls before it is logged.
            from ..dsh_sdk_composition import refuse_reverse_request

            answer = refuse_reverse_request(frame, lambda line: logger.warning("session %s: %s", self.session_id, line))
            if answer is None:
                return
            try:
                self._send(answer)
            except Exception as exc:
                self.fail(
                    exc
                    if isinstance(exc, SdkError)
                    else ProcessFailed("could not answer a server request")
                )
            return
        if kind == "response":
            with self._lock:
                waiter = self._pending.pop(frame.get("id"), None)
            if waiter is not None:
                waiter.put(frame)
            return
        observer = self.on_note
        if observer is not None:
            try:
                observer(frame)
            except Exception:
                logger.info("dsh sdk session %s note observer failed", self.session_id, exc_info=True)
        self._notes.put(frame)

    def stderr_text(self) -> str:
        """Everything the process has written to its stderr so far."""
        try:
            return self.stderr_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def _send(self, frame: dict[str, Any]) -> None:
        data = protocol.dumps(frame)
        with self._write_lock:
            stdin = self.proc.stdin
            if stdin is None or stdin.closed:
                raise ProcessFailed("stdin is closed")
            stdin.write(data)
            stdin.flush()

    def _raise_if_failed(self) -> None:
        with self._lock:
            error = self.error
        if error is not None:
            raise error

    def _close_stdin(self) -> None:
        with self._write_lock:
            stdin = self.proc.stdin
            if stdin is None or stdin.closed:
                return
            try:
                stdin.close()
            except Exception:
                logger.info("dsh sdk session %s stdin close failed", self.session_id)

    def _close_stderr(self) -> None:
        handle = self._stderr
        self._stderr = None
        if handle is not None and not handle.closed:
            handle.close()

    def _join_reader(self) -> None:
        reader = self._reader
        if (
            reader is not None
            and reader.is_alive()
            and reader is not threading.current_thread()
        ):
            reader.join(timeout=1.0)
