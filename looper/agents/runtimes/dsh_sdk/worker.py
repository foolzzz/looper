"""The Worker's run on the DSH ``sdk`` entry (experimental, default off).

``[runtimes] dsh = "sdk"`` with ``dsh_sdk_worker = "on"`` routes a Worker step through one ``dsh --profile sdk``
process built from the launch composition (``dsh_sdk_composition``). Every other role, and a Worker run this path
does not serve, keeps the runner adapter's behaviour: this adapter subclasses it and overrides nothing else.

The run is a hosted run: ``SdkRun`` is the handle and the channel the Worker already consumes. The process's session
events are projected onto the same event shapes the headless stream produces (``DshStream``), so the Worker's
recording, usage, cost and result reading are the code the runner path uses. Looper's instructions go into the
process's system prompt through the composition; the task text is the first prompt.

A message sent while the turn runs is steered into it (``steer``: a pull-only mailbox, delivered by the Looper-shipped
steer plugin and confirmed only when the process's own session events show it). A read-only Worker gets the read tools
and no shell or writer (``dsh_sdk_composition.READ_ONLY_TOOLS``). Tool calls other than the shell run under the
deadline of ``tool-deadlines.json``, the file the runner path reads.

A Worker whose Agent Profile loads DSH plugins takes the same path with a launch plan (``dsh_sdk_launch``): the
plugins are verified against the store, the guard's allowlist is extended by exactly their recorded tools, and the
launch manifest goes into the step's launch record. The plan is made when the run launches (it reads the operator's
switch and starts the engine once), and any refusal comes before a model process starts.

What this path does not do yet: platform tools, per-request admission and the agent room. A launch that needs one of
them is refused before any process starts.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from .... import child_env
from ... import dsh_plugin_switch, dsh_plugins, engine_options
from ...agent_settings import AgentType
from ...run_usage import Usage
from .. import RuntimeUnsupported, anthropic_root, dsh, dsh_runner, dsh_sdk_launch
from ..channel import DeliveryResult, Fork, RunStartError
from ..dsh_sdk_composition import (
    IDENTITY_ENV_ALLOWED,
    MODEL_VISIBLE_TOOLS,
    REQUEST_LIMIT_MARKER,
    SETTINGS_ENV_ALLOWED,
    CompositionRefused,
    PluginInactive,
    SdkComposition,
    compose,
)
from ..pricing import usage_event
from ..runner.protocol import ErrorCode, ProtocolError
from . import steer
from .errors import LeaseLost, SdkError
from .gateway import Grant
from .process import ProcessState, SdkProcess, ShutdownBudget
from .runtime import SdkCapability, set_capability

if TYPE_CHECKING:
    from ...agent_settings import Launch
    from ..api.loop import TurnTools
    from ..runner.turn import TurnLimits
    from .manager import SessionManager

logger = logging.getLogger(__name__)

ISOLATION_ID = "dsh-sdk/v1"
TYPED_REFUSAL = "sdk_worker_refused"
_ASSISTANT_TEXT = ("text",)
_ASSISTANT_THINKING = ("thinking", "reasoning")


class _SdkStream(dsh.DshStream):
    """``DshStream`` driven by a caller instead of a process's stdout: the sdk process never exits at the end of a
    turn, so the host decides when the run is over and what exit it reports."""

    def fail(self, message: str) -> None:
        self._error(message)

    def finish(self, returncode: int | None) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        if self._open_steps or not self._steps or self._errors:
            # A missing step end (a process lost mid-request) leaves the budget unverifiable, as on the runner.
            self._root_usage_complete = False
            events.append(usage_event(self.model, Usage(), **self._base(), usage_complete=False,
                                      root_usage_complete=False, cost_basis="observed", raw_usage=None))
        events.append(self._result(returncode))
        return events


class SessionProjection:
    """Session events of one ``dsh --profile sdk`` process, as the events the Worker already reads.

    Each notification is mapped to the headless record the runner path's stream parser knows (session, text,
    tool_call, tool_result, status) and handed to that parser, so the two paths cannot read an event differently.
    Called from the process's reader thread only."""

    def __init__(self, *, session_id: str, model: str, cwd: str) -> None:
        self.session_id, self.cwd = session_id, cwd
        self.stream = _SdkStream(model=model, require_session=True)
        self._usage: dict[tuple[Any, Any], Any] = {}
        self._answer = ""
        self.messages = 0  # model responses so far: the run's request count
        self.tool_names: list[str] | None = None  # the last request's tool names

    def open(self) -> list[dict[str, Any]]:
        return self.stream.translate({"type": "session", "sessionId": self.session_id, "cwd": self.cwd})

    def feed(self, frame: Mapping[str, Any]) -> list[dict[str, Any]]:
        params = frame.get("params")
        if frame.get("method") != "session.event" or not isinstance(params, Mapping):
            return []
        if params.get("sessionId") not in (None, self.session_id):
            return []
        event = params.get("event")
        if not isinstance(event, Mapping):
            return []
        kind, data = event.get("type"), event.get("data")
        data = data if isinstance(data, Mapping) else {}
        out: list[dict[str, Any]] = []
        for record in self._records(kind, data):
            out.extend(self.stream.translate(record))
        return out

    def _records(self, kind: Any, data: Mapping[str, Any]) -> list[dict[str, Any]]:
        turn, step = data.get("turn"), data.get("step")
        if kind == "turn/start":
            return [{"type": "status", "phase": "turn_start", "turn": turn}]
        if kind == "step/start":
            return [{"type": "status", "phase": "step_start", "turn": turn, "step": step}]
        if kind == "step/end":
            usage = self._usage.pop((turn, step), None)
            return [{"type": "status", "phase": "step_end", "turn": turn, "step": step,
                     **({"usage": usage} if isinstance(usage, Mapping) else {})}]
        if kind == "turn/end":
            return [{"type": "status", "phase": "turn_end", "turn": turn, "reason": data.get("reason")}]
        if kind == "request/header":
            header = data.get("header")
            tools = header.get("tools") if isinstance(header, Mapping) else None
            if isinstance(tools, list):
                self.tool_names = [str(t["name"]) for t in tools if isinstance(t, Mapping) and "name" in t]
            return []
        if kind == "assistant/message":
            return self._assistant(data, turn, step)
        if kind == "tool/call":
            arguments = data.get("arguments")
            try:
                parsed = json.loads(arguments) if isinstance(arguments, str) else arguments
            except ValueError:
                parsed = arguments  # invalid JSON stays a string, as on the headless stream
            return [{"type": "tool_call", "callId": data.get("callId"), "tool": data.get("name"), "input": parsed}]
        if kind == "tool/result":
            message = data.get("message")
            message = message if isinstance(message, Mapping) else {}
            blocks = message.get("content")
            text = blocks if isinstance(blocks, str) else "".join(
                b.get("text", "") for b in blocks or [] if isinstance(b, Mapping) and b.get("type") == "text")
            return [{"type": "tool_result", "callId": message.get("toolCallId"),
                     "status": "error" if message.get("isError") else "completed", "result": text}]
        return []

    def _assistant(self, data: Mapping[str, Any], turn: Any, step: Any) -> list[dict[str, Any]]:
        self.messages += 1
        message = data.get("message")
        content = message.get("content") if isinstance(message, Mapping) else None
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else (content or [])
        records: list[dict[str, Any]] = []
        answer = ""
        for block in blocks:
            if not isinstance(block, Mapping):
                continue
            text = block.get("text") if isinstance(block.get("text"), str) else block.get("thinking")
            if block.get("type") in _ASSISTANT_TEXT and isinstance(text, str):
                records.append({"type": "text", "text": text})
                answer += text
            elif block.get("type") in _ASSISTANT_THINKING and isinstance(text, str):
                records.append({"type": "thinking", "text": text})
        # The answer is the text of the last model response; a response with no text (a tool call) clears it.
        self._answer = answer
        usage = data.get("usage")
        if isinstance(usage, Mapping):
            self._usage[(turn, step)] = usage
        return records

    def close_turn(self) -> list[dict[str, Any]]:
        """The turn's final answer record, once the session reports idle."""
        return self.stream.translate({"type": "final", "text": self._answer})


