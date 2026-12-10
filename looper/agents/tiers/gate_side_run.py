"""Independent read-only side run for ``gate`` (Planner user-gate turns).

When ``gate`` has an explicit per-use override, Looper runs each logical [GATE] turn and its at-most-one
protocol repair turn on a short-lived side resident session bound to the same pinned override Agent Profile.
The main Planner session's resident process, saved session id, profile binding, usage totals and incremental
plan view stay untouched.

Main Planner code owns parsing (``parse_gate``), pre-commit snapshot/cursor/version re-verification, permitted
CHAT actions, atomic gate close (conclusion + supplement in one transaction), retry/error handling, and
injecting a bounded provenance-tagged summary into the main Planner's next turn without an extra model turn.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from ...db import llm_records as db_llm_records, user_gates as db_user_gates
from .. import failures, turn_admission, untrusted
from ..llmrec import control as llmrec
from ..agent_settings import EMPTY_LIBRARY, Access, AgentSettings, AgentType, Launch
from ..claude_cli import ClaudeRunRecorder, TurnBlocked
from ..model_use_override import OverrideUnavailable, SideRunNoTools
from ..model_uses import Incompatibility
from ..turn_request_cap import load_request_cap
from ..runtimes import InProcessTools, ReadOnly, RuntimeUnsupported
from ..runtimes.runner.bridge import RpcFailure
from ..runtimes.runner.protocol import ProtocolError as RunnerProtocolError
from ..user_gates import GateState, MessageRole, conclusion_text, resolved
from . import manager_routing
from .plan_view import render as render_plan_view
from .planner_protocol import (
    ChatAction,
    GateContext,
    GateReply,
    GateVerdict,
    TurnKind,
    parse_gate,
)

if TYPE_CHECKING:
    from .planner import PlanStep, PlannerAgent, TaskPlan

logger = logging.getLogger(__name__)

GATE_SIDE_RUN_NOTE = (
    "\n\n[Gate side-run mode]\n"
    "You are answering this [GATE] turn in an independent, read-only side session on a dedicated Agent Profile, "
    "separate from the task's main Planner session.\n"
    "- You have no Looper platform tools and must not claim to have edited files or executed tools.\n"
    "- Rely on the plan projection, task journal, gate discussion history and new user messages in this turn.\n"
    "- End with exactly one ```json block in the GATE shape defined in REPLY_CONTRACT.\n"
    "- The main Planner validates and atomically commits your reply, agenda, conclusion and plan actions."
)

_MAX_GATE_NOTES = 5
_START_TIMEOUT_SEC = 30.0
_STOP_TIMEOUT_SEC = 10.0


@dataclass(frozen=True)
class GateSnapshot:
    """Task, gate, cursor and plan-step version captured before launching a gate side run."""

    task_id: str
    step_id: str
    gate_label: str
    plan_status: str
    gate_state: GateState
    delivered_through: int
    turns: int
    newest_message_id: int
    step_version: tuple[tuple[str, str, int, str | None, int | None], ...]


def _step_version(plan: TaskPlan) -> tuple[tuple[str, str, int, str | None, int | None], ...]:
    return tuple(
        (
            step.step_id,
            step.status,
            step.retries,
            step.gate.state.value if step.gate is not None else None,
            step.gate.delivered_through if step.gate is not None else None,
        )
        for step in plan.steps
    )


def capture_snapshot(planner: PlannerAgent, plan: TaskPlan, step: PlanStep, newest: int) -> GateSnapshot:
    gate = step.gate
    assert gate is not None
    return GateSnapshot(
        task_id=planner._task_id,
        step_id=step.step_id,
        gate_label=step.label,
        plan_status=plan.status,
        gate_state=gate.state,
        delivered_through=gate.delivered_through,
        turns=gate.turns,
        newest_message_id=newest,
        step_version=_step_version(plan),
    )


async def verify_snapshot(
    planner: PlannerAgent,
    plan: TaskPlan,
    step: PlanStep,
    snapshot: GateSnapshot,
) -> str | None:
    """Re-verify task, gate state, cursor and persisted gate row before committing a side-run result."""
    from .planner import _LIVE

    if planner._task_id != snapshot.task_id:
        return "task_changed"
    if plan.status not in _LIVE:
        return "plan_not_live"
    gate = step.gate
    if gate is None or not gate.state.waiting:
        return "gate_not_waiting"
    if gate.delivered_through != snapshot.delivered_through or gate.turns != snapshot.turns:
        return "cursor_advanced"
    if _step_version(plan) != snapshot.step_version:
        return "step_version_changed"
    try:
        rows = await db_user_gates.list_for_task(snapshot.task_id)
    except Exception:
        logger.warning("planner %s: could not re-read gate %s for snapshot check", planner.agent_id, step.label,
                       exc_info=True)
        return "gate_unreadable"
    persisted = next((row for row in rows if row.get("step_id") == snapshot.step_id), None)
    if persisted is not None:
        if persisted.get("state") not in (GateState.OPEN.value, GateState.DISCUSSING.value):
            return "persisted_gate_closed"
        persisted_cursor = int(persisted.get("delivered_through") or 0)
        if persisted_cursor != snapshot.delivered_through:
            return "persisted_cursor_advanced"
    return None


async def build_gate_prompt(
    planner: PlannerAgent,
    plan: TaskPlan,
    step: PlanStep,
    messages: list[dict[str, Any]],
    context: GateContext,
    *,
    fence: bool,
) -> str:
    """Assemble the bounded gate side-run input: plan projection, topic, agenda, history, new messages and END."""
    from .planner import PLAN_VIEW, THREAD_MAX_CHARS, _clip, _thread_lines

    gate = step.gate
    assert gate is not None
    base = planner._gate_message(plan, step, messages, context, fence=fence)
    # Render PLAN_VIEW full without mutating the main Planner's incremental _plan_shown/_plan_staged.
    progress = planner._progress_lines(plan)[1:]
    rendered = render_plan_view(planner._plan_items(plan), progress, None, full_reason="gate side run")
    body = base.replace(PLAN_VIEW, "\n".join(rendered.lines))

    history_lines: list[str] = []
    try:
        thread = await db_user_gates.thread(step.step_id)
    except Exception:
        thread = []
    had = [m for m in thread if m.get("role") != MessageRole.USER.value or int(m.get("id") or 0) <= gate.delivered_through]
    if any(m.get("role") != MessageRole.LOOPER.value for m in had):
        history_lines += [
            f'Earlier discussion in gate {step.label} "{_clip(gate.topic, 200)}" (oldest first):',
            *_thread_lines(had, THREAD_MAX_CHARS, fence=fence),
        ]
    if planner._pending_handoff:
        history_lines += ["", "Task handoff summary:", _clip(planner._pending_handoff, 800)]
    if not history_lines:
        return body
    return "[Gate side-run context]\n" + "\n".join(history_lines) + "\n\n" + body


def record_gate_summary(
    planner: PlannerAgent,
    step: PlanStep,
    reply: GateReply,
    *,
    profile_name: str,
    record_id: int | None,
) -> None:
    """Queue a bounded provenance-tagged gate summary for the main Planner's next turn (no extra LLM call)."""
    from .planner import _clip

    gate = step.gate
    if gate is None:
        return
    run_tag = str(record_id) if record_id is not None else "none"
    if reply.verdict is GateVerdict.CLOSE and reply.summary is not None:
        conclusion = conclusion_text(step.label, gate.topic, reply.summary)
        plan_change = gate.plan_change or {}
        change = ", ".join(f"{name} {'+'.join(labels)}" for name, labels in plan_change.items() if labels)
        note = (
            f"[Gate side-run committed | gate={step.label} | profile={profile_name} | run={run_tag} "
            f"| verdict=close | plan={change or 'unchanged'}]\n{conclusion}"
        )
    else:
        done, total = resolved(reply.agenda)
        action = reply.chat.action.value if reply.chat.action is not ChatAction.NONE else "none"
        note = (
            f"[Gate side-run committed | gate={step.label} | profile={profile_name} | run={run_tag} "
            f"| verdict=continue | agenda={done}/{total} resolved | action={action}]\n"
            f"Reply to user: {_clip(reply.chat.reply, 240)}"
        )
    planner._gate_side_run_notes = [*planner._gate_side_run_notes, note][-_MAX_GATE_NOTES:]


