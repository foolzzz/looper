"""A Worker's Codex app-server run, translated through the exec event adapter."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from time import monotonic
from typing import Any

from ..claude_cli import iter_lines
from ..log_redaction import redact, redact_diagnostic, strip_ansi
from ..run_usage import Usage
from .channel import DeliveryAttempt, DeliveryResult, RoomSteerWindow, delivery_attempt
from .codex import GRACEFUL_INTERRUPT_TIMEOUT_SEC, CodexStream, _tool_call, codex_total_usage

logger = logging.getLogger(__name__)
_DEFAULT_REQUEST_TIMEOUT_SEC = 4.0
_REQUEST_TIMEOUT_SEC = _DEFAULT_REQUEST_TIMEOUT_SEC  # CodexChannel.send_timeout (must stay <= WORKER_INPUT_DELIVERY_TIMEOUT)
_APP_SERVER_REQUEST_TIMEOUT_SEC = 15.0  # CodexAppServerSession / CodexSharedServerPool RPC timeout
_START_RPC_TIMEOUT_MULTIPLIER = 4.0  # 60s default for cold initialize / thread/start / thread/resume
SHARED_SERVER_IDLE_TIMEOUT_SEC = 60.0
SHARED_SERVER_MAX_PROCESSES = 16
_TIMEOUT_STDERR_TAIL_MAX_CHARS = 400


def _format_stderr_suffix(stderr_tail: bytearray | bytes, *, max_chars: int = _TIMEOUT_STDERR_TAIL_MAX_CHARS) -> str:
    """Return a bounded, redacted single-line stderr diagnostic suffix for RPC timeout errors."""
    if not stderr_tail:
        return ""
    cleaned = redact(redact_diagnostic(strip_ansi(stderr_tail.decode("utf-8", "replace"))))
    text = " ".join(cleaned.split())
    if not text:
        return ""
    if len(text) > max_chars:
        text = text[-max_chars:]
    return f" (stderr: {text})"


def _default_app_server_request_timeout() -> float:
    """Resolve the default Codex app-server RPC timeout, honoring test monkeypatches."""
    if _REQUEST_TIMEOUT_SEC != _DEFAULT_REQUEST_TIMEOUT_SEC:
        return _REQUEST_TIMEOUT_SEC
    return _APP_SERVER_REQUEST_TIMEOUT_SEC


def exec_item(item: Mapping[str, Any]) -> dict[str, Any] | None:
    """An app-server item in the shape ``CodexStream`` already reads from exec."""
    kind = item.get("type", "")
    if kind == "userMessage":
        parts = item.get("content") or []
        return {"id": item.get("id"), "type": "user_message", "text": "\n".join(
            part if isinstance(part, str) else part["text"]
            for part in parts if isinstance(part, str) or (
                isinstance(part, Mapping) and part.get("type") == "text" and isinstance(part.get("text"), str)))}
    converted = {**item, "type": re.sub(r"(?<!^)(?=[A-Z])", "_", str(kind)).lower()}
    if kind == "agentMessage":
        converted.pop("phase", None)
    elif kind == "reasoning":
        parts = [text for key in ("summary", "content") for part in item.get(key) or []
                 if (text := part.get("text") if isinstance(part, Mapping) else part)]
        converted = {"id": item.get("id"), "type": "reasoning", "text": "\n".join(parts)}
    elif kind == "commandExecution":
        converted = {"id": item.get("id"), "type": "command_execution", "command": item.get("command"),
                     "aggregated_output": item.get("aggregatedOutput"), "exit_code": item.get("exitCode"),
                     "status": item.get("status")}
    elif kind == "fileChange":
        converted["changes"] = [{"path": change.get("path"), "kind": change.get("kind", {}).get("type")}
                                for change in item.get("changes") or []]
    elif kind == "plan":
        converted = {"id": item.get("id"), "type": "todo_list",
                     "items": [{"text": item.get("text", ""), "completed": False}]}
    if "status" in converted:
        converted["status"] = {"inProgress": "in_progress", "declined": "failed"}.get(
            converted["status"], converted["status"])
    return converted


def exec_events(method: str, params: Mapping[str, Any], usage: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """Notifications that exec reports too; deltas and other protocol bookkeeping are ignored."""
    if method == "turn/started":
        return [{"type": "turn.started"}]
    if method in ("item/started", "item/completed"):
        raw_item = params.get("item")
        if not isinstance(raw_item, Mapping):
            return []
        item = exec_item(raw_item)
        return [{"type": method.replace("/", "."), "item": item}] if item is not None else []
    if method == "turn/completed":
        turn = params.get("turn")
        if not isinstance(turn, Mapping):
            return []
        if turn.get("status") == "completed":
            event: dict[str, Any] = {"type": "turn.completed"}
            if isinstance(usage, Mapping) and usage:
                event["usage"] = {
                    "input_tokens": usage.get("inputTokens", 0),
                    "cached_input_tokens": usage.get("cachedInputTokens", 0),
                    "cache_write_input_tokens": usage.get("cacheWriteInputTokens", 0),
                    "output_tokens": usage.get("outputTokens", 0),
                }
            return [event]
        error = turn.get("error") if isinstance(turn.get("error"), Mapping) else {}
        message = "the turn was interrupted" if turn.get("status") == "interrupted" \
            else error.get("message") or "the turn failed"
        # codexErrorInfo, when Codex gives one, types the failure (``failures.codex``).
        info = {"codex_error_info": error["codexErrorInfo"]} if error.get("codexErrorInfo") is not None else {}
        return [{"type": "turn.failed", "error": {"message": message, **info}}]
    if method == "error":
        error = params.get("error") if isinstance(params.get("error"), Mapping) else {}
        info = {"codex_error_info": error["codexErrorInfo"], "will_retry": params.get("willRetry") is True} \
            if error.get("codexErrorInfo") is not None else {}
        return [{"type": "error", "message": error.get("message"), **info}]
    return []


def codex_stream_events(method: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Translate fine-grained Codex app-server streaming notifications into canonical ``stream_event``s.

    Used by ``CodexAppServerSession`` so live workers receive incremental ``text_delta``,
    ``thinking_delta``, and immediate ``tool_call_start`` events without altering ``exec_events``.
    """
    if method == "item/agentMessage/delta":
        delta = params.get("delta")
        if isinstance(delta, str) and delta:
            return [{
                "type": "stream_event",
                "event": {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": delta},
                },
            }]
        return []
    if method in ("item/reasoning/summaryTextDelta", "item/reasoning/textDelta"):
        delta = params.get("delta")
        if isinstance(delta, str) and delta:
            return [{
                "type": "stream_event",
                "event": {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "thinking_delta", "thinking": delta},
                },
            }]
        return []
    if method == "item/started":
        raw_item = params.get("item")
        if not isinstance(raw_item, Mapping):
            return []
        item = exec_item(raw_item)
        if item is None:
            return []
        call = _tool_call(item)
        if call is None:
            return []
        name, tool_input = call
        item_id = str(item.get("id") or "")
        label = str(
            tool_input.get("command")
            or tool_input.get("query")
            or name
        )
        return [{
            "type": "stream_event",
            "event": {
                "type": "tool_call_start",
                "tool_use_id": item_id,
                "name": name,
                "label": label,
            },
        }]
    return []


