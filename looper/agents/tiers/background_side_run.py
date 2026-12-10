"""Independent read-only side run for ``manager.background`` (completion, idle check, triage).

When ``manager.background`` has an explicit per-use override, Looper runs the background turn in a short-lived
side resident session on the override Agent Profile with bounded same-session context and zero Looper tools.
The main Manager session's resident process, session id, profile binding and usage totals stay untouched.

Main Looper code owns all side effects: scope checks, session-generation checks, target validation, idempotent
delivery claims, outbound review/fallbacks, and injecting a bounded provenance-tagged summary into the main
session's next user turn without an extra writeback model turn.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ...db import chat as db_chat
from ...db.llm_records import RecordStatus
from .. import lanes, session_visibility, turn_admission, untrusted
from ..llmrec import control as llmrec
from ..agent_settings import EMPTY_LIBRARY, Access, AgentSettings, AgentType, Launch
from ..claude_cli import ClaudeRunRecorder, TurnBlocked
from ..message import MessageEnvelope
from ..model_use_override import OverrideUnavailable, SideRunNoTools
from ..model_uses import Incompatibility
from ..ops import TurnOrigin
from ..turn_request_cap import load_request_cap
from ..run_usage import Usage
from ..runtimes import InProcessTools, ReadOnly
from ..runtimes.cancel import TurnCancelled
from ..system_prompt import build_system_prompt
from . import manager_budget, manager_routing
from .manager_session import MAIN_SESSION, ManagerSession
from .turn_token import TurnPhase, TurnStopped, TurnToken

if TYPE_CHECKING:
    from .manager import ManagerAgent

logger = logging.getLogger(__name__)

SIDE_RUN_CONTRACT_NAME = "BACKGROUND_SIDE_RUN_CONTRACT"
SIDE_RUN_CONTRACT = (
    "You are running an independent, read-only background Manager turn on a dedicated Agent Profile, "
    "separate from the main interactive Manager session.\n"
    "- You have no Looper tools and must not claim to have executed tools, changed tasks, or sent messages.\n"
    "- Use only the event facts, goals and bounded same-session summary provided in this turn.\n"
    "- Follow the exact output format required by the background prompt (for example, a concise completion "
    "reply, SILENT or a single message for an idle check, or a concise triage update / SILENT).\n"
    "- Looper's main flow validates authorization, session generation and delivery before sending anything."
)

_MAX_CONTEXT_CHARS = 2400
_MAX_RECENT_MESSAGES = 6
_MAX_MESSAGE_CHARS = 240
_MAX_HANDOFF_CHARS = 600
_MAX_GOALS = 5
_MAX_GOAL_CHARS = 120
_MAX_SUMMARY_CHARS = 350
_MAX_SUMMARY_NOTES = 3
_START_TIMEOUT_SEC = 30.0
_STOP_TIMEOUT_SEC = 10.0


@dataclass(frozen=True)
class Snapshot:
    """Immutable session identity and generation captured before launching a background side run."""

    session_key: str
    route: str
    generation: int
    session_id: str | None
    target_channel: str | None
    target_chat: str | None
    target_channel_id: str | None


def scope_allowed(agent: ManagerAgent, session: ManagerSession) -> bool:
    """Restricted (group/DM/client) sessions may never run a global background side run or expand access."""
    return session_visibility.for_session(session.route, manager_id=agent.agent_id) is None


def capture_snapshot(agent: ManagerAgent, target: MessageEnvelope) -> Snapshot:
    from .manager import _message_origin

    session = agent._session_now()
    origin = _message_origin(target)
    return Snapshot(
        session_key=session.key,
        route=session.route.text,
        generation=session.background_generation,
        session_id=session.session_id,
        target_channel=origin["channel"],
        target_chat=origin["chat"],
        target_channel_id=origin["channel_id"],
    )


def validate_commit(agent: ManagerAgent, state: dict[str, Any], *, mark_committed: bool = True) -> str | None:
    """Re-verify scope, generation, target and idempotency before the main flow commits a side-run result.

    Returns None when safe to commit, or a typed refusal reason string.
    """
    snapshot: Snapshot | None = state.get("side_run_snapshot")
    if snapshot is None:
        return None
    if state.get("side_run_committed"):
        return "already_committed"
    session = agent._session_now()
    if not scope_allowed(agent, session):
        return "scope_restricted"
    if agent._turned_off:
        return "manager_off"
    token: TurnToken | None = state.get("token")
    if token is not None and (token.cancel.requested or token.abandoned):
        return "turn_stopped"
    if session.key != snapshot.session_key or session.route.text != snapshot.route:
        return "target_changed"
    if session.background_generation != snapshot.generation:
        return "stale_generation"
    if session.session_id != snapshot.session_id:
        return "session_changed"
    if mark_committed:
        state["side_run_committed"] = True
    return None


def record_committed_summary(
    agent: ManagerAgent,
    state: dict[str, Any],
    *,
    origin: TurnOrigin,
    reply: str,
    delivered: bool,
) -> None:
    """Record a bounded, provenance-tagged summary for the main session's next user turn (no extra LLM call)."""
    side = state.get("side_run")
    if not side:
        return
    session = agent._session_now()
    if not scope_allowed(agent, session):
        return
    cleaned = " ".join((reply or "").split())
    if len(cleaned) > _MAX_SUMMARY_CHARS:
        cleaned = cleaned[: _MAX_SUMMARY_CHARS - 1] + "…"
    profile_name = side.get("profile_name") or side.get("profile_id") or "override"
    record_id = state.get("record_id")
    outcome = "delivered" if delivered else "silent"
    header = (
        f"[Looper background side-run | origin={origin.value} | profile={profile_name} "
        f"| run={record_id if record_id is not None else 'none'} | outcome={outcome}]"
    )
    note = f"{header}\n{cleaned}" if cleaned else header
    session.side_run_notes = [*session.side_run_notes, note][-_MAX_SUMMARY_NOTES:]