async def ask_gate(
    planner: PlannerAgent,
    plan: TaskPlan,
    step: PlanStep,
    messages: list[dict[str, Any]],
    context: GateContext,
    view: Any,
    *,
    override_settings: AgentSettings,
) -> tuple[GateReply, str, str, int | None]:
    """Run one logical [GATE] turn and its at-most-one repair turn on a pinned side resident session."""
    from ..runtimes.api.session import ApiSession
    from ..runtimes.runner.session import RunnerSession
    from ..runtimes.runner.turn import TurnLimits
    from .planner import PlannerTurnError, _Process, load_settings

    knowledge = await planner._load_knowledge(plan)
    settings = await load_settings()
    launch = Launch(
        override_settings,
        EMPTY_LIBRARY,
        knowledge,
        role=AgentType.PLANNER,
        access=Access.READ_ONLY,
        use_id="gate",
        read_dirs=tuple(s.workspace.path for s in plan.steps if s.isolated and s.workspace is not None),
    )
    if launch.read_only_mode is ReadOnly.CHECK:
        raise OverrideUnavailable(
            "gate",
            launch.profile.id,
            f"Agent Profile {launch.profile.name!r} cannot enforce read-only for gate",
            reason=Incompatibility.READ_ONLY_NOT_ENFORCED.value,
            reasons=(Incompatibility.READ_ONLY_NOT_ENFORCED.value,),
        )
    if not launch.runtime.can_side_run:
        raise OverrideUnavailable(
            "gate",
            launch.profile.id,
            f"Agent Profile {launch.profile.name!r} runtime {launch.runtime.label!r} cannot run a side run for gate",
            reason=Incompatibility.SIDE_RUN_UNSUPPORTED.value,
            reasons=(Incompatibility.SIDE_RUN_UNSUPPORTED.value,),
        )
    launch = await llmrec.attach(launch, agent_id=planner.agent_id, task_id=planner._task_id,
                                 reuse=True, cwd=plan.work_dir)
    base_prompt = planner._system_prompt(plan, settings, knowledge, launch.settings.harness,
                                         custom_prompt=launch.profile.custom_prompt)
    # Append the side-run note to a fresh SystemPrompt without altering main Planner prompts.
    system_prompt = replace(base_prompt, text=base_prompt.text + GATE_SIDE_RUN_NOTE)
    try:
        prompt_file = system_prompt.write_file(planner._runtime_root)
    except OSError as exc:
        raise PlannerTurnError(f"cannot write the gate side-run system prompt file: {exc}",
                               failure=failures.start_failure(exc)) from None
    try:
        from ..llmrec.gateway import translated

        if translated(launch):
            launch.environment()
        command = await asyncio.to_thread(planner._claude_command, prompt_file, settings, launch, plan.work_dir)
    except (OSError, RuntimeUnsupported) as exc:
        error = f"cannot start gate side run ({launch.runtime.label}): {exc}"
        raise PlannerTurnError(error, failure=failures.start_failure(exc)) from None

    fence = await untrusted.enabled()
    side_message = await build_gate_prompt(planner, plan, step, messages, context, fence=fence)
    side_label = f"{planner._directory_label(plan)}.gate.{uuid.uuid4().hex[:8]}"
    side_claude = launch.runtime.resident_session(side_label)
    signature = (tuple(command), system_prompt.sha256, launch.env_sha256, launch.knowledge.add_dirs,
                 launch.binding_sha256)
    process = _Process(command, signature, system_prompt, launch)
    last_record_id: int | None = None
    limit = settings.timeout_seconds
    slot_cm: Any = None

    async def _one_gate_turn(turn_text: str) -> str:
        nonlocal last_record_id, slot_cm
        if not side_claude.started:
            if slot_cm is None:
                from .manager import TurnFailed

                cm = manager_routing.pool.side_run_slot(side_label)
                try:
                    await cm.__aenter__()
                except TurnFailed as exc:
                    raise PlannerTurnError(f"gate side-run could not acquire a resident slot: {exc.error}") from None
                slot_cm = cm
            try:
                async with asyncio.timeout(_START_TIMEOUT_SEC):
                    await side_claude.start(
                        command,
                        cwd=plan.work_dir,
                        signature=signature,
                        env=launch.environment(),
                        price=launch.price,
                    )
            except (OSError, RuntimeUnsupported, RunnerProtocolError, RpcFailure, TimeoutError) as exc:
                error = f"cannot start gate side run ({launch.runtime.label}): {exc}"
                recorder = ClaudeRunRecorder(
                    agent_id=planner.agent_id,
                    task_id=planner._task_id,
                    command=command,
                    cwd=plan.work_dir,
                    input_text=turn_text,
                    session_id=None,
                    system_prompt=system_prompt,
                    launch=launch,
                    pid_of=lambda: side_claude.pid,
                )
                async with recorder:
                    await recorder.annotate({
                        "model_use": "gate",
                        "side_run": True,
                        "override_profile_id": launch.profile.id,
                        "gate_step_id": step.step_id,
                        "gate_label": step.label,
                    })
                    await recorder.finish(output_text=None, result_event=None, error=error,
                                          failure=failures.start_failure(exc))
                raise PlannerTurnError(error, failure=failures.start_failure(exc)) from None

        recorder = ClaudeRunRecorder(
            agent_id=planner.agent_id,
            task_id=planner._task_id,
            command=side_claude.command if side_claude.started else process.command,
            cwd=plan.work_dir,
            input_text=turn_text,
            session_id=None,
            pid=side_claude.pid,
            system_prompt=system_prompt,
            launch=launch,
            pid_of=lambda: side_claude.pid,
        )
        async with recorder:
            planner._last_record_id = recorder.record_id
            last_record_id = recorder.record_id
            await recorder.annotate({
                "model_use": "gate",
                "side_run": True,
                "override_profile_id": launch.profile.id,
                "gate_step_id": step.step_id,
                "gate_label": step.label,
            })

            async def on_event(event: dict[str, Any]) -> None:
                await recorder.record(event)

            if isinstance(side_claude, InProcessTools):
                side_claude.set_turn_tools(SideRunNoTools())
            if isinstance(side_claude, ApiSession):
                side_claude.set_turn_budget(max_requests=await load_request_cap("planner"))
            if isinstance(side_claude, RunnerSession):
                async def limits() -> TurnLimits:
                    execution = await planner._read_execution()
                    costs = (await db_llm_records.task_costs([planner._task_id]))[planner._task_id]
                    return {
                        "run_cap": override_settings.max_budget_usd,
                        "task_cap": execution.task_budget_usd,
                        "task_spent": float(costs["cost_usd"]) if costs["cost_usd"] is not None else None,
                    }

                side_claude.set_turn_budget(
                    provider_id=launch.profile.provider.id,
                    model=launch.model,
                    price=launch.price,
                    limits=limits,
                    max_requests=await load_request_cap("planner"),
                )
            try:
                async with asyncio.timeout(limit if limit > 0 else None):
                    turn = await side_claude.run_turn(turn_text, on_event, stop=lambda: recorder.cap_stop)
            except TurnBlocked as exc:
                await recorder.finish(output_text=None, result_event=None, error=str(exc))
                raise PlannerTurnError(str(exc)) from None
            except TimeoutError:
                error = f"the gate side-run turn ran longer than the {limit} s limit (timeout_seconds)"
                await recorder.finish(output_text=None, result_event=None, error=error, failure=failures.TIMED_OUT)
                raise PlannerTurnError(error, failure=failures.TIMED_OUT) from None
            except Exception as exc:
                error = f"gate side-run failed: {type(exc).__name__}: {exc}"
                await recorder.finish(output_text=None, result_event=None, error=error)
                raise PlannerTurnError(error, failure=recorder.failure_signal()) from None

            result_event = turn.result_event
            if result_event is None or result_event.get("is_error"):
                detail = ""
                if isinstance(result_event, dict):
                    detail = str(result_event.get("result") or "; ".join(
                        str(item) for item in (result_event.get("errors") or ())))[:300]
                error = f"gate side-run returned an error: {detail}" if detail else "gate side-run returned no result"
                await recorder.finish(output_text=None, result_event=result_event, error=error, usage=turn.usage)
                raise PlannerTurnError(error)
            output = str(result_event.get("result") or "")
            await recorder.finish(output_text=output or None, result_event=result_event, error=None, usage=turn.usage)
            return output

    async def run_side_turn(turn_text: str) -> str:
        # Same account slot as a main [GATE] exchange. timeout_seconds starts only after the slot is held, so a
        # frozen window does not consume the model limit. Each repair turn takes the slot again.
        async def admitted(agent, text, process, limit, *, maintenance=False, **kwargs):
            del agent, process, limit, maintenance, kwargs
            return await _one_gate_turn(text)

        return await turn_admission.admitted_planner_exchange(admitted)(planner, turn_text, process, limit)

    accepted_raw = ""

    def parse_and_keep(text: str) -> GateReply:
        nonlocal accepted_raw
        parsed = parse_gate(text, context, view)
        accepted_raw = text
        return parsed

    try:
        reply = await planner._ask(
            TurnKind.GATE,
            side_message,
            parse_and_keep,
            run=run_side_turn,
        )
        return reply, accepted_raw, launch.profile.name, last_record_id
    finally:
        try:
            async with asyncio.timeout(_STOP_TIMEOUT_SEC):
                await side_claude.stop(kill=True)
        except Exception:
            logger.warning("planner %s: could not stop gate side-run session %s", planner.agent_id, side_label,
                           exc_info=True)
        finally:
            if slot_cm is not None:
                await slot_cm.__aexit__(None, None, None)
