"""Duplex live worker Chat-mode session adapters across all Looper runtimes.

Keeps runtime command construction and protocol bridging strictly inside
``looper/agents/runtimes/`` so ``LiveWorkerPool`` works against a single
provider-neutral ``LiveChatSession`` interface.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from ..claude_cli import ResidentClaude
from ..run_usage import Usage
from . import ADAPTERS, Capability
from .acp_resident import AcpResidentSession, FallbackAcpResidentSession
from .channel import DeliveryResult
from .codex import codex_total_usage
from .codex_steer import CodexAppServerSession

logger = logging.getLogger(__name__)

LiveEventCallback = (
    Callable[[dict[str, Any]], Awaitable[None]]
    | Callable[[str, str, dict[str, Any]], Awaitable[None]]
)


@dataclass
class LiveStreamState:
    """Per-turn deduplication and tool-name tracking for canonical live streaming events."""

    tool_names: dict[str, str] = field(default_factory=dict)
    started_tools: set[str] = field(default_factory=set)
    streamed_thinking: bool = False
    streamed_text: bool = False


def extract_canonical_events(
    event: Mapping[str, Any],
    *,
    state: LiveStreamState | None = None,
) -> list[tuple[str, str, dict[str, Any]]]:
    """Normalize a raw runtime event dict into canonical ``(kind, text, meta)`` tuples.

    Canonical kinds:
    - ``thinking_delta``: incremental reasoning text chunk
    - ``assistant_delta``: incremental assistant output text chunk
    - ``tool_start``: ``{"tool_use_id", "name", "label"}`` emitted as soon as tool invocation begins
    - ``tool_end``: ``{"tool_use_id", "name", "is_error"}`` emitted when tool completes
    - ``steer``: mid-turn steer delivery event
    """
    st = state if state is not None else LiveStreamState()
    etype = event.get("type")
    out: list[tuple[str, str, dict[str, Any]]] = []

    if etype == "steer":
        text = str(event.get("text") or "")
        meta = dict(event.get("metadata") or {}) if isinstance(event.get("metadata"), Mapping) else {}
        return [("steer", text, meta)]

    if etype == "stream_event":
        inner = event.get("event")
        if not isinstance(inner, Mapping):
            return out
        inner_type = inner.get("type")
        if inner_type == "content_block_delta":
            delta = inner.get("delta")
            if isinstance(delta, Mapping):
                dtype = delta.get("type")
                if dtype == "thinking_delta":
                    chunk = delta.get("thinking")
                    if isinstance(chunk, str) and chunk:
                        st.streamed_thinking = True
                        out.append(("thinking_delta", chunk, {"raw_type": "stream_event"}))
                elif dtype == "text_delta":
                    chunk = delta.get("text")
                    if isinstance(chunk, str) and chunk:
                        st.streamed_text = True
                        out.append(("assistant_delta", chunk, {"raw_type": "stream_event"}))
        elif inner_type == "tool_call_start":
            tid = str(inner.get("tool_use_id") or "")
            name = str(inner.get("name") or "tool")
            label = str(inner.get("label") or name)
            if not tid or tid not in st.started_tools:
                if tid:
                    st.started_tools.add(tid)
                    st.tool_names[tid] = name
                out.append(("tool_start", label, {"tool_use_id": tid, "name": name, "label": label}))
        elif inner_type == "content_block_start":
            cb = inner.get("content_block")
            if isinstance(cb, Mapping) and cb.get("type") == "tool_use":
                tid = str(cb.get("id") or "")
                name = str(cb.get("name") or "tool")
                label = str(cb.get("title") or name)
                if not tid or tid not in st.started_tools:
                    if tid:
                        st.started_tools.add(tid)
                        st.tool_names[tid] = name
                    out.append(("tool_start", label, {"tool_use_id": tid, "name": name, "label": label}))
        return out

    if etype == "assistant":
        msg = event.get("message")
        if isinstance(msg, Mapping):
            for block in msg.get("content") or ():
                if not isinstance(block, Mapping):
                    continue
                btype = block.get("type")
                if btype == "thinking":
                    chunk = block.get("thinking")
                    if isinstance(chunk, str) and chunk and not st.streamed_thinking:
                        out.append(("thinking_delta", chunk, {"raw_type": "assistant"}))
                elif btype == "text":
                    chunk = block.get("text")
                    if isinstance(chunk, str) and chunk and not st.streamed_text:
                        out.append(("assistant_delta", chunk, {"raw_type": "assistant"}))
                elif btype == "tool_use":
                    tid = str(block.get("id") or "")
                    name = str(block.get("name") or "tool")
                    label = str(block.get("title") or name)
                    if tid:
                        st.tool_names[tid] = name
                    if not tid or tid not in st.started_tools:
                        if tid:
                            st.started_tools.add(tid)
                        out.append(("tool_start", label, {"tool_use_id": tid, "name": name, "label": label}))
        # Reset per-message delta guards for the next assistant segment after a tool call.
        st.streamed_thinking = False
        st.streamed_text = False
        return out

    if etype == "user":
        msg = event.get("message")
        if isinstance(msg, Mapping):
            for block in msg.get("content") or ():
                if not isinstance(block, Mapping) or block.get("type") != "tool_result":
                    continue
                tid = str(block.get("tool_use_id") or "")
                name = st.tool_names.get(tid) or str(block.get("name") or "tool")
                is_error = bool(block.get("is_error", False))
                content = block.get("content")
                text = content if isinstance(content, str) else ""
                out.append(("tool_end", text, {"tool_use_id": tid, "name": name, "is_error": is_error}))
        return out

    return out


def _accepts_canonical_triple(callback: Callable[..., Awaitable[None]]) -> bool:
    """True when ``callback`` accepts ``(kind, text, meta)`` instead of a single raw event dict."""
    try:
        sig = inspect.signature(callback)
    except (TypeError, ValueError):
        return False
    positional = [
        p
        for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    return len(positional) >= 3


class _LiveEventEmitter:
    """Dispatches events to either ``on_event(kind, text, meta)`` or legacy ``on_event(event_dict)``."""

    def __init__(self, on_event: LiveEventCallback, *, runtime_type: str) -> None:
        self._on_event = on_event
        self._runtime_type = runtime_type
        self._triple = _accepts_canonical_triple(on_event)
        self._state = LiveStreamState()

    async def emit_raw(self, event: dict[str, Any]) -> None:
        if self._triple:
            cb: Any = self._on_event
            for kind, text, meta in extract_canonical_events(event, state=self._state):
                await cb(kind, text, meta)
        else:
            cb_dict: Any = self._on_event
            await cb_dict(event)

    async def emit_steer(self, text: str) -> None:
        meta = {"runtime": self._runtime_type, "delivery": "accepted"}
        if self._triple:
            cb: Any = self._on_event
            await cb("steer", text, meta)
        else:
            cb_dict: Any = self._on_event
            await cb_dict({"type": "steer", "kind": "steer", "text": text, "metadata": meta})


@dataclass
class LiveTurnResult:
    """Normalized outcome of one turn on a live worker session."""

    outcome: str = "succeeded"  # "succeeded" | "failed"
    summary: str = ""
    session_id: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    cache_creation_1h_tokens: int | None = None
    total_input_tokens: int = 0
    cost_usd: float | None = None
    usage_reported: bool = False
    cost_reported: bool = False
    duration_ms: int = 0
    cold_start_ms: int = 0
    model: str | None = None
    interrupted: bool = False
    error: str | None = None
    session_lost: bool = False
    native_system_prompt_sent: bool | None = None
    files_modified: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.cache_read_tokens and not self.cached_input_tokens:
            self.cached_input_tokens = int(self.cache_read_tokens)
        elif self.cached_input_tokens and not self.cache_read_tokens:
            self.cache_read_tokens = int(self.cached_input_tokens)
        if self.total_input_tokens == 0 and (
            self.input_tokens or self.cached_input_tokens or self.cache_creation_tokens
        ):
            self.total_input_tokens = max(
                0,
                int(self.input_tokens) + int(self.cached_input_tokens) + int(self.cache_creation_tokens),
            )
        if (
            self.input_tokens
            or self.output_tokens
            or self.cached_input_tokens
            or self.cache_read_tokens
            or self.cache_creation_tokens
            or self.total_input_tokens
        ):
            self.usage_reported = True
        if self.cost_usd is not None:
            self.cost_usd = float(self.cost_usd)
            self.cost_reported = True


class LiveChatSession(Protocol):
    """Provider-neutral duplex live worker session interface."""

    transport_mode: str  # "duplex_chat" | "per_turn_fallback"
    runtime_type: str

    @property
    def session_id(self) -> str | None: ...

    @property
    def can_steer(self) -> bool: ...

    async def start(self) -> None: ...

    async def run_turn(
        self,
        prompt: str,
        on_event: LiveEventCallback,
    ) -> LiveTurnResult: ...

    async def steer(self, text: str) -> DeliveryResult: ...

    async def interrupt(self) -> bool: ...

    async def stop(self) -> None: ...


def _extract_tokens(event: Mapping[str, Any]) -> tuple[int, int]:
    """Return ``(cached_input_tokens, total_input_tokens)`` from a result or usage event."""
    metrics = _extract_usage_metrics(event)
    return metrics["cached_input_tokens"], metrics["total_input_tokens"]


def _new_usage_acc() -> dict[str, Any]:
    return {
        "input_tokens": 0,
        "output_tokens": 0,
        "cached_input_tokens": 0,
        "cache_creation_tokens": 0,
        "cache_creation_1h_tokens": None,
        "total_input_tokens": 0,
        "cost_usd": None,
        "usage_reported": False,
        "cost_reported": False,
        "duration_ms": 0,
        "model": None,
    }


def _opt_int(mapping: Mapping[str, Any], *keys: str) -> int | None:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            return val
    return None


def _extract_usage_metrics(event: Mapping[str, Any]) -> dict[str, Any]:
    """Extract normalized token counts, cost, duration, and model from a runtime event."""
    out = _new_usage_acc()
    raw_model = event.get("model")
    if not isinstance(raw_model, str) or not raw_model.strip():
        msg = event.get("message")
        if isinstance(msg, Mapping):
            raw_model = msg.get("model")
    if isinstance(raw_model, str) and raw_model.strip():
        out["model"] = raw_model.strip()

    for dur_key in ("duration_ms", "durationMs", "duration_api_ms"):
        raw_dur = event.get(dur_key)
        if isinstance(raw_dur, (int, float)) and not isinstance(raw_dur, bool) and raw_dur > 0:
            out["duration_ms"] = int(raw_dur)
            break

    for cost_key in ("total_cost_usd", "cost_usd", "costUsd"):
        raw_cost = event.get(cost_key)
        if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool) and raw_cost >= 0:
            out["cost_usd"] = float(raw_cost)
            out["cost_reported"] = True
            break

    usage = event.get("usage")
    if not isinstance(usage, Mapping):
        msg = event.get("message")
        if isinstance(msg, Mapping) and isinstance(msg.get("usage"), Mapping):
            usage = msg["usage"]
    if not isinstance(usage, Mapping):
        return out

    if not out["cost_reported"]:
        for cost_key in ("cost_usd", "total_cost_usd", "costUsd"):
            raw_cost = usage.get(cost_key)
            if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool) and raw_cost >= 0:
                out["cost_usd"] = float(raw_cost)
                out["cost_reported"] = True
                break

    if event.get("subtype") == "codex_usage" and event.get("usage_scope") != "turn_delta":
        normalized = codex_total_usage(usage)
        if normalized != Usage():
            in_tok = normalized.input_tokens or 0
            out_tok = normalized.output_tokens or 0
            cached = normalized.cache_read_tokens or 0
            cc_tok = normalized.cache_creation_tokens or 0
            out["input_tokens"] = max(0, in_tok)
            out["output_tokens"] = max(0, out_tok)
            out["cached_input_tokens"] = max(0, cached)
            out["cache_creation_tokens"] = max(0, cc_tok)
            out["total_input_tokens"] = max(0, in_tok + cached + cc_tok)
            out["usage_reported"] = True
        return out

    cached_opt = _opt_int(
        usage,
        "cache_read_input_tokens",
        "cache_read_tokens",
        "cached_input_tokens",
        "cachedInputTokens",
        "cachedReadTokens",
    )
    raw_in_opt = _opt_int(usage, "input_tokens", "inputTokens")
    raw_out_opt = _opt_int(usage, "output_tokens", "outputTokens")
    cache_create_opt = _opt_int(
        usage,
        "cache_creation_input_tokens",
        "cache_creation_tokens",
        "cache_write_input_tokens",
        "cacheWriteInputTokens",
        "cachedWriteTokens",
    )
    split = usage.get("cache_creation")
    if isinstance(split, Mapping):
        one_hour_opt = _opt_int(split, "ephemeral_1h_input_tokens")
        if one_hour_opt is None:
            one_hour_opt = 0
    else:
        one_hour_opt = _opt_int(usage, "cache_creation_1h_tokens", "ephemeral_1h_input_tokens")
    if (
        cached_opt is None
        and raw_in_opt is None
        and raw_out_opt is None
        and cache_create_opt is None
    ):
        return out

    cached = cached_opt or 0
    raw_in = raw_in_opt or 0
    raw_out = raw_out_opt or 0
    cache_create = cache_create_opt or 0
    total = raw_in + cached + cache_create
    out["input_tokens"] = max(0, raw_in)
    out["output_tokens"] = max(0, raw_out)
    out["cached_input_tokens"] = max(0, cached)
    out["cache_creation_tokens"] = max(0, cache_create)
    out["cache_creation_1h_tokens"] = one_hour_opt
    out["total_input_tokens"] = max(0, total)
    out["usage_reported"] = True
    return out


def _merge_usage(acc: dict[str, Any], metrics: Mapping[str, Any]) -> None:
    if metrics.get("usage_reported"):
        acc["usage_reported"] = True
        acc["cached_input_tokens"] = max(acc["cached_input_tokens"], int(metrics["cached_input_tokens"]))
        acc["cache_creation_tokens"] = max(acc["cache_creation_tokens"], int(metrics["cache_creation_tokens"]))
        one_hour = metrics.get("cache_creation_1h_tokens")
        if one_hour is not None:
            prev_1h = acc.get("cache_creation_1h_tokens")
            acc["cache_creation_1h_tokens"] = int(one_hour) if prev_1h is None else max(int(prev_1h), int(one_hour))
        acc["total_input_tokens"] = max(acc["total_input_tokens"], int(metrics["total_input_tokens"]))
        acc["input_tokens"] = max(acc["input_tokens"], int(metrics["input_tokens"]))
        acc["output_tokens"] = max(acc["output_tokens"], int(metrics["output_tokens"]))
    if metrics.get("cost_reported") and metrics.get("cost_usd") is not None:
        val = float(metrics["cost_usd"])
        acc["cost_reported"] = True
        acc["cost_usd"] = val if acc["cost_usd"] is None else max(float(acc["cost_usd"]), val)
    if metrics["duration_ms"] > 0:
        acc["duration_ms"] = max(acc["duration_ms"], int(metrics["duration_ms"]))
    if metrics["model"]:
        acc["model"] = metrics["model"]


def _merge_turn_usage_obj(acc: dict[str, Any], turn_usage: Any) -> None:
    if turn_usage is None:
        return
    cached_raw = getattr(turn_usage, "cache_read_input_tokens", None)
    if cached_raw is None:
        cached_raw = getattr(turn_usage, "cache_read_tokens", None)
    in_raw = getattr(turn_usage, "input_tokens", None)
    out_raw = getattr(turn_usage, "output_tokens", None)
    cc_raw = getattr(turn_usage, "cache_creation_input_tokens", None)
    if cc_raw is None:
        cc_raw = getattr(turn_usage, "cache_creation_tokens", None)
    one_hour_raw = getattr(turn_usage, "cache_creation_1h_tokens", None)
    if any(v is not None for v in (cached_raw, in_raw, out_raw, cc_raw)):
        cached = int(cached_raw or 0)
        in_tok = int(in_raw or 0)
        out_tok = int(out_raw or 0)
        cc_tok = int(cc_raw or 0)
        acc["usage_reported"] = True
        acc["cached_input_tokens"] = max(acc["cached_input_tokens"], cached)
        acc["cache_creation_tokens"] = max(acc["cache_creation_tokens"], cc_tok)
        if isinstance(one_hour_raw, int) and not isinstance(one_hour_raw, bool) and one_hour_raw >= 0:
            prev_1h = acc.get("cache_creation_1h_tokens")
            acc["cache_creation_1h_tokens"] = one_hour_raw if prev_1h is None else max(int(prev_1h), one_hour_raw)
        acc["input_tokens"] = max(acc["input_tokens"], in_tok)
        acc["output_tokens"] = max(acc["output_tokens"], out_tok)
        acc["total_input_tokens"] = max(acc["total_input_tokens"], in_tok + cached + cc_tok)
    cost_raw = getattr(turn_usage, "cost_usd", None)
    if isinstance(cost_raw, (int, float)) and not isinstance(cost_raw, bool) and cost_raw >= 0:
        val = float(cost_raw)
        acc["cost_reported"] = True
        acc["cost_usd"] = val if acc["cost_usd"] is None else max(float(acc["cost_usd"]), val)


def _extract_result_text(event: Mapping[str, Any]) -> str:
    text = event.get("result")
    if isinstance(text, str) and text.strip():
        return text.strip()
    return ""


class ClaudeLiveSession:
    """Duplex ``stream-json`` live session over ``ResidentClaude``."""

    transport_mode = "duplex_chat"
    runtime_type = "claude-code"

    def __init__(
        self,
        *,
        label: str,
        command: list[str],
        cwd: str,
        env: Mapping[str, str] | None,
        signature: Any,
        resume_session_id: str | None = None,
        resume_args: list[str] | None = None,
    ) -> None:
        self._resident = ResidentClaude(label=label)
        self._command = list(command)
        self._cwd = cwd
        self._env = dict(env) if env is not None else None
        self._signature = signature
        self._resume_session_id = resume_session_id
        self._resume_args = list(resume_args or ())
        self._session_id: str | None = resume_session_id
        self._active_emitter: _LiveEventEmitter | None = None
        self._pending_cold_start_ms: int = 0

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def can_steer(self) -> bool:
        return True

    async def start(self) -> None:
        if self._resident.started:
            return
        t0 = time.monotonic()
        cmd = [*self._command, *self._resume_args] if (self._resume_session_id and self._resume_args) else list(self._command)
        await self._resident.start(cmd, cwd=self._cwd, signature=self._signature, env=self._env)
        self._pending_cold_start_ms = max(0, int((time.monotonic() - t0) * 1000))

    async def run_turn(
        self,
        prompt: str,
        on_event: LiveEventCallback,
    ) -> LiveTurnResult:
        was_resuming = bool(self._resume_session_id and not self._resident.started)
        await self.start()
        cold_start_ms = self._pending_cold_start_ms
        self._pending_cold_start_ms = 0
        turn_t0 = time.monotonic()
        acc = _new_usage_acc()
        last_text = ""
        emitter = _LiveEventEmitter(on_event, runtime_type=self.runtime_type)
        self._active_emitter = emitter

        async def _collect(event: dict[str, Any]) -> None:
            nonlocal last_text
            sid = event.get("session_id")
            if isinstance(sid, str) and sid:
                self._session_id = sid
            _merge_usage(acc, _extract_usage_metrics(event))
            if event.get("type") == "assistant":
                msg = event.get("message")
                if isinstance(msg, Mapping):
                    for block in msg.get("content") or ():
                        if isinstance(block, Mapping) and block.get("type") == "text" and isinstance(block.get("text"), str):
                            last_text = block["text"]
            await emitter.emit_raw(event)

        try:
            turn = await self._resident.run_turn(prompt, _collect)
        finally:
            if self._active_emitter is emitter:
                self._active_emitter = None
        wall_ms = max(0, int((time.monotonic() - turn_t0) * 1000))
        result_event = turn.result_event or {}
        if isinstance(result_event.get("session_id"), str) and result_event["session_id"]:
            self._session_id = result_event["session_id"]
        _merge_usage(acc, _extract_usage_metrics(result_event))
        _merge_turn_usage_obj(acc, getattr(turn, "usage", None))
        session_started = getattr(turn, "session_started", True)
        exit_code = getattr(turn, "exit_code", None)
        no_result_failure = turn.result_event is None and turn.stopped is None and (
            not session_started or exit_code not in (None, 0)
        )
        session_lost = bool(was_resuming and not session_started and turn.stopped is None)
        is_error = bool(result_event.get("is_error")) or no_result_failure or session_lost
        summary = _extract_result_text(result_event) or last_text
        errors = result_event.get("errors")
        err_msg = "; ".join(str(e) for e in errors) if isinstance(errors, list) and errors else None
        if not err_msg and session_lost:
            err_msg = f"saved provider session {self._resume_session_id} could not be resumed"
        elif not err_msg and no_result_failure:
            err_msg = f"runtime turn ended without a result (exit_code={exit_code})"
        return LiveTurnResult(
            outcome="failed" if is_error else "succeeded",
            summary=summary,
            session_id=self._session_id,
            input_tokens=acc["input_tokens"],
            output_tokens=acc["output_tokens"],
            cached_input_tokens=acc["cached_input_tokens"],
            cache_read_tokens=acc["cached_input_tokens"],
            cache_creation_tokens=acc["cache_creation_tokens"],
            cache_creation_1h_tokens=acc["cache_creation_1h_tokens"],
            total_input_tokens=acc["total_input_tokens"],
            cost_usd=acc["cost_usd"],
            usage_reported=acc["usage_reported"],
            cost_reported=acc["cost_reported"],
            duration_ms=acc["duration_ms"] or wall_ms,
            cold_start_ms=cold_start_ms,
            model=acc["model"],
            interrupted=turn.stopped is not None,
            error=err_msg,
            session_lost=session_lost,
            native_system_prompt_sent=self.native_system_prompt_sent,
        )

    async def steer(self, text: str) -> DeliveryResult:
        if not self._resident.started:
            return DeliveryResult.REJECTED
        emitter = self._active_emitter
        try:
            merged = await self._resident.write_mid_turn(text)
            if merged:
                if emitter is not None:
                    await emitter.emit_steer(text)
                return DeliveryResult.ACCEPTED
            return DeliveryResult.REJECTED
        except Exception:
            logger.debug("ClaudeLiveSession mid-turn steer failed", exc_info=True)
            return DeliveryResult.REJECTED

    async def interrupt(self) -> bool:
        if not self._resident.started:
            return False
        stopped = await self._resident.interrupt()
        return stopped is not None

    async def stop(self) -> None:
        await self._resident.stop()


class CodexLiveSession:
    """Duplex JSON-RPC live session over persistent ``codex app-server``."""

    transport_mode = "duplex_chat"

    def __init__(self, app_session: CodexAppServerSession, *, runtime_type: str = "codex") -> None:
        self._app = app_session
        self.runtime_type = runtime_type
        self._active_emitter: _LiveEventEmitter | None = None
        self._started_once: bool = False
        self._pending_cold_start_ms: int = 0
        self._cumulative_baseline: Usage = Usage()

    @property
    def session_id(self) -> str | None:
        return self._app.session_id

    @property
    def can_steer(self) -> bool:
        return True

    async def start(self) -> None:
        if self._started_once:
            return
        t0 = time.monotonic()
        await self._app.start()
        self._started_once = True
        self._pending_cold_start_ms = max(0, int((time.monotonic() - t0) * 1000))

    async def run_turn(
        self,
        prompt: str,
        on_event: LiveEventCallback,
    ) -> LiveTurnResult:
        cold_start_ms = self._pending_cold_start_ms
        self._pending_cold_start_ms = 0
        turn_t0 = time.monotonic()
        acc = _new_usage_acc()
        authoritative_usage: Usage | None = None
        fallback_usage: Usage | None = None
        turn_raw_cumulative: Usage | None = None
        last_text = ""
        saw_result = False
        is_error = False
        err_msg: str | None = None
        interrupted = False
        emitter = _LiveEventEmitter(on_event, runtime_type=self.runtime_type)
        self._active_emitter = emitter

        try:
            async for event in self._app.run_turn(prompt):
                etype = event.get("type")
                if etype == "usage" and isinstance(event.get("usage"), Mapping):
                    u = Usage.from_dict(dict(event["usage"]))
                    if u != Usage():
                        authoritative_usage = u
                    if isinstance(event.get("model"), str) and event["model"].strip():
                        acc["model"] = event["model"].strip()
                elif etype == "system" and event.get("subtype") == "codex_usage" and isinstance(event.get("usage"), Mapping):
                    if event.get("usage_scope") == "turn_delta":
                        metrics = _extract_usage_metrics(event)
                        if metrics["usage_reported"]:
                            fallback_usage = Usage(
                                input_tokens=metrics["input_tokens"],
                                output_tokens=metrics["output_tokens"],
                                cache_read_tokens=metrics["cached_input_tokens"],
                                cache_creation_tokens=metrics["cache_creation_tokens"],
                                cache_creation_1h_tokens=metrics["cache_creation_1h_tokens"],
                            )
                    else:
                        cum = codex_total_usage(event["usage"])
                        if cum != Usage():
                            turn_raw_cumulative = cum
                            fallback_usage = cum.since(self._cumulative_baseline)
                else:
                    _merge_usage(acc, _extract_usage_metrics(event))
                if etype == "assistant":
                    msg = event.get("message")
                    if isinstance(msg, Mapping):
                        for block in msg.get("content") or ():
                            if isinstance(block, Mapping) and block.get("type") == "text" and isinstance(block.get("text"), str):
                                last_text = block["text"]
                elif etype == "result":
                    saw_result = True
                    is_error = bool(event.get("is_error"))
                    if res_text := _extract_result_text(event):
                        last_text = res_text
                    errors = event.get("errors")
                    if isinstance(errors, list) and errors:
                        err_msg = "; ".join(str(e) for e in errors)
                        if "interrupted" in err_msg.lower():
                            interrupted = True
                await emitter.emit_raw(event)
        finally:
            if self._active_emitter is emitter:
                self._active_emitter = None
            if turn_raw_cumulative is not None:
                self._cumulative_baseline = turn_raw_cumulative
        if not saw_result:
            is_error = True
            if not err_msg:
                err_msg = "Codex turn ended before turn/completed"
        final_usage = authoritative_usage if authoritative_usage is not None else fallback_usage
        if final_usage is not None:
            in_tok = max(0, int(final_usage.input_tokens or 0))
            out_tok = max(0, int(final_usage.output_tokens or 0))
            cached = max(0, int(final_usage.cache_read_tokens or 0))
            cc_tok = max(0, int(final_usage.cache_creation_tokens or 0))
            acc["input_tokens"] = in_tok
            acc["output_tokens"] = out_tok
            acc["cached_input_tokens"] = cached
            acc["cache_creation_tokens"] = cc_tok
            if final_usage.cache_creation_1h_tokens is not None:
                acc["cache_creation_1h_tokens"] = max(0, int(final_usage.cache_creation_1h_tokens))
            acc["total_input_tokens"] = in_tok + cached + cc_tok
            acc["usage_reported"] = True
        wall_ms = max(0, int((time.monotonic() - turn_t0) * 1000))
        return LiveTurnResult(
            outcome="failed" if is_error else "succeeded",
            summary=last_text,
            session_id=self._app.session_id,
            input_tokens=acc["input_tokens"],
            output_tokens=acc["output_tokens"],
            cached_input_tokens=acc["cached_input_tokens"],
            cache_read_tokens=acc["cached_input_tokens"],
            cache_creation_tokens=acc["cache_creation_tokens"],
            cache_creation_1h_tokens=acc["cache_creation_1h_tokens"],
            total_input_tokens=acc["total_input_tokens"],
            cost_usd=acc["cost_usd"],
            usage_reported=acc["usage_reported"],
            cost_reported=acc["cost_reported"],
            duration_ms=acc["duration_ms"] or wall_ms,
            cold_start_ms=cold_start_ms,
            model=acc["model"],
            interrupted=interrupted,
            error=err_msg,
        )

    async def steer(self, text: str) -> DeliveryResult:
        emitter = self._active_emitter
        res = await self._app.steer(text)
        if res is DeliveryResult.ACCEPTED and emitter is not None:
            await emitter.emit_steer(text)
        return res

    async def interrupt(self) -> bool:
        return await self._app.interrupt()

    async def stop(self) -> None:
        await self._app.stop()


class AcpLiveSession:
    """Live session over ``AcpResidentSession`` (``agy``, ``dsh``, and other ACP v1 runtimes)."""

    transport_mode = "duplex_chat"
    transport_kind = "acp"

    def __init__(
        self,
        resident: AcpResidentSession | FallbackAcpResidentSession,
        *,
        runtime_type: str,
        command: list[str],
        cwd: str,
        env: Mapping[str, str] | None,
        signature: Any,
        resume_session_id: str | None = None,
        resume_args: list[str] | None = None,
    ) -> None:
        self._resident = resident
        self.runtime_type = runtime_type
        self._command = list(command)
        self._cwd = cwd
        self._env = dict(env) if env is not None else None
        self._signature = signature
        self._resume_session_id = resume_session_id
        self._resume_args = list(resume_args or ())
        self._session_id: str | None = resume_session_id
        self._active_emitter: _LiveEventEmitter | None = None
        self._pending_cold_start_ms: int = 0

    @property
    def _acp(self) -> AcpResidentSession | None:
        if isinstance(self._resident, AcpResidentSession):
            return self._resident
        inner = getattr(self._resident, "_acp", None)
        return inner if isinstance(inner, AcpResidentSession) else None

    @property
    def session_id(self) -> str | None:
        acp = self._acp
        if acp is not None and acp.session_id:
            self._session_id = acp.session_id
        return self._session_id

    @property
    def can_steer(self) -> bool:
        acp = self._acp
        return bool(acp is not None and acp.can_steer)

    @property
    def native_system_prompt_sent(self) -> bool | None:
        acp = self._acp
        if acp is None:
            return None
        return acp.native_system_prompt_sent

    async def start(self) -> None:
        if self._resident.started:
            return
        t0 = time.monotonic()
        cmd = [*self._command, *self._resume_args] if (self._resume_session_id and self._resume_args) else list(self._command)
        await self._resident.start(cmd, cwd=self._cwd, signature=self._signature, env=self._env)
        self._pending_cold_start_ms = max(0, int((time.monotonic() - t0) * 1000))

    async def run_turn(
        self,
        prompt: str,
        on_event: LiveEventCallback,
    ) -> LiveTurnResult:
        acp_before = self._acp
        was_resuming = bool(
            (self._resume_session_id or (acp_before is not None and acp_before.session_id))
            and not self._resident.started
        )
        await self.start()
        cold_start_ms = self._pending_cold_start_ms
        self._pending_cold_start_ms = 0
        acp_after_start = self._acp or self._resident
        consume_lost = getattr(acp_after_start, "consume_replaced_lost_session", None)
        if was_resuming and callable(consume_lost) and consume_lost():
            return LiveTurnResult(
                outcome="failed",
                summary="",
                session_id=self.session_id,
                cold_start_ms=cold_start_ms,
                error=f"saved ACP session {self._resume_session_id or self._session_id} could not be resumed",
                session_lost=True,
            )
        turn_t0 = time.monotonic()
        acc = _new_usage_acc()
        last_text = ""
        emitter = _LiveEventEmitter(on_event, runtime_type=self.runtime_type)
        self._active_emitter = emitter

        async def _collect(event: dict[str, Any]) -> None:
            nonlocal last_text
            sid = event.get("session_id")
            if isinstance(sid, str) and sid:
                self._session_id = sid
            _merge_usage(acc, _extract_usage_metrics(event))
            if event.get("type") == "assistant":
                msg = event.get("message")
                if isinstance(msg, Mapping):
                    for block in msg.get("content") or ():
                        if isinstance(block, Mapping) and block.get("type") == "text" and isinstance(block.get("text"), str):
                            last_text = block["text"]
            await emitter.emit_raw(event)

        try:
            turn = await self._resident.run_turn(prompt, _collect)
        finally:
            if self._active_emitter is emitter:
                self._active_emitter = None
        wall_ms = max(0, int((time.monotonic() - turn_t0) * 1000))
        result_event = turn.result_event or {}
        if isinstance(result_event.get("session_id"), str) and result_event["session_id"]:
            self._session_id = result_event["session_id"]
        _merge_usage(acc, _extract_usage_metrics(result_event))
        _merge_turn_usage_obj(acc, getattr(turn, "usage", None))
        session_started = getattr(turn, "session_started", True)
        exit_code = getattr(turn, "exit_code", None)
        acp_after = self._acp
        replaced_lost = bool(
            acp_after is not None
            and hasattr(acp_after, "consume_replaced_lost_session")
            and acp_after.consume_replaced_lost_session()
        )
        no_result_failure = turn.result_event is None and turn.stopped is None and (
            not session_started or exit_code not in (None, 0)
        )
        session_lost = bool(
            (was_resuming and not session_started and turn.stopped is None)
            or (replaced_lost and not session_started)
        )
        is_error = bool(result_event.get("is_error")) or no_result_failure or session_lost
        summary = _extract_result_text(result_event) or last_text
        errors = result_event.get("errors")
        err_msg = "; ".join(str(e) for e in errors) if isinstance(errors, list) and errors else None
        if not err_msg and session_lost:
            err_msg = f"saved ACP session {self._resume_session_id or self._session_id} could not be resumed"
        elif not err_msg and no_result_failure:
            err_msg = f"ACP turn ended without a result (exit_code={exit_code})"
        return LiveTurnResult(
            outcome="failed" if is_error else "succeeded",
            summary=summary,
            session_id=self.session_id,
            input_tokens=acc["input_tokens"],
            output_tokens=acc["output_tokens"],
            cached_input_tokens=acc["cached_input_tokens"],
            cache_read_tokens=acc["cached_input_tokens"],
            cache_creation_tokens=acc["cache_creation_tokens"],
            cache_creation_1h_tokens=acc["cache_creation_1h_tokens"],
            total_input_tokens=acc["total_input_tokens"],
            cost_usd=acc["cost_usd"],
            usage_reported=acc["usage_reported"],
            cost_reported=acc["cost_reported"],
            duration_ms=acc["duration_ms"] or wall_ms,
            cold_start_ms=cold_start_ms,
            model=acc["model"],
            interrupted=turn.stopped is not None,
            error=err_msg,
            session_lost=session_lost,
            native_system_prompt_sent=self.native_system_prompt_sent,
        )

    async def steer(self, text: str) -> DeliveryResult:
        acp = self._acp
        if acp is None or not acp.can_steer:
            return DeliveryResult.REJECTED
        emitter = self._active_emitter
        res = await acp.steer(text)
        if res is DeliveryResult.ACCEPTED and emitter is not None:
            await emitter.emit_steer(text)
        return res

    async def interrupt(self) -> bool:
        stopped = await self._resident.interrupt()
        return stopped is not None

    async def stop(self) -> None:
        await self._resident.stop()


AgyLiveSession = AcpLiveSession


class ResidentFallbackLiveSession:
    """Generic resident/per-turn fallback wrapper for runtimes without native duplex steering."""

    def __init__(
        self,
        resident: Any,
        *,
        runtime_type: str,
        command: list[str],
        cwd: str,
        env: Mapping[str, str] | None,
        signature: Any,
        transport_mode: str = "per_turn_fallback",
        resume_session_id: str | None = None,
        resume_args: list[str] | None = None,
    ) -> None:
        self._resident = resident
        self.runtime_type = runtime_type
        self.transport_mode = transport_mode
        self._command = list(command)
        self._cwd = cwd
        self._env = dict(env) if env is not None else None
        self._signature = signature
        self._resume_session_id = resume_session_id
        self._resume_args = list(resume_args or ())
        self._session_id: str | None = resume_session_id
        self._active_emitter: _LiveEventEmitter | None = None
        self._pending_cold_start_ms: int = 0

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def can_steer(self) -> bool:
        return hasattr(self._resident, "steer") and bool(getattr(self._resident, "can_steer", False))

    async def start(self) -> None:
        if getattr(self._resident, "started", False):
            return
        t0 = time.monotonic()
        cmd = [*self._command, *self._resume_args] if (self._resume_session_id and self._resume_args) else list(self._command)
        await self._resident.start(cmd, cwd=self._cwd, signature=self._signature, env=self._env)
        self._pending_cold_start_ms = max(0, int((time.monotonic() - t0) * 1000))

    async def run_turn(
        self,
        prompt: str,
        on_event: LiveEventCallback,
    ) -> LiveTurnResult:
        was_resuming = bool(self._resume_session_id and not getattr(self._resident, "started", False))
        await self.start()
        cold_start_ms = self._pending_cold_start_ms
        self._pending_cold_start_ms = 0
        turn_t0 = time.monotonic()
        acc = _new_usage_acc()
        last_text = ""
        emitter = _LiveEventEmitter(on_event, runtime_type=self.runtime_type)
        self._active_emitter = emitter

        async def _collect(event: dict[str, Any]) -> None:
            nonlocal last_text
            sid = event.get("session_id")
            if isinstance(sid, str) and sid:
                self._session_id = sid
            _merge_usage(acc, _extract_usage_metrics(event))
            if event.get("type") == "assistant":
                msg = event.get("message")
                if isinstance(msg, Mapping):
                    for block in msg.get("content") or ():
                        if isinstance(block, Mapping) and block.get("type") == "text" and isinstance(block.get("text"), str):
                            last_text = block["text"]
            await emitter.emit_raw(event)

        try:
            turn = await self._resident.run_turn(prompt, _collect)
        finally:
            if self._active_emitter is emitter:
                self._active_emitter = None
        wall_ms = max(0, int((time.monotonic() - turn_t0) * 1000))
        result_event = turn.result_event or {}
        if isinstance(result_event.get("session_id"), str) and result_event["session_id"]:
            self._session_id = result_event["session_id"]
        _merge_usage(acc, _extract_usage_metrics(result_event))
        _merge_turn_usage_obj(acc, getattr(turn, "usage", None))
        session_started = getattr(turn, "session_started", True)
        exit_code = getattr(turn, "exit_code", None)
        no_result_failure = turn.result_event is None and turn.stopped is None and (
            not session_started or exit_code not in (None, 0)
        )
        session_lost = bool(was_resuming and not session_started and turn.stopped is None)
        is_error = bool(result_event.get("is_error")) or no_result_failure or session_lost
        summary = _extract_result_text(result_event) or last_text
        errors = result_event.get("errors")
        err_msg = "; ".join(str(e) for e in errors) if isinstance(errors, list) and errors else None
        if not err_msg and session_lost:
            err_msg = f"saved provider session {self._resume_session_id} could not be resumed"
        elif not err_msg and no_result_failure:
            err_msg = f"runtime turn ended without a result (exit_code={exit_code})"
        return LiveTurnResult(
            outcome="failed" if is_error else "succeeded",
            summary=summary,
            session_id=self._session_id,
            input_tokens=acc["input_tokens"],
            output_tokens=acc["output_tokens"],
            cached_input_tokens=acc["cached_input_tokens"],
            cache_read_tokens=acc["cached_input_tokens"],
            cache_creation_tokens=acc["cache_creation_tokens"],
            cache_creation_1h_tokens=acc["cache_creation_1h_tokens"],
            total_input_tokens=acc["total_input_tokens"],
            cost_usd=acc["cost_usd"],
            usage_reported=acc["usage_reported"],
            cost_reported=acc["cost_reported"],
            duration_ms=acc["duration_ms"] or wall_ms,
            cold_start_ms=cold_start_ms,
            model=acc["model"],
            interrupted=turn.stopped is not None,
            error=err_msg,
            session_lost=session_lost,
            native_system_prompt_sent=self.native_system_prompt_sent,
        )

    async def steer(self, text: str) -> DeliveryResult:
        if self.can_steer:
            emitter = self._active_emitter
            res = await self._resident.steer(text)
            if res is DeliveryResult.ACCEPTED and emitter is not None:
                await emitter.emit_steer(text)
            return res
        return DeliveryResult.REJECTED

    async def interrupt(self) -> bool:
        if hasattr(self._resident, "interrupt"):
            stopped = await self._resident.interrupt()
            return stopped is not None
        return False

    async def stop(self) -> None:
        if hasattr(self._resident, "stop"):
            await self._resident.stop()


def build_live_session(
    *,
    launch: Any,
    work_dir: str,
    prompt_file: Path,
    label: str,
    signature: str,
    resume_session_id: str | None = None,
    session_dir: Path | None = None,
) -> LiveChatSession:
    """Build a duplex ``LiveChatSession`` for ``launch`` using its registered runtime adapter."""
    profile = launch.profile
    runtime_type = str(profile.runtime.type)
    adapter = ADAPTERS.get(runtime_type) or launch.runtime
    executable = profile.runtime.executable or adapter.default_executable
    env = adapter.environment(launch)

    if runtime_type == "claude-code":
        command = adapter.resident_command(executable, cwd=work_dir, prompt_file=prompt_file, launch=launch)
        resume_args = adapter.resume_args(resume_session_id) if resume_session_id else []
        return ClaudeLiveSession(
            label=label,
            command=command,
            cwd=work_dir,
            env=env,
            signature=signature,
            resume_session_id=resume_session_id,
            resume_args=resume_args,
        )

    if runtime_type in ("codex", "coco"):
        if getattr(launch, "steers", False) and hasattr(adapter, "steer_command"):
            command = adapter.steer_command(
                executable,
                cwd=work_dir,
                prompt_file=prompt_file,
                launch=launch,
                session_dir=session_dir,
            )
            app_session = CodexAppServerSession(
                command,
                cwd=work_dir,
                model=launch.model,
                effort=launch.effort,
                keep_session=True,
                runtime=runtime_type,
                env=env,
                resume_session_id=resume_session_id,
            )
            return CodexLiveSession(app_session, runtime_type=runtime_type)

    command = adapter.resident_command(executable, cwd=work_dir, prompt_file=prompt_file, launch=launch)
    resume_args = (
        adapter.resume_args(resume_session_id)
        if (resume_session_id and Capability.RESUME in adapter.capabilities)
        else []
    )
    resident = adapter.resident_session(label)
    if isinstance(resident, (AcpResidentSession, FallbackAcpResidentSession)):
        return AcpLiveSession(
            resident,
            runtime_type=runtime_type,
            command=command,
            cwd=work_dir,
            env=env,
            signature=signature,
            resume_session_id=resume_session_id,
            resume_args=resume_args,
        )
    transport_mode = "duplex_chat" if runtime_type in ("dsh", "pi", "omp") else "per_turn_fallback"
    return ResidentFallbackLiveSession(
        resident,
        runtime_type=runtime_type,
        command=command,
        cwd=work_dir,
        env=env,
        signature=signature,
        transport_mode=transport_mode,
        resume_session_id=resume_session_id,
        resume_args=resume_args,
    )
