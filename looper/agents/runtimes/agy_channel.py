"""One Worker or Reviewer run over ``agy acp``: ACP v1 on stdio, one session, one prompt.

Unlike the generic Reviewer pilot channel (``acp_channel``) this one serves a run that may change files, so it
decides every ``session/request_permission`` by the run's access (``READ_ONLY_KINDS``, ``FULL_KINDS``), names the session's model
(``session/set_model``), hands the run's MCP servers and extra directories to ``session/new``, and reports the
tokens of the finished prompt. Anything it does not understand is refused, never approved.

Wire fields follow https://agentclientprotocol.com/protocol/v1/schema. ``session/set_model`` and
``additionalDirectories`` are the agent's documented extensions; a refusal of either ends the run before any prompt
is sent, so a run never silently uses another model or lacks a directory it was given.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from enum import Enum, auto
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import file_io
from ..claude_cli import iter_lines
from .acp_channel import INIT_TIMEOUT_SEC, PROTOCOL_VERSION, SESSION_TIMEOUT_SEC
from .channel import DeliveryResult

if TYPE_CHECKING:
    from .warm_pool import WarmAcpHandle

# ACP ToolKind values. A run that must not change files may only read and search: an execute request cannot be
# proved read-only from its display text.
READ_ONLY_KINDS = frozenset({"read", "search"})
# A run with every tool: what changes files, runs commands, fetches pages, or is another kind the agent defines
# (its MCP tools arrive as ``other``). An unknown kind, or a missing one, is refused.
FULL_KINDS = frozenset({"read", "search", "edit", "delete", "move", "execute", "fetch", "other"})
# agy reports no typed authentication error (ACP's -32000 code is the generic server error: quota errors use it too),
# so the match is text, and narrow: the CLI's own sign-in wording. Words such as credentials, authorization or login
# also appear in unrelated errors (an MCP server's, say) and do not match. A false match is cheap anyway: it only makes
# the next launch probe the login again, and the probe decides.
_AUTH_ERROR = re.compile(r"(?i)\b(please sign[ -]?in|not signed in|sign[ -]?in required|authentication (?:failed|required)"
                         r"|unauthenticated)\b")
# A rate-limit or quota error: the JSON-RPC code or ``data`` status 429 is typed, these words in the message are text.
_RATE_LIMIT_TEXT = re.compile(r"(?i)\b429\b|rate[ _-]?limit|resource[ _-]?exhausted|quota")
_DENIED_INPUT_CHARS = 500
_ERROR_CHARS = 300


class _Step(Enum):
    NEW = auto()
    INITIALIZING = auto()
    CREATING = auto()
    FORKING = auto()
    LOADING = auto()
    SELECTING_MODEL = auto()
    RUNNING = auto()
    FINISHED = auto()


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _parse_acp_error(response: Mapping[str, Any], method: str) -> tuple[str, bool, bool | None]:
    """Return ``(message, login_required, rate_limited)`` for an agy JSON-RPC error response."""
    from ..log_redaction import redact

    error = response.get("error")
    text = error.get("message") if isinstance(error, Mapping) else None
    text = redact(text)[:_ERROR_CHARS] if isinstance(text, str) else "no message"
    login_required = bool(_AUTH_ERROR.search(text))
    data = error.get("data") if isinstance(error, Mapping) else None
    statuses = (
        error.get("code") if isinstance(error, Mapping) else None,
        *((data.get(key) for key in ("status", "httpStatus", "statusCode")) if isinstance(data, Mapping) else ()),
    )
    rate_limited: bool | None = None
    if any(type(status) is int and status == 429 for status in statuses):
        rate_limited = True
    elif _RATE_LIMIT_TEXT.search(text) and not login_required:
        rate_limited = False
    return f"agy {method} failed: {text}", login_required, rate_limited


def classify_acp_error(
    response: Mapping[str, Any],
    method: str,
    *,
    record_host_login: bool = True,
) -> dict[str, Any]:
    """Classify an agy JSON-RPC error response for login and rate-limit signals."""
    from . import agy_login

    message, login_required, rate_limited = _parse_acp_error(response, method)
    fields: dict[str, Any] = {"errors": [message]}
    if rate_limited is not None:
        fields["api_error_status"] = 429
        fields["api_error_typed"] = rate_limited
    if login_required:
        notice = (
            agy_login.SIGNED_OUT_NOTICE
            if record_host_login
            else agy_login.POOLED_SIGNED_OUT_NOTICE
        )
        fields["errors"] = [f"{notice}: {message}"]
        fields["login_required"] = True
        if record_host_login:
            agy_login.note_run_signed_out()
    return fields


class AgyChannel:
    """The single stdout owner: setup, notifications and the agent's requests, in order."""

    send_timeout = 0.0

    def __init__(self, process: asyncio.subprocess.Process, *, cwd: str, prompt_file: Path | None, model: str | None,
                 mcp_servers: Sequence[Mapping[str, Any]] = (), directories: Sequence[str] = (),
                 read_only: bool = False, no_tools: bool = False, run_dir: Path | None = None,
                 resume_session_id: str | None = None, fork_session: bool = False,
                 consult_meta: Path | None = None, warm_handle: WarmAcpHandle | None = None,
                 record_host_login: bool = True) -> None:
        if warm_handle is not None and (resume_session_id is not None or consult_meta is not None):
            raise ValueError("warm_handle is only supported for fresh sessions")
        self._process, self._cwd = process, cwd
        self._prompt_file, self._model = prompt_file, model
        self._no_tools = bool(no_tools)
        self._no_tools_violated = False
        self._mcp_servers = [] if self._no_tools else [dict(server) for server in mcp_servers]
        self._directories = [] if self._no_tools else list(directories)
        self._allowed = frozenset() if self._no_tools else (READ_ONLY_KINDS if read_only else FULL_KINDS)
        self._run_dir = run_dir
        self._resume_session_id = resume_session_id
        self._fork_session = bool(fork_session)
        self._consult_meta = consult_meta
        self._warm_handle = warm_handle
        self._emit_warm_start = False
        self._step = _Step.NEW
        self._session: str | None = warm_handle.session_id if warm_handle is not None else None
        self._deadline: float | None = None
        self._ids = warm_handle.requests_sent if warm_handle is not None else 0
        self._awaiting: dict[int, str] = {}
        self._prompt: list[dict[str, str]] = []
        self._startup_error: str | None = None
        self._text: list[str] = []
        self._tools: set[str] = set()
        self._denials: list[dict[str, str]] = []
        self._can_add_directories = warm_handle.can_add_directories if warm_handle is not None else False
        self._can_fork = False
        self._can_load = warm_handle.can_load if warm_handle is not None else False
        self._login_required = False
        self._record_host_login = bool(record_host_login)
        self._rate_limited: bool | None = None  # None: no rate-limit error; True: typed 429; False: from the text
        self._cancel_sent = False

    # --- Output ---

    async def _record_request(self, message: Mapping[str, Any]) -> None:
        if self._run_dir is not None:
            # Keep the RPC flow without copying prompts or MCP credentials from request parameters.
            envelope = {key: message[key] for key in ("id", "method", "result", "error") if key in message}
            await file_io.append_text(self._run_dir / "acp.requests.jsonl", json.dumps(envelope) + "\n")

    async def _write(self, message: dict[str, Any]) -> None:
        stdin = self._process.stdin
        if stdin is None or stdin.is_closing():
            raise BrokenPipeError("agy stdin is closed")
        stdin.write((json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n").encode("utf-8"))
        await stdin.drain()
        await self._record_request(message)

    async def _request(self, method: str, params: dict[str, Any]) -> None:
        self._ids += 1
        self._awaiting[self._ids] = method
        await self._write({"id": self._ids, "method": method, "params": params})

    def _cancel(self) -> None:
        """Queue ``session/cancel`` before EOF; ending the process belongs to the run's process owner."""
        stdin = self._process.stdin
        if self._session and not self._cancel_sent and stdin is not None and not stdin.is_closing():
            self._cancel_sent = True
            try:
                stdin.write((json.dumps({"jsonrpc": "2.0", "method": "session/cancel",
                                         "params": {"sessionId": self._session}}) + "\n").encode("utf-8"))
            except (OSError, RuntimeError):
                pass

    # --- The first prompt ---

    async def start(self, prompt: str) -> None:
        if self._step is not _Step.NEW:
            raise RuntimeError("an agy run accepts exactly one prompt")
        self._step = _Step.INITIALIZING
        try:
            if self._consult_meta is not None:
                raw_meta = json.loads((await file_io.read_bytes(self._consult_meta)).decode("utf-8"))
                if self._resume_session_id is None:
                    session_id = raw_meta.get("session_id") if isinstance(raw_meta, Mapping) else None
                    if not isinstance(session_id, str) or not session_id:
                        raise ValueError("missing consult session_id")
                    self._resume_session_id = session_id
                    self._fork_session = bool(raw_meta.get("fork", True))
                if self._prompt_file is None and isinstance(raw_meta, Mapping):
                    meta_prompt = raw_meta.get("prompt_file")
                    if isinstance(meta_prompt, str) and meta_prompt:
                        self._prompt_file = Path(meta_prompt)
            if self._prompt_file is None:
                raise OSError("no prompt_file was supplied")
            # read_text() normalizes newlines; the contract must reach the agent verbatim.
            contract = (await file_io.read_bytes(self._prompt_file)).decode("utf-8")
            self._prompt = [{"type": "text", "text": contract}, {"type": "text", "text": prompt}]
        except (OSError, UnicodeError, ValueError) as exc:
            self._startup_error = f"agy prompt_file is unreadable: {exc}"
            return
        if self._warm_handle is not None:
            try:
                await self._begin()
            except (OSError, RuntimeError) as exc:
                self._startup_error = f"agy session/prompt could not be sent: {exc}"
            else:
                self._emit_warm_start = True
            return
        self._deadline = asyncio.get_running_loop().time() + INIT_TIMEOUT_SEC
        try:
            # No client capability is offered: the agent edits and runs commands itself, never through us.
            await self._request("initialize", {"protocolVersion": PROTOCOL_VERSION, "clientCapabilities": {},
                                               "clientInfo": {"name": "looper", "version": "1"}})
        except (OSError, RuntimeError) as exc:
            self._startup_error = f"agy initialize could not be sent: {exc}"

    # --- What the agent asks of the client ---

    async def _permission(self, message: Mapping[str, Any]) -> None:
        from ..log_redaction import redact

        params = message.get("params")
        params = params if isinstance(params, Mapping) else {}
        tool = params.get("toolCall")
        tool = tool if isinstance(tool, Mapping) else {}
        options = params.get("options")
        options = options if isinstance(options, list) else []
        kind = tool.get("kind")
        # A request that arrives before the session exists (None == None) belongs to no session: refused.
        allowed = (self._session is not None and params.get("sessionId") == self._session
                   and isinstance(kind, str) and kind in self._allowed)
        wanted = "allow_once" if allowed else "reject_once"
        chosen = next((option["optionId"] for option in options if isinstance(option, Mapping)
                       and option.get("kind") == wanted and isinstance(option.get("optionId"), str)), None)
        outcome = ({"outcome": "selected", "optionId": chosen} if chosen is not None else {"outcome": "cancelled"})
        if not allowed or chosen is None:
            raw = redact(json.dumps(tool.get("rawInput"), ensure_ascii=False, default=str))
            self._denials.append({"tool": kind if isinstance(kind, str) and kind else "unknown",
                                  "input": raw[:_DENIED_INPUT_CHARS]})
        await self._write({"id": message["id"], "result": {"outcome": outcome}})

    async def _refuse(self, message: Mapping[str, Any]) -> None:
        method = str(message.get("method"))
        writing = method == "fs/write_text_file" or method.startswith("terminal/")
        self._denials.append({"tool": method, "input": "unsupported client request"})
        await self._write({"id": message["id"], "error": {"code": -32000 if writing else -32601,
                                                           "message": "agy client request denied"}})

    # --- What the agent reports ---

    def _turn_stage(self, stage: str, *, warm_standby: bool = False) -> dict[str, Any]:
        return {
            "type": "system",
            "subtype": "turn_stage",
            "stage": stage,
            "session_id": self._session,
            "runtime": "agy",
            "transport": "acp",
            "warm_standby": warm_standby,
        }

    def _assistant(self, content: list[dict[str, Any]]) -> dict[str, Any]:
        return {"type": "assistant", "session_id": self._session,
                "message": {"role": "assistant", "model": self._model, "content": content}}

    def _updates(self, update: Mapping[str, Any]) -> list[dict[str, Any]]:
        kind = update.get("sessionUpdate")
        if kind in {"agent_message_chunk", "agent_thought_chunk"}:
            content = update.get("content")
            text = content.get("text") if isinstance(content, Mapping) and content.get("type") == "text" else None
            if isinstance(text, str) and text:
                field = "text" if kind == "agent_message_chunk" else "thinking"
                if field == "text":
                    self._text.append(text)
                return [self._assistant([{"type": field, field: text}])]
        elif kind in {"tool_call", "tool_call_update"}:
            if self._no_tools:
                from ..log_redaction import redact

                raw = redact(json.dumps(update.get("rawInput"), ensure_ascii=False, default=str))
                tool_name = str(update.get("kind") or update.get("title") or "unknown")
                self._denials.append({"tool": tool_name, "input": raw[:_DENIED_INPUT_CHARS]})
                self._no_tools_violated = True
                return []
            ident = update.get("toolCallId")
            if not isinstance(ident, str) or not ident:
                return []
            events = []
            if ident not in self._tools:
                self._tools.add(ident)
                raw = update.get("rawInput")
                events.append(self._assistant([{"type": "tool_use", "id": ident,
                    "name": str(update.get("title") or update.get("kind") or "agy tool"),
                    "input": raw if isinstance(raw, dict) else {"value": raw}}]))
            if update.get("status") in {"completed", "failed"}:
                parts = []
                for block in update.get("content") or []:
                    content = block.get("content") if isinstance(block, Mapping) else None
                    if isinstance(content, Mapping) and content.get("type") == "text" and isinstance(content.get("text"), str):
                        parts.append(content["text"])
                if not parts and "rawOutput" in update:
                    parts.append(json.dumps(update["rawOutput"], ensure_ascii=False, default=str))
                events.append({"type": "user", "session_id": self._session, "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": ident, "content": "\n".join(parts),
                     "is_error": update.get("status") == "failed"}]}})
            return events
        # usage_update measures the context window, not billable tokens: not read here.
        return []

    def _result(self, *, error: str | None = None, usage: Mapping[str, Any] | None = None) -> dict[str, Any]:
        event: dict[str, Any] = {"type": "result", "subtype": "error" if error else "success",
                                 "is_error": error is not None, "result": "".join(self._text),
                                 "session_id": self._session}
        tokens = {"inputTokens": _count((usage or {}).get("inputTokens")),
                  # Thinking tokens are billed with the output.
                  "outputTokens": _count((usage or {}).get("outputTokens")) + _count((usage or {}).get("thoughtTokens")),
                  "cacheReadInputTokens": _count((usage or {}).get("cachedReadTokens")),
                  "cacheCreationInputTokens": _count((usage or {}).get("cachedWriteTokens"))}
        # No token report: say the usage is unknown instead of recording zero tokens.
        event["usage_complete"] = bool(usage) and any(tokens.values())
        if event["usage_complete"]:
            event["modelUsage"] = {self._model or "agy": tokens}
        if self._denials:
            event["permission_denials"] = self._denials
        from . import agy_login

        if error:
            event["errors"] = [error]
            if self._rate_limited is not None:
                event["api_error_status"] = 429
                event["api_error_typed"] = self._rate_limited
            if self._login_required:
                # Never a silent failure: the run says why, and the host login state hears of it when non-pooled.
                notice = (
                    agy_login.SIGNED_OUT_NOTICE
                    if self._record_host_login
                    else agy_login.POOLED_SIGNED_OUT_NOTICE
                )
                event["errors"] = [f"{notice}: {error}"]
                event["login_required"] = True
                if self._record_host_login:
                    agy_login.note_run_signed_out()
        elif self._record_host_login:
            agy_login.note_run_succeeded()
        return event

    def _failed(self, response: Mapping[str, Any], method: str) -> str:
        """The error of a JSON-RPC error response, bounded; an authentication failure is marked."""
        message, login_required, rate_limited = _parse_acp_error(response, method)
        if login_required:
            self._login_required = True
        if rate_limited is not None:
            self._rate_limited = rate_limited
        return message

    # --- The run ---

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        assert self._process.stdout is not None
        lines = iter_lines(self._process.stdout)
        succeeded = False
        transcript = self._run_dir / "acp.stdout.log" if self._run_dir is not None else None
        try:
            if transcript is not None:
                await file_io.append_bytes(transcript, b"")
            if self._startup_error:
                raise RuntimeError(self._startup_error)
            if self._step is _Step.NEW:
                raise RuntimeError("the agy run has not started")
            if self._emit_warm_start:
                self._emit_warm_start = False
                yield {"type": "system", "subtype": "init", "session_id": self._session, "runtime": "agy",
                       "model": self._model, "cwd": self._cwd, "warm_standby": True}
                yield self._turn_stage("prompt_dispatched", warm_standby=True)
            while self._step is not _Step.FINISHED:
                try:
                    async with asyncio.timeout_at(self._deadline):
                        line = await anext(lines)
                except StopAsyncIteration:
                    raise RuntimeError("agy exited before its session/prompt result") from None
                if transcript is not None:
                    await file_io.append_bytes(transcript, line)
                try:
                    message = json.loads(line)
                except (ValueError, UnicodeError):
                    raise RuntimeError("agy stdout is not valid JSON-RPC") from None
                if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                    raise RuntimeError("agy stdout is not a JSON-RPC 2.0 object")
                method, ident = message.get("method"), message.get("id")
                if method is not None:
                    if not isinstance(method, str):
                        raise RuntimeError("agy sent a method that is not a string")
                    if ident is not None:
                        if method == "session/request_permission":
                            await self._permission(message)
                        else:
                            await self._refuse(message)
                    elif method == "session/update":
                        params = message.get("params")
                        if isinstance(params, Mapping) and params.get("sessionId") == self._session:
                            update = params.get("update")
                            if isinstance(update, Mapping):
                                for event in self._updates(update):
                                    yield event
                                if self._no_tools_violated:
                                    raise RuntimeError("agy emitted a tool call during a no_tools run")
                    continue
                if type(ident) is not int or ident not in self._awaiting:
                    continue
                answered = self._awaiting.pop(ident)
                response = message.get("result")
                if "error" in message:
                    err_obj = message.get("error")
                    if (answered == "session/fork" and self._fork_session and self._can_load
                            and isinstance(err_obj, Mapping) and err_obj.get("code") == -32601):
                        await self._send_load(asyncio.get_running_loop())
                        continue
                    raise RuntimeError(self._failed(message, answered))
                if not isinstance(response, Mapping):
                    raise RuntimeError(f"agy {answered} returned an invalid response")
                async for event in self._answer(answered, response):
                    if event.get("type") == "result" and not event.get("is_error"):
                        succeeded = True
                    yield event
        except TimeoutError:
            where = {
                _Step.INITIALIZING: "initialize",
                _Step.CREATING: "session/new",
                _Step.FORKING: "session/fork",
                _Step.LOADING: "session/load",
            }.get(self._step, "session/set_model")
            yield self._result(error=f"agy {where} timed out")
        except (OSError, RuntimeError, ValueError) as exc:
            yield self._result(error=str(exc))
        finally:
            if not succeeded:
                self._cancel()
            self.end_input()
            await lines.aclose()
            if self._warm_handle is not None and self._warm_handle.stderr_task is not None:
                if not self._warm_handle.stderr_task.done():
                    self._warm_handle.stderr_task.cancel()
                with contextlib.suppress(BaseException):
                    await self._warm_handle.stderr_task

    async def _send_load(self, loop: asyncio.AbstractEventLoop) -> None:
        self._step, self._deadline = _Step.LOADING, loop.time() + SESSION_TIMEOUT_SEC
        params: dict[str, Any] = {
            "sessionId": self._resume_session_id,
            "cwd": self._cwd,
            "mcpServers": self._mcp_servers,
        }
        if self._directories:
            params["additionalDirectories"] = self._directories
        await self._request("session/load", params)

    async def _answer(self, method: str, response: Mapping[str, Any]) -> AsyncIterator[dict[str, Any]]:
        loop = asyncio.get_running_loop()
        if method == "initialize":
            version = response.get("protocolVersion")
            if type(version) is not int or version != PROTOCOL_VERSION:
                raise RuntimeError("unsupported ACP protocolVersion: expected 1")
            capabilities = response.get("agentCapabilities")
            sessions = capabilities.get("sessionCapabilities") if isinstance(capabilities, Mapping) else None
            self._can_add_directories = isinstance(sessions, Mapping) and "additionalDirectories" in sessions
            self._can_fork = isinstance(sessions, Mapping) and "fork" in sessions
            self._can_load = bool(
                isinstance(capabilities, Mapping)
                and (capabilities.get("loadSession") or (isinstance(sessions, Mapping) and "load" in sessions))
            )
            if self._directories and not self._can_add_directories:
                raise RuntimeError("agy does not accept additional directories, which this run needs")
            if self._resume_session_id:
                if self._fork_session and self._can_fork:
                    self._step, self._deadline = _Step.FORKING, loop.time() + SESSION_TIMEOUT_SEC
                    await self._request("session/fork", {"sessionId": self._resume_session_id, "cwd": self._cwd})
                else:
                    if not self._can_load:
                        raise RuntimeError("agy does not support loading saved sessions")
                    await self._send_load(loop)
            else:
                self._step, self._deadline = _Step.CREATING, loop.time() + SESSION_TIMEOUT_SEC
                params: dict[str, Any] = {"cwd": self._cwd, "mcpServers": self._mcp_servers}
                if self._directories:
                    params["additionalDirectories"] = self._directories
                await self._request("session/new", params)
        elif method in {"session/new", "session/fork", "session/load"}:
            session = response.get("sessionId")
            if (not isinstance(session, str) or not session) and method in {"session/fork", "session/load"}:
                session = self._resume_session_id
            if not isinstance(session, str) or not session:
                raise RuntimeError(f"agy {method} returned no session id")
            self._session = session
            yield {"type": "system", "subtype": "init", "session_id": session, "runtime": "agy",
                   "model": self._model, "cwd": self._cwd}
            if self._model:
                self._step, self._deadline = _Step.SELECTING_MODEL, loop.time() + SESSION_TIMEOUT_SEC
                await self._request("session/set_model", {"sessionId": session, "modelId": self._model})
            else:
                await self._begin()
                yield self._turn_stage("prompt_dispatched", warm_standby=False)
        elif method == "session/set_model":
            await self._begin()
            yield self._turn_stage("prompt_dispatched", warm_standby=False)
        elif method == "session/prompt":
            if self._no_tools_violated:
                raise RuntimeError("agy emitted a tool call during a no_tools run")
            reason = response.get("stopReason")
            if reason != "end_turn":
                raise RuntimeError(f"agy session/prompt ended with stopReason {str(reason)[:40]!r}, not end_turn")
            if not "".join(self._text).strip():
                raise RuntimeError("agy end_turn contained no final text")
            usage = response.get("usage")
            self._step = _Step.FINISHED
            yield self._result(usage=usage if isinstance(usage, Mapping) else None)

    async def _begin(self) -> None:
        self._step, self._deadline = _Step.RUNNING, None
        await self._request("session/prompt", {"sessionId": self._session, "prompt": self._prompt})

    # --- The RunChannel contract ---

    async def wait_input_ready(self) -> None:
        raise RuntimeError("an agy run takes no further turn")

    async def send(self, text: str, *, uuid: str | None = None) -> DeliveryResult:
        raise RuntimeError("an agy run takes no further turn")

    def end_input(self) -> None:
        if self._step is not _Step.FINISHED:
            self._cancel()
        self._step = _Step.FINISHED
        stdin = self._process.stdin
        if stdin is not None and not stdin.is_closing():
            stdin.close()
