"""One ``dsh --profile sdk`` process and its stdio JSON-RPC session.

States are ``starting``, ``ready``, ``running``, ``stopping``, ``ended`` and
``failed``. Stderr is appended to the session log and is not framed. Any
stdout line that is not a JSON-RPC frame ends the process with
``protocol_violation``. A request the server sends is answered with a typed
"not supported yet" error and nothing else.
"""

from __future__ import annotations

import logging
import os
import queue
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, IO

from . import protocol
from .errors import ProcessFailed, ProtocolViolation, SdkError

logger = logging.getLogger(__name__)

_LIVE_POLL_S = 0.02


class ProcessState(str, Enum):
    STARTING = "starting"
    READY = "ready"
    RUNNING = "running"
    STOPPING = "stopping"
    ENDED = "ended"
    FAILED = "failed"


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
    """How long each step of shutdown may take before the next one."""

    response_s: float = 5.0
    eof_s: float = 2.0
    term_s: float = 2.0


def process_started(pid: int) -> str | None:
    """The process start stamp ``ps`` prints for ``pid``, or None when it is not running.

    Callers compare this with the stamp stored in a marker file. The command
    name is not read.
    """
    if pid <= 0:
        return None
    try:
        result = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            check=False, capture_output=True, text=True, timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    stamp = result.stdout.strip()
    return stamp or None


def terminate_group(
    pgid: int, *, term_s: float, kill_s: float = 1.0, pid: int | None = None,
    proc: subprocess.Popen[bytes] | None = None,
) -> None:
    """SIGTERM the process group, then SIGKILL only if it is still there after ``term_s``.

    On macOS ``killpg`` of a zombie group raises ``PermissionError`` instead of
    reporting that it has exited. The leader is also signalled directly, and a
    ``Popen`` we own is reaped with ``poll`` so a zombie counts as gone.
    """
    leader = pid if pid is not None and pid > 0 else pgid
    if pgid <= 0 and leader <= 0:
        return
    with _TERMINATE_LOCK:
        if _reaped(proc):
            return
        _signal_targets(pgid, leader, _signal_term())
        if _leader_gone(leader, proc, term_s):
            return
        _signal_targets(pgid, leader, _signal_kill())
        _leader_gone(leader, proc, kill_s)


def _signal_term() -> int:
    import signal
    return signal.SIGTERM


def _signal_kill() -> int:
    import signal
    return signal.SIGKILL


_TERMINATE_LOCK = threading.Lock()


def _signal_targets(pgid: int, leader: int, sig: int) -> None:
    """Signal the group and its leader. A missing or zombie target is not an error."""
    for send, target in ((os.killpg, pgid), (os.kill, leader)):
        if target <= 0:
            continue
        try:
            send(target, sig)
        except (ProcessLookupError, PermissionError):
            continue


def _reaped(proc: subprocess.Popen[bytes] | None) -> bool:
    return proc is not None and proc.poll() is not None