class SdkRun:
    """One Worker run as a hosted run on its own sdk process: the handle and the channel in one object."""

    send_timeout = 3.0
    pid = None  # a hosted session never enters the process-tree cleanup; the manager owns the process

    def __init__(self, *, manager: SessionManager, composition: SdkComposition | None, session_id: str, cwd: str,
                 route: str, model: str, effort: str, executable: str, max_turns: int, timeout_s: int,
                 limits: Callable[[], Awaitable[TurnLimits]] | None = None, grant: Grant | None = None,
                 planner: Callable[[], Awaitable[LaunchPlan]] | None = None,
                 mailbox: steer.SteerMailbox | None = None) -> None:
        self._limits = limits
        self._grant = grant
        self._planner = planner  # a Worker with Agent Profile plugins: its composition is planned at launch
        self.launch_record: dict[str, Any] = {}
        self._mailbox, self._sent, self._dropped = mailbox, {}, []
        self._dropped_ids: set[str] = set()
        if mailbox is not None:
            mailbox.on_returned = self._steer_returned
        self._manager, self._composition, self._session_id = manager, composition, session_id
        self._cwd, self._route, self._model, self._effort = cwd, route, model, effort
        self._executable, self._max_turns, self._timeout_s = executable, max_turns, timeout_s
        self._projection = SessionProjection(session_id=session_id, model=model, cwd=cwd)
        self._events: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ready = asyncio.Event()
        self._process: SdkProcess | None = None
        self._turn: asyncio.Task[None] | None = None
        self._ending: asyncio.Task[None] | None = None
        self._input_closed = False
        self._launched = False
        self._clean = False
        self._stopped = threading.Event()
        self._stop_reason: str | None = None

    # -- handle --------------------------------------------------------------------------------------------------

    @property
    def command(self) -> list[str]:
        """Record-safe: the launch's identity (patch and plugin digests), never the patch's contents or the key."""
        if self._composition is None:  # planned at launch
            return ["dsh", "--profile", dsh_plugins.PROFILE, "--patch-sha256", "(planned at launch)"]
        return ["dsh", "--profile", self._composition.profile, "--patch-sha256", self._composition.patch_sha256,
                "--plugins-sha256", self._composition.plugin_fingerprint]

    @property
    def channel(self) -> SdkRun:
        return self

    async def _refuse_budget_caps(self) -> None:
        """A run or task budget cap needs a check before every model request, which this path cannot make (the
        process sends its requests itself). Refuse before anything starts, as the ACP Reviewer does."""
        if self._limits is None:
            return
        values = await self._limits()
        if values["run_cap"] is not None or values["task_cap"] is not None:
            raise RuntimeUnsupported(
                f"{TYPED_REFUSAL}: budget_cap_unsupported: the DSH sdk Worker path cannot enforce a run or task "
                "budget cap; remove the cap or run the Worker on the runner")

    async def _plan(self) -> None:
        """The launch plan of a Worker with plugins, before anything is started. A refusal is typed and final."""
        assert self._planner is not None
        try:
            plan = await self._plan_or_revoke()
        except CompositionRefused as exc:
            self._remove_directory()  # a refusal after the patch was written leaves nothing behind
            code = getattr(exc, "code", None)
            raise RuntimeUnsupported(f"{TYPED_REFUSAL}: plugin_launch_refused: "
                                     f"{code + ': ' if code else ''}{self._without_root(exc)}") from None
        except (dsh_plugins.PluginError, OSError) as exc:
            self._remove_directory()
            raise RuntimeUnsupported(f"{TYPED_REFUSAL}: plugin_launch_refused: {self._without_root(exc)}") from None
        except Exception as exc:  # e.g. a profile-creation timeout: typed too, and nothing is left behind
            self._remove_directory()
            raise RuntimeUnsupported(f"{TYPED_REFUSAL}: plugin_launch_refused: "
                                     f"{type(exc).__name__}") from None
        self._composition = plan.composition
        if self._grant is not None:
            # The gateway admits exactly the tool set this launch declares (the Worker's fixed tools plus the plugin
            # tools of THIS launch, the same list the in-process guard allows); the process has not started yet.
            self._grant.tools = frozenset(plan.composition.tools)
        self.launch_record ={"dsh_plugin_launch": dict(plan.manifest)}

    async def _plan_or_revoke(self) -> LaunchPlan:
        """A refused or failed plan ends the session's standing at the gateway before the refusal is raised."""
        assert self._planner is not None
        try:
            return await self._planner()
        except BaseException:
            self._revoke()
            raise

    def _without_root(self, exc: BaseException) -> str:
        """The refusal's text for a step record: the runtime root's absolute path is not part of it."""
        text = str(exc)
        for root in {str(self._manager.runtime_root), str(self._manager.runtime_root.resolve())}:
            text = text.replace(root, "<runtime>")
        return text

    async def launch(self) -> None:
        await self._refuse_budget_caps()
        if self._planner is not None:
            await self._plan()
        assert self._composition is not None
        self._loop = asyncio.get_running_loop()
        try:
            self._process = await asyncio.to_thread(
                self._manager.start, self._session_id, cwd=Path(self._cwd), provider=self._route, model=self._model,
                effort=self._effort, role="worker", composition=self._composition, executable=self._executable,
                on_note=self._on_note,
                secret=self._grant.token.encode() if self._grant is not None else None)
        except PluginInactive as exc:
            # No prompt was sent and the process group is gone: a typed refusal in the step's record.
            raise RuntimeUnsupported(f"{TYPED_REFUSAL}: plugin_inactive: {exc}") from None
        except RuntimeUnsupported:
            raise
        except LeaseLost as exc:
            raise RunStartError(f"{exc.code}: {exc}") from None
        except ProtocolError as exc:
            if exc.code == ErrorCode.CAPACITY:
                raise RunStartError("the DSH sdk pool has no free worker slot (CAPACITY); a slot frees when a "
                                    "run ends") from None
            raise RunStartError("the DSH sdk session could not start") from None
        except (SdkError, OSError, ValueError) as exc:
            raise RunStartError(f"the DSH sdk session could not start ({getattr(exc, 'code', type(exc).__name__)})"
                                ) from None
        self._launched = True

    async def end(self) -> None:
        if self._ending is None:
            self.end_input()
            self._ending = asyncio.create_task(self._end())
        await asyncio.shield(self._ending)

    async def _end(self) -> None:
        self._stop_reason = self._stop_reason or "the run was ended"
        self._stopped.set()
        await self._stop_process()
        if self._turn is not None:
            await asyncio.gather(self._turn, return_exceptions=True)
        self._events.put_nowait(None)  # idempotent: a closed stream stays closed for a consumer that is gone
        self._ready.set()
        self._revoke_steer()
        self._forget_directory()

    def _revoke(self) -> None:
        """End the session's standing at the gateway first: a request the dying process still sends is refused."""
        if self._grant is not None:
            self._grant.revoked = True

    def gateway_usage(self) -> dict[str, Any] | None:
        """What the gateway metered for this run (admitted requests and the token usage it read), or None."""
        return self._grant.meter.snapshot() if self._grant is not None else None

    async def _stop_process(self) -> None:
        self._revoke()
        process = self._process
        if process is None:
            return

        def stop() -> None:
            try:
                # Through the manager so its table forgets the session once the process is gone.
                self._manager.shutdown(self._session_id, ShutdownBudget(response_s=1.0, eof_s=0.5))
            except Exception:
                logger.info("dsh sdk run %s did not shut down cleanly", self._session_id, exc_info=True)
                try:
                    process.close()
                except Exception:
                    logger.info("dsh sdk run %s did not close", self._session_id, exc_info=True)

        await asyncio.to_thread(stop)

    def _revoke_steer(self) -> None:
        service = steer.current()
        if self._mailbox is not None:
            self._mailbox.close()
            if service is not None:
                service.close(self._mailbox)

    def _forget_directory(self) -> None:
        """A finished, clean run leaves nothing behind; a failed one keeps its directory (stderr log) to read."""
        if self._clean:
            self._remove_directory()

    def _remove_directory(self) -> None:
        directory = self._manager.session_path(self._session_id)
        if directory.parent == self._manager.session_dir.absolute() and directory.name == self._session_id:
            shutil.rmtree(directory, ignore_errors=True)

    async def wait(self) -> int:
        if self._turn is not None:
            await asyncio.gather(self._turn, return_exceptions=True)
        await self._stop_process()
        self._revoke_steer()
        self._forget_directory()
        return 0

    async def error_output(self) -> str:
        return ""

    def dropped_input(self) -> list[str]:
        return list(self._dropped)

    # -- channel -------------------------------------------------------------------------------------------------

    async def start(self, prompt: str) -> None:
        if not self._launched:
            raise RuntimeError("the run has not launched")
        if self._turn is not None or self._input_closed:
            raise RuntimeError("the run has already started or ended")
        self._turn = asyncio.create_task(self._run(prompt))

    async def wait_input_ready(self) -> None:
        if self._turn is None:
            raise RuntimeError("the run has not started")
        await self._ready.wait()
        if self._input_closed:
            raise RuntimeError("the run has ended")

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        while (event := await self._events.get()) is not None:
            yield event

    async def send(self, text: str, *, uuid: str | None = None) -> DeliveryResult:
        """Queue a message for the running turn. ACCEPTED means queued: it reached the model only when a
        ``steer_applied`` event names it, and one that did not by the end of the turn is a ``steer_dropped``. A run
        with no steer endpoint, or no turn in progress, refuses (the message is the next turn's, not this one's)."""
        mailbox, turn = self._mailbox, self._turn
        if (mailbox is None or self._input_closed or self._stopped.is_set() or turn is None or turn.done()
                or not self._ready.is_set()):
            return DeliveryResult.REJECTED
        message_id = uuid or "steer-" + uuid4().hex
        if not message_id.startswith("looper-reminder-"):
            self._sent[message_id] = text  # Only Planner input is returned by dropped_input().
        if not mailbox.offer(message_id, text):
            self._sent.pop(message_id, None)
            return DeliveryResult.REJECTED
        return DeliveryResult.ACCEPTED

    def _steer_event(self, subtype: str, message_id: str, **runner: Any) -> dict[str, Any]:
        return {"type": "system", "subtype": subtype, "runner": {"message_id": message_id, **runner}}

    def _steer_returned(self, message_id: str, _text: str) -> None:
        """The plugin found no turn running when it had the message: handed back, not applied."""
        self._steer_drop(message_id, "no_turn_running", emit=self._emit)

    def _steer_drop(self, message_id: str, reason: str, *, emit: Callable[[dict[str, Any]], None]) -> None:
        if message_id in self._dropped_ids:  # one receipt per message, whichever path reports it first
            return
        self._dropped_ids.add(message_id)
        text = self._sent.pop(message_id, None)
        if text is not None:
            self._dropped.append(text)
        emit(self._steer_event("steer_dropped", message_id, reason=reason))

    def _note_steer(self, frame: Mapping[str, Any]) -> None:
        """Reader thread: the message the plugin applied shows up as a ``user/message`` event with the Looper source."""
        mailbox = self._mailbox
        params = frame.get("params")
        event = params.get("event") if frame.get("method") == "session.event" and isinstance(params, Mapping) else None
        if mailbox is None or not isinstance(event, Mapping) or event.get("type") != "user/message":
            return
        data = event.get("data")
        source = data.get("source") if isinstance(data, Mapping) else None
        message_id = data.get("id") if isinstance(data, Mapping) else None
        if (isinstance(source, Mapping) and source.get("kind") == steer.SOURCE_KIND and isinstance(message_id, str)
                and mailbox.confirm(message_id)):
            self._sent.pop(message_id, None)
            self._emit(self._steer_event("steer_applied", message_id, after_request_id=self._projection.messages))

    def end_input(self) -> None:
        self._input_closed = True

    # -- the turn ------------------------------------------------------------------------------------------------

    def _emit(self, event: dict[str, Any]) -> None:
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._events.put_nowait, event)

    def _on_note(self, frame: dict[str, Any]) -> None:
        """Reader-thread callback: project the note, and stop the process on a tool set that is not the role's."""
        process = self._process
        self._note_steer(frame)
        try:
            events = self._projection.feed(frame)
        except Exception:
            logger.warning("dsh sdk run %s could not project a session event", self._session_id, exc_info=True)
            return
        names = self._projection.tool_names
        if names is not None and not self._stopped.is_set():
            self._projection.tool_names = None
            try:
                # The post-hoc backstop to the check before the first prompt: this request already left.
                assert self._composition is not None
                self._composition.require_active(
                    stderr=process.stderr_text() if process is not None else "", tool_names=names)
            except PluginInactive as exc:
                self._stop(f"{TYPED_REFUSAL}: plugin_inactive: {exc}", process, exc)
        if self._max_turns > 0 and self._projection.messages > self._max_turns and not self._stopped.is_set():
            self._stop(f"the run reached its limit of {self._max_turns} model requests", process,
                       SdkError("request limit reached"))
        for event in events:
            self._emit(event)

    def _note_request_limit(self) -> None:
        """The guard plugin refused request N+1 inside the process (it never left): say so as the run's reason."""
        process = self._process
        if (self._stop_reason is None and process is not None
                and REQUEST_LIMIT_MARKER in process.stderr_text()):
            self._stop(f"the run reached its limit of {self._max_turns} model requests", process,
                       SdkError("request limit reached"))

    def _stop(self, reason: str, process: SdkProcess | None, error: BaseException) -> None:
        self._stop_reason = reason
        self._stopped.set()
        self._revoke()
        if process is not None:
            process.fail(error)  # ends the whole process group; the turn then fails with this reason

    async def _run(self, prompt: str) -> None:
        returncode: int | None = None
        try:
            for event in self._projection.open():
                self._emit(event)
            self._ready.set()
            try:
                await asyncio.to_thread(self._manager.prompt, self._session_id, prompt, timeout=float(self._timeout_s))
            finally:
                self._note_request_limit()
            for event in self._projection.close_turn():
                self._emit(event)
            process = self._process
            healthy = process is not None and process.state is ProcessState.READY and process.error is None
            returncode = 0 if healthy and not self._stopped.is_set() else (
                (process.proc.poll() if process is not None else None) or 1)
        except Exception as error:
            self._projection.stream.fail(self._stop_reason or f"the DSH sdk run failed ({_code(error)})")
            process = self._process
            returncode = (process.proc.poll() if process is not None else None) or 1
        finally:
            if self._stop_reason is not None and returncode == 0:
                self._projection.stream.fail(self._stop_reason)
                returncode = 1
            self._clean = returncode == 0
            if self._mailbox is not None:
                # What the turn never took in is dropped, in order, before the run's result.
                for message_id, _text in self._mailbox.unconfirmed():
                    self._steer_drop(message_id, "turn_ended", emit=self._events.put_nowait)
                self._mailbox.close()
            for event in self._projection.stream.finish(returncode):
                self._events.put_nowait(event)
            self.end_input()
            self._events.put_nowait(None)
            self._ready.set()


