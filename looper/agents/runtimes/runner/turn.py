"""Host-owned tool admission and monetary accounting for one runner trace."""
from __future__ import annotations

import asyncio
import json
import logging
import math
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal, TypedDict, get_args

from ... import output_gate
from ...run_usage import Price, Usage
from ...turn_request_cap import DEFAULT_REQUEST_CAP
from .. import pricing
from ..api.loop import ToolCall, ToolOutcome, TurnTools
from ..api.tools import invalid_arguments
from .protocol import ErrorCode, ProtocolError, RequestKind

logger = logging.getLogger(__name__)
# How long closing a turn waits for tool calls the runner had already started. Past the bound the call
# is abandoned: cancelled, reported as unknown outcome, never retried, and any later result is discarded.
# Normal stop, finish and idle disposal use TOOL_JOIN_SECONDS. A service stop adds this wait straight to
# its downtime (and the whole shutdown has a 15 s deadline), so it uses the much shorter SHUTDOWN_TOOL_JOIN_SECONDS.
TOOL_JOIN_SECONDS = 30.0
SHUTDOWN_TOOL_JOIN_SECONDS = 2.0
_service_stopping = False


def begin_service_shutdown() -> None:
    """Called at the very start of a service stop: every later wait on tool calls uses the short bound."""
    global _service_stopping
    _service_stopping = True


def reset_service_shutdown() -> None:
    global _service_stopping
    _service_stopping = False


def join_seconds() -> float:
    """The bound in force right now; read at each wait so a service stop shortens waits that start after it."""
    return SHUTDOWN_TOOL_JOIN_SECONDS if _service_stopping else TOOL_JOIN_SECONDS
BudgetPhase = Literal["authorize", "request_end", "finish"]


class TurnLimits(TypedDict):
    run_cap: float | None
    task_cap: float | None
    task_spent: float | None


CapReason = Literal["run_cap", "task_cap", "max_requests", "budget_unverifiable"]
# Loss is host-owned; the wire protocol deliberately excludes it.
Outcome = Literal["completed", "cancelled", "capped", "max_requests", "failed", "lost"]


@dataclass(frozen=True)
class TurnSummary:
    usage: Usage
    totals: Usage
    model_usage: dict[str, Usage]
    outcome: Outcome
    cap_reason: CapReason | None
    usage_complete: bool
    abandoned_tools: tuple[str, ...] = ()


def unknown_outcome_text(name: str) -> str:
    return f"tool {name} did not return before the runner closed; its result is unknown; it was not retried"


@dataclass(eq=False)
class _Call:
    name: str
    call_id: str
    gone: asyncio.Future  # resolved when the call is abandoned
    abandoned_at: float | None = None


@dataclass
class _Request:
    kind: str
    estimate: float | None
    raw: dict[str, Any] | None = None


def _count(value: Any) -> bool:
    return type(value) is int and value >= 0