class CodexChannel:
    """One app-server thread and turn; the reader drives the handshake and resolves steering replies."""

    def __init__(self, process: asyncio.subprocess.Process, *, model: str, effort: str, cwd: str,
                 keep_session: bool, runtime: str = "codex") -> None:
        self._process = process
        self._model = model
        self._effort = effort
        self._cwd = cwd
        self._keep_session = keep_session
        self._stream = CodexStream(model=model, runtime=runtime)
        self._room_window = RoomSteerWindow()
        self._lock = asyncio.Lock()
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next_id = 0
        self._handshake: tuple[str, int] | None = None
        self._prompt = ""
        self._thread_id: str | None = None
        self._turn_id: str | None = None
        self._turn_ready = asyncio.Event()
        self._ended = False

    async def _write(self, message: dict[str, Any]) -> None:
        assert self._process.stdin is not None
        self._process.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
        await self._process.stdin.drain()

    async def _request(self, method: str, params: dict[str, Any]) -> tuple[int, asyncio.Future[dict[str, Any]]]:
        """Called with the write lock held, including the request's registration."""
        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._write({"id": request_id, "method": method, "params": params})
        except BaseException:
            self._pending.pop(request_id, None)
            future.cancel()
            raise
        return request_id, future

    async def _handshake_request(self, method: str, params: dict[str, Any]) -> None:
        async with self._lock:
            request_id, _ = await self._request(method, params)
            self._handshake = method, request_id

    async def start(self, prompt: str) -> None:
        self._prompt = prompt
        await self._handshake_request("initialize", {"clientInfo": {"name": "looper", "title": None, "version": "0"}})

    def _failed(self, message: str) -> dict[str, Any]:
        self._ended = True
        self._turn_ready.set()
        return {"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "",
                "errors": [f"Codex app-server: {message}"]}

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        # A consumer may await send() while handling an event. Keep reading RPC
        # replies independently so that its acknowledgement can complete.
        events: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        reader = asyncio.create_task(self._read_events(events))
        try:
            while (event := await events.get()) is not None:
                yield event
            await reader
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

    async def _read_events(self, events: asyncio.Queue[dict[str, Any] | None]) -> None:
        assert self._process.stdout is not None
        usage: Mapping[str, Any] = {}
        collect_limits, next_limit_check = False, 0.
        try:
            async for line in iter_lines(self._process.stdout):
                try:
                    message = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    logger.debug("ignoring a non-JSON Codex app-server line (%d bytes)", len(line))
                    continue
                if not isinstance(message, dict):
                    logger.debug("ignoring a Codex app-server line that is not an object")
                    continue
                request_id = message.get("id")
                if "id" in message and (isinstance(request_id, bool) or not isinstance(request_id, (int, str))):
                    logger.debug("ignoring a Codex app-server envelope with a bad id (%s)", type(request_id).__name__)
                    continue
                params = message.get("params")
                result = message.get("result")
                if ("params" in message and not isinstance(params, dict)) or (
                        "result" in message and not isinstance(result, dict)):
                    logger.debug("ignoring a Codex app-server envelope whose params or result is not an object "
                                 "(%d keys)", len(message))
                    continue
                if "method" in message:
                    method = message["method"]
                    if not isinstance(method, str):
                        logger.debug("ignoring a Codex app-server envelope with a bad method")
                        continue
                    if "id" in message:
                        async with self._lock:
                            await self._write({"id": message["id"], "error": {
                                "code": -32601, "message": "Looper runs Codex without interactive requests"}})
                        events.put_nowait({"type": "system", "subtype": "codex_server_request", "method": method})
                        continue
                    params = params or {}
                    if method == "account/rateLimits/updated":
                        from .. import limit_signals

                        now = monotonic()
                        if now >= next_limit_check:
                            try:
                                collect_limits = await limit_signals.enabled()
                            except Exception:
                                collect_limits = False
                                limit_signals._warn("setting", "could not read provider limit setting")
                            next_limit_check = now + 5.
                        if collect_limits:
                            events.put_nowait({"type": limit_signals.CODEX_EVENT, "rateLimits": params.get("rateLimits")})
                    if method == "thread/tokenUsage/updated":
                        token_usage = params.get("tokenUsage")
                        total = token_usage.get("total") if isinstance(token_usage, dict) else None
                        usage = total if isinstance(total, dict) else {}
                        # Totals are charged once at turn completion; retain early work evidence separately.
                        events.put_nowait({"type": "system", "subtype": "codex_usage", "usage": dict(usage)})
                    if method == "turn/completed":
                        self._turn_id = None
                    try:
                        translated = []
                        for raw in exec_events(method, params, usage):
                            item = raw.get("item") or {}
                            if item.get("type") == "user_message":
                                # History receipt, never model output or evidence of model work.
                                translated.append({"type": "system", "subtype": "user_message_receipt",
                                                   "text": item["text"]})
                            else:
                                translated.extend(self._stream.translate(raw))
                    except (AttributeError, TypeError, ValueError) as exc:
                        logger.debug("ignoring a Codex app-server notification that does not fit its shape (%s)",
                                     type(exc).__name__)
                        continue
                    for event in translated:
                        self._room_window.observe(event)
                        events.put_nowait(event)
                    continue
                future = self._pending.pop(request_id, None)
                if future is None or future.done():
                    continue
                future.set_result(message)
                if self._handshake is None or self._handshake[1] != request_id:
                    continue
                method = self._handshake[0]
                if "error" in message:
                    error = message["error"]
                    events.put_nowait(self._failed(str((error.get("message") if isinstance(error, dict) else None)
                                                      or "request failed")))
                    return
                result = result or {}
                if method == "initialize":
                    async with self._lock:
                        await self._write({"method": "initialized"})
                    await self._handshake_request("thread/start", {
                        "cwd": self._cwd, "model": self._model, "approvalPolicy": "never",
                        "sandbox": "danger-full-access", "ephemeral": not self._keep_session,
                    })
                elif method == "thread/start":
                    thread = result.get("thread")
                    self._thread_id = thread.get("id") if isinstance(thread, dict) else None
                    if not self._thread_id:
                        events.put_nowait(self._failed("thread/start returned no thread id"))
                        return
                    for event in self._stream.translate({"type": "thread.started", "thread_id": self._thread_id}):
                        events.put_nowait(event)
                    await self._handshake_request("turn/start", {
                        "threadId": self._thread_id, "input": [{"type": "text", "text": self._prompt}],
                        **({"effort": self._effort} if self._effort else {}),
                    })
                elif method == "turn/start":
                    turn = result.get("turn")
                    self._turn_id = turn.get("id") if isinstance(turn, dict) else None
                    if not self._turn_id:
                        events.put_nowait(self._failed("turn/start returned no turn id"))
                        return
                    self._handshake = None
                    self._turn_ready.set()
            if not self._turn_ready.is_set():
                events.put_nowait(self._failed("connection closed before the turn started"))
        except (BrokenPipeError, ConnectionResetError) as exc:
            if not self._turn_ready.is_set():
                events.put_nowait(self._failed(str(exc)))
        finally:
            self._ended = True
            self._turn_id = None
            self._turn_ready.set()
            for request_id, future in self._pending.items():
                if not future.done():
                    future.set_exception(ConnectionResetError("Codex app-server closed its output"))
                    if self._handshake is not None and self._handshake[1] == request_id:
                        future.exception()  # The handshake is driven here, not awaited by a caller.
            self._pending.clear()
            events.put_nowait(None)

    def _check_open(self) -> None:
        assert self._process.stdin is not None
        if self._ended or self._process.stdin.is_closing():
            raise RuntimeError("the Codex run has ended")

    @property
    def send_timeout(self) -> float:
        return _REQUEST_TIMEOUT_SEC

    async def wait_input_ready(self) -> None:
        self._check_open()
        await self._turn_ready.wait()
        self._check_open()
        if self._turn_id is None:
            raise RuntimeError("no active turn")

    async def send(self, text: str, *, uuid: str | None = None) -> DeliveryResult:
        async with delivery_attempt(self.send_timeout) as attempt:
            await self._steer(text, attempt, uuid=uuid)
        return attempt.result

    async def _steer(self, text: str, attempt: DeliveryAttempt, *, uuid: str | None = None) -> None:
        """Readiness, lock, write and acknowledgement under the caller's one deadline."""
        await self.wait_input_ready()
        async with self._lock:
            self._check_open()
            if self._turn_id is None:
                raise RuntimeError("no active turn")
            self._room_window.check(uuid)
            attempt.writing = True
            request_id, future = await self._request("turn/steer", {
                "threadId": self._thread_id, "expectedTurnId": self._turn_id,
                "input": [{"type": "text", "text": text}],
            })
        try:
            response = await future
        finally:
            self._pending.pop(request_id, None)
        if "error" in response:
            error = response["error"]
            raise RuntimeError(str((error.get("message") if isinstance(error, dict) else None)
                                   or "Codex app-server rejected the steer"))

    async def interrupt(self, *, timeout: float = GRACEFUL_INTERRUPT_TIMEOUT_SEC) -> bool:
        """Send a graceful ``turn/interrupt`` JSON-RPC request guarded by ``asyncio.timeout``.

        Returns True if the app-server acknowledged the interrupt without an RPC error.
        Returns False without raising if no turn is active, the transport is closed, or
        the timeout/transport fails so callers can cleanly fall back to process termination.
        """
        stdin = self._process.stdin
        if self._ended or stdin is None or stdin.is_closing() or not self._thread_id or not self._turn_id:
            return False
        request_id: int | None = None
        try:
            async with asyncio.timeout(timeout):
                async with self._lock:
                    if self._ended or stdin.is_closing() or not self._thread_id or not self._turn_id:
                        return False
                    request_id, future = await self._request("turn/interrupt", {
                        "threadId": self._thread_id,
                        "turnId": self._turn_id,
                    })
                response = await future
            return isinstance(response, dict) and "error" not in response
        except (TimeoutError, OSError, RuntimeError, ConnectionError) as exc:
            logger.debug("Codex app-server turn/interrupt failed or timed out (%s)", type(exc).__name__)
            return False
        finally:
            if request_id is not None:
                self._pending.pop(request_id, None)

    def end_input(self) -> None:
        assert self._process.stdin is not None
        if not self._process.stdin.is_closing():
            self._process.stdin.close()


