"""Resident model API sessions with persistent neutral conversation history."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from uuid import uuid4
from urllib.parse import urlparse

from ....db import api_sessions
from ... import claude_cli, file_io, log_redaction
from ...ops import OpError
from ...run_usage import Price, Usage, run_usage
from ...turn_request_cap import DEFAULT_REQUEST_CAP
from .. import StopMethod, pricing
from ..cancel import TurnCancel, TurnCancelled
from .adapter import Descriptor, KEY_ENV
from .transcript import DbTranscript, TranscriptMismatch
from .loop import (
    AgentLoop, ErrorKind, LoopEvent, LoopResult, ModelTarget, Outcome, RequestDone, RequestUsage,
    TextDelta, ToolCall, ToolDone, ToolOutcome, ToolSpec, TurnTools, loop_for,
)

FORBIDDEN_ENV = (
    "OPENAI_ORG_ID", "OPENAI_PROJECT_ID", "OPENAI_ADMIN_KEY", "OPENAI_CUSTOM_HEADERS",
    "ANTHROPIC_CUSTOM_HEADERS", "OPENAI_LOG", "ANTHROPIC_LOG",
)
logger = logging.getLogger("looper.agents.runtimes.api")


class _TurnTools:
    """One listing snapshot for both init and every request in this turn."""

    def __init__(self, tools: TurnTools, specs: list[ToolSpec]):
        self._tools, self._specs = tools, specs

    async def specs(self) -> list[ToolSpec]:
        return self._specs

    async def call(self, call: ToolCall) -> ToolOutcome:
        return await self._tools.call(call)


def _arguments(raw: str) -> dict[str, Any]:
    try:
        value = json.loads(raw or '{}')
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _tokens(usage: RequestUsage) -> dict[str, int | None]:
    return {"input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens,
            "cache_read_input_tokens": usage.cache_read_tokens,
            "cache_creation_input_tokens": usage.cache_write_tokens}


def _error_message(result: LoopResult, model: str) -> str:
    status = result.error_status if result.error_status is not None else "no response"
    detail = result.error_message or "unknown error"
    messages = {
        ErrorKind.AUTH: f"the provider refused the API key (HTTP {status}): update it in Settings → LLM Providers",
        ErrorKind.NOT_FOUND: f"the provider has no model {model}",
        ErrorKind.RATE_LIMITED: f"the model API is not available now (HTTP {status}, after retries); try again later",
        ErrorKind.UNAVAILABLE: f"the model API is not available now (HTTP {status}, after retries); try again later",
        ErrorKind.CONTEXT_OVERFLOW: "the conversation is longer than the model's context window; send /new to start a new session",
        ErrorKind.TRUNCATED: "the reply was longer than the output limit and did not finish",
        ErrorKind.INVALID_REQUEST: f"the provider refused the request: {detail}",
        ErrorKind.PROTOCOL: f"the provider's stream could not be read: {detail}",
    }
    return log_redaction.redact(messages[result.error_kind])[:300]


class ApiSession:
    shares_bridge = False
    can_interrupt = True
    pid = None

    def __init__(self, label: str):
        self.label = label
        self._descriptor: Descriptor | None = None
        self._loop: AgentLoop | None = None
        self._totals = Usage()
        self._tools: TurnTools | None = None
        self._session: str | None = None
        self._contexts: dict[str, int | None] = {}
        self._cancel: TurnCancel | None = None
        self._turn_done: asyncio.Event | None = None
        self._max_requests = DEFAULT_REQUEST_CAP  # replaced before every turn by set_turn_budget

    @property
    def started(self) -> bool:
        return self._descriptor is not None

    @property
    def idle(self) -> bool:
        return self._turn_done is None

    @property
    def context_tokens(self) -> int | None:
        return self._contexts.get(self._session)

    @property
    def context_limit(self) -> int:
        window = self._descriptor.context_window if self._descriptor else None
        return min(int(0.7 * (window or 200_000)), 200_000)

    @property
    def context_full(self) -> bool:
        return self.context_tokens is not None and self.context_tokens > self.context_limit

    @property
    def command(self) -> list[str]:
        return self._descriptor.to_argv() if self._descriptor else []

    @property
    def totals(self) -> Usage:
        return self._totals

    def stale(self, signature: Any) -> bool:
        return self.started and signature != self._signature

    async def start(self, command: list[str], *, cwd: str, signature: Any,
                    env: dict[str, str] | None = None, totals: Usage | None = None,
                    autonomous: Callable[[Any], Awaitable[Any]] | None = None,
                    price: Price | None = None) -> None:
        try:
            descriptor = Descriptor.parse(command)
        except ValueError as exc:
            raise OSError(str(exc)) from exc
        key = (env or {}).get(KEY_ENV)
        if not key:
            raise OSError("the provider's API key did not reach the api runtime")
        for name in FORBIDDEN_ENV:
            if name in os.environ:
                raise OSError(f"{name} is set in looper serve's environment; the api runtime does not start with it, "
                              "because the SDK would add it to every request or log: unset it and restart the service")
        prompt = await file_io.read_text(descriptor.system_prompt_file, encoding="utf-8")
        log_redaction.add_secret(key)
        for name in ("openai", "httpx2"):
            logging.getLogger(name).setLevel(logging.WARNING)
        self._loop = loop_for(descriptor.protocol)
        base_url = (env or {}).get("LOOPER_LLMREC_BASE_URL") or descriptor.base_url
        self._target = ModelTarget(descriptor.protocol, base_url, descriptor.model,
                                   descriptor.effort, descriptor.context_window, key)
        self._prompt = prompt
        self._signature, self._totals, self._price = signature, totals or Usage(), price
        self._session = descriptor.session
        if self._session:
            self._contexts[self._session] = await api_sessions.context_tokens(self._session)
        self._descriptor = descriptor

    def set_turn_budget(self, *, max_requests: int) -> None:
        """The most model requests the next turn may make (``turn_request_cap``)."""
        self._max_requests = max_requests

    def set_turn_tools(self, tools: Any) -> None:
        self._tools = tools

    async def run_turn(self, text: str, on_event: Callable[[dict[str, Any]], Awaitable[None]], *,
                       tag: Any = None, stop: Callable[[], claude_cli.CapStop | None] | None = None,
                       cancel: TurnCancel | None = None) -> claude_cli.ResidentTurn:
        self._cancel = cancel or TurnCancel.never()
        self._turn_done = done = asyncio.Event()
        try:
            return await self._run_turn(text, on_event, stop=stop, cancel=self._cancel)
        finally:
            self._tools = None
            self._cancel = None
            self._turn_done = None
            done.set()

    async def _run_turn(self, text, on_event, *, stop, cancel):
        def stopped_before_request():
            return claude_cli.ResidentTurn(
                claude_cli.user_stop_result(), session_started=True, usage=Usage(),
                stopped=StopMethod.CANCEL, usage_complete=True, prompt_sent=cancel.prompt_sent)

        if cancel.requested:
            return stopped_before_request()

        def failed(message, *, session_started=True, typed=None):
            return claude_cli.ResidentTurn(
                {"type": "result", "subtype": "error_during_execution", "is_error": True,
                 "errors": [message], "num_turns": 0,
                 **({"error_kind": typed.error_kind.value, "error_status": typed.error_status} if typed else {})},
                session_started=session_started, usage=Usage(), prompt_sent=False)

        if self._tools is None:
            return failed("the Manager gave the api session no tools")
        sid = self._session or f"api-{uuid4().hex}"
        descriptor = self._descriptor
        transcript = DbTranscript(sid, descriptor.protocol, descriptor.model)
        try:
            history = await transcript.items()
        except TranscriptMismatch:
            return failed(f"session {sid} could not be resumed", session_started=False)
        if self._session and not history:
            return failed(f"session {sid} could not be resumed", session_started=False)
        try:
            specs = await cancel.race(self._tools.specs())
        except TurnCancelled:
            return stopped_before_request()
        except OpError as exc:
            return failed(f"Looper's platform tools are unavailable: {exc}")
        if cancel.requested:
            return stopped_before_request()
        tools = _TurnTools(self._tools, specs)
        model = descriptor.model

        initialized = False

        async def init() -> None:
            nonlocal initialized
            if not initialized:
                initialized = True
                await on_event({"type": "system", "subtype": "init", "session_id": sid, "model": model,
                                "tools": [s.name for s in specs]})

        async def send(event: dict[str, Any]) -> None:
            if not cancel.requested:
                await init()
                await on_event(event)

        async def emit(event: LoopEvent) -> None:
            if isinstance(event, TextDelta):
                await send({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0,
                           "delta": {"type": "text_delta", "text": event.text}}})
            elif isinstance(event, RequestDone):
                if event.record.prompt_tokens is not None:
                    self._contexts[sid] = event.record.prompt_tokens
                await api_sessions.save_context_tokens(sid, event.record.prompt_tokens)
                content = []
                if event.reasoning_summary:
                    content.append({"type": "thinking", "thinking": event.reasoning_summary})
                if event.text:
                    content.append({"type": "text", "text": event.text})
                content.extend({"type": "tool_use", "id": call.call_id, "name": call.name,
                                "input": _arguments(call.arguments)} for call in event.tool_calls)
                await send({"type": "assistant", "message": {"model": model, "role": "assistant",
                            "content": content, "usage": _tokens(event.record.usage)}})
                u = event.record.usage
                await send(pricing.usage_event(model, Usage(input_tokens=u.input_tokens, output_tokens=u.output_tokens,
                           cache_read_tokens=u.cache_read_tokens, cache_creation_tokens=u.cache_write_tokens),
                           **({} if u.complete else {"usage_complete": False})))
            elif isinstance(event, ToolDone):
                await send({"type": "user", "message": {"role": "user", "content": [{"type": "tool_result",
                           "tool_use_id": event.call.call_id, "content": event.outcome.text,
                           "is_error": event.outcome.is_error}]}})

        max_requests = self._max_requests  # this turn's, whatever a later turn is given
        if not self._session:
            await api_sessions.create(sid, descriptor.protocol.value)
        try:
            result = await self._loop.run(target=self._target, system_prompt=self._prompt, user_text=text,
                        session_id=sid, transcript=transcript, tools=tools, cancel=cancel, emit=emit,
                        over_cap=lambda: stop is not None and stop() is not None, max_requests=max_requests)
        finally:
            # An interrupted or failed first request has no conversation to resume.
            if not self._session and await api_sessions.last_turn(sid) is None:
                await api_sessions.delete(sid)
        for request in result.requests:
            u = request.usage
            fields = {
                "agent": self.label, "protocol": descriptor.protocol.value, "model": model,
                "host": urlparse(descriptor.base_url).hostname, "request": request.index, "status": request.status,
                "duration_ms": request.duration_ms, "first_token_ms": request.first_token_ms,
                "retries": request.retries, "input_tokens": u.input_tokens,
                "cache_read_tokens": u.cache_read_tokens, "cache_write_tokens": u.cache_write_tokens,
                "output_tokens": u.output_tokens, "complete": u.complete,
                "upstream_id": log_redaction.redact(request.upstream_id) if request.upstream_id else None,
                "outcome": result.outcome.value,
            }
            logger.info("api_request %s", log_redaction.redact(
                " ".join(f"{key}={value}" for key, value in fields.items())), extra={"api_request": fields})
        if result.outcome is Outcome.CANCELLED and not result.requests:
            return stopped_before_request()
        if result.error_kind is ErrorKind.CONTEXT_OVERFLOW:
            self._contexts[sid] = max(self._contexts.get(sid) or 0, self.context_limit + 1)
            if result.first_request_failed and not initialized:
                # Only retry before any output is visible; streamed text must not be shown twice.
                self._session = sid
                return failed(_error_message(result, model), session_started=False, typed=result)
        if not cancel.requested:
            await init()
        complete = all(r.usage.complete for r in result.requests)
        tokens = {}
        for key in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
            counts = [_tokens(r.usage)[key] for r in result.requests if _tokens(r.usage)[key] is not None]
            tokens[key] = sum(counts) if counts else None
        event = {"type": "result"}
        cap = None
        if result.outcome is Outcome.ANSWERED:
            event.update(subtype="success", is_error=False, result=result.final_text)
        elif result.outcome is Outcome.MAX_REQUESTS:
            event.update(subtype="error_max_turns", is_error=True, errors=[
                f"the turn made {max_requests} model requests, the most a turn may make; it stopped there, and what its tool calls did was not undone"])
        elif result.outcome is Outcome.FAILED:
            # The typed error kind and status, for the failure's class (``failures.api``).
            event.update(subtype="error_during_execution", is_error=True, errors=[_error_message(result, model)],
                         error_kind=result.error_kind.value if result.error_kind is not None else None,
                         error_status=result.error_status)
        elif result.outcome is Outcome.CAPPED:
            cap = stop()
            event.update(cap.result_event)
        elif result.outcome is Outcome.CANCELLED:
            event.update(claude_cli.user_stop_result())
        event.update(session_id=sid, num_turns=len(result.requests), usage=tokens,
                     modelUsage={model: {"inputTokens": tokens["input_tokens"],
                                         "outputTokens": tokens["output_tokens"],
                                         "cacheReadInputTokens": tokens["cache_read_input_tokens"],
                                         "cacheCreationInputTokens": tokens["cache_creation_input_tokens"]}},
                     usage_complete=complete,
                     api={"protocol": descriptor.protocol.value, "requests": len(result.requests),
                          "retries": sum(r.retries for r in result.requests),
                          "incomplete": sum(not r.usage.complete for r in result.requests),
                          "upstream_ids": [log_redaction.redact(r.upstream_id)
                                           for r in result.requests if r.upstream_id][:30]})
        usage = cap.usage if cap else run_usage(event, price=self._price)
        self._totals = self._totals.plus(usage)
        # An interrupted first request created no durable history to resume, even if init was not observed.
        self._session = (None if result.outcome is Outcome.CANCELLED and result.first_request_failed and not history
                         else sid)
        return claude_cli.ResidentTurn(event, session_started=True, usage=usage, prompt_sent=cancel.prompt_sent,
                                       usage_complete=complete,
                                       stopped=StopMethod.CANCEL if result.outcome is Outcome.CANCELLED or cancel.requested else None)

    async def stop(self, *, kill: bool = False) -> None:
        try:
            if self._loop is not None:
                await self._loop.aclose()
        finally:
            self._loop = None
            self._descriptor = None

    async def try_stop_if_idle(self) -> bool:
        """Close the loop of an idle session so its slot can be reused; its saved history resumes it. No await
        between the check and the claim, as ``ResidentClaude`` does."""
        if not self.started or not self.idle:
            return False
        await self.stop()
        return True

    async def interrupt(self) -> StopMethod | None:
        cancel, done = self._cancel, self._turn_done
        if cancel is None:
            return None
        cancel.request()
        try:
            await asyncio.wait_for(done.wait(), timeout=5)
        except TimeoutError:
            pass  # A tool call may still be finishing; never cancel its write.
        return StopMethod.CANCEL