async def _build_context(agent: ManagerAgent, session: ManagerSession, target: MessageEnvelope) -> str:
    """Bounded same-session summary (goals, handoff, recent same-chat excerpt). Never crosses session scope."""
    from .manager import _session_key, active_goal_snapshots

    parts: list[str] = [f"Session scope: {session.key}"]
    if session.pending_handoff:
        handoff = session.pending_handoff.strip()
        if len(handoff) > _MAX_HANDOFF_CHARS:
            handoff = handoff[: _MAX_HANDOFF_CHARS - 1] + "…"
        parts.append(f"Session handoff summary:\n{handoff}")
    goals = [snap for _, snap in active_goal_snapshots(getattr(agent, "_goal_snapshots", {}))][:_MAX_GOALS]
    if goals:
        goal_lines = [
            f"- {g.goal_id}: status={g.status}" + (f" ({g.progress[:_MAX_GOAL_CHARS]})" if g.progress else "")
            for g in goals
        ]
        parts.append("Active goals:\n" + "\n".join(goal_lines))
    chat_session_id = _session_key(target)
    if session.key == MAIN_SESSION and chat_session_id:
        try:
            recent = await db_chat.get_recent_messages(chat_session_id, limit=_MAX_RECENT_MESSAGES)
        except Exception:
            recent = []
        if recent:
            fence = await untrusted.enabled()
            excerpt: list[str] = []
            for row in recent:
                role = row.get("role") or "user"
                body = " ".join(str(row.get("content") or "").split())
                if not body:
                    continue
                if len(body) > _MAX_MESSAGE_CHARS:
                    body = body[: _MAX_MESSAGE_CHARS - 1] + "…"
                if fence and role == "user":
                    body = untrusted.fence(body, source=untrusted.Source.CHAT,
                                           provenance={"chat": chat_session_id})
                excerpt.append(f"- {role}: {body}")
            if excerpt:
                parts.append("Recent same-chat messages (oldest first):\n" + "\n".join(excerpt))
    if session.side_run_notes:
        parts.append("Earlier committed background summaries:\n" + "\n".join(session.side_run_notes[-2:]))
    joined = "\n\n".join(parts)
    if len(joined) > _MAX_CONTEXT_CHARS:
        joined = joined[: _MAX_CONTEXT_CHARS - 1] + "…"
    return f"[Background side-run context]\n{joined}"


