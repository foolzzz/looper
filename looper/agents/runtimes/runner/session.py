"""Host sessions managed by a shared runner supervisor."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, fields
import logging
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from ... import claude_cli, file_io
from ...run_usage import Price, Usage
from ...turn_request_cap import DEFAULT_REQUEST_CAP
from .. import ApiProtocol, StopMethod
from ..api.adapter import KEY_ENV
from ..api.loop import TurnTools
from ..cancel import TurnCancel, TurnCancelled
from .bridge import ConnectionLost, RpcFailure, _value
from .protocol import ErrorCode, ProtocolError
from .supervisor import RunnerSupervisor, _joined
if TYPE_CHECKING:
    from .turn import RunnerTurn, TurnLimits

logger = logging.getLogger(__name__)
SETTLE_TIMEOUT = 5.0
GRACEFUL_ABORT_TIMEOUT = 1.5


@dataclass(frozen=True, repr=False)
class Descriptor:
    """Record-safe description, never an executable command or credential store."""

    kind: str
    role: Literal["manager", "planner", "worker", "reviewer", "task_manager"]
    provider_id: str
    protocol: ApiProtocol
    base_url: str
    model: str
    effort: str | None
    context_window: int | None
    system_prompt_file: str
    # The most a turn may make when the descriptor is all that limits it; a resident session starts at the ceiling
    # (``MAX_TURNS_LIMIT``) and each turn's own limit (``set_turn_budget``, read at the turn's start) applies.
    max_requests: int = DEFAULT_REQUEST_CAP
    session: str | None = None
    add_dirs: tuple[str, ...] = ()
    read_only: bool = False
    system_prompt_mode: Literal["replace", "append"] = "replace"
    reasoning: bool = False
    builtin: tuple[str, ...] = ()
    tool_timeout_s: int = 120
    fork_from: str | None = None

    def __post_init__(self) -> None:
        if self.session is not None and self.fork_from is not None:
            raise ValueError("session and fork_from are mutually exclusive")

    def to_argv(self) -> list[str]:
        argv = ["looper-runner"]
        for f in fields(self):
            value = getattr(self, f.name)
            if f.name in {"session", "fork_from", "add_dirs", "builtin"}:
                continue
            argv.extend(["--" + f.name.replace("_", "-"),
                         value.value if isinstance(value, ApiProtocol) else
                         "" if value is None else str(value)])
        for name in self.builtin:
            argv.extend(["--builtin", name])
        for directory in self.add_dirs:
            argv.extend(["--add-dir", directory])
        if self.session is not None:
            return argv + ["--session", self.session]
        return argv + ["--fork-from", self.fork_from] if self.fork_from is not None else argv

    @classmethod
    def parse(cls, argv: list[str]) -> Descriptor:
        try:
            names = [f.name for f in fields(cls) if f.name not in {"session", "fork_from", "add_dirs", "builtin"}]
            size = 1 + 2 * len(names)
            if (not all(isinstance(v, str) for v in argv) or len(argv) < size or argv[0] != "looper-runner"
                    or argv[1:size:2] != ["--" + n.replace("_", "-") for n in names]):
                raise ValueError
            values = dict(zip(names, argv[2:size:2]))
            values["protocol"] = ApiProtocol(values["protocol"])
            values["effort"] = values["effort"] or None
            values["context_window"] = int(values["context_window"]) if values["context_window"] else None
            values["max_requests"] = int(values["max_requests"])
            values["tool_timeout_s"] = int(values["tool_timeout_s"])
            if (values["role"] not in {"manager", "planner", "worker", "reviewer", "task_manager"} or values["max_requests"] <= 0
                    or values["tool_timeout_s"] <= 0
                    or values["read_only"] not in {"True", "False"}
                    or values["reasoning"] not in {"True", "False"}
                    or values["system_prompt_mode"] not in {"replace", "append"}
                    or any(not values[n] for n in ("kind", "provider_id", "base_url", "model", "system_prompt_file"))):
                raise ValueError
            values["read_only"] = values["read_only"] == "True"
            values["reasoning"] = values["reasoning"] == "True"
            builtin = []
            directories = []
            tail = argv[size:]
            while len(tail) >= 2 and tail[0] == "--builtin":
                if not re.fullmatch(r"[a-z][a-z_]*", tail[1]):
                    raise ValueError
                builtin.append(tail[1])
                tail = tail[2:]
            while len(tail) >= 2 and tail[0] == "--add-dir":
                directories.append(tail[1])
                tail = tail[2:]
            if tail and (len(tail) != 2 or tail[0] not in {"--session", "--fork-from"} or not tail[1]):
                raise ValueError
            saved = {tail[0][2:].replace("-", "_"): tail[1]} if tail else {}
            return cls(**values, builtin=tuple(builtin), add_dirs=tuple(directories), **saved)
        except (ValueError, TypeError, IndexError):
            raise ValueError("not a runner session description") from None


class RunnerSession:
    shares_bridge = False
    pid = None  # A shared process must never enter a tier's process cleanup.

    def __init__(self, label: str, supervisor: RunnerSupervisor, kind: str, *,
                 owned: bool = True, state_dir: Path | None = None):
        self.label, self.supervisor, self.kind = label, supervisor, kind
        self._owned, self._state_dir = owned, state_dir
        self._descriptor: Descriptor | None = None
        self._lease = None
        self._signature = None
        self._totals = Usage(cost_usd=0)
        self._models: dict[str, Usage] = {}
        self._tools: TurnTools | None = None
        self._budget: dict | None = None
        self._turn: RunnerTurn | None = None
        self._cancel: TurnCancel | None = None
        self._cancelling: asyncio.Task | None = None
        self._done: asyncio.Event | None = None
        self._closing = False
        self._resume_lost = False
        self._turn_check: Callable[[list[str] | None], str | None] | None = None
        self.turn_mismatch: str | None = None  # why the last turn's check refused it (the turn was stopped)

    @property
    def resume_lost(self) -> bool:
        """The saved session this one was asked to load is gone: the next turn has nothing to continue."""
        return self._resume_lost

    @property
    def startup_report(self) -> dict | None:
        """What the runner reported at ``session/new`` or ``session/load`` (tools its guard admits, path roots);
        None for a runner that sends none, and while no session is open."""
        lease = self._lease
        entry = lease.bridge.sessions.get(lease.session_id) if lease and lease.session_id else None
        return entry.report if entry is not None else None

    @property
    def started(self) -> bool:
        return (self._descriptor is not None and not self._closing and
                (self._resume_lost or self._lease is not None and self._lease.valid
                 and not self._lease.bridge._error))

    @property
    def can_interrupt(self) -> bool:
        return bool(self._lease and self._lease.valid and not self._lease.bridge._error
                    and self._lease.bridge.capabilities.get("cancel"))

    @property
    def runner_id(self) -> str | None:
        return self._lease.runner_id if self._lease else None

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
                    autonomous: Callable | None = None, price: Price | None = None) -> None:
        if self._descriptor is not None:
            await self.stop()
        descriptor = Descriptor.parse(command)
        if descriptor.kind != self.kind:
            raise ValueError("runner kind does not match session description")
        key = (env or {}).get(KEY_ENV)
        if not key:
            raise OSError("the provider's API key did not reach the runner session")
        prompt = await file_io.read_text(descriptor.system_prompt_file, encoding="utf-8")
        self._closing = False
        self._signature, self._totals = signature, totals if totals is not None else Usage(cost_usd=0)
        self._models = {}
        self._resume_lost = False
        lease = await self.supervisor.acquire(self.kind, owner=self.label if self._owned else None,
                                              state_dir=self._state_dir)
        params = {"role": descriptor.role, "cwd": cwd,
            "add_dirs": list(descriptor.add_dirs), "env": {k: v for k, v in (env or {}).items() if k != KEY_ENV},
            "provider": {"account_id": descriptor.provider_id, "reasoning": descriptor.reasoning,
                "protocol": descriptor.protocol.value, "base_url": descriptor.base_url,
                "model": descriptor.model, "effort": descriptor.effort,
                "context_window": descriptor.context_window, "api_key": key},
            "system_prompt": {"mode": descriptor.system_prompt_mode, "text": prompt},
            "tools": {"builtin": list(descriptor.builtin), "platform": [], "read_only": descriptor.read_only},
            "limits": {"max_requests_per_turn": descriptor.max_requests,
                "tool_timeout_s": descriptor.tool_timeout_s, "tool_output_bytes": 102400}}
        try:
            if descriptor.session is not None:
                await lease.load_session({**params, "session_id": descriptor.session})
            elif descriptor.fork_from is not None:
                if lease.bridge.capabilities.get("fork") is not True:
                    raise ProtocolError(ErrorCode.UNSUPPORTED)
                await lease.open_session({**params, "fork_from": {"session_id": descriptor.fork_from}})
            else:
                await lease.open_session(params)
        except RpcFailure as error:
            await lease.release()
            if ((descriptor.session is None and descriptor.fork_from is None)
                    or error.code not in {ErrorCode.SESSION_NOT_FOUND, ErrorCode.SESSION_OWNED}):
                raise
            self._resume_lost = True
        except BaseException:
            await lease.release()
            raise
        else:
            self._lease = lease
        self._descriptor = descriptor

    def set_turn_tools(self, tools: TurnTools) -> None:
        self._tools = tools

    def set_turn_check(self, check: Callable[[list[str] | None], str | None]) -> None:
        """For the next turn: ``check(tools the runner admitted for the prompt)`` returns why the turn must not run
        (None: fine). A refused turn is cancelled and none of its events is delivered; ``turn_mismatch`` says why."""
        self._turn_check = check

    def set_turn_budget(self, *, provider_id: str, model: str, price: Price | None,
                        limits: Callable[[], Awaitable[TurnLimits]], max_requests: int = DEFAULT_REQUEST_CAP) -> None:
        self._budget = dict(provider_id=provider_id, model=model, price=price, limits=limits,
                            max_requests=min(max_requests, self._descriptor.max_requests)
                            if self._descriptor else max_requests)

    async def _graceful_abort(
        self,
        lease: Any,
        turn: Any,
        *,
        timeout: float = GRACEFUL_ABORT_TIMEOUT,
    ) -> bool:
        """Send a bounded graceful abort/cancel RPC to the active runner session before force-closing.

        Uses ``asyncio.timeout`` (never ``asyncio.wait_for``). Returns True when the abort RPC is
        acknowledged (or the turn is already not running); returns False without raising if the
        transport is closed, the RPC fails, or the timeout expires.
        """
        if lease is None or turn is None or getattr(lease.bridge, "_error", None):
            return False
        abort_fn = getattr(lease.bridge, "abort", None)
        rpc_call = abort_fn if callable(abort_fn) else lease.bridge.cancel_turn
        try:
            async with asyncio.timeout(timeout):
                try:
                    await rpc_call(turn.session_id, turn.trace_id)
                except (RpcFailure, ProtocolError) as error:
                    if error.code != ErrorCode.NOT_RUNNING:
                        raise
            return True
        except (TimeoutError, ConnectionLost, RpcFailure, ProtocolError, OSError, RuntimeError) as error:
            logger.warning(
                "%s: graceful runner abort timed out or failed (%s); falling back to invalidate/close",
                self.label,
                type(error).__name__,
            )
            return False

    async def _cancel_turn(self) -> None:
        lease, turn = self._lease, self._turn
        if lease is None or turn is None:
            return
        aborted = await self._graceful_abort(lease, turn)
        if not aborted:
            if not lease.bridge._error:  # A lost generation is already owned by supervisor recovery.
                await self.supervisor.invalidate(lease, ConnectionLost("runner cancellation did not settle"))
            return
        try:
            async with asyncio.timeout(SETTLE_TIMEOUT):
                await lease.bridge.wait_settled(turn.session_id, turn.trace_id)
        except (TimeoutError, ConnectionLost, RpcFailure, ProtocolError):
            if not lease.bridge._error:  # A lost generation is already owned by supervisor recovery.
                await self.supervisor.invalidate(lease, ConnectionLost("runner cancellation did not settle"))

    def _request_cancel(self) -> None:
        if self._turn is not None:
            self._turn.stop()  # Close host admission before scheduling any I/O.
            entry = self._lease.bridge.sessions.get(self._turn.session_id)
            if entry is not None:
                entry.stopped = True
            if self._cancelling is None:
                self._cancelling = asyncio.create_task(self._cancel_turn())

    async def run_turn(self, text: str, on_event: Callable, *, tag: Any = None,
                       stop: Callable[[], claude_cli.CapStop | None] | None = None,
                       cancel: TurnCancel | None = None) -> claude_cli.ResidentTurn:
        if self._done is not None or self._closing:
            raise ProtocolError(ErrorCode.SESSION_BUSY)
        self._done, self._cancel = asyncio.Event(), cancel or TurnCancel.never()
        trace = str(uuid4())
        self.turn_mismatch = None
        def unregister():
            pass
        entry = None
        outcome = "failed"
        try:
            descriptor, budget, tools = self._descriptor, self._budget, self._tools
            if descriptor is None:
                raise RuntimeError("runner session has not started")
            initialized = False
            async def init():
                nonlocal initialized
                if not initialized:
                    initialized = True
                    await _value(on_event({"type": "system", "subtype": "init",
                        "session_id": self._lease.session_id if self._lease else descriptor.session,
                        "model": descriptor.model, "trace_id": trace, "session_started": False}))

            async def failure(message):
                await init()
                return self._failure(message, trace)

            if self._resume_lost:
                return await failure("runner saved session is unavailable; could not be resumed")
            if budget is None or tools is None:
                return await failure("runner turn requires host tools and budget context before prompting")
            if budget["provider_id"] != descriptor.provider_id or budget["model"] != descriptor.model:
                return await failure("runner turn budget does not match the bound provider/model")
            if not self.started:
                return await failure("runner generation was lost")
            try:
                specs = await self._cancel.race(tools.specs())
            except TurnCancelled:
                outcome = "cancelled"
                return claude_cli.ResidentTurn({**claude_cli.user_stop_result(), "trace_id": trace}, session_started=False,
                    usage=Usage(cost_usd=0), stopped=StopMethod.CANCEL, prompt_sent=False)
            lease = self._lease
            bridge, sid = lease.bridge, lease.session_id
            async def capped(_):
                self._request_cancel()
            from .turn import RunnerTurn

            self._turn = RunnerTurn(session_id=sid, trace_id=trace, role=descriptor.role, tools=tools,
                prior_totals=self._totals, prior_model_usage=self._models, cancel=capped, **budget)
            checked = False

            async def emit(event):
                nonlocal initialized, checked
                if self._turn_check is not None and not checked:
                    # The session's first event is made when the prompt is accepted, before any runner update is
                    # delivered, and the acceptance's result carries the admitted tools (none named: a mismatch). So
                    # the decision is taken at the acceptance and the turn is cancelled before any of its output.
                    checked = True
                    self.turn_mismatch = self._turn_check(bridge.sessions[sid].turn_tools)
                    if self.turn_mismatch is not None:
                        self._request_cancel()
                if self.turn_mismatch is not None and event.get("type") != "result":
                    return
                # An opened session owns the resume brief only after accepting this prompt.
                event["session_started"] = bridge.sessions[sid].session_started
                if event.get("type") == "system" and event.get("subtype") == "init":
                    initialized = True
                    event["model"] = descriptor.model  # The recorder's record model, as on the CLI paths.
                # Internal recorder events need the ordinary JSON modelUsage shape.
                if event.get("type") == "result":
                    await init()  # A lost trace may settle before the prompt was accepted.
                    event["modelUsage"] = {model: {"inputTokens": u.input_tokens, "outputTokens": u.output_tokens,
                        "cacheReadInputTokens": u.cache_read_tokens, "cacheCreationInputTokens": u.cache_creation_tokens,
                        "costUSD": u.cost_usd} for model, u in event["modelUsage"].items()}
                    if event["runner"]["outcome"] == "capped":
                        event[claude_cli.SOFT_CAP] = True
                    bridge.sessions[sid].result_event = event
                await _value(on_event(event))
                if stop is not None and stop() is not None:
                    self._request_cancel()
            logger.info("runner turn start runner_id=%s session_id=%s trace_id=%s", lease.runner_id, sid, trace)
            # begin_turn installs admission synchronously before writing. Cancellation
            # subscribes after it starts, and is checked before the prompt as well.
            if self._cancel.requested:
                outcome = "cancelled"
                return claude_cli.ResidentTurn({**claude_cli.user_stop_result(), "trace_id": trace}, session_started=False,
                    usage=Usage(cost_usd=0), stopped=StopMethod.CANCEL, prompt_sent=False)
            lease.wake_tree()
            beginning = asyncio.create_task(bridge.begin_turn(sid, trace, emit, self._turn, text=text,
                tools=[{"name": s.name, "description": s.description, "inputSchema": dict(s.schema)} for s in specs]))
            unregister = self._cancel.on_request(self._request_cancel)
            try:
                await beginning
            except (RpcFailure, ProtocolError):
                entry = bridge.sessions[sid]
                if entry.prompt_sent:
                    self._cancel.sent()  # written, then rejected: the runner may have seen it
                failed = await failure("runner rejected the prompt")
                return claude_cli.ResidentTurn(failed.result_event, session_started=entry.session_started,
                    usage_complete=False, prompt_sent=entry.prompt_sent)
            except (ConnectionLost, TimeoutError):
                entry = bridge.sessions.get(sid)
                if entry is None or entry.trace_id != trace or entry.settled is None:
                    outcome = "lost"
                    if entry is not None and entry.trace_id == trace and entry.prompt_sent:
                        self._cancel.sent()
                    return await failure("runner generation was lost before prompting")
                # An installed trace owns a single lost settlement, never replay.
            entry = bridge.sessions[sid]
            if entry.prompt_sent:
                self._cancel.sent()
            summary = await bridge.wait_settled(sid, trace)
            self._totals, self._models = summary.totals, summary.model_usage
            outcome = summary.outcome
            result = entry.result_event
            return claude_cli.ResidentTurn(result, session_started=entry.session_started, usage=summary.usage,
                usage_complete=summary.usage_complete, prompt_sent=entry.prompt_sent,
                stopped=StopMethod.CANCEL if self._cancel.requested else None)
        except asyncio.CancelledError:
            self._request_cancel()
            if self._cancelling is not None:
                await _joined(self._cancelling)
            await self._close_lease()
            raise
        finally:
            unregister()
            try:
                if self._turn is not None:
                    self._turn.stop()
                    await self._turn.drain_tools()
                if self._cancelling is not None:
                    await _joined(self._cancelling)
            finally:
                logger.info("runner turn end runner_id=%s session_id=%s trace_id=%s outcome=%s",
                    self.runner_id, self._lease.session_id if self._lease else None, trace, outcome)
                self._tools = self._budget = self._turn = self._cancel = self._cancelling = self._turn_check = None
                done, self._done = self._done, None
                done.set()

    @staticmethod
    def _failure(message: str, trace: str) -> claude_cli.ResidentTurn:
        return claude_cli.ResidentTurn({"type": "result", "subtype": "error_during_execution",
            "is_error": True, "errors": [message], "trace_id": trace, "num_turns": 0},
            session_started=False, usage_complete=False, prompt_sent=False)

    async def steer(self, text: str, *, message_id: str, if_idle: str = "reject",
                    before_write: Callable[[], None] | None = None) -> dict:
        if if_idle != "reject":
            raise ProtocolError(ErrorCode.INVALID_PARAMS)
        if self._turn is None or self._closing:
            raise ProtocolError(ErrorCode.NOT_RUNNING)
        turn = self._turn
        return await self._lease.bridge.steer(turn.session_id, turn.trace_id, message_id, text, before_write=before_write)

    async def interrupt(self) -> StopMethod | None:
        if self._cancel is None:
            return None
        self._cancel.request()
        self._request_cancel()
        await self._done.wait()
        return StopMethod.CANCEL

    async def _close_lease(self) -> None:
        lease, self._lease = self._lease, None
        if lease is not None:
            closing = asyncio.create_task(lease.release())
            try:
                done, _ = await asyncio.wait({closing}, timeout=SETTLE_TIMEOUT)
                if not done and not lease.bridge._error:
                    await self.supervisor.invalidate(lease, ConnectionLost("runner close did not settle"))
            finally:
                await _joined(closing)
                if not lease.bridge._error and lease.session_id in lease.bridge.sessions:
                    await self.supervisor.invalidate(lease, ConnectionLost("runner session close was refused"))

    async def stop(self, *, kill: bool = False) -> None:
        self._closing = True
        if self._cancel is not None:
            await self.interrupt()
        elif self._turn is not None and self._lease is not None:
            await self._graceful_abort(self._lease, self._turn)
        try:
            await self._close_lease()
        finally:
            self._descriptor = None
            self._tools = self._budget = None

    async def try_stop_if_idle(self) -> bool:
        if self._done is not None or self._closing:
            return False
        self._closing = True
        await self.stop()
        return True