def _leader_gone(leader: int, proc: subprocess.Popen[bytes] | None, wait_s: float) -> bool:
    """Whether ``leader`` has exited. A zombie child of ``proc`` is reaped and counts as gone."""
    deadline = time.monotonic() + wait_s
    while True:
        if _reaped(proc):
            return True
        try:
            os.kill(leader, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(_LIVE_POLL_S)


class SdkProcess:
    """The child, the framed stdio, and the marker that identifies it after a restart."""

    def __init__(
        self,
        *,
        session_id: str,
        argv: Sequence[str],
        cwd: Path,
        env: Mapping[str, str],
        stderr_path: Path,
        marker_path: Path,
    ) -> None:
        self.session_id = session_id
        self.argv = list(argv)
        self.cwd = cwd
        self.stderr_path = stderr_path
        self.marker_path = marker_path
        self.server_info: ServerInfo | None = None
        self.error: BaseException | None = None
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
        try:
            self.proc = subprocess.Popen(
                list(argv),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=self._stderr,
                cwd=str(cwd),
                env=dict(env),
                start_new_session=True,
            )
        except Exception:
            self._stderr.close()
            self._stderr = None
            raise
        self.pid = self.proc.pid
        self.pgid = self.pid
        try:
            self._write_marker()
        except Exception:
            if self.proc.poll() is None:
                terminate_group(self.pgid, term_s=0.2, kill_s=0.5, pid=self.pid, proc=self.proc)
            self._close_stderr()
            raise
        assert self.proc.stdout is not None
        self._reader = threading.Thread(target=self._read, name=f"dsh-sdk-{session_id}", daemon=True)
        self._reader.start()
        logger.info("dsh sdk session %s starting pid=%s", session_id, self.pid)

    @property
    def state(self) -> ProcessState:
        with self._lock:
            return self._state

    def _set_state(self, state: ProcessState) -> None:
        with self._lock:
            if self._state in (ProcessState.ENDED, ProcessState.FAILED) and state not in (
                ProcessState.ENDED, ProcessState.FAILED,
            ):
                return
            self._state = state
        logger.info("dsh sdk session %s %s", self.session_id, state.value)

    def initialize(self, params: Mapping[str, Any], *, timeout: float) -> ServerInfo:
        result = self.request("initialize", params, timeout=timeout)
        info = result.get("serverInfo") if isinstance(result, dict) else None
        if (not isinstance(info, dict) or not isinstance(info.get("name"), str)
                or not isinstance(info.get("version"), str) or not info["name"] or not info["version"]):
            self.fail(ProtocolViolation("initialize result has no serverInfo"))
            raise self.error  # type: ignore[misc]
        self.server_info = ServerInfo(info["name"], info["version"])
        self._set_state(ProcessState.READY)
        return self.server_info

    def prompt(self, text: str, *, timeout: float) -> PromptAnswer:
        if self.state is not ProcessState.READY:
            raise SdkError(f"session {self.session_id} is {self.state.value}, not ready")
        self._set_state(ProcessState.RUNNING)
        try:
            result = self.request(
                "session/prompt",
                {"sessionId": self.session_id, "contentBlocks": [{"type": "text", "text": text}]},
                timeout=timeout,
            )
        except Exception:
            self.fail(self.error or ProcessFailed("prompt was not accepted"))
            raise
        if not isinstance(result, dict) or not isinstance(result.get("messageId"), str) or not result["messageId"]:
            self.fail(ProtocolViolation("session/prompt result has no messageId"))
            raise self.error  # type: ignore[misc]
        answer = self._wait_until_idle(timeout=timeout)
        self._set_state(ProcessState.READY)
        return PromptAnswer(result["messageId"], answer)

    def request(self, method: str, params: Mapping[str, Any] | None = None, *, timeout: float) -> Any:
        self._raise_if_failed()
        with self._lock:
            request_id = self._next_id
            self._next_id += 1
            waiter: queue.Queue[Any] = queue.Queue(maxsize=1)
            self._pending[request_id] = waiter
        frame: dict[str, Any] = {"jsonrpc": protocol.JSONRPC, "id": request_id, "method": method}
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
            payload = item["error"] if isinstance(item["error"], dict) else {"message": str(item["error"])}
            from .errors import SdkError as _Sdk
            raise _Sdk(str(payload.get("message") or "rpc error"))
        return item.get("result")

    def shutdown(self, budget: ShutdownBudget | None = None) -> None:
        """``shutdown``, then stdin EOF, then SIGTERM, then SIGKILL after the budget."""
        budget = budget or ShutdownBudget()
        if self.state in (ProcessState.ENDED, ProcessState.FAILED) and self.proc.poll() is not None:
            self._remove_marker()
            return
        self._shutting_down = True
        self._set_state(ProcessState.STOPPING)
        try:
            self.request("shutdown", None, timeout=budget.response_s)
        except Exception:
            logger.info("dsh sdk session %s shutdown request did not complete", self.session_id)
        self._close_stdin()
        try:
            self.proc.wait(timeout=budget.eof_s)
        except subprocess.TimeoutExpired:
            terminate_group(self.pgid, term_s=budget.term_s, pid=self.pid, proc=self.proc)
            try:
                self.proc.wait(timeout=max(budget.term_s, 1.0))
            except subprocess.TimeoutExpired:
                logger.info("dsh sdk session %s did not exit after SIGKILL", self.session_id)
        self._set_state(ProcessState.ENDED if self.error is None else ProcessState.FAILED)
        self._remove_marker()
        self._join_reader()

    def fail(self, exc: BaseException) -> None:
        """Record ``exc``, end the process group, and drop the marker. Idempotent."""
        with self._lock:
            already = self.error is not None or self._state in (ProcessState.FAILED, ProcessState.ENDED)
            if self.error is None:
                self.error = exc
            self._state = ProcessState.FAILED
            waiters = list(self._pending.values())
            self._pending.clear()
        if not already:
            logger.info("dsh sdk session %s failed: %s", self.session_id, type(exc).__name__)
        for waiter in waiters:
            waiter.put(exc)
        if self.proc.poll() is None:
            terminate_group(self.pgid, term_s=0.2, kill_s=0.5, pid=self.pid, proc=self.proc)
        self._close_stdin()
        self._remove_marker()

    def close(self) -> None:
        if self.state not in (ProcessState.ENDED, ProcessState.FAILED):
            try:
                self.shutdown(ShutdownBudget(response_s=1.0, eof_s=0.5, term_s=0.5))
            except Exception:
                self.fail(ProcessFailed("close failed"))
        else:
            if self.proc.poll() is None:
                terminate_group(self.pgid, term_s=0.2, pid=self.pid, proc=self.proc)
            self._remove_marker()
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
                    self.fail(ProcessFailed(f"process exited {self.proc.returncode} during the turn"))
                    raise self.error  # type: ignore[misc]
                continue
            if note.get("method") == "session.event":
                params = note.get("params")
                if isinstance(params, dict) and params.get("sessionId") in (None, self.session_id):
                    parts.append(protocol.assistant_text(params.get("event")))
            if note.get("method") == "session.status":
                params = note.get("params")
                if (isinstance(params, dict) and params.get("status") == "idle"
                        and params.get("sessionId") == self.session_id):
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
            if not self._shutting_down and self.error is None and self.state not in (
                ProcessState.ENDED, ProcessState.FAILED, ProcessState.STOPPING,
            ):
                code = self.proc.poll()
                self.fail(ProcessFailed(f"stdout closed (exit {code})"))

    def _dispatch(self, frame: dict[str, Any]) -> None:
        kind = protocol.kind(frame)
        if kind == "request":
            try:
                self._send({
                    "jsonrpc": protocol.JSONRPC,
                    "id": frame.get("id"),
                    "error": protocol.NOT_SUPPORTED_ERROR,
                })
            except Exception as exc:
                self.fail(exc if isinstance(exc, SdkError) else ProcessFailed("could not answer a server request"))
            return
        if kind == "response":
            with self._lock:
                waiter = self._pending.pop(frame.get("id"), None)
            if waiter is not None:
                waiter.put(frame)
            return
        self._notes.put(frame)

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
        if reader is not None and reader.is_alive() and reader is not threading.current_thread():
            reader.join(timeout=1.0)

    def _write_marker(self) -> None:
        import json
        started = None
        for _ in range(5):
            started = process_started(self.pid)
            if started is not None or self.proc.poll() is not None:
                break
            time.sleep(_LIVE_POLL_S)
        if started is None:
            self.fail(ProcessFailed("session process exited before it could be marked"))
            self._close_stderr()
            raise self.error  # type: ignore[misc]
        text = json.dumps({
            "pid": self.pid, "pgid": self.pgid, "started": started, "session_id": self.session_id,
        })
        self.marker_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.marker_path.with_name(self.marker_path.name + ".tmp")
        temporary.write_text(text, encoding="utf-8")
        os.chmod(temporary, 0o600)
        os.replace(temporary, self.marker_path)

    def _remove_marker(self) -> None:
        try:
            self.marker_path.unlink(missing_ok=True)
        except OSError:
            logger.info("dsh sdk session %s marker remained", self.session_id)