def _code(error: BaseException) -> str:
    return getattr(error, "code", None) or type(error).__name__


# --- the adapter -------------------------------------------------------------------------------------------------


def _worker_launch(launch: Launch) -> bool:
    """The one launch this path serves: a Worker's run with its tools (not a consult, an explorer or a tool-less one)."""
    return (launch.role is AgentType.WORKER and not launch.no_tools and not launch.consult and not launch.explore)


class SdkWorkerRuntime(dsh_runner.DshRunnerRuntime):
    """The runner's adapter with one difference: a Worker's hosted run goes to its own sdk process."""

    def __init__(self, base: dsh_runner.DshRunnerRuntime, manager: SessionManager) -> None:
        super().__init__(base.supervisor, dsh=base.dsh, unavailable=base.unavailable)
        self.manager = manager

    def hosted_run(self, executable: str, *, cwd: str | Path, prompt_file: Path, launch: Launch,
                   max_turns: int, timeout_s: int, session_dir: Path | None, tools: TurnTools | None,
                   limits: Callable[[], Awaitable[TurnLimits]], fork: Fork | None = None) -> Any:
        if not _worker_launch(launch):
            return super().hosted_run(executable, cwd=cwd, prompt_file=prompt_file, launch=launch,
                                      max_turns=max_turns, timeout_s=timeout_s, session_dir=session_dir,
                                      tools=tools, limits=limits, fork=fork)
        if self.unavailable:
            raise RuntimeUnsupported(self.unavailable)
        if tools is not None or session_dir is not None or fork is not None:
            raise RuntimeUnsupported(f"{TYPED_REFUSAL}: agent_room: the DSH sdk Worker path has no platform tools "
                                     "and keeps no session; a run in an agent room cannot take it")
        self._check_executable(executable)
        provider = launch.profile.provider
        if provider.env:
            raise RuntimeUnsupported(f"{TYPED_REFUSAL}: provider_env: the DSH sdk entry cannot apply a provider's "
                                     "environment variables")
        if dsh._web_search(launch):
            raise RuntimeUnsupported(f"{TYPED_REFUSAL}: web_search: the DSH sdk entry has no web search")
        dsh.bind_provider(provider, launch.model, launch.effort)
        policy = dsh.validate_provider(provider, launch.model, launch.effort)
        # The run's identity comes from the same place as on the runner path (``Launch.environment()``): the names
        # the composition's identity entry accepts, so the in-run refusals of ``looper`` commands apply in the
        # model's shell. Without it the run would be refused here rather than start without them.
        identity = {k: v for k, v in launch.environment().items() if k in IDENTITY_ENV_ALLOWED}
        if set(identity) != IDENTITY_ENV_ALLOWED:
            raise RuntimeUnsupported(f"{TYPED_REFUSAL}: run_identity: the launch carries no agent-run marker")
        session_id = "w" + uuid4().hex[:24]
        max_requests = max_turns if max_turns > 0 else dsh_runner.RUN_MAX_REQUESTS
        text = dsh_runner._prompt_text(Path(prompt_file).read_text(encoding="utf-8"), launch, cwd=cwd)
        # The settings an operator may give a run are locale, time zone and terminal names; any other name of the
        # launch's environment is not passed on (the composition refuses it, and the runner drops it as well).
        settings = {name: value for name, value in dict(launch.env).items()
                    if name in SETTINGS_ENV_ALLOWED and isinstance(value, str)}
        # The provider key stays in this process: the gateway admits each request of the session and forwards it with
        # the key. The dsh process gets a per-session token over an inherited pipe, never the key.
        try:
            grant = self.manager.gateway.register(
                session_id, upstream=anthropic_root(policy.base_url), api_key=provider.api_key, model=policy.model,
                tools=MODEL_VISIBLE_TOOLS["worker"], turn_open=lambda: self.manager.turn_open(session_id),
                max_requests=max_requests)
        except (OSError, ValueError, SdkError) as exc:
            raise RuntimeUnsupported(f"{TYPED_REFUSAL}: gateway_unavailable: the DSH sdk gateway could not admit the "
                                     f"session ({type(exc).__name__})") from None
        service = steer.current()
        mailbox = None
        try:
            mailbox = service.open(session_id) if service is not None and service.ready else None
            arguments: dict[str, Any] = dict(
                root=self.manager.session_path(session_id), route=policy.route, model=policy.model,
                base_url=grant.base_url, workspace=cwd, inherited=child_env.inherited(), settings=settings,
                gateway=True, identity=identity, max_requests=max_requests,
                add_dirs=(*launch.knowledge.add_dirs, *launch.read_dirs), effort=policy.effort,
                context_window=launch.settings.resolved_model.model.context_window, read_only=launch.read_only,
                system_prompt=text, tool_timeout_s=dsh_runner.tool_deadlines()["default_s"],
                steer={"url": service.url, "token": mailbox.token} if mailbox is not None else None)
            run = dict(manager=self.manager, session_id=session_id, cwd=str(cwd), route=policy.route,
                       model=policy.model, effort=policy.effort, executable=str(self.dsh), max_turns=max_requests,
                       timeout_s=timeout_s, limits=limits, grant=grant, mailbox=mailbox)
            options = getattr(launch.profile, "engine_options", engine_options.NONE)
            if options.dsh_plugins:
                # The plan is made when the run launches: it reads the operator's switch and starts the engine once.
                return SdkRun(composition=None, planner=self._planner(launch, arguments), **run)
            composition = compose(role="worker", **arguments)
            # The gateway admits exactly the tool list this launch declares, platform tools included.
            grant.tools = frozenset(composition.tools)
            return SdkRun(composition=composition, **run)
        except BaseException as exc:
            # Whatever went wrong before the run owns the grant and the mailbox, neither may stay registered.
            self.manager.gateway.revoke(session_id)
            if mailbox is not None:
                service.close(mailbox)
            if isinstance(exc, CompositionRefused):
                raise RuntimeUnsupported(f"{TYPED_REFUSAL}: {exc}") from None
            raise

    def plugin_engine(self) -> dsh_plugins.Engine:
        """The engine a plugin launch's fresh DSH profile is created by: the installed DSH of this adapter."""
        return dsh_plugins.DshEngine(str(self.dsh))

    def _planner(self, launch: Launch, arguments: Mapping[str, Any]) -> Callable[[], Awaitable[LaunchPlan]]:
        runtime_root = self.manager.runtime_root

        async def plan() -> LaunchPlan:
            # The switch is read at the moment of launch, and an agent room never reaches this path (refused above).
            switch_on = await dsh_plugin_switch.enabled()
            return await asyncio.to_thread(
                dsh_sdk_launch.plan_launch, profile=launch.profile, role="worker", runtime_root=runtime_root,
                switch_on=switch_on, room_on=False, engine=self.plugin_engine(), **arguments)

        return plan

    def launch_record(self, launch: Launch) -> dict[str, Any]:
        record = super().launch_record(launch)
        if _worker_launch(launch):
            # Only the request count is limited here: a run or task budget cap is refused at launch. The count is
            # kept inside the process, so request N + 1 is refused before it leaves.
            limits = {"max_requests": "checked before every model request, inside the process; the request that "
                                      "would exceed the limit is refused and never sent",
                      "run_cap": "refused before the process starts (budget_cap_unsupported)",
                      "task_cap": "refused before the process starts (budget_cap_unsupported)"}
            record = {**record, "isolation": ISOLATION_ID, "experimental": "dsh_sdk_worker", "runtime_limits": limits}
        return record


def install_worker(manager: SessionManager) -> tuple[Any, SdkCapability, Any]:
    """Put ``SdkWorkerRuntime`` in place of the runner's adapter and open the Worker role on the transport.

    Returns what ``runtime.restore``, ``set_capability`` and ``dsh_sdk_launch.restore_entry`` need to undo all three. The runner's adapter must be
    installed already (``dsh_runner.enable``): this does not start one."""
    from .. import ADAPTERS

    previous = ADAPTERS.get("dsh")
    if not isinstance(previous, dsh_runner.DshRunnerRuntime):
        # No runner to keep the other roles on: start nothing rather than guess which adapter they would get.
        raise RuntimeUnsupported("the DSH sdk Worker path needs the runner adapter for the other roles")
    ADAPTERS["dsh"] = SdkWorkerRuntime(previous, manager)
    steer.enable()
    # Only now may a Worker whose Agent Profile loads plugins launch: ``launch_problem`` stops one everywhere else.
    return previous, set_capability(SdkCapability(composition_ready=True)), dsh_sdk_launch.open_entry()