def shared_server_key(
    command: list[str] | tuple[str, ...],
    *,
    cwd_root: str = "",
    env: Mapping[str, str] | None = None,
    launch_key: str | None = None,
) -> str:
    """Compute a secret-safe SHA-256 pool key from ``(launch_key/command, cwd_root, env_sig)``."""
    hasher = hashlib.sha256()
    if launch_key is not None:
        hasher.update(f"lk={launch_key}\0".encode("utf-8", "surrogateescape"))
    else:
        for arg in command:
            hasher.update(arg.encode("utf-8", "surrogateescape"))
            hasher.update(b"\x1f")
        hasher.update(b"\0")
    hasher.update(f"cwd={cwd_root}\0".encode("utf-8", "surrogateescape"))
    if env is not None:
        env_hasher = hashlib.sha256()
        for key, value in sorted(env.items()):
            env_hasher.update(f"{key}={value}\0".encode("utf-8", "surrogateescape"))
        hasher.update(env_hasher.digest())
    return hasher.hexdigest()


@dataclass
class _ThreadSlot:
    thread_id: str
    stream: CodexStream
    queue: asyncio.Queue[dict[str, Any] | None] | None = None
    turn_id: str | None = None
    last_usage: dict[str, Any] = field(default_factory=dict)


def _extract_notification_thread_id(params: Mapping[str, Any]) -> str | None:
    tid = params.get("threadId")
    if isinstance(tid, str) and tid:
        return tid
    thread = params.get("thread")
    if isinstance(thread, Mapping) and isinstance(thread.get("id"), str) and thread["id"]:
        return thread["id"]
    turn = params.get("turn")
    if isinstance(turn, Mapping) and isinstance(turn.get("threadId"), str) and turn["threadId"]:
        return turn["threadId"]
    return None


def _extract_notification_turn_id(params: Mapping[str, Any]) -> str | None:
    tid = params.get("turnId")
    if isinstance(tid, str) and tid:
        return tid
    turn = params.get("turn")
    if isinstance(turn, Mapping) and isinstance(turn.get("id"), str) and turn["id"]:
        return turn["id"]
    return None


