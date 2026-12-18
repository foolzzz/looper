"""A Worker's Codex app-server run, translated through the exec event adapter."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from collections.abc import AsyncIterator, Mapping
from time import monotonic
from typing import Any

from ..claude_cli import iter_lines
from .channel import DeliveryAttempt, DeliveryResult, RoomSteerWindow, delivery_attempt
from .codex import GRACEFUL_INTERRUPT_TIMEOUT_SEC, CodexStream, _tool_call

logger = logging.getLogger(__name__)
_REQUEST_TIMEOUT_SEC = 4.0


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
            totals = usage or {}
            return [{"type": "turn.completed", "usage": {
                "input_tokens": totals.get("inputTokens", 0),
                "cached_input_tokens": totals.get("cachedInputTokens", 0),
                "cache_write_input_tokens": totals.get("cacheWriteInputTokens", 0),
                "output_tokens": totals.get("outputTokens", 0),
            }}]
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


class CodexAppServerSession:
    """Multi-turn resident ``codex app-server`` duplex Chat session.

    Performs JSON-RPC ``initialize`` + ``thread/start`` (or ``thread/resume``) once,
    then serves multiple sequential ``run_turn`` calls on the same warm process while
    allowing immediate mid-turn ``turn/steer`` and ``turn/interrupt`` RPCs.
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
        request_timeout: float = _REQUEST_TIMEOUT_SEC,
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
        self._request_timeout = request_timeout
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
        return self._turn_id

    @property
    def alive(self) -> bool:
        return (
            not self._closed
            and self._process is not None
            and self._process.returncode is None
            and self._process.stdin is not None
            and not self._process.stdin.is_closing()
        )

    async def _write(self, message: dict[str, Any]) -> None:
        if self._process is None or self._process.stdin is None or self._process.stdin.is_closing():
            raise ConnectionResetError("Codex app-server stdin is closed")
        self._process.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
        await self._process.stdin.drain()

    async def _rpc(self, method: str, params: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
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
            async with asyncio.timeout(timeout or self._request_timeout):
                return await future
        finally:
            self._pending.pop(request_id, None)

    async def start(self) -> str:
        """Spawn (if needed) and perform ``initialize`` + ``thread/start`` or ``thread/resume`` once."""
        if self._started and self._thread_id and self.alive:
            return self._thread_id
        if self._closed:
            raise RuntimeError("CodexAppServerSession is closed")
        if self._process is None:
            self._process = await asyncio.create_subprocess_exec(
                *self._command,
                cwd=self._cwd,
                env=self._env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        if self._reader_task is None or self._reader_task.done():
            self._reader_task = asyncio.create_task(self._read_loop(), name="codex-app-server-reader")
        if self._process.stderr is not None and (self._stderr_task is None or self._stderr_task.done()):
            self._stderr_task = asyncio.create_task(self._drain_stderr(), name="codex-app-server-stderr")

        try:
            init_resp = await self._rpc(
                "initialize",
                {"clientInfo": {"name": "looper", "title": None, "version": "0"}},
            )
            if "error" in init_resp:
                raise RuntimeError(f"Codex app-server initialize failed: {init_resp['error']}")
            async with self._lock:
                await self._write({"method": "initialized"})

            thread_id: str | None = None
            if self._resume_session_id:
                resume_resp = await self._rpc(
                    "thread/resume",
                    {
                        "threadId": self._resume_session_id,
                        "cwd": self._cwd,
                        "model": self._model,
                        "approvalPolicy": "never",
                        "sandbox": "danger-full-access",
                    },
                )
                if "error" not in resume_resp:
                    thread = (resume_resp.get("result") or {}).get("thread")
                    if isinstance(thread, Mapping) and isinstance(thread.get("id"), str) and thread["id"]:
                        thread_id = thread["id"]
                    else:
                        thread_id = self._resume_session_id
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
                )
                if "error" in start_resp:
                    raise RuntimeError(f"Codex app-server thread/start failed: {start_resp['error']}")
                thread = (start_resp.get("result") or {}).get("thread")
                thread_id = thread.get("id") if isinstance(thread, Mapping) else None
                if not isinstance(thread_id, str) or not thread_id:
                    raise RuntimeError("Codex app-server thread/start returned no thread id")

            self._thread_id = thread_id
            self._started = True
            return thread_id
        except BaseException:
            await self.stop()
            raise

    async def _drain_stderr(self) -> None:
        if self._process is None or self._process.stderr is None:
            return
        max_bytes = 16384
        try:
            while chunk := await self._process.stderr.read(4096):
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
                        if isinstance(total, Mapping):
                            self._last_usage = dict(total)
                            if self._turn_queue is not None:
                                self._turn_queue.put_nowait({
                                    "type": "system",
                                    "subtype": "codex_usage",
                                    "usage": dict(self._last_usage),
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
            self._turn_id = None
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(ConnectionResetError("Codex app-server closed its output"))
            self._pending.clear()
            if self._turn_queue is not None:
                self._turn_queue.put_nowait(None)

    async def run_turn(self, prompt: str) -> AsyncIterator[dict[str, Any]]:
        """Run one turn on the persistent ``threadId`` and keep the process alive afterward."""
        thread_id = await self.start()
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._turn_queue = queue
        self._last_usage = {}
        try:
            for init_event in self._stream.translate({"type": "thread.started", "thread_id": thread_id}):
                yield init_event
            resp = await self._rpc(
                "turn/start",
                {
                    "threadId": thread_id,
                    "input": [{"type": "text", "text": prompt}],
                    **({"effort": self._effort} if self._effort else {}),
                },
            )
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
            self._turn_id = turn.get("id") if isinstance(turn, Mapping) else None
            if not self._turn_id:
                yield {
                    "type": "result",
                    "subtype": "error_during_execution",
                    "is_error": True,
                    "result": "",
                    "errors": ["Codex app-server: turn/start returned no turn id"],
                }
                return
            while (event := await queue.get()) is not None:
                yield event
        finally:
            self._turn_id = None
            if self._turn_queue is queue:
                self._turn_queue = None

    async def steer(self, text: str) -> DeliveryResult:
        """Send an immediate ``turn/steer`` JSON-RPC message on the active turn (no tool-window gate)."""
        if not self.alive or not self._thread_id or not self._turn_id:
            return DeliveryResult.REJECTED
        try:
            resp = await self._rpc(
                "turn/steer",
                {
                    "threadId": self._thread_id,
                    "expectedTurnId": self._turn_id,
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
        if not self.alive or not self._thread_id or not self._turn_id:
            return False
        try:
            resp = await self._rpc(
                "turn/interrupt",
                {"threadId": self._thread_id, "turnId": self._turn_id},
                timeout=timeout,
            )
            return isinstance(resp, dict) and "error" not in resp
        except (TimeoutError, OSError, RuntimeError, ConnectionError):
            return False

    async def stop(self) -> None:
        """Gracefully close stdin and terminate the persistent app-server process."""
        self._closed = True
        self._turn_id = None
        proc = self._process
        if proc is not None and proc.stdin is not None and not proc.stdin.is_closing():
            try:
                proc.stdin.close()
            except OSError:
                pass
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
        self._process = None