def _money(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _add(before: Usage, current: Usage) -> Usage:
    # Usage.plus intentionally tolerates partial costs; runner totals must not.
    cost = (None if before.cost_usd is None or current.cost_usd is None else
            round(before.cost_usd + current.cost_usd, 10))
    return replace(before.plus(current), cost_usd=cost)


async def _returned_or_gone(work: asyncio.Task, info: _Call) -> None:
    await asyncio.wait({work, info.gone}, return_when=asyncio.FIRST_COMPLETED)


def _drop_exception(task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()


class RunnerTurn:
    def __init__(self, *, session_id: str, trace_id: str, role: Literal["manager", "planner", "worker", "reviewer", "task_manager"],
                 tools: TurnTools, provider_id: str, model: str, price: Price | None,
                 limits: Callable[[], Awaitable[TurnLimits]], max_requests: int = DEFAULT_REQUEST_CAP,
                 prior_totals: Usage | None = None, prior_model_usage: Mapping[str, Usage] | None = None,
                 cancel: Callable[[str], Awaitable[None]] | None = None) -> None:
        if role not in ("manager", "planner", "worker", "reviewer", "task_manager"):
            raise ValueError("a runner turn must be Manager, Planner, Worker, Reviewer or task Manager")
        if type(max_requests) is not int or max_requests <= 0:
            raise ValueError("max_requests must be a positive integer")
        self.session_id, self.trace_id, self.role = session_id, trace_id, role
        self._tools, self._provider, self._model, self._price = tools, provider_id, model, price
        self._limits, self._cancel = limits, cancel
        self.max_requests = max_requests
        self._prior = prior_totals
        self._prior_models = dict(prior_model_usage or {})
        self._active = True
        self._lock = asyncio.Lock()
        self._requests: dict[str, _Request] = {}
        self._work: dict[asyncio.Task, _Call] = {}
        self.abandoned_tools: list[str] = []
        self.usage = Usage(cost_usd=0, input_tokens=0, output_tokens=0,
                           cache_read_tokens=0, cache_creation_tokens=0)
        self.usage_complete = True
        self.cap_reason: CapReason | None = None
        self._summary: TurnSummary | None = None

    def _trace(self, params: Mapping[str, Any]) -> None:
        if params.get("session_id") != self.session_id:
            raise ProtocolError(ErrorCode.SESSION_NOT_FOUND)
        if params.get("trace_id") != self.trace_id:
            raise ProtocolError(ErrorCode.TRACE_MISMATCH)

    def _reply(self, **values: Any) -> dict[str, Any]:
        return {"session_id": self.session_id, "trace_id": self.trace_id, **values}

    async def _cap(self, reason: CapReason) -> None:
        first = self.cap_reason is None
        self.cap_reason = self.cap_reason or reason
        self.stop()
        if first and self._cancel is not None:
            await self._cancel(self.cap_reason)

    async def call_tool(self, params: Mapping[str, Any]) -> dict[str, Any]:
        self._trace(params)
        if not self._active:
            raise ProtocolError(ErrorCode.NOT_RUNNING)
        arguments = params.get("arguments")
        if not isinstance(arguments, dict):
            result = invalid_arguments()
        else:
            for key in ("call_id", "name"):
                if not isinstance(params.get(key), str) or not params[key]:
                    raise ProtocolError(ErrorCode.INVALID_PARAMS)
            call = ToolCall(params["call_id"], params["name"], json.dumps(arguments, ensure_ascii=False))
            timeout = 120
            wait = (arguments.get("wait_seconds")
                    if call.name in {"looper_room_inbox", "looper_agent_spawn", "looper_agent_wait"} else None)
            if isinstance(wait, (int, float)) and not isinstance(wait, bool) and math.isfinite(wait) and wait > 0:
                timeout = max(timeout, float(wait) + 20)
            work = asyncio.create_task(self._tools.call(call))
            info = _Call(call.name, call.call_id, asyncio.get_running_loop().create_future())
            self._work[work] = info
            guard = asyncio.create_task(self._guard(work, info))
            guard.add_done_callback(_drop_exception)
            # A timeout/cancel cannot establish whether an admitted write ran.
            # Retain it until finish/shutdown drains it, without cancelling it.
            try:
                result = await asyncio.wait_for(asyncio.shield(guard), timeout=timeout)
            except TimeoutError:
                result = ToolOutcome(f"Looper did not answer the call to {call.name} within {timeout:g} s. "
                                     "It may still have run, so check its effect before calling it again.",
                                     is_error=True, ran=True)
        return self._reply(text=result.text, is_error=result.is_error, ran=result.ran)

    async def _guard(self, work: asyncio.Task, info: _Call) -> ToolOutcome:
        await asyncio.wait({work, info.gone}, return_when=asyncio.FIRST_COMPLETED)
        if info.abandoned_at is not None:
            # Whatever the call does after abandonment is discarded; the model is told the outcome is unknown.
            return ToolOutcome(unknown_outcome_text(info.name), is_error=True, ran=True)
        return work.result()

    def _abandon(self, work: asyncio.Task) -> None:
        info = self._work[work]
        loop = asyncio.get_running_loop()
        info.abandoned_at = loop.time()
        self.abandoned_tools.append(info.name)
        logger.warning("runner tool abandoned session_id=%s trace_id=%s tool=%s call_id=%s: no return before the "
                       "runner closed; outcome unknown, not retried", self.session_id, self.trace_id,
                       info.name, info.call_id)
        work.cancel()
        if not info.gone.done():
            info.gone.set_result(None)

        def late(done: asyncio.Task) -> None:
            if done.cancelled():
                return
            done.exception()  # retrieved; never surfaced
            logger.warning("runner tool %s (call_id=%s, trace_id=%s) returned %.1f s after the runner closed; "
                           "result discarded", info.name, info.call_id, self.trace_id, loop.time() - info.abandoned_at)
        work.add_done_callback(late)

    async def _current_limits(self) -> TurnLimits:
        values = dict(await self._limits())
        if self.role == "manager":
            values.update(task_cap=None, task_spent=0)
        return values

    def _unverifiable(self, limits: TurnLimits, estimate: float | None = 0, *, phase: BudgetPhase) -> bool:
        capped = limits["run_cap"] is not None or limits["task_cap"] is not None
        if not capped:
            return False
        # Report the first failing predicate, without prompts, credentials or provider errors.
        cause = next((name for name, unknown in (
            ("usage_incomplete", not self.usage_complete),
            ("run_cost", not _money(self.usage.cost_usd)),
            ("estimate", not _money(estimate)),
            ("pending_estimate", any(r.raw is None and not _money(r.estimate) for r in self._requests.values())),
            ("task_spent", limits["task_cap"] is not None and not _money(limits["task_spent"])),
        ) if unknown), None)
        if cause is None:
            return False
        logger.warning("runner budget unverifiable session_id=%s trace_id=%s phase=%s cause=%s requests=%d ended=%d",
                       self.session_id, self.trace_id, phase, cause, len(self._requests),
                       sum(r.raw is not None for r in self._requests.values()))
        return True

    def _actual_cap_reason(self, limits: TurnLimits, *, phase: BudgetPhase) -> CapReason | None:
        if self._unverifiable(limits, phase=phase):
            return "budget_unverifiable"
        if limits["run_cap"] is not None and self.usage.cost_usd >= limits["run_cap"]:
            return "run_cap"
        if limits["task_cap"] is not None and round(limits["task_spent"] + self.usage.cost_usd, 10) >= limits["task_cap"]:
            return "task_cap"
        return None

    async def authorize(self, params: Mapping[str, Any]) -> dict[str, Any]:
        self._trace(params)
        # No new model request while run output is not being stored (output_gate): the channel's consumer is held
        # at its write, so this bounds what queues up in memory to the rest of the request under way. Waited for
        # outside the lock, which request_end (the bridge's update worker) also takes.
        await output_gate.wait_open()
        async with self._lock:
            if not self._active:
                return self._reply(allow=False, reason="stopped")
            request_id = params.get("request_id")
            if (not isinstance(request_id, str) or not request_id or request_id in self._requests
                    or params.get("provider") != self._provider or params.get("model") != self._model
                    or params.get("kind") not in get_args(RequestKind)
                    or not _count(params.get("estimated_input_tokens"))
                    or not _count(params.get("max_output_tokens"))):
                raise ProtocolError(ErrorCode.INVALID_PARAMS)
            limits = await self._current_limits()
            if not self._active:  # Stop may arrive during the settings read.
                return self._reply(allow=False, reason="stopped")
            estimate_usage = Usage(input_tokens=params["estimated_input_tokens"],
                                   output_tokens=min(params["max_output_tokens"], 8192),
                                   cache_read_tokens=0, cache_creation_tokens=0)
            estimate = self._price(self._model, estimate_usage) if self._price else None
            estimate = estimate if _money(estimate) else None
            reserved = sum(r.estimate or 0 for r in self._requests.values() if r.raw is None)
            amount = round((self.usage.cost_usd or 0) + reserved + (estimate or 0), 10)
            reason = None
            if len(self._requests) >= self.max_requests:
                reason = "max_requests"
            elif self._unverifiable(limits, estimate, phase="authorize"):
                reason = "budget_unverifiable"
            elif limits["run_cap"] is not None and amount > limits["run_cap"]:
                reason = "run_cap"
            elif limits["task_cap"] is not None and round(limits["task_spent"] + amount, 10) > limits["task_cap"]:
                reason = "task_cap"
            if reason is None:
                self._requests[request_id] = _Request(params["kind"], estimate)
                return self._reply(allow=True)
            # Close admission under the lock; the callback can reenter Bridge.
            self._active = False
        await self._cap(reason)
        return self._reply(allow=False, reason=reason)

    async def request_end(self, params: Mapping[str, Any]) -> dict[str, Any]:
        self._trace(params)
        async with self._lock:
            request_id = params.get("request_id")
            request = self._requests.get(request_id) if isinstance(request_id, str) else None
            if (self._summary is not None or request is None or request.raw is not None
                    or params.get("model") != self._model or params.get("request_kind") != request.kind
                    or type(params.get("complete")) is not bool
                    or any(key in params and not _count(params[key])
                           for key in ("input_uncached", "output", "cache_read", "cache_write"))
                    or (params.get("reasoning") is not None and not _count(params["reasoning"]))):
                raise ProtocolError(ErrorCode.INVALID_PARAMS)
            complete = params["complete"] and all(key in params for key in
                                                  ("input_uncached", "output", "cache_read", "cache_write"))
            usage = Usage(input_tokens=params.get("input_uncached"), output_tokens=params.get("output"),
                          cache_read_tokens=params.get("cache_read"), cache_creation_tokens=params.get("cache_write"))
            cost = self._price(self._model, usage) if complete and self._price else None
            usage = replace(usage, cost_usd=cost if _money(cost) else None)
            request.raw = dict(params)
            self.usage = _add(self.usage, usage)
            self.usage_complete = self.usage_complete and complete
            limits = await self._current_limits()
            reason = self._actual_cap_reason(limits, phase="request_end")
            if reason:
                self._active = False
        if reason:
            await self._cap(reason)
        return pricing.usage_event(self._model, usage, trace_id=self.trace_id,
                                   request_id=params["request_id"], request_kind=params["request_kind"],
                                   usage_complete=complete)

    def stop(self) -> None:
        """Close admission synchronously; finish drains admitted platform work."""
        self._active = False

    async def drain_tools(self, timeout: float | None = None) -> None:
        """Wait for admitted writes even after their RPC timed out, for at most `timeout` seconds.

        Calls still running at the bound are abandoned (see TOOL_JOIN_SECONDS)."""
        timeout = join_seconds() if timeout is None else timeout
        live = {work: info for work, info in self._work.items() if info.abandoned_at is None}
        if not live:
            return
        # A concurrent drain that abandons a call also releases this one (the call's `gone` future).
        waits = [asyncio.ensure_future(_returned_or_gone(work, info)) for work, info in live.items()]
        try:
            await asyncio.wait(waits, timeout=timeout)
        finally:
            for wait in waits:
                wait.cancel()
        for work, info in live.items():
            if work.done():
                if not work.cancelled():
                    work.exception()
            elif info.abandoned_at is None:
                self._abandon(work)

    async def finish(self, params: Mapping[str, Any]) -> TurnSummary:
        self._trace(params)
        self.stop()
        await self.drain_tools()
        async with self._lock:
            if self._summary is not None:
                raise ProtocolError(ErrorCode.NOT_RUNNING)
            ended = sum(r.raw is not None for r in self._requests.values())
            lost = params.get("outcome") == "lost"
            # Loss counts only callbacks the bridge completed. A request_end may
            # already have recorded usage before an in-flight settings read failed.
            if (not _count(params.get("requests"))
                    or (not lost and not ended <= params["requests"] <= len(self._requests))
                    or params.get("outcome") not in get_args(Outcome)
                    or type(params.get("usage_complete")) is not bool):
                raise ProtocolError(ErrorCode.INVALID_PARAMS)
            self.usage_complete = (not lost and self.usage_complete and ended == len(self._requests)
                                   and params.get("usage_complete") is True)
            if not self.usage_complete:
                self.usage = replace(self.usage, cost_usd=None)
            # There is no runner left to cancel; loss must remain the terminal cause,
            # even under a cap or when current settings can no longer be read.
            reason = None
            if not lost and self.cap_reason is None:
                try:
                    reason = self._actual_cap_reason(await self._current_limits(), phase="finish")
                except Exception:
                    if params.get("outcome") != "failed":
                        raise
                    # A failed settings callback must still release reservations
                    # and settle this trace if the settings remain unavailable.
                    self.usage_complete = False
                    self.usage = replace(self.usage, cost_usd=None)
            notify = reason is not None
            if notify:
                self.cap_reason = reason
            totals = self.usage if self._prior is None else _add(self._prior, self.usage)
            models = dict(self._prior_models)
            if self._requests:
                models[self._model] = (_add(models[self._model], self.usage)
                                       if self._model in models else self.usage)
            outcome = params.get("outcome", "failed")
            if self.cap_reason and not lost:
                outcome = "max_requests" if self.cap_reason == "max_requests" else "capped"
            if self.abandoned_tools and not lost and outcome not in ("capped", "max_requests"):
                outcome = "failed"  # an abandoned call's effect is unknown, so the turn cannot be reported as done
            self._summary = TurnSummary(self.usage, totals, models, outcome, self.cap_reason, self.usage_complete,
                                        tuple(self.abandoned_tools))
            self._requests.clear()  # Settlement releases every outstanding reservation.
        # Failed request processing already stopped admission. Final accounting
        # must not reenter the cancellation callback that may have just failed.
        if notify and self._cancel is not None and params.get("outcome") != "failed":
            await self._cancel(self.cap_reason)
        return self._summary