class _SharedAppServer:
    """One persistent ``codex app-server`` subprocess multiplexing multiple concurrent threads/turns."""

    def __init__(
        self,
        key: str,
        command: list[str],
        *,
        cwd: str,
        env: dict[str, str] | None,
        request_timeout: float | None = None,
        loop: asyncio.AbstractEventLoop,
        on_exit: Callable[[str, _SharedAppServer], None],
        process_factory: Callable[..., Awaitable[asyncio.subprocess.Process]] | None = None,
    ) -> None:
        self.key = key
        self.command = list(command)
        self.cwd = cwd
        self.env = dict(env) if env is not None else None
        self.request_timeout = request_timeout
        self.loop = loop
        self._on_exit = on_exit
        self._process_factory = process_factory or asyncio.create_subprocess_exec

        self.process: asyncio.subprocess.Process | None = None
        self._write_lock = asyncio.Lock()
        self._init_lock = asyncio.Lock()
        self._initialized = False
        self._dead = False
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._slots: dict[str, _ThreadSlot] = {}
        self._turn_to_thread: dict[str, str] = {}
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail = bytearray()
        self.leases = 0
        self.last_active = monotonic()

    @property
    def alive(self) -> bool:
        return (
            not self._dead
            and self.process is not None
            and self.process.returncode is None
            and self.process.stdin is not None
            and not self.process.stdin.is_closing()
        )

    @property
    def usable(self) -> bool:
        """True while the server is either initializing or initialized and alive."""
        if self._dead:
            return False
        if not self._initialized:
            return True
        return self.alive

    async def _write(self, message: dict[str, Any]) -> None:
        if self._dead or self.process is None or self.process.stdin is None or self.process.stdin.is_closing():
            raise ConnectionResetError("shared Codex app-server stdin is closed")
        self.process.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
        await self.process.stdin.drain()

    def _effective_request_timeout(self) -> float:
        return _default_app_server_request_timeout() if self.request_timeout is None else self.request_timeout

    def _start_rpc_timeout(self) -> float:
        return self._effective_request_timeout() * _START_RPC_TIMEOUT_MULTIPLIER

    async def rpc(self, method: str, params: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        if self._dead:
            raise ConnectionResetError("shared Codex app-server is closed")
        resolved_timeout = timeout if timeout is not None else self._effective_request_timeout()
        async with self._write_lock:
            self._next_id += 1
            request_id = self._next_id
            future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
            self._pending[request_id] = future
            try:
                await self._write({"id": request_id, "method": method, "params": params})
            except BaseException:
                self._pending.pop(request_id, None)
                future.cancel()
                raise
        try:
            async with asyncio.timeout(resolved_timeout):
                return await future
        except TimeoutError as exc:
            stderr_suffix = _format_stderr_suffix(self._stderr_tail)
            raise TimeoutError(
                f"Codex app-server {method!r} timed out after {resolved_timeout:g}s{stderr_suffix}"
            ) from exc
        finally:
            self._pending.pop(request_id, None)

    async def ensure_initialized(self) -> None:
        async with self._init_lock:
            if self._dead:
                raise ConnectionResetError("shared Codex app-server has exited")
            if self._initialized and self.alive:
                return
            self.process = await self._process_factory(
                *self.command,
                cwd=self.cwd or None,
                env=self.env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            self._reader_task = asyncio.create_task(self._read_loop(), name=f"codex-shared-reader-{self.key[:8]}")
            if self.process.stderr is not None:
                self._stderr_task = asyncio.create_task(self._drain_stderr(), name=f"codex-shared-stderr-{self.key[:8]}")
            init_resp = await self.rpc(
                "initialize",
                {"clientInfo": {"name": "looper", "title": None, "version": "0"}},
                timeout=self._start_rpc_timeout(),
            )
            if "error" in init_resp:
                raise RuntimeError(f"Codex app-server initialize failed: {init_resp['error']}")
            async with self._write_lock:
                await self._write({"method": "initialized"})
            self._initialized = True
            self.last_active = monotonic()

    def register_slot(self, slot: _ThreadSlot) -> None:
        self._slots[slot.thread_id] = slot

    def unregister_slot(self, thread_id: str) -> None:
        slot = self._slots.pop(thread_id, None)
        if slot is not None and slot.turn_id is not None:
            self._turn_to_thread.pop(slot.turn_id, None)

    def bind_turn(self, thread_id: str, turn_id: str) -> None:
        self._turn_to_thread[turn_id] = thread_id

    def unbind_turn(self, turn_id: str | None) -> None:
        if turn_id:
            self._turn_to_thread.pop(turn_id, None)

    async def _drain_stderr(self) -> None:
        if self.process is None or self.process.stderr is None:
            return
        max_bytes = 16384
        try:
            while chunk := await self.process.stderr.read(4096):
                self._stderr_tail.extend(chunk)
                if len(self._stderr_tail) > max_bytes:
                    del self._stderr_tail[:-max_bytes]
        except (OSError, asyncio.CancelledError):
            pass

    def _target_slots(self, method: str, params: Mapping[str, Any]) -> list[_ThreadSlot]:
        thread_id = _extract_notification_thread_id(params)
        if thread_id is not None:
            slot = self._slots.get(thread_id)
            return [slot] if slot is not None else []
        turn_id = _extract_notification_turn_id(params)
        if turn_id is not None:
            mapped_tid = self._turn_to_thread.get(turn_id)
            if mapped_tid is not None:
                slot = self._slots.get(mapped_tid)
                return [slot] if slot is not None else []
        active = [slot for slot in self._slots.values() if slot.queue is not None]
        if method == "account/rateLimits/updated":
            return active
        if len(active) == 1:
            return active
        return []

    async def _read_loop(self) -> None:
        assert self.process is not None and self.process.stdout is not None
        collect_limits = False
        next_limit_check = 0.0
        try:
            async for line in iter_lines(self.process.stdout):
                try:
                    message = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(message, dict):
                    continue
                self.last_active = monotonic()
                request_id = message.get("id")
                if "method" in message:
                    method = message["method"]
                    if not isinstance(method, str):
                        continue
                    params = message.get("params") if isinstance(message.get("params"), Mapping) else {}
                    if "id" in message:
                        async with self._write_lock:
                            await self._write({
                                "id": request_id,
                                "error": {
                                    "code": -32601,
                                    "message": "Looper runs Codex without interactive requests",
                                },
                            })
                        for slot in self._target_slots(method, params):
                            if slot.queue is not None:
                                slot.queue.put_nowait({
                                    "type": "system",
                                    "subtype": "codex_server_request",
                                    "method": method,
                                })
                        continue

                    targets = self._target_slots(method, params)
                    if not targets:
                        continue
                    if method == "account/rateLimits/updated":
                        from .. import limit_signals

                        now_mono = monotonic()
                        if now_mono >= next_limit_check:
                            try:
                                collect_limits = await limit_signals.enabled()
                            except Exception:
                                collect_limits = False
                                limit_signals._warn("setting", "could not read provider limit setting")
                            next_limit_check = now_mono + 5.0
                        if collect_limits:
                            rate_limits = params.get("rateLimits")
                            for slot in targets:
                                if slot.queue is not None:
                                    slot.queue.put_nowait({
                                        "type": limit_signals.CODEX_EVENT,
                                        "rateLimits": rate_limits,
                                    })
                        continue
                    for slot in targets:
                        if method == "thread/tokenUsage/updated":
                            token_usage = params.get("tokenUsage")
                            total = token_usage.get("total") if isinstance(token_usage, Mapping) else None
                            if isinstance(total, Mapping) and total:
                                slot.last_usage = dict(total)
                                cumulative = codex_total_usage(total)
                                delta = cumulative.since(slot.stream.before)
                                if slot.queue is not None and delta != Usage():
                                    slot.queue.put_nowait({
                                        "type": "system",
                                        "subtype": "codex_usage",
                                        "usage_scope": "turn_delta",
                                        "usage": {
                                            "input_tokens": delta.input_tokens or 0,
                                            "output_tokens": delta.output_tokens or 0,
                                            "cache_read_input_tokens": delta.cache_read_tokens or 0,
                                            "cache_creation_input_tokens": delta.cache_creation_tokens or 0,
                                        },
                                    })
                            continue
                        translated: list[dict[str, Any]] = []
                        try:
                            translated.extend(codex_stream_events(method, params))
                            for raw in exec_events(method, params, slot.last_usage):
                                item = raw.get("item") or {}
                                if item.get("type") == "user_message":
                                    translated.append({
                                        "type": "system",
                                        "subtype": "user_message_receipt",
                                        "text": item["text"],
                                    })
                                else:
                                    translated.extend(slot.stream.translate(raw))
                        except (AttributeError, TypeError, ValueError):
                            continue
                        queue = slot.queue
                        if queue is not None:
                            for event in translated:
                                queue.put_nowait(event)
                        if method == "turn/completed":
                            self.unbind_turn(slot.turn_id)
                            slot.turn_id = None
                            if queue is not None:
                                queue.put_nowait(None)
                    continue

                if isinstance(request_id, int) and not isinstance(request_id, bool):
                    future = self._pending.pop(request_id, None)
                    if future is not None and not future.done():
                        future.set_result(message)
        except (BrokenPipeError, ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            self._dead = True
            self._on_exit(self.key, self)
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(ConnectionResetError("Codex app-server closed its output"))
            self._pending.clear()
            for slot in list(self._slots.values()):
                queue = slot.queue
                had_active_turn = slot.turn_id is not None
                self.unbind_turn(slot.turn_id)
                slot.turn_id = None
                if queue is not None:
                    if had_active_turn:
                        queue.put_nowait({
                            "type": "result",
                            "subtype": "error_during_execution",
                            "is_error": True,
                            "result": "",
                            "errors": ["Codex app-server exited unexpectedly"],
                        })
                    queue.put_nowait(None)

    async def stop(self) -> None:
        self._dead = True
        proc = self.process
        if proc is not None and proc.stdin is not None and not proc.stdin.is_closing():
            with contextlib.suppress(OSError):
                proc.stdin.close()
        if self._reader_task is not None and not self._reader_task.done():
            self._reader_task.cancel()
            await asyncio.gather(self._reader_task, return_exceptions=True)
        self._reader_task = None
        if self._stderr_task is not None and not self._stderr_task.done():
            self._stderr_task.cancel()
            await asyncio.gather(self._stderr_task, return_exceptions=True)
        self._stderr_task = None
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
                async with asyncio.timeout(2.0):
                    await proc.wait()
            except (TimeoutError, ProcessLookupError, OSError):
                with contextlib.suppress(ProcessLookupError, OSError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()
        self.process = None


class CodexSharedServerPool:
    """Multiplex concurrent Codex threads/turns onto shared persistent ``codex app-server`` processes.

    Servers are keyed by ``(launch_key / command, cwd_root, env_sig)``, auto-stopped after
    ``idle_timeout_sec`` (default 60s) with zero active leases, and automatically evicted on crash
    so subsequent turns start cleanly on a fresh process.
    """

    def __init__(
        self,
        *,
        idle_timeout_sec: float = SHARED_SERVER_IDLE_TIMEOUT_SEC,
        request_timeout_sec: float | None = None,
        max_servers: int = SHARED_SERVER_MAX_PROCESSES,
        process_factory: Callable[..., Awaitable[asyncio.subprocess.Process]] | None = None,
    ) -> None:
        self._idle_timeout_sec = idle_timeout_sec
        self._request_timeout_sec = request_timeout_sec
        self._max_servers = max(1, max_servers)
        self._process_factory = process_factory
        self._servers: dict[str, _SharedAppServer] = {}
        self._idle_timers: dict[str, asyncio.Task[None]] = {}
        self._spawn_count = 0
        self._reuse_count = 0
        self._evicted_count = 0

    @property
    def spawn_count(self) -> int:
        return self._spawn_count

    @property
    def reuse_count(self) -> int:
        return self._reuse_count

    @property
    def evicted_count(self) -> int:
        return self._evicted_count

    def stats(self) -> dict[str, int]:
        return {
            "servers": len(self._servers),
            "spawn_count": self._spawn_count,
            "reuse_count": self._reuse_count,
            "evicted_count": self._evicted_count,
        }

    def _cancel_idle_timer(self, key: str) -> None:
        timer = self._idle_timers.pop(key, None)
        if timer is not None and not timer.done():
            timer.cancel()

    def _on_server_exit(self, key: str, server: _SharedAppServer) -> None:
        if self._servers.get(key) is server:
            self._servers.pop(key, None)
            self._cancel_idle_timer(key)

    async def _evict_oldest_idle(self) -> None:
        idle = [srv for srv in self._servers.values() if srv.leases == 0]
        if not idle:
            return
        oldest = min(idle, key=lambda srv: srv.last_active)
        self._servers.pop(oldest.key, None)
        self._cancel_idle_timer(oldest.key)
        self._evicted_count += 1
        await oldest.stop()

    async def acquire(
        self,
        command: list[str] | tuple[str, ...],
        *,
        cwd_root: str = "",
        env: Mapping[str, str] | None = None,
        launch_key: str | None = None,
    ) -> _SharedAppServer:
        loop = asyncio.get_running_loop()
        key = shared_server_key(command, cwd_root=cwd_root, env=env, launch_key=launch_key)
        server = self._servers.get(key)
        reused = False
        if server is not None and (server.loop is not loop or not server.usable):
            self._servers.pop(key, None)
            self._cancel_idle_timer(key)
            await server.stop()
            server = None

        if server is None:
            if len(self._servers) >= self._max_servers:
                await self._evict_oldest_idle()
            server = _SharedAppServer(
                key,
                list(command),
                cwd=cwd_root,
                env=dict(env) if env is not None else None,
                request_timeout=self._request_timeout_sec,
                loop=loop,
                on_exit=self._on_server_exit,
                process_factory=self._process_factory,
            )
            self._servers[key] = server
            self._spawn_count += 1
        else:
            reused = True
            self._reuse_count += 1

        self._cancel_idle_timer(key)
        server.leases += 1
        server.last_active = monotonic()
        try:
            await server.ensure_initialized()
        except BaseException:
            server.leases = max(0, server.leases - 1)
            if self._servers.get(key) is server:
                self._servers.pop(key, None)
            await server.stop()
            raise
        if reused:
            server.last_active = monotonic()
        return server

    def release(self, server: _SharedAppServer) -> None:
        server.leases = max(0, server.leases - 1)
        server.last_active = monotonic()
        if server.leases > 0:
            return
        if not server.alive:
            if self._servers.get(server.key) is server:
                self._servers.pop(server.key, None)
            self._cancel_idle_timer(server.key)
            return
        self._schedule_idle_stop(server)

    def _schedule_idle_stop(self, server: _SharedAppServer) -> None:
        if self._idle_timeout_sec < 0:
            return
        self._cancel_idle_timer(server.key)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _idle_stop() -> None:
            try:
                await asyncio.sleep(self._idle_timeout_sec)
                if (
                    self._servers.get(server.key) is server
                    and server.leases == 0
                    and (monotonic() - server.last_active) >= self._idle_timeout_sec - 0.005
                ):
                    self._servers.pop(server.key, None)
                    self._evicted_count += 1
                    await server.stop()
            except asyncio.CancelledError:
                return
            finally:
                if self._idle_timers.get(server.key) is asyncio.current_task():
                    self._idle_timers.pop(server.key, None)

        self._idle_timers[server.key] = loop.create_task(_idle_stop(), name=f"codex-shared-idle-{server.key[:8]}")

    async def evict_idle(self) -> int:
        now = monotonic()
        evicted = 0
        for key, server in list(self._servers.items()):
            if server.leases == 0 and (not server.alive or (now - server.last_active) >= self._idle_timeout_sec):
                self._servers.pop(key, None)
                self._cancel_idle_timer(key)
                await server.stop()
                self._evicted_count += 1
                evicted += 1
        return evicted

    async def close(self) -> None:
        timers = list(self._idle_timers.values())
        self._idle_timers.clear()
        for timer in timers:
            if not timer.done():
                timer.cancel()
        if timers:
            await asyncio.gather(*timers, return_exceptions=True)
        servers = list(self._servers.values())
        self._servers.clear()
        for server in servers:
            await server.stop()

    def open_session(
        self,
        command: list[str] | tuple[str, ...],
        *,
        cwd: str,
        model: str,
        effort: str = "",
        keep_session: bool = True,
        runtime: str = "codex",
        env: Mapping[str, str] | None = None,
        resume_session_id: str | None = None,
        launch_key: str | None = None,
        cwd_root: str | None = None,
        request_timeout: float | None = None,
        fallback_to_dedicated: bool = True,
    ) -> CodexAppServerSession:
        return CodexAppServerSession(
            command,
            cwd=cwd,
            model=model,
            effort=effort,
            keep_session=keep_session,
            runtime=runtime,
            env=env,
            resume_session_id=resume_session_id,
            request_timeout=request_timeout if request_timeout is not None else self._request_timeout_sec,
            shared_pool=self,
            launch_key=launch_key,
            cwd_root=cwd_root,
            fallback_to_dedicated=fallback_to_dedicated,
        )


_DEFAULT_SHARED_POOL = CodexSharedServerPool()


def get_shared_server_pool() -> CodexSharedServerPool:
    return _DEFAULT_SHARED_POOL


async def close_shared_server_pool() -> None:
    await _DEFAULT_SHARED_POOL.close()


class CodexAppServerSession:
    """Multi-turn resident ``codex app-server`` duplex Chat session.

    Performs JSON-RPC ``initialize`` + ``thread/start`` (or ``thread/resume``) once,
    then serves multiple sequential ``run_turn`` calls on the same warm process while
    allowing immediate mid-turn ``turn/steer`` and ``turn/interrupt`` RPCs. When given
    a ``shared_pool``, multiplexes its thread/turns onto a shared persistent app-server
    process with crash isolation and optional fallback to a dedicated process.
    """

    def __init__(
        self,
        command: list[str] | tuple[str, ...],
        *,
        cwd: str,
        model: str,
        effort: str = "",
        keep_session: bool = True,
        runtime: str = "codex",
        env: Mapping[str, str] | None = None,
        resume_session_id: str | None = None,
        process: asyncio.subprocess.Process | None = None,
        request_timeout: float | None = None,
        shared_pool: CodexSharedServerPool | None = None,
        launch_key: str | None = None,
        cwd_root: str | None = None,
        fallback_to_dedicated: bool = True,
    ) -> None:
        self._command = list(command)
        self._cwd = cwd
        self._model = model
        self._effort = effort
        self._keep_session = keep_session
        self._runtime = runtime
        self._env = dict(env) if env is not None else None
        self._resume_session_id = resume_session_id
        self._process = process
        self._request_timeout_override = request_timeout
        self._shared_pool = shared_pool if process is None else None
        self._launch_key = launch_key
        self._cwd_root = cwd_root if cwd_root is not None else cwd
        self._fallback_to_dedicated = fallback_to_dedicated
        self._shared_server: _SharedAppServer | None = None
        self._shared_slot: _ThreadSlot | None = None
        self._stream = CodexStream(model=model, runtime=runtime)
        self._lock = asyncio.Lock()
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next_id = 0
        self._thread_id: str | None = None
        self._turn_id: str | None = None
        self._turn_queue: asyncio.Queue[dict[str, Any] | None] | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail = bytearray()
        self._started = False
        self._closed = False
        self._last_usage: dict[str, Any] = {}

    @property
    def session_id(self) -> str | None:
        return self._thread_id

    @property
    def active_turn_id(self) -> str | None:
        if self._shared_slot is not None:
            return self._shared_slot.turn_id
        return self._turn_id

    @property
    def alive(self) -> bool:
        if self._closed:
            return False
        if self._shared_server is not None:
            return self._shared_server.alive
        return (
            self._process is not None
            and self._process.returncode is None
            and self._process.stdin is not None
            and not self._process.stdin.is_closing()
        )

    @property
    def using_shared_server(self) -> bool:
        return self._shared_server is not None

    async def _write(self, message: dict[str, Any]) -> None:
        if self._process is None or self._process.stdin is None or self._process.stdin.is_closing():
            raise ConnectionResetError("Codex app-server stdin is closed")
        self._process.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
        await self._process.stdin.drain()

    @property
    def _request_timeout(self) -> float:
        return _default_app_server_request_timeout() if self._request_timeout_override is None else self._request_timeout_override

    def _start_rpc_timeout(self) -> float:
        return self._request_timeout * _START_RPC_TIMEOUT_MULTIPLIER

    async def _rpc(self, method: str, params: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        resolved_timeout = timeout if timeout is not None else self._request_timeout
        if self._shared_server is not None:
            return await self._shared_server.rpc(method, params, timeout=resolved_timeout)
        async with self._lock:
            self._next_id += 1
            request_id = self._next_id
            future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
            self._pending[request_id] = future
            try:
                await self._write({"id": request_id, "method": method, "params": params})
            except BaseException:
                self._pending.pop(request_id, None)
                future.cancel()
                raise
        try:
            async with asyncio.timeout(resolved_timeout):
                return await future
        except TimeoutError as exc:
            stderr_suffix = _format_stderr_suffix(self._stderr_tail)
            raise TimeoutError(
                f"Codex app-server {method!r} timed out after {resolved_timeout:g}s{stderr_suffix}"
            ) from exc
        finally:
            self._pending.pop(request_id, None)

    def _release_shared(self) -> None:
        server = self._shared_server
        slot = self._shared_slot
        self._shared_server = None
        self._shared_slot = None
        if server is not None:
            if slot is not None:
                server.unregister_slot(slot.thread_id)
            if self._shared_pool is not None:
                self._shared_pool.release(server)

    async def _start_thread_via_rpc(self, resume_id: str | None) -> str:
        thread_id: str | None = None
        start_timeout = self._start_rpc_timeout()
        if resume_id:
            resume_resp = await self._rpc(
                "thread/resume",
                {
                    "threadId": resume_id,
                    "cwd": self._cwd,
                    "model": self._model,
                    "approvalPolicy": "never",
                    "sandbox": "danger-full-access",
                },
                timeout=start_timeout,
            )
            if "error" not in resume_resp:
                thread = (resume_resp.get("result") or {}).get("thread")
                if isinstance(thread, Mapping) and isinstance(thread.get("id"), str) and thread["id"]:
                    thread_id = thread["id"]
                else:
                    thread_id = resume_id
            else:
                logger.info("Codex app-server thread/resume failed (%s); falling back to thread/start", resume_resp.get("error"))

        if not thread_id:
            start_resp = await self._rpc(
                "thread/start",
                {
                    "cwd": self._cwd,
                    "model": self._model,
                    "approvalPolicy": "never",
                    "sandbox": "danger-full-access",
                    "ephemeral": not self._keep_session,
                },
                timeout=start_timeout,
            )
            if "error" in start_resp:
                raise RuntimeError(f"Codex app-server thread/start failed: {start_resp['error']}")
            thread = (start_resp.get("result") or {}).get("thread")
            thread_id = thread.get("id") if isinstance(thread, Mapping) else None
            if not isinstance(thread_id, str) or not thread_id:
                raise RuntimeError("Codex app-server thread/start returned no thread id")
        return thread_id

    async def _start_shared(self) -> str:
        assert self._shared_pool is not None
        server = await self._shared_pool.acquire(
            self._command,
            cwd_root=self._cwd_root,
            env=self._env,
            launch_key=self._launch_key,
        )
        self._shared_server = server
        try:
            if self._closed:
                raise RuntimeError("CodexAppServerSession is closed")
            resume_id = self._thread_id or self._resume_session_id
            thread_id = await self._start_thread_via_rpc(resume_id)
            if self._closed:
                raise RuntimeError("CodexAppServerSession is closed")
            slot = _ThreadSlot(thread_id=thread_id, stream=self._stream)
            server.register_slot(slot)
            self._shared_slot = slot
            self._thread_id = thread_id
            self._started = True
            return thread_id
        except BaseException:
            self._release_shared()
            raise

    async def _teardown_dedicated(self) -> None:
        """Tear down dedicated subprocess, tasks, and pending RPCs without permanently closing the session."""
        self._started = False
        self._turn_id = None
        proc, self._process = self._process, None
        reader_task, self._reader_task = self._reader_task, None
        stderr_task, self._stderr_task = self._stderr_task, None
        pending = list(self._pending.values())
        self._pending.clear()
        for future in pending:
            if not future.done():
                future.set_exception(ConnectionResetError("Codex app-server closed"))
        try:
            if proc is not None and proc.stdin is not None and not proc.stdin.is_closing():
                with contextlib.suppress(OSError):
                    proc.stdin.close()
            if reader_task is not None and not reader_task.done():
                reader_task.cancel()
                await asyncio.gather(reader_task, return_exceptions=True)
            if stderr_task is not None and not stderr_task.done():
                stderr_task.cancel()
                await asyncio.gather(stderr_task, return_exceptions=True)
            if proc is not None and proc.returncode is None:
                try:
                    proc.terminate()
                    async with asyncio.timeout(2.0):
                        await proc.wait()
                except (TimeoutError, ProcessLookupError, OSError):
                    with contextlib.suppress(ProcessLookupError, OSError):
                        proc.kill()
                    with contextlib.suppress(Exception):
                        await proc.wait()
        finally:
            if reader_task is not None and not reader_task.done():
                reader_task.cancel()
            if stderr_task is not None and not stderr_task.done():
                stderr_task.cancel()
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    proc.kill()

    async def _start_dedicated(self) -> str:
        if self._process is not None and (
            self._process.returncode is not None
            or self._process.stdin is None
            or self._process.stdin.is_closing()
        ):
            await self._teardown_dedicated()
        if self._closed:
            raise RuntimeError("CodexAppServerSession is closed")
        try:
            if self._process is None:
                self._stderr_tail.clear()
                self._process = await asyncio.create_subprocess_exec(
                    *self._command,
                    cwd=self._cwd,
                    env=self._env,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            if self._closed:
                raise RuntimeError("CodexAppServerSession is closed")
            if self._reader_task is None or self._reader_task.done():
                self._reader_task = asyncio.create_task(self._read_loop(), name="codex-app-server-reader")
            if self._process.stderr is not None and (self._stderr_task is None or self._stderr_task.done()):
                self._stderr_task = asyncio.create_task(self._drain_stderr(), name="codex-app-server-stderr")
            init_resp = await self._rpc(
                "initialize",
                {"clientInfo": {"name": "looper", "title": None, "version": "0"}},
                timeout=self._start_rpc_timeout(),
            )
            if "error" in init_resp:
                raise RuntimeError(f"Codex app-server initialize failed: {init_resp['error']}")
            async with self._lock:
                await self._write({"method": "initialized"})
            thread_id = await self._start_thread_via_rpc(self._thread_id or self._resume_session_id)
            if self._closed:
                raise RuntimeError("CodexAppServerSession is closed")
            self._thread_id = thread_id
            self._started = True
            return thread_id
        except BaseException:
            await self._teardown_dedicated()
            raise

    async def start(self) -> str:
        """Spawn or acquire a pooled server and perform ``thread/start`` or ``thread/resume`` once."""
        if self._started and self._thread_id and self.alive:
            return self._thread_id
        if self._closed:
            raise RuntimeError("CodexAppServerSession is closed")
        # Clean up any dead shared server reference before starting/re-acquiring.
        if self._shared_server is not None and not self._shared_server.alive:
            self._release_shared()
        if self._shared_pool is not None and self._process is None:
            try:
                return await self._start_shared()
            except (ConnectionError, OSError, TimeoutError, RuntimeError) as exc:
                if self._closed or not self._fallback_to_dedicated:
                    raise
                logger.warning("Shared Codex app-server unavailable (%s); falling back to dedicated process", exc)
                self._shared_pool = None
        return await self._start_dedicated()

    async def _drain_stderr(self) -> None:
        stderr = self._process.stderr if self._process is not None else None
        if stderr is None:
            return
        max_bytes = 16384
        try:
            while chunk := await stderr.read(4096):
                self._stderr_tail.extend(chunk)
                if len(self._stderr_tail) > max_bytes:
                    del self._stderr_tail[:-max_bytes]
        except (OSError, asyncio.CancelledError):
            pass

    async def _read_loop(self) -> None:
        assert self._process is not None and self._process.stdout is not None
        try:
            async for line in iter_lines(self._process.stdout):
                try:
                    message = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(message, dict):
                    continue
                request_id = message.get("id")
                if "method" in message:
                    method = message["method"]
                    if not isinstance(method, str):
                        continue
                    if "id" in message:
                        async with self._lock:
                            await self._write({
                                "id": request_id,
                                "error": {
                                    "code": -32601,
                                    "message": "Looper runs Codex without interactive requests",
                                },
                            })
                        if self._turn_queue is not None:
                            self._turn_queue.put_nowait({
                                "type": "system",
                                "subtype": "codex_server_request",
                                "method": method,
                            })
                        continue
                    params = message.get("params") if isinstance(message.get("params"), Mapping) else {}
                    if method == "thread/tokenUsage/updated":
                        token_usage = params.get("tokenUsage")
                        total = token_usage.get("total") if isinstance(token_usage, Mapping) else None
                        if isinstance(total, Mapping) and total:
                            self._last_usage = dict(total)
                            cumulative = codex_total_usage(total)
                            delta = cumulative.since(self._stream.before)
                            if self._turn_queue is not None and delta != Usage():
                                self._turn_queue.put_nowait({
                                    "type": "system",
                                    "subtype": "codex_usage",
                                    "usage_scope": "turn_delta",
                                    "usage": {
                                        "input_tokens": delta.input_tokens or 0,
                                        "output_tokens": delta.output_tokens or 0,
                                        "cache_read_input_tokens": delta.cache_read_tokens or 0,
                                        "cache_creation_input_tokens": delta.cache_creation_tokens or 0,
                                    },
                                })
                        continue
                    translated: list[dict[str, Any]] = []
                    try:
                        translated.extend(codex_stream_events(method, params))
                        for raw in exec_events(method, params, self._last_usage):
                            item = raw.get("item") or {}
                            if item.get("type") == "user_message":
                                translated.append({
                                    "type": "system",
                                    "subtype": "user_message_receipt",
                                    "text": item["text"],
                                })
                            else:
                                translated.extend(self._stream.translate(raw))
                    except (AttributeError, TypeError, ValueError):
                        continue
                    queue = self._turn_queue
                    if queue is not None:
                        for event in translated:
                            queue.put_nowait(event)
                    if method == "turn/completed":
                        self._turn_id = None
                        if queue is not None:
                            queue.put_nowait(None)
                    continue

                if isinstance(request_id, int) and not isinstance(request_id, bool):
                    future = self._pending.pop(request_id, None)
                    if future is not None and not future.done():
                        future.set_result(message)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            had_active_turn = self._turn_id is not None
            self._turn_id = None
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(ConnectionResetError("Codex app-server closed its output"))
            self._pending.clear()
            queue = self._turn_queue
            if queue is not None:
                if had_active_turn:
                    queue.put_nowait({
                        "type": "result",
                        "subtype": "error_during_execution",
                        "is_error": True,
                        "result": "",
                        "errors": ["Codex app-server exited unexpectedly"],
                    })
                queue.put_nowait(None)

    async def run_turn(self, prompt: str) -> AsyncIterator[dict[str, Any]]:
        """Run one turn on the persistent ``threadId`` and keep the process alive afterward."""
        thread_id = await self.start()
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        slot = self._shared_slot
        server = self._shared_server
        if slot is not None:
            slot.queue = queue
            slot.last_usage = {}
        else:
            self._turn_queue = queue
            self._last_usage = {}
        try:
            for init_event in self._stream.translate({"type": "thread.started", "thread_id": thread_id}):
                yield init_event
            try:
                resp = await self._rpc(
                    "turn/start",
                    {
                        "threadId": thread_id,
                        "input": [{"type": "text", "text": prompt}],
                        **({"effort": self._effort} if self._effort else {}),
                    },
                )
            except (ConnectionError, OSError, TimeoutError) as exc:
                yield {
                    "type": "result",
                    "subtype": "error_during_execution",
                    "is_error": True,
                    "result": "",
                    "errors": [f"Codex app-server: {exc}"],
                }
                return
            if "error" in resp:
                err = resp["error"]
                msg = err.get("message") if isinstance(err, Mapping) else str(err)
                yield {
                    "type": "result",
                    "subtype": "error_during_execution",
                    "is_error": True,
                    "result": "",
                    "errors": [f"Codex app-server: {msg}"],
                }
                return
            turn = (resp.get("result") or {}).get("turn")
            turn_id = turn.get("id") if isinstance(turn, Mapping) else None
            if not turn_id:
                yield {
                    "type": "result",
                    "subtype": "error_during_execution",
                    "is_error": True,
                    "result": "",
                    "errors": ["Codex app-server: turn/start returned no turn id"],
                }
                return
            if slot is not None and server is not None:
                slot.turn_id = turn_id
                server.bind_turn(thread_id, turn_id)
            else:
                self._turn_id = turn_id
            saw_result = False
            while (event := await queue.get()) is not None:
                if event.get("type") == "result":
                    saw_result = True
                yield event
            if not saw_result:
                yield {
                    "type": "result",
                    "subtype": "error_during_execution",
                    "is_error": True,
                    "result": "",
                    "errors": ["Codex app-server exited before turn/completed"],
                }
        finally:
            if slot is not None and server is not None:
                if slot.last_usage:
                    latest_total = codex_total_usage(slot.last_usage)
                    if latest_total != Usage():
                        slot.stream.before = latest_total
                server.unbind_turn(slot.turn_id)
                slot.turn_id = None
                if slot.queue is queue:
                    slot.queue = None
            else:
                if self._last_usage:
                    latest_total = codex_total_usage(self._last_usage)
                    if latest_total != Usage():
                        self._stream.before = latest_total
                self._turn_id = None
                if self._turn_queue is queue:
                    self._turn_queue = None

    async def steer(self, text: str) -> DeliveryResult:
        """Send an immediate ``turn/steer`` JSON-RPC message on the active turn (no tool-window gate)."""
        turn_id = self.active_turn_id
        if not self.alive or not self._thread_id or not turn_id:
            return DeliveryResult.REJECTED
        try:
            resp = await self._rpc(
                "turn/steer",
                {
                    "threadId": self._thread_id,
                    "expectedTurnId": turn_id,
                    "input": [{"type": "text", "text": text}],
                },
            )
        except (TimeoutError, OSError, RuntimeError, ConnectionError):
            return DeliveryResult.REJECTED
        if not isinstance(resp, dict) or "error" in resp:
            return DeliveryResult.REJECTED
        return DeliveryResult.ACCEPTED

    async def interrupt(self, *, timeout: float = GRACEFUL_INTERRUPT_TIMEOUT_SEC) -> bool:
        """Send ``turn/interrupt`` for the active turn without tearing down the persistent process."""
        turn_id = self.active_turn_id
        if not self.alive or not self._thread_id or not turn_id:
            return False
        try:
            resp = await self._rpc(
                "turn/interrupt",
                {"threadId": self._thread_id, "turnId": turn_id},
                timeout=timeout,
            )
            return isinstance(resp, dict) and "error" not in resp
        except (TimeoutError, OSError, RuntimeError, ConnectionError):
            return False

    async def stop(self) -> None:
        """Detach from a shared server or terminate the dedicated persistent app-server process."""
        self._closed = True
        self._started = False
        self._turn_id = None
        if self._shared_server is not None:
            self._release_shared()
            return
        await self._teardown_dedicated()