async def run_turn(
    agent: ManagerAgent,
    *,
    override_settings: AgentSettings,
    origin_kind: TurnOrigin,
    message: Any,
    metadata: dict[str, Any],
    target: MessageEnvelope,
    state: dict[str, Any],
) -> str:
    """Execute one background Manager turn on an independent short-lived resident session."""
    from ..runtimes.api.session import ApiSession
    from ..runtimes.runner.session import RunnerSession
    from .manager import NoReply, OverCap, Prepared, RunState, _CompletionNotTaken, answer_text

    session = agent._session_now()
    if not scope_allowed(agent, session):
        raise _CompletionNotTaken()
    if agent._turned_off:
        raise _CompletionNotTaken()

    token: TurnToken = state["token"]
    snapshot = capture_snapshot(agent, target)
    state["side_run_snapshot"] = snapshot
    state["side_run"] = {
        "use_id": "manager.background",
        "profile_id": override_settings.profile.id,
        "profile_name": override_settings.profile.name,
        "origin": origin_kind.value,
    }
    try:
        token.advance(TurnPhase.PREPARING)
        text = await token.step("background_input", message(token, target)) if callable(message) else str(message)
        if (err := validate_commit(agent, state, mark_committed=False)) is not None:
            if err in ("manager_off", "scope_restricted"):
                raise _CompletionNotTaken()
            raise TurnStopped()
        context_block = await token.step("side_run_context", _build_context(agent, session, target))
        side_prompt = f"{context_block}\n\n{text}" if context_block else text
        launch = Launch(
            override_settings, EMPTY_LIBRARY, role=AgentType.MANAGER, access=Access.READ_ONLY,
            use_id="manager.background",
        )
        if launch.read_only_mode is ReadOnly.CHECK:
            state["override_error"] = Incompatibility.READ_ONLY_NOT_ENFORCED.value
            raise OverrideUnavailable(
                "manager.background",
                launch.profile.id,
                f"Agent Profile {launch.profile.name!r} cannot enforce read-only for manager.background",
                reason=Incompatibility.READ_ONLY_NOT_ENFORCED.value,
                reasons=(Incompatibility.READ_ONLY_NOT_ENFORCED.value,),
            )
        if not launch.runtime.can_side_run:
            state["override_error"] = Incompatibility.SIDE_RUN_UNSUPPORTED.value
            raise OverrideUnavailable(
                "manager.background",
                launch.profile.id,
                f"Agent Profile {launch.profile.name!r} runtime {launch.runtime.label!r} cannot run a side run for manager.background",
                reason=Incompatibility.SIDE_RUN_UNSUPPORTED.value,
                reasons=(Incompatibility.SIDE_RUN_UNSUPPORTED.value,),
            )
        launch = await token.step("llmrec_attach", llmrec.attach(
            launch, agent_id=agent.agent_id, task_id=None, reuse=True, cwd=agent._session_work_dir()))
        system_prompt = build_system_prompt(
            harness=override_settings.harness,
            custom_prompt=launch.profile.custom_prompt,
            role_id=agent.agent_id,
            role=agent._system_prompt,
            recommended=agent._prompt_recommended,
            contract_name=SIDE_RUN_CONTRACT_NAME,
            contract=SIDE_RUN_CONTRACT,
        )
        prompt_file = system_prompt.write_file(agent._session_root())
        command = await token.step("claude_command", asyncio.to_thread(
            launch.runtime.resident_command,
            launch.executable(agent._config.claude_bin),
            cwd=str(agent._session_work_dir()),
            prompt_file=prompt_file,
            launch=launch,
        ))
        side_label = f"{agent._resident_label()}.bg.{uuid.uuid4().hex[:8]}"
        side_session = launch.runtime.resident_session(side_label)
        prepared = Prepared(
            envelope=target, turn=token.ops_turn, launch=launch, session=session, run=RunState(),
        )

        async def admitted(_agent, _token, _prepared) -> str:
            # Same admission and per-turn budget as the main background turn this replaces. The caller's deadline
            # keeps running while the slot is waited for; the side session starts only after both the provider slot
            # and a bounded resident slot are held, so the start timeout does not include that wait. Both leases
            # cover stopping the short-lived session.
            del _agent, _token, _prepared
            side_budget, budget_options = await token.step(
                "session_budget", manager_budget.prepare_side_run(token, launch))
            recorder = ClaudeRunRecorder(
                agent_id=agent.agent_id,
                task_id=None,
                command=command,
                cwd=str(agent._session_work_dir()),
                input_text=side_prompt,
                session_id=None,
                system_prompt=system_prompt,
                launch=launch,
                pid_of=lambda: side_session.pid,
                **budget_options,
            )
            turn_annotation = {
                "model_use": "manager.background",
                "side_run": True,
                "override_profile_id": launch.profile.id,
                **metadata,
                **lanes.completion_metadata(token),
            }
            parts: list[str] = []
            async with manager_routing.pool.side_run_slot(side_label, router=getattr(agent, "_router", None)):
                try:
                    async with recorder:
                        state["record_id"] = recorder.record_id
                        await recorder.annotate(turn_annotation)
                        token.advance(TurnPhase.STARTING)
                        async with asyncio.timeout(_START_TIMEOUT_SEC):
                            await side_session.start(
                                command,
                                cwd=str(agent._session_work_dir()),
                                signature=(tuple(command), system_prompt.sha256, launch.env_sha256, launch.binding_sha256),
                                env=agent._session_environment(launch),
                                price=launch.price,
                            )
                        if isinstance(side_session, InProcessTools):
                            side_session.set_turn_tools(SideRunNoTools())
                        if isinstance(side_session, ApiSession):
                            side_session.set_turn_budget(max_requests=await load_request_cap("manager"))
                        if isinstance(side_session, RunnerSession):
                            async def side_runner_limits():
                                limits = dict(await agent._runner_limits())
                                if side_budget is not None:
                                    existing = limits.get("run_cap")
                                    limits["run_cap"] = (
                                        min(existing, side_budget.usd) if existing is not None else side_budget.usd
                                    )
                                return limits

                            side_session.set_turn_budget(
                                provider_id=launch.profile.provider.id,
                                model=launch.model,
                                price=launch.price,
                                limits=side_runner_limits,
                                max_requests=await load_request_cap("manager"),
                            )

                        async def on_event(payload: dict[str, Any]) -> None:
                            await recorder.record(payload)
                            msg = payload.get("message")
                            if (payload.get("type") == "assistant" and payload.get("parent_tool_use_id") is None
                                    and isinstance(msg, dict)):
                                parts.extend(str(block.get("text") or "") for block in msg.get("content") or []
                                             if isinstance(block, dict) and block.get("type") == "text")

                        token.advance(TurnPhase.RUNNING)
                        try:
                            turn_result = await side_session.run_turn(
                                side_prompt, on_event, stop=lambda: recorder.cap_stop, cancel=token.cancel)
                        except TurnCancelled:
                            await recorder.finish(output_text=None, result_event=None, error="stopped by preemption",
                                                  status=RecordStatus.INTERRUPTED, usage=Usage())
                            raise TurnStopped() from None
                        except TurnBlocked as exc:
                            await recorder.finish(output_text=None, result_event=None, error=str(exc))
                            raise
                        if turn_result.stopped is not None or token.cancel.requested:
                            await recorder.finish(output_text=None, result_event=turn_result.result_event,
                                                  error="stopped by preemption", status=RecordStatus.INTERRUPTED,
                                                  usage=turn_result.usage)
                            raise TurnStopped()
                        result_event = turn_result.result_event
                        reply = answer_text(result_event, parts).strip()
                        over_cap = launch.runtime.budget_error(result_event)
                        if over_cap:
                            await recorder.finish(
                                output_text=reply or None,
                                result_event=result_event,
                                error=over_cap,
                                usage=turn_result.usage,
                            )
                            if origin_kind is TurnOrigin.COMPLETION and side_budget is not None:
                                return manager_budget.side_run_over_cap_reply(side_budget)
                            raise OverCap(over_cap)
                        succeeded = result_event is not None and not result_event.get("is_error")
                        await recorder.finish(
                            output_text=reply or None,
                            result_event=result_event,
                            error=None if succeeded else "background side run failed",
                            usage=turn_result.usage,
                        )
                        if not succeeded:
                            raise RuntimeError("background side run ended in error")
                        if (err := validate_commit(agent, state, mark_committed=False)) is not None:
                            if err in ("manager_off", "scope_restricted"):
                                raise _CompletionNotTaken()
                            raise TurnStopped()
                        if not reply:
                            raise NoReply()
                        return reply
                finally:
                    try:
                        async with asyncio.timeout(_STOP_TIMEOUT_SEC):
                            await side_session.stop(kill=True)
                    except Exception:
                        logger.warning("%s: could not stop background side-run session %s", agent._log, side_label,
                                       exc_info=True)

        # A main turn takes ``turn_lock`` and only then its account slot.
        # This side run takes neither lock, so it cannot invert that order.
        # ``drain_waiting`` already treats ``lock_owner.admission_waiting`` as
        # not busy. Publish the token the same way, and never release the lock.
        published = False
        if turn_admission.admission.enabled() and session.lock_owner is None:
            session.lock_owner = token
            published = True
        try:
            return await turn_admission.admitted_manager_turn(admitted)(agent, token, prepared)
        finally:
            if published and session.lock_owner is token:
                session.lock_owner = None
    finally:
        if agent._running_token is token:
            agent._running_token = None
        token.settle(token.outcome)
