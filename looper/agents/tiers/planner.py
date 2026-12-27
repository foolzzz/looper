"""Planner Agent: one per task, backed by a resident Claude Code process.

Each task has one PlannerAgent for its whole life, and the Planner keeps one
Claude Code process running for as long as the task runs: stream-json in and
out, in the task's directory, with every tool and no permission prompts like
every agent; its role prompt keeps it to planning and deciding, and Workers
make the changes. Each event is one user turn on it:

- the TASK_REQUEST: Claude splits the requirement into steps, each with an
  instruction, acceptance criteria, dependencies and whether an independent
  Reviewer must pass it;
- each Worker or Reviewer result: Claude decides to accept the step, send it
  to review, retry it in a new Worker, replan the steps not started yet, or
  fail the task;
- each change to the task (``db.task_changes``): a supplement (every chat
  message from a user is one, and the Manager passes others on) or an edit of
  the requirement. Claude answers, and decides whether the plan still fits:
  it may pass text to a running Worker, add steps, or replan the steps not
  started (stopping running steps the change makes wrong). Every change
  reaches Claude in a turn: one arriving while a turn runs waits for it to
  end, several waiting are given together, and a change is delivered only once
  its turn's reply is done, so a failed turn or a restart gives it again.

Every reply ends with JSON that ``planner_protocol`` validates; code then
does the dispatching. Code writes the task journal (``journal``) as things
happen: a step accepted, failed or retried, with its agents' learnings; the
Planner's replans, added steps and spend-cap stop, with the reason; the
supplements; a new session and the handoff before it. The Planner's
turns carry a plan change view with every step's status and the journal when
it changes. The full view returns on the first view, a new session or process,
after compaction, failure or an autonomous turn, every 20 change turns, when
changes exceed half the full view, and on runtimes without compaction events.
Each Worker's first turn carries the journal back, each Worker's and Reviewer's
task section the supplements, and a project with ``distill_lessons`` gets one LESSONS turn when
a task completes, saved as a project knowledge document or a draft of one; a project with ``vault`` on gets
one VAULT turn when its task completes or fails to keep lasting notes in the knowledge vault. A
learning a Worker or Reviewer says holds for the whole project becomes a draft
when it arrives. The plan, its steps,
its journal and the Planner's Claude session live in PostgreSQL (``plans``,
``agent_sessions``), written as they change; a
Planner started after the server restarted reads them back and carries on
(TASK_RESUME) without planning again. When the Planner's agent can no longer
resume its session (``session_switch``), the old session, while it runs, hands
over in one HANDOFF turn, and the new session's first turn starts with a resume
brief; so does the first turn of any new session for a plan under way. The
system prompt is rebuilt for every turn from the harness, the ``planner``
config and the task's project as it is now (its
background and the index of its knowledge included, the knowledge's
directories mounted with ``--add-dir``) and the catalog items installed for
the Planner, globally or in the project (each a ``--plugin-dir``). Its agent
settings (harness, model, effort, environment, ``--max-budget-usd``) are
resolved for the Planner in the task's project every turn
(``agent_settings.load_agent_settings``); when the prompt, a flag or the
environment changes, Claude restarts and resumes its session. The project's
execution settings (``project_execution``) set the supervision interval,
whether every step needs a review and the task's spend cap, read before each
event's turns. An
invalid reply gets one repair turn. Planning that
still fails fails the task; a decision that still fails falls back to the
step's own verdict. When the task completes or fails, the Planner signals the
TaskRouter, which tears it down and ends its Claude.

Under ``looper serve`` the Planner also has platform tools of its own
(``ops.planner``): Looper's MCP server, with a token for this task that it
gets when it starts and that stops working when it stops. With them it
chooses its Workers' and Reviewers' Agent Profiles from its project's list
and changes its task's concurrency; they change things only
in a turn Looper sends it, and its system prompt says how to use them after
the reply contract. Where its project lets it (``planner_roles`` ``on``), it also
defines roles for its steps (``task_roles``): a step's Worker may run as a work
role, and a reviewed step may have review roles that review it, one after
another, once the built-in Reviewer passed it (``ReviewStage``,
``StepReviewRole``): the built-in Reviewer and each required one must pass; an
advisory one's verdict only goes to the decision.

Where its task may (``user_gates.GatePolicy``: its project has ``user_gates``
``on`` and its schedule, if any, opted in), a step of its plan may be a user gate: when
the steps it depends on are done it opens and waits for the user, and the
steps that depend on it wait with it, while the rest of the plan runs on. The
user's messages in it (``db.user_gates``, stored first; ``GATE_MESSAGE`` only
wakes the Planner) reach Claude after each event, a gate's waiting ones
together, in a [GATE] turn, whose reply updates the agenda and either goes on
or closes the gate, the summary kept as a supplement (``via`` ``gate``) in the
same transaction, and may change the plan as a CHAT reply does. A turn that
fails is tried again on its own after each of ``GATE_RETRY_WAIT_SEC``, then
with the user's next message. A DECISION or CHAT reply may update a gate or
cancel it (``gates``). While a gate waits the Planner reports the task as
``waiting_user``; when nothing else runs and no turn came for
``GATE_IDLE_STOP_SEC``, its resident Claude stops, and the next turn resumes
its session (a new session's resume brief carries the gates' discussions). A
step may also be a wait (``waits``): once the steps it depends on are done it
opens and waits, and the steps that depend on it wait with it, while the rest
of the plan runs. It takes no Worker and is not reviewed. Opening it is saved
with the plan; a restart reads the wait back. While an open wait is the only
live thing, the Planner reports the task as ``waiting``. A ready wait is
verified from the row (no model turn); cancelling waits happens before the
reply's action. A wait that timed out or that the user cancelled is a [WAIT]
turn at the end of the event: extend it, proceed, or fail the task. A turn
that fails is tried again on its own after each of ``waits.RETRY_WAIT_SEC``,
then at the end of every later event. With no step in flight, an open wait
stops Claude the same way a gate does, and the next turn resumes the session.
A scheduled run reads its stop time once each event, before a wait is checked,
and a wait may not be asked to last past it; with no run timeout only the
system limits apply.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, TypeVar

from . import planner_budget
from ..acceptance_checks import Check, parse_checks
from ..turn_request_cap import load_request_cap
from .. import turn_admission
from .. import acceptance_decisions, acceptance_result
from ..project_execution import AcceptanceChecksMode
from ..bus import MessageBus
from ..supervisor import cancel_and_wait
from ..kept_run import AdoptOutcome, AdoptResult, RunHold
from .. import fallback_policy
from ..agent_settings import (
    AgentSettings, AgentType, Harness, Launch, fallback_settings, filter_supported_kwargs, load_agent_settings,
)
from .. import research
from ..library import EMPTY_LIBRARY
from ..model_use_override import OverrideUnavailable, load_override_settings
from ..claude_cli import (
    AUTONOMOUS_INPUT,
    AutonomousHandler,
    AutonomousRun,
    ClaudeRunRecorder,
    ResidentTurn,
    TurnBlocked,
    exit_note,
)
from .. import knowledge as project_knowledge
from .. import attempts, failures, session_switch
from .. import untrusted, task_budget
from .. import scheduler_settings
from ..schedule_session import SessionBound, session_bound
from ..llmrec import LlmrecRoute, control as llmrec
from ..scheduler import continuing_run_preface
from .. import memory_closeout
from .. import vault
from ..vault import VaultConfig
from ..ops.vault import planner_guide
from .. import reported_files
from .. import step_workspaces as workspaces
from ..knowledge import AgentKnowledge, documents_label, load_knowledge
from ..operator_notes import notes_note
from ..library import AgentLibrary, items_label, load_installed
from ..log_redaction import redact
from ..project_execution import LessonsMode, ProjectExecution, TaskBudgetAction, format_usd
from ..run_usage import Usage, compaction, request_context
from ..room import REF_MAX_CHARS, seat_key
from ..runtimes import ADAPTERS, CLAUDE_CODE, Capability, InProcessTools, ReadOnly, ReportsContext, RuntimeUnsupported
from ..runtimes.cursor_agent import cursor_failure
from ..runtimes.runner.bridge import RpcFailure
from ..runtimes.runner.protocol import ProtocolError as RunnerProtocolError
from ..session_switch import SessionSwitch, SwitchReason
from ..step_workspaces import MergeError, MergeResult, Repo, StepWorkspace, StepWorkspaceState, Unusable
from ..task_roles import RoleKind, TaskRole
from .. import ladder, subagent_delivery, waits
from .. import workflow_reporting as workflows
from ..workflow_reporting import Phase
from ..waits import (
    Wait,
    WaitAction,
    WaitOutcome,
    WaitPolicy,
    WaitSpec,
    WaitState,
    WaitView,
    describe,
    effective_every,
    open_times,
)
from ..task_notice import NotifyChannel, notify_channel
from ..user_gates import (
    MESSAGE_MAX_CHARS,
    RETRY_WAIT_SEC,
    THREAD_MAX_CHARS,
    WAITING_USER,
    AgendaItem,
    Gate,
    GateAction,
    GatePolicy,
    GatePurpose,
    GateState,
    GateVerdict,
    GateView,
    MessageKind,
    MessageRole,
    conclusion_text,
    gate_policy,
    resolved,
)
from ..system_prompt import (
    SystemPrompt, _requirement as clip_task_requirement, build_system_prompt, is_recommended, plan_task_section,
)
from ..message import (
    TASK_ROUTER_ADDRESS,
    AgentAddress,
    MessageEnvelope,
    MessageType,
    RestartMode,
    planner_address,
    worker_address,
)
from . import decisions, journal
from .. import memory_lesson_injection as lesson_injection
from ...db import memory_lesson_injection as db_lesson_injection
from .plan_view import PlanItem, PlanShown, render as render_plan_view
from .. import skill_proposal_sources
from .conditions import State, StepOutcome, evaluate, leaves, parse as parse_condition, render, to_json
from .journal import JournalEntry, JournalKind, LearningScope
from .planner_protocol import (
    ChatAction,
    ChatReply,
    Decision,
    DecisionContext,
    DecisionReply,
    GateChange,
    GateContext,
    GateReply,
    PlanView,
    ProgressNote,
    ProtocolError,
    ResultKind,
    StepSpec,
    SuperviseAction,
    TurnKind,
    WaitChange,
    WaitContext,
    parse_chat,
    parse_decision,
    parse_gate,
    parse_handoff,
    parse_lessons,
    parse_vault,
    parse_plan,
    parse_supervise,
    parse_wait,
    parse_wrap_up,
    reply_contract,
)

from .worker import WORKER_INPUT_DELIVERY_TIMEOUT
from ..runtimes.channel import DeliveryResult

logger = logging.getLogger(__name__)

from ...db import activity as db_activity, role_configs as db_role_configs, llm_records as db_llm_records
from ...db import agent_sessions as db_agent_sessions, plans as db_plans, projects as db_projects
from ...db import journal as db_journal, step_workspaces as db_step_workspaces, task_changes as db_changes
from ...db import role_templates as db_templates, task_roles as db_roles, tasks as db_tasks
from ...db import user_gates as db_user_gates
from ...db import schedules as db_schedules
from ...db import waits as db_waits
from ...db import room as db_room
from ...db.agent_spawns import SpawnState
from ...db.task_changes import TaskChanges
from ...db.tasks import FailKind, settle_completion, update_task_phase

# The pool reserves the channel's acceptance timeout; leave half a second for its
# acknowledgement so refusal settles before this request expires.
WORKER_INPUT_TIMEOUT = WORKER_INPUT_DELIVERY_TIMEOUT + 0.5
# A schedule run's requirement, repeated in its PLAN user message. The Task section is not part of the
# session transcript, so a later run that continues the conversation would not see what this run was asked,
# including the gate output. Clipped with the Task section's limit and marker.
SCHEDULE_RUN_REQUIREMENT_HEADING = "This run's requirement (kept in the conversation for later runs):"
# A Planner turn's time limit without a readable ``planner`` config row.
DEFAULT_TURN_TIMEOUT_SEC = 1200
# How often the Planner looks at the Workers running now when no result has
# arrived (a SUPERVISE turn), to steer or stop one that drifts or stalls.
# 0 turns the periodic check off. Any Planner turn re-arms the interval.
DEFAULT_SUPERVISE_INTERVAL_SEC = 300
# A plan whose task still runs.
_LIVE = ("executing", "verifying")
# What a Planner decision on a step means to the operator: an accepted step finished, a failed one failed.
_DECISION_CATEGORY = {Decision.ACCEPT: db_activity.ActivityCategory.STEP_FINISHED,
                      Decision.FAIL: db_activity.ActivityCategory.STEP_FAILED}
# A step in flight: its Worker runs, a decision on its result is due, or it is in review.
_IN_FLIGHT = ("dispatched", "deciding", "completed", "consulting")
# How long a task that only waits (a gate or an open wait, and no step is in flight) keeps its Planner's resident
# Claude without a turn, and how often that is checked; the next turn resumes the session.
GATE_IDLE_STOP_SEC = 900
GATE_IDLE_CHECK_SEC = 60
# A [GATE] turn that failed is tried again on its own once for each wait (``user_gates.RETRY_WAIT_SEC``), checked
# every ``GATE_IDLE_CHECK_SEC``; after the last, the user's next message sends the messages again.
GATE_RETRY_WAIT_SEC = RETRY_WAIT_SEC
# A [ROOM] turn that failed gives its messages again with a newer message, or once this long has passed.
ROOM_RETRY_SEC = 600
ROOM_BATCH_MAX_CHARS = 12_000
PLAN_VIEW = "\x00plan-view\x00"
PLAN_VIEW_CLIPPED = "\x00plan-view-clipped\x00"
# CHAT and RESTART carry the journal separately, with new supplements removed from it.
PLAN_VIEW_STEPS = "\x00plan-view-steps\x00"
# How much of a refused call's input the task's activity shows (the run's record keeps more).
DENIAL_SHOWN_CHARS = 80
# Why an accepted step's branch could not be merged, for the decision turn.
_MERGE_REASONS = {
    MergeError.CONFLICT: "its changes conflict with what the branch has now",
    MergeError.LOCAL_CHANGES: "uncommitted changes in the task directory are in the way",
    MergeError.BRANCH_CHANGED: "the task directory's branch changed under the task",
    MergeError.STEP_BRANCH_CHANGED: "the step's own branch was switched or rewritten",
    MergeError.GIT_FAILED: "a git command failed",
}

# The Planner runs read-only (``Launch.read_only``); this recommended role
# prompt is what keeps it to planning and deciding.
DEFAULT_SYSTEM_PROMPT = """\
You are the Planner of one Looper task. You live as long as the task: you plan
its steps, decide what happens after each step's result, and answer the
user's messages about it.

- You plan and decide; Workers do the work. Each step runs in a fresh Claude
  Code session that sees only its step. Do not modify files yourself, not even
  for a small fix: every change to the project goes to a Worker as a step.
- You run read-only: inspect the project and each step's worktree when that
  helps you plan a step or judge a result. Use your runtime's available reading
  tools: Read, Glob and Grep in Claude Code, or the equivalent tools in other
  runtimes. When your runtime exposes a shell for reading (as Codex does), use
  read-only shell inspection such as `cat`, `ls` and `rg` under its existing
  sandbox. Do not seek broader permissions or bypass the sandbox. Leave builds,
  tests, file changes and other commands that change state to Workers. Looper
  refuses or reports the tool calls that would change files.
- Split the work into steps that each deliver one result that can be checked
  on its own. Keep a small piece of work whole when splitting it would only
  add hand-offs.
- Steps without a dependency between them run at the same time. Make a step
  depend on another only when it needs that step's result, and let
  independent parts run side by side instead of chaining them.
- When parts must fit together (a front end and its back end, a library and
  the code that uses it), first have one step pin the interface between them
  in a file (for example the API's routes and payloads, or the library's
  function signatures), then build the parts in parallel against that file,
  and finish with a step that integrates them and checks them together.
- Steps that run at the same time share the working directory: give each its
  own files, and never ask a step to commit with `git add -A` or `git add .`;
  a Worker stages only the paths it changed.
- Give each step an instruction a Worker can follow on its own and acceptance
  criteria that say how to tell it is done.
- Ask for an independent Reviewer when a step is risky or its result is hard
  to judge from the Worker's own report.
- Accept a step only when its result meets the acceptance criteria. Retry with
  specific feedback when a Worker can fix what is wrong; replan when the
  approach must change; fail when the task cannot be done.
- A replan builds on what is done: the accepted steps stay, and new steps
  depend on the ones whose results they need instead of doing their work
  again. It replaces only work that is not done: the steps not started, a
  step whose result cannot be accepted and, when the task changes, the
  running steps the change makes wrong.
"""

T = TypeVar("T")


class FilesCheck(str, Enum):
    """How a read-only Planner's turn was checked where its runtime cannot refuse writes (``ReadOnly.CHECK``): the
    run's ``metadata.read_only_check``."""

    COMPARED = "compared"  # the task directory's git checkout before and after the turn
    NO_CHECKOUT = "no_checkout"  # the task directory is in no git checkout: not checked
    SHARED = "shared"  # a Worker, a Reviewer or another task may change files there too: whose change it is is unknown


@dataclass(frozen=True)
class _Watched:
    """A turn's check as it starts: the task directory's state (``step_workspaces.tree_state``) and how it is checked."""

    state: dict[str, str] | None
    check: FilesCheck


@dataclass(frozen=True)
class PlannerSettings:
    """The ``planner`` agent config, read for every turn."""

    system_prompt: str
    timeout_seconds: int  # per turn; 0 for no limit
    max_turns: int  # 0 for no limit
    supervise_interval_seconds: int  # periodic SUPERVISE turn; 0 to turn off
    recommended: bool = True  # whether system_prompt is the recommended one (default_prompt)


async def load_settings() -> PlannerSettings:
    """Read the ``planner`` agent config; without a readable row use the defaults."""
    try:
        config = await db_role_configs.get_config("planner")
    except Exception:
        logger.warning("cannot read the planner agent config; using defaults", exc_info=True)
        config = None
    if config is None:
        return PlannerSettings(DEFAULT_SYSTEM_PROMPT, DEFAULT_TURN_TIMEOUT_SEC, 0, DEFAULT_SUPERVISE_INTERVAL_SEC)
    interval = config.get("supervise_interval_seconds")
    system_prompt = str(config.get("system_prompt") or "").strip() or DEFAULT_SYSTEM_PROMPT
    return PlannerSettings(
        system_prompt=system_prompt,
        recommended=is_recommended(system_prompt, str(config.get("default_prompt") or "") or DEFAULT_SYSTEM_PROMPT),
        timeout_seconds=int(config.get("timeout_seconds") or 0),
        max_turns=int(config.get("max_turns") or 0),
        supervise_interval_seconds=(
            DEFAULT_SUPERVISE_INTERVAL_SEC if interval is None else max(0, int(interval))
        ),
    )


# How many turns follow one that stopped at its model-request limit before the request fails (a plan's stops instead).
REQUEST_LIMIT_CONTINUATIONS = 3
# What the [PLAN] turn of a task started again after planning stopped at the model-request limit adds.
CONTINUE_PLANNING = ("Your planning stopped at its model-request limit before you replied, and the task was started "
                     "again to continue it. What you did is kept in this conversation; continue from there and reply "
                     "with the plan.")


class PlannerTurnError(Exception):
    """A Planner turn produced no valid reply, retaining its runtime's typed cause."""

    def __init__(self, message: str, *, failure: failures.Failure | None = None,
                 fail_kind: FailKind | None = None, network_unavailable: bool = False,
                 request_limit: bool = False) -> None:
        super().__init__(message)
        self.failure = failure
        self.fail_kind = fail_kind
        self.network_unavailable = network_unavailable
        # The turn stopped at its model-request limit (``turn_request_cap``): its work so far is kept in the session.
        self.request_limit = request_limit


@dataclass
class _TurnFailureContext:
    # Shared by the original request and its one protocol repair, rather than a retry loop at each layer.
    failures: int = 0


class _SessionNotResumed(Exception):
    """Claude never started the saved session its process was told to resume; the message says so."""


def _preserve_step_metadata(previous: dict[str, Any] | None, result: dict[str, Any]) -> dict[str, Any]:
    """Keep step-level operator visibility markers (such as checkpoint ``review_skipped``) across result updates."""
    if previous and "review_skipped" in previous and "review_skipped" not in result:
        return {**result, "review_skipped": previous["review_skipped"]}
    return result


class _ContextOverflow(Exception):
    """The Planner's session exceeded the model's context window; rotate to a fresh session with a resume brief."""


PLANNER_CONTEXT_ROTATE_RATIO = 0.85
PLANNER_UNMEASURED_ROTATE_TURNS = 25


@dataclass(frozen=True)
class _Process:
    """What the Planner's running Claude was started with; each turn on it is recorded with these."""

    command: list[str]
    signature: Any
    system_prompt: SystemPrompt
    launch: Launch


class ReviewStage(str, Enum):
    """Which review a step in review waits for: the built-in Reviewer's, or then one of its review roles'
    (``PlanStep.review_position``)."""

    BUILTIN = "builtin"
    ROLE = "role"


@dataclass
class StepReviewRole:
    """A review role of a step: whether its verdict blocks the step, and the version its latest review ran with."""

    role: str
    required: bool = True
    version: int | None = None

    def row(self) -> dict[str, Any]:
        return {"role": self.role, "required": self.required, "version": self.version}

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> StepReviewRole:
        return cls(str(row["role"]), row.get("required") is not False, row.get("version"))

    @property
    def label(self) -> str:
        return self.role + ("" if self.required else " (advisory)")


@dataclass
class PlanStep:
    step_id: str  # unique across tasks: the task_steps row id
    index: int
    instruction: str
    key: str = ""  # the Planner's label for the step, unique within the task
    target_files: list[str] = field(default_factory=list)
    validation_commands: list[str] = field(default_factory=list)
    acceptance_criteria: list[str] = field(default_factory=list)
    depends_on: list[str] = field(default_factory=list)  # step_ids
    ready_when: dict | str | None = None  # persisted with step ids
    accept_when: dict | str | None = None
    reviews: str | None = None
    review: bool = False  # a Reviewer must pass the step before it is accepted
    # "pending" | "dispatched" | "deciding" | "consulting" (waiting for the advisor) | "completed" (in review)
    # | "verified" | "failed" | "skipped"
    status: str = "pending"
    result: dict[str, Any] | None = None
    worker_id: str | None = None
    reviewer_id: str | None = None
    retries: int = 0
    feedback: list[str] = field(default_factory=list)  # for retries
    # User text the Planner forwarded that reached this step's Worker too late.
    missed_messages: list[str] = field(default_factory=list)
    # Its latest worktree, in a project with step workspaces (step_workspaces rows, not the step's).
    workspace: StepWorkspace | None = None
    # The roles its task's Planner defined that it runs as (None: the built-in Worker), with the version its latest
    # attempt ran with, and that review it after the built-in Reviewer, in order (none: the built-in Reviewer alone).
    role: str | None = None
    role_version: int | None = None
    review_roles: list[StepReviewRole] = field(default_factory=list)
    review_stage: ReviewStage | None = None  # in review: which review it waits for
    review_position: int | None = None  # in a role's review: the index of that role in review_roles
    # A gate step's gate (``user_gates``): its instruction is its topic, and no Worker runs it.
    gate: Gate | None = None
    # A wait step's wait (``waits``): its instruction is its topic, and no Worker runs it.
    wait: Wait | None = None
    # When its run was first dispatched; kept through its retries and reviews, gone when it is sent back to not
    # started (task_steps.started_at).
    started_at: datetime | None = None
    # How hard its Planner says it is (with the advisor on): a critical step's plan is reviewed before it starts.
    difficulty: str | None = None
    # The consult of the advisor whose answer its next attempt follows (the Planner wrote what it took into that
    # attempt's feedback); its Worker's record names it. Not kept over a restart.
    consult: int | None = None
    # Observation only; never included in the step row, journal, or model context.
    attempt_id: int | None = None
    attempt_trigger: attempts.Trigger | None = None
    attempt_loaded: bool = False
    checks: tuple[Check, ...] = ()
    # Current system hold and the next execution's recovery facts; populated only in act mode.
    failure_hold: dict[str, Any] | None = None
    failure_retry: dict[str, Any] | None = None
    failure_history: list[dict[str, Any]] = field(default_factory=list)
    # Escalation ladder state (populated only when the project's ladder switch is on).
    ladder_level: ladder.LadderLevel | None = None
    ladder_strong_profile_id: str | None = None

    @property
    def kind(self) -> str:
        return "review" if self.reviews else "gate" if self.gate else "wait" if self.wait else "work"

    @property
    def label(self) -> str:
        return self.key or self.step_id

    @property
    def isolated(self) -> bool:
        """Whether the step works in a worktree of its own: in it now, being merged, or awaiting a decision on
        a merge that failed."""
        return self.workspace is not None and self.workspace.state in (
            StepWorkspaceState.ACTIVE, StepWorkspaceState.MERGING, StepWorkspaceState.UNMERGED)

    @property
    def started(self) -> bool:
        """A work step started when its first Worker did, a gate when it opened, a wait when it left pending."""
        if self.failure_hold is not None:
            return False
        if self.wait is not None:
            return self.wait.state is not WaitState.PENDING
        if self.gate is not None:
            return self.status != "pending"
        return self.worker_id is not None


@dataclass
class TaskPlan:
    plan_id: str
    goal_id: str
    requirement: str
    work_dir: str
    steps: list[PlanStep] = field(default_factory=list)
    # "planning" | "executing" | "verifying" | "stopping" (at the spend cap) | "completed" | "failed"
    status: str = "planning"
    correlation_id: str = ""
    origin_channel_id: str = ""
    project_id: str = ""
    # The task's project as last read; refreshed before every event's turns, never saved.
    project_name: str = ""
    project_description: str = ""
    project_background: str = ""
    project_updated_at: str = ""  # the project's version, for the system prompt's record
    project_work_dir: str = ""  # the project's default directory, where its path documents are
    session_id: str | None = None  # the Planner's Claude session (agent_sessions), resumed after a restart
    # The session's running totals at its last result; a process that resumes the session starts from them.
    session_totals: Usage = field(default_factory=Usage)
    # The runtime type and the provider the session belongs to and the Agent Profile that ran it last (None: a
    # session saved before they were recorded).
    session_runtime: str | None = None
    session_profile: str | None = None
    session_provider: str | None = None
    # The task's result: the final summary of the decision that completed it, else the last accepted step's summary.
    final_summary: str = ""
    fail_reason: str = ""
    # The task journal (task_journal), oldest first: an entry per accepted step, written as it is accepted.
    journal: list[JournalEntry] = field(default_factory=list)
    # With step workspaces: the task directory's branch and its commit when the task dispatched its first step.
    start_branch: str = ""
    start_commit: str = ""
    # The task run number that owns this plan row (task_plans.run_no); None for legacy rows saved before it existed.
    run_no: int | None = None
    # Runtime projection only: never serialized into the plan or model context.
    network_pause: dict[str, Any] | None = None

    @property
    def is_complete(self) -> bool:
        return all(s.status in ("verified", "skipped") for s in self.steps)

    @property
    def has_failed(self) -> bool:
        return any(s.status == "failed" for s in self.steps)

    def last_open(self, step: PlanStep) -> bool:
        """Whether settling ``step`` leaves only panel reviews, which need no delivery summary of their own."""
        return all(s.status in ("verified", "skipped") for s in self.steps if s is not step and not s.reviews)

    def ready_steps(self, *, isolate_steps: bool = False) -> list[PlanStep]:
        """Steps whose dependencies are all verified."""
        done = {s.step_id for s in self.steps if s.status == "verified"}
        return [
            s for s in self.steps
            if s.status == "pending" and s.failure_hold is None and (all(d in done for d in s.depends_on) if s.ready_when is None
                                          else self.ready_state(s, isolate_steps=isolate_steps) is State.SATISFIED)
        ]

    def ready_state(self, step: PlanStep, *, isolate_steps: bool = False) -> State:
        # Panel seats review the Worker's snapshot before acceptance; waiting for verified would deadlock it.
        return evaluate(parse_condition(step.ready_when, "ready_when"),
                        lambda sid: StepOutcome.from_step(self.step(sid)),
                        isolate_steps=isolate_steps and not step.reviews)

    def condition_text(self, step: PlanStep) -> str:
        labels = self.labels()
        cond = parse_condition(step.ready_when, "ready_when")
        return render(parse_condition(to_json(cond, lambda sid: labels.get(sid, sid)), "ready_when"))

    def step(self, step_id: str) -> PlanStep | None:
        return next((s for s in self.steps if s.step_id == step_id), None)

    def labels(self) -> dict[str, str]:
        """step_id → label."""
        return {s.step_id: s.label for s in self.steps}

    def view(self) -> PlanView:
        labels = self.labels()

        def deps(step: PlanStep) -> tuple[str, ...]:
            return tuple(labels.get(d, d) for d in step.depends_on)

        live = [s for s in self.steps if s.status != "skipped" and not s.reviews]
        dropped = [s for s in self.steps if s.status == "skipped"]
        return PlanView(
            started={s.label: deps(s) for s in live if s.started},
            pending={s.label: deps(s) for s in live if not s.started},
            retired=frozenset(s.label for s in dropped),
            running=frozenset(s.label for s in live if s.status == "dispatched"),
            done=frozenset(s.label for s in live if s.started and s.status == "verified"),
            gates={s.label: GateView(s.gate.state, s.gate.agenda, s.gate.purpose)
                   for s in live if s.gate is not None},
            waits={s.label: WaitView(s.wait.state) for s in live if s.wait is not None},
        )

    def waiting_gates(self) -> list[PlanStep]:
        """The gate steps that wait for the user, in plan order."""
        return [s for s in self.steps if s.gate is not None and s.gate.state.waiting]

    def open_waits(self) -> list[PlanStep]:
        """The wait steps that are open, in plan order."""
        return [s for s in self.steps if s.wait is not None and s.wait.state.open]

    def progress_summary(self) -> str:
        live = [s for s in self.steps if s.status != "skipped" and not s.reviews]
        total = len(live)
        done = sum(1 for s in live if s.status == "verified")
        running = sum(1 for s in live if s.status in ("dispatched", "deciding", "completed"))
        failed = sum(1 for s in live if s.status == "failed")
        waiting_user = sum(1 for s in live if s.status == WAITING_USER)
        waiting = sum(1 for s in live if s.wait is not None and s.wait.state.open)
        parts = [f"{done}/{total} 完成"]
        if running:
            parts.append(f"{running} 执行中")
        if waiting_user:
            parts.append(f"{waiting_user} 等待用户")
        if waiting:
            parts.append(f"{waiting} 等待中")
        if failed:
            parts.append(f"{failed} 失败")
        return ", ".join(parts)

    def row(self) -> dict[str, Any]:
        """The plan's own state, as ``plans.save`` writes it."""
        return {
            "plan_id": self.plan_id,
            "status": self.status,
            "correlation_id": self.correlation_id,
            "origin_channel_id": self.origin_channel_id,
            "final_summary": self.final_summary,
            "fail_reason": self.fail_reason,
            "start_branch": self.start_branch,
            "start_commit": self.start_commit,
            "run_no": self.run_no,
        }


def _step_row(step: PlanStep) -> dict[str, Any]:
    """``step`` as ``plans.save`` writes it."""
    return {
        "id": step.step_id,
        "index": step.index,
        "key": step.key,
        "instruction": step.instruction,
        "target_files": step.target_files,
        "validation_commands": step.validation_commands,
        "acceptance_criteria": step.acceptance_criteria,
        "depends_on": step.depends_on,
        "ready_when": step.ready_when,
        "accept_when": step.accept_when,
        "reviews": step.reviews,
        "review": step.review,
        "status": step.status,
        "result": step.result,
        "worker_id": step.worker_id,
        "reviewer_id": step.reviewer_id,
        "retries": step.retries,
        "feedback": step.feedback,
        "missed_messages": step.missed_messages,
        "role_key": step.role,
        "role_version": step.role_version,
        "review_roles": [item.row() for item in step.review_roles],
        "review_stage": step.review_stage.value if step.review_stage else None,
        "review_position": step.review_position,
        "kind": step.kind,
        "started_at": step.started_at,
        "difficulty": step.difficulty,
        **({"checks": [check.row() for check in step.checks]} if step.checks else {}),
    }


@dataclass
class _Consult:
    """A consult of the advisor going now: what it is about (a step, or the plan when ``step_id`` is None), the
    decision it was asked in and that decision's report (a step's), the planning it was asked in (the plan's), the
    local material its request is checked against, when it opened, and its latest outcome."""

    step_id: str | None = None
    context: DecisionContext | None = None
    report: list[str] = field(default_factory=list)
    checkpoint: bool = False
    material: str = ""
    changes: Any = None
    envelope: Any = None
    spawn_id: int = 0
    started: float = field(default_factory=time.monotonic)
    outcome: Any = None
    task: asyncio.Task[None] | None = None
    ladder: bool = False

    @classmethod
    def about(cls, step: PlanStep, context: DecisionContext, report: Sequence[str], *, checkpoint: bool = False,
              material: str = "", ladder: bool = False) -> _Consult:
        return cls(step.step_id, context, list(report), checkpoint, material, ladder=ladder)


def _allowed_text(context: DecisionContext) -> str:
    """The decisions ``context`` allows, as a DECISION message lists them (a retry with how many are left)."""
    return ", ".join(f"retry ({context.max_retries - context.retries} left)" if d is Decision.RETRY else d.value
                     for d in context.allowed())


def _clip(text: Any, limit: int) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _clip_ends(text: Any, limit: int) -> str:
    """Keep a failed run's prefix and its final diagnostic within ``limit`` characters."""
    flat = " ".join(str(text or "").split())
    if len(flat) <= limit:
        return flat
    head = limit // 3
    return flat[:head] + "…" + flat[len(flat) - (limit - head - 1):]


def _sentence(text: str) -> str:
    """``text`` with a period at its end, unless it already ends a sentence."""
    return text if text.endswith((".", "!", "?", "…")) else text + "."


def _ago(moment: datetime) -> str:
    """How long ago ``moment`` was, roughly: ``3 h``, ``12 min``, ``2 d``."""
    seconds = max(0.0, (datetime.now(timezone.utc) - moment).total_seconds())
    if seconds < 3600:
        return f"{int(seconds // 60)} min"
    if seconds < 172_800:
        return f"{int(seconds // 3600)} h"
    return f"{int(seconds // 86_400)} d"


def _message_line(message: Mapping[str, Any], *, fenced: bool = False) -> str:
    """A message of a gate's discussion as a turn's message shows it: who (the user's: from where), when, the option
    chosen."""
    role = str(message.get("role") or MessageRole.USER.value)
    where = [str(message.get("via") or "") or "dashboard"] if role == MessageRole.USER.value else []
    if message.get("author") and not fenced:  # a fenced message names its author inside its block
        where.append(str(message["author"]))
    created = message.get("created_at")
    if isinstance(created, datetime):
        where.append(created.astimezone(timezone.utc).strftime("%H:%M UTC"))
    if message.get("option"):
        where.append(f"chose \"{message['option']}\" for {message.get('agenda_item') or 'the agenda'}")
    if message.get("kind") == MessageKind.END.value:
        where.append("ended the discussion")
    who = {MessageRole.PLANNER.value: "you", MessageRole.LOOPER.value: "Looper"}.get(role, "")
    text = journal.kept_text(message.get("text"), MESSAGE_MAX_CHARS)
    if fenced:  # after the cut, so the block always closes
        provenance = {"via": str(message.get("via") or ""), "from": str(message.get("author") or "")}
        text = untrusted.fence(text, source=untrusted.Source.GATE_MESSAGE,
                               provenance={key: value for key, value in provenance.items() if value})
    text = text.replace("\n", "\n  ")
    return f"- ({', '.join(filter(None, [who, *where]))}) {text}".rstrip()


def _outside_message(message: Mapping[str, Any]) -> bool:
    """A user's gate message the operator did not write in their own turn (``from_operator`` not TRUE); an empty one
    (an end of the discussion) too, as its author is outside content as well."""
    return str(message.get("role") or MessageRole.USER.value) == MessageRole.USER.value \
        and message.get("from_operator") is not True


def _message_lines(messages: Sequence[Mapping[str, Any]], *, fence: bool) -> list[str]:
    """A gate turn's new messages (``_message_line``); with ``fence`` (the untrusted fence is on), an outside one
    (``_outside_message``) has its text and author in a ``gate_message`` block, after one lead line."""
    outside = fence and any(_outside_message(m) for m in messages)
    return [*([untrusted.LEAD_LINE] if outside else []),
            *(_message_line(message, fenced=fence and _outside_message(message)) for message in messages)]


def _retry_due(gate: Gate, now: datetime) -> bool:
    """Whether ``gate``'s failed [GATE] turn is due for its automatic retry: one is left (``GATE_RETRY_WAIT_SEC``),
    and its wait since the failure is over."""
    due = gate.retry_at(GATE_RETRY_WAIT_SEC)
    return due is not None and now >= due


def _wait_turn_due(wait: Wait, now: datetime) -> bool:
    """Whether a [WAIT] turn runs now: no failure yet, its automatic retry is due, or those retries are spent
    (every later event tries again). ``waits.RETRY_WAIT_SEC`` is read now, so a test can shorten it."""
    if wait.failures <= 0:
        return True
    due = wait.retry_at(waits.RETRY_WAIT_SEC)
    return due is None or now >= due


def _wait_retry_due(wait: Wait, now: datetime) -> bool:
    """Whether the idle loop should wake a failed [WAIT] turn: an automatic retry is left and its wait is over.

    Once those retries are spent, ``retry_at`` is None and the loop stops; a later event tries again instead.
    """
    if wait.state not in (WaitState.TIMED_OUT, WaitState.CANCEL_REQUESTED):
        return False
    due = wait.retry_at(waits.RETRY_WAIT_SEC)
    return due is not None and now >= due


def _clock(value: Any) -> str | None:
    """``value`` as ``HH:MM UTC``, when it is a time."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%H:%M UTC")


def _tail_text(text: str, limit: int) -> str:
    """The newest ``limit`` bytes of ``text``, dropping a character split by the cut."""
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    tail = raw[-limit:]
    start = 0
    while start < len(tail) and tail[start] & 0xC0 == 0x80:
        start += 1
    return tail[start:].decode("utf-8", errors="ignore")


def _thread_lines(messages: Sequence[Mapping[str, Any]], limit: int, *, fence: bool = False) -> list[str]:
    """``messages`` as ``_message_line`` shows them, the newest that fit in ``limit`` characters, oldest first,
    after a note on how many older ones were left out. With ``fence``, an outside one (``_outside_message``) is in a
    ``gate_message`` block, and one lead line comes before them."""
    shown: list[str] = []
    used = 0
    for message in reversed(messages):
        line = _message_line(message, fenced=fence and _outside_message(message))
        if used + len(line) > limit:
            break
        shown.insert(0, line)
        used += len(line)
    omitted = len(messages) - len(shown)
    lead = [untrusted.LEAD_LINE] if fence and any(_outside_message(m) for m in messages[omitted:]) else []
    return ([f"({omitted} older message(s) left out)"] if omitted else []) + lead + shown


def _verdict_reason(verdict: Mapping[str, Any], findings: str, summary: str) -> str:
    """Why a review did not pass, in a line: its findings, else its summary."""
    found = "; ".join(_clip_ends(f, 200) for f in verdict.get(findings) or [] if str(f).strip())
    return found or _clip_ends(verdict.get(summary), 300) or "no reason given"


def _role_reviews(result: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The verdicts of a step's review roles on its last result, in the order they reviewed it."""
    reviews = result.get("role_reviews")
    return [r for r in reviews if isinstance(r, Mapping)] if isinstance(reviews, list) else []


def result_outcome(result: Mapping[str, Any]) -> str:
    """What a step's last result was, in a line: what a retry, a failure or an unfinished step is about."""
    failed = [r for r in _role_reviews(result) if r.get("passed") is not True]
    # A required review role's failure is what stopped the chain; an advisory one's is the reason otherwise.
    role_review = next((r for r in failed if r.get("required") is not False), failed[0] if failed else None)
    if role_review is not None:
        return f"review by role {role_review.get('role')} failed: {_verdict_reason(role_review, 'findings', 'summary')}"
    if "verify_passed" in result and result.get("verify_passed") is not True:
        return f"review failed: {_verdict_reason(result, 'verify_findings', 'verify_summary')}"
    status = str(result.get("status") or "unknown")
    detail = result.get("summary") if status == "completed" else result.get("error") or result.get("summary")
    detail = _clip(detail, 400) if status == "completed" else _clip_ends(detail, 400)
    return f"{status}: {detail or 'no reason given'}"


# How a closing note names a step that is not done, by its status.
_NOT_DONE = {"pending": "not started", "dispatched": "was running", "deciding": "awaiting a decision",
             "consulting": "waiting for the advisor",
             "completed": "awaiting review", "failed": "failed", WAITING_USER: "a gate waiting for the user",
             waits.WAITING: "a wait not over"}


def _reported_status(plan: TaskPlan) -> str:
    """The task status a progress report publishes: a gate waiting for the user, else an open wait with nothing
    in flight, else the plan's own status."""
    if plan.network_pause is not None:
        return 'waiting_user' if plan.network_pause['state'] == 'waiting_user' else 'waiting'
    if plan.status not in _LIVE:
        return plan.status
    if plan.waiting_gates() or any(s.status != "skipped" and s.failure_hold
                                   and s.failure_hold.get("kind") in ("environment", "breaker")
                                   for s in plan.steps):
        return WAITING_USER
    if plan.open_waits() and not any(step.status in _IN_FLIGHT for step in plan.steps):
        return waits.WAITING
    return plan.status


def closing_note(why: str, steps: Iterable[tuple[str, str, Mapping[str, Any] | None]], *, process: str = "") -> str:
    """What a task that ended without completing leaves as its result: why it ended, what its steps delivered, and
    what is not done. ``steps`` are (label, status, last result); a dropped step is neither."""
    done: list[str] = []
    not_done: list[str] = []
    for label, status, result in steps:
        if status == "verified":
            done.append(f"- {label}: {_clip((result or {}).get('summary'), 300) or 'done'}")
        elif status != "skipped":
            outcome = f": {result_outcome(result)}" if result else ""
            not_done.append(f"- {label} ({_NOT_DONE.get(status, status)}){outcome}")
    return "\n\n".join([f"## Why it ended\n{why}", "## Done\n" + ("\n".join(done) or "- nothing"),
                        "## Not done\n" + ("\n".join(not_done) or "- nothing"), *([process] if process else [])])


def _requirement_diff(edit: Any) -> str:
    """What a requirement edit changed: a unified diff of its lines, else (a diff longer than the new text) the
    new text whole."""
    import difflib

    before, after = edit.before_text.splitlines(), edit.text.splitlines()
    diff = "\n".join(difflib.unified_diff(before, after, f"version {edit.before_version}", f"version {edit.version}",
                                          lineterm=""))
    return diff if len(diff) <= len(edit.text) + 200 else "(rewritten; the new text is in the Task section)"


def _learning_lines(value: Any) -> list[str]:
    """A report's learnings as decision-turn lines, a project-wide one marked as such."""
    return [f"- learning{' (holds for the whole project)' if item.scope is LearningScope.PROJECT else ''}: "
            f"{item.text}" for item in journal.parse_learnings(value)]


def _prepare_work_dir(work_dir: str) -> str | None:
    """Create the task's directory if needed; the problem, if it cannot be used."""
    if not work_dir:
        return "the task has no work directory"
    try:
        Path(work_dir).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return f"cannot create work directory {reported_files.prompt_name(work_dir)}: {exc}"
    return None


@dataclass(frozen=True)
class _RoundBase:
    """Where the new worktrees of a round of steps start: a commit on the task directory's branch, or why there
    is none."""

    repo: Repo | None = None
    commit: str = ""
    checkpoint: bool = False
    error: str = ""


class _NoWorkspace(Exception):
    """A step that needs a worktree could not get one; the message says why."""


def _fallback_changes(result: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The profile fallbacks a worker or reviewer result reports, and its refused one (typed code) if any."""
    refused = result.get("fallback_refused")
    return [*(result.get("fallback") or []), *([{"refused": refused}] if refused else [])]


class PlannerAgent:
    """Per-task Planner: one instance and one resident Claude per task."""

    def __init__(self, *, task_id: str, runtime_root: Path, claude_bin: str = "claude", ops: Any = None,
                 adopter: Callable[[str, RunHold], Awaitable[AdoptResult]] | None = None) -> None:
        self._task_id = task_id
        self._run_no: int | None = None
        self._runtime_root = runtime_root
        self._claude_bin = claude_bin
        self._turn_kind: TurnKind | None = None
        self._admission_recovered = False
        self._last_record_id: int | None = None
        self._checkpointed: set[str] = set()  # the steps whose checkpoint consult this Planner started
        self._consults: dict[int, _Consult] = {}  # the consults of the advisor going now, by agent_spawns id
        self._advisor_profile_state: str | None = None
        self._advisor_init_pending: bool = False
        # The Planner's own platform tools (``ops.planner.PlannerOps``), and the token they know it by while it runs;
        # without them it has none.
        self._ops = ops
        self._adopter = adopter
        self._adopted_runs: set[str] = set()
        self._ending_runs: set[str] = set()
        self._token: str | None = None
        # The MCP configuration files that carry the token, removed when the Planner stops.
        self._token_files: set[str] = set()
        self._bus: MessageBus | None = None
        self._plan: TaskPlan | None = None
        # Whether the untrusted fence is on, as last read (each event, and each turn's plan view).
        self._fence = False
        self._plan_shown: PlanShown | None = None
        self._plan_staged: PlanShown | None = None
        self._plan_compacted = False
        self._gate_side_run_notes: list[str] = []
        # What the task's template said when the task was created (None for a task from none); it never changes.
        self._template: Mapping[str, Any] | None = None
        self._workflow: Mapping[str, Any] | None = None
        self._loop_task: asyncio.Task[Any] | None = None
        self._running = False
        self._claude = CLAUDE_CODE.resident_session(self.agent_id)
        self._claude_runtime = CLAUDE_CODE  # the runtime type whose session self._claude is
        self._handling_message = False
        self._turn_lock = asyncio.Lock()
        self._supervise_task: asyncio.Task[Any] | None = None
        # When the last turn ended, so a periodic SUPERVISE is skipped right
        # after a result/chat/plan turn already looked at the plan.
        self._last_turn_at = 0.0
        # The project background the last turn's system prompt carried (None before the first turn).
        self._prompt_background: str | None = None
        # The project knowledge the last turn ran with (None before the first turn); a turn that cannot
        # read the knowledge keeps it, as a failed project read keeps the last project.
        self._knowledge: AgentKnowledge | None = None
        self._vault: VaultConfig | None = None
        self._vault_closed = False
        self._lesson_delivery: dict[str, Any] | None = None
        self._lesson_recovery: Mapping[str, Any] | None = None
        # The installed items the last turn ran with, kept the same way when a turn cannot read them.
        self._library: AgentLibrary | None = None
        # The agent settings the last turn ran with, kept the same way when a turn cannot read them.
        self._agent_settings: AgentSettings | None = None
        # The project's execution settings as last read; everything inherits until the project is read.
        self._execution = ProjectExecution()
        # A research task's work tree as its Planner first started (``_note_research_start``); None until then.
        self._research_tree: dict[str, str] | None = None
        # Whether the task is a research task, as its Planner's last turn read it.
        self._research = False
        self._unknown_budget_models: tuple[str, ...] = ()
        self._condition_attempts: set[str] = set()
        # What the running Claude was started with (None before the first start).
        self._process: _Process | None = None
        # Why the session was last dropped and the handoff its old session wrote, until the new session's first
        # turn has its resume brief.
        self._pending_switch: SessionSwitch | None = None
        self._pending_handoff: str | None = None
        # The project-wide learnings already saved as drafts, so a retry that reports one again adds none.
        self._drafted: set[str] = set()
        # Why the last round of steps started fewer than were ready (step workspaces), noted once.
        self._round_note = ""
        # The task's roles by key as last read (after each reply, before it is checked); None while its project lets
        # its Planner define none.
        self._roles: dict[str, RoleKind] | None = None
        # Whether a schedule started the task, and its opt-in to user gates, as its project was last read.
        self._scheduled = False
        self._schedule_gates = "off"
        # This event's scheduled-run stop time (absolute), read once; None when the run does not limit a wait.
        self._run_deadline: datetime | None = None
        self._run_deadline_read = False
        self._schedule_id: str | None = None
        self._schedule_session_id: str | None = None
        self._schedule_previous: Mapping[str, Any] | None = None
        self._schedule_bound: SessionBound | None = None
        self._schedule_max_tokens = scheduler_settings.SESSION_CONTEXT_MAX_TOKENS
        self._schedule_run_cost: float | None = None
        self._schedule_compacted_tokens: int | None = None
        self._schedule_session_writes = False
        # Where this task's session files live. The schedule directory is used only for the stored
        # schedule session: this process claimed that conversation and is still writing it, or a resume
        # is finding the directory a persisted label already names. Any fresh session (nothing to resume,
        # including after a restart that found an empty session) uses this task's own label, whatever the
        # task row still says. The persisted label does not adopt the schedule directory.
        self._planner_session_label: str | None = None
        self._own_session_label = False
        self._own_label_pending = False
        self._schedule_directory_adopted = False
        self._idle_task: asyncio.Task[Any] | None = None
        # The newest room message a failed [ROOM] turn had, and when it failed: the same messages go again only with
        # a newer one, or after ``ROOM_RETRY_SEC``.
        self._room_failed: tuple[int, float] = (0, 0.0)
        self._failure_bootstrap_pending = False
        self._failure_bootstrap_events: list[MessageEnvelope] = []
        self._last_context_tokens: int | None = None
        self._unmeasured_turns: int = 0

    @property
    def agent_id(self) -> str:
        return f"planner-{self._task_id}"

    @property
    def agent_address(self) -> AgentAddress:
        return planner_address(self._task_id)

    async def start(self, bus: MessageBus, *, run_no: int) -> None:
        # type() rejects bool, which is an int. A missing or non-positive number is a broken start.
        if type(run_no) is not int or run_no <= 0:
            raise ValueError(
                f"task {self._task_id} cannot start with run number {run_no!r} ({type(run_no).__name__})"
            )
        self._bus = bus
        self._replies: dict[int, str] = {}  # a supplement's journal id → the reply of the turn that delivered it
        self._running = True
        if self._ops is not None:
            self._token = self._ops.issue(self._task_id)  # the task's earlier Planner's stops working
        self._run_no = run_no
        await self._load_plan()
        if self._plan is not None:
            # Only a restored owner can quarantine launches left by its predecessor.
            # This precedes adoption or redispatch and also covers ordinary runs
            # without keeper manifests. Never sweep preparations during live turns.
            try:
                if await db_lesson_injection.has_prepared_injections(self._task_id):
                    await db_lesson_injection.recover_prepared(task_id=self._task_id)
            except Exception:
                logger.warning("planner %s cannot recover interrupted lesson deliveries", self.agent_id, exc_info=True)

        if self._plan is not None and self._plan.steps:
            from .. import failure_handling
            service = failure_handling.get_service()
            self._failure_bootstrap_pending = service is not None and (
                service.known_mode() is failures.FailureTyping.ACT or service.recovering)
        self._loop_task = asyncio.create_task(self._message_loop())
        self._supervise_task = asyncio.create_task(self._supervise_loop())
        self._idle_task = asyncio.create_task(self._idle_loop())
        logger.info("planner %s started", self.agent_id)

    async def stop(self) -> None:
        """Stop handling messages and end the Planner's Claude."""
        self._running = False
        self._retire_token()
        # The files that carry the token go with it, before this stop waits for anything: a stop the server's
        # shutdown cuts off would leave them behind.
        self._remove_token_files()
        supervise_task, self._supervise_task = self._supervise_task, None
        idle_task, self._idle_task = self._idle_task, None
        if idle_task:
            idle_task.cancel()
        loop_task, self._loop_task = self._loop_task, None
        cancelled = False
        try:
            await self._end_consults("the task's Planner stopped")
            await self._cancel_room_consults()
            if supervise_task:
                await cancel_and_wait(supervise_task)
            # Stop the Workers this task still runs; otherwise they keep
            # changing files after the task is gone.
            await self._kill_running_workers()
            if loop_task:
                await cancel_and_wait(loop_task)
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            async def cleanup(kill: bool) -> None:
                try:
                    for task in (supervise_task, loop_task):
                        if task is not None and not task.done():
                            await cancel_and_wait(task)
                except asyncio.CancelledError:
                    kill = True  # hurried: Claude is ended at once, and the loops not waited for yet are cancelled
                    for task in (supervise_task, loop_task):
                        if task is not None and not task.done():
                            task.cancel()
                    raise
                finally:
                    # A turn the loop was in has already killed Claude; an idle one
                    # ends when its stdin closes. Never leave it running.
                    try:
                        await self._claude.stop(kill=kill)
                    except asyncio.CancelledError:
                        # Resident cleanup outlives its cancelled caller; hurry it and join it before returning.
                        await self._claude.stop(kill=True)
                        raise
                    finally:
                        self._remove_token_files()  # and one a turn wrote meanwhile

            # Run to its end even when this stop is cancelled again: a second cancellation only hurries it (Claude
            # ended at once rather than after its grace).
            cleaning = asyncio.create_task(cleanup(cancelled))
            hurried = False
            while not cleaning.done():
                try:
                    await asyncio.shield(cleaning)
                except asyncio.CancelledError:
                    if not hurried:
                        hurried = True
                        cleaning.cancel()
            if hurried:
                raise asyncio.CancelledError
            cleaning.result()

    def _retire_token(self) -> None:
        """The Planner's token stops working (idempotent); ``stop`` does the same, later."""
        if self._ops is not None and self._token is not None:
            self._ops.revoke(self._token)

    def _remove_token_files(self) -> None:
        """Delete the MCP configuration files that carry this Planner's token, which no longer works."""
        for path in list(self._token_files):
            Path(path).unlink(missing_ok=True)
        self._token_files.clear()

    def is_healthy(self) -> bool:
        return self._running

    async def _message_loop(self) -> None:
        assert self._bus is not None
        try:
            async for envelope in self._bus.subscribe(self.agent_id):
                if not self._running:
                    break
                self._handling_message = True
                try:
                    await self._handle(envelope)
                except Exception:
                    logger.exception("planner %s error handling %s", self.agent_id, envelope.message_id)
                finally:
                    self._handling_message = False
        except asyncio.CancelledError:
            pass

    @planner_budget.event
    async def _handle(self, envelope: MessageEnvelope) -> None:
        try:
            await self._handle_event(envelope)
        except TurnBlocked as exc:
            assert self._plan is not None
            await self._fail_plan(self._plan, reason=str(exc), model_closeout=False)
        finally:
            if self._failure_bootstrap_pending and envelope.message_type in (
                    MessageType.TASK_RESUME, MessageType.TASK_REQUEST):
                self._failure_bootstrap_pending = False
                pending, self._failure_bootstrap_events = self._failure_bootstrap_events, []
                for event in pending:
                    await self._bus.publish(event)
            if not self._failure_bootstrap_pending and self._plan is not None \
                    and self._plan.status in _LIVE and envelope.payload.get("event") != "failure_hold_released" \
                    and any(step.failure_hold and step.failure_hold.get("kind") == "recovery"
                            for step in self._plan.steps):
                from .. import failure_handling
                service = failure_handling.get_service()
                if service is not None:
                    await service.restore_task(self._task_id)

    async def _handle_event(self, envelope: MessageEnvelope) -> None:
        if self._failure_bootstrap_pending and envelope.message_type is MessageType.SYSTEM_EVENT \
                and envelope.payload.get("event") == "failure_hold_released":
            # The router has started this mailbox but has not necessarily queued
            # TASK_RESUME yet. New recovery runs must not be adopted as old ones.
            self._failure_bootstrap_events.append(envelope)
            return
        if envelope.message_type is MessageType.SYSTEM_EVENT:
            from ..body_delivery import RESUME_EVENT

            if envelope.payload.get("type") == RESUME_EVENT:
                event_run = envelope.payload.get("run_no")
                try:
                    current = await db_tasks.get_task_run_no(self._task_id)
                except Exception:
                    logger.warning("task %s: discarded body resend for run %r; cannot check current run",
                                   self._task_id, event_run)
                    return
                if (envelope.payload.get("task_id") != self._task_id or type(event_run) is not int
                        or event_run != self._run_no or event_run != current):
                    logger.info("task %s: discarded body resend for run %r; current run is %r",
                                self._task_id, event_run, current)
                    return
                plan = self._plan
                record = getattr(self, "_delivery_record", None)
                if (plan is not None and plan.status in _LIVE and plan.is_complete and record is not None
                        and (record.run_no, record.body_sha256)
                        == (envelope.payload.get("run_no"), envelope.payload.get("body_sha256"))):
                    await self._complete_plan(plan)
                return
        self._condition_attempts.clear()
        # The running run is read again for this event, once, before its first wait check.
        self._run_deadline = None
        self._run_deadline_read = False
        if self._plan is not None and envelope.message_type is not MessageType.TASK_REQUEST:
            # Turns this event runs see the project as it is now, in their
            # message and in the system prompt (a new plan reads it itself).
            await self._refresh_project(self._plan)
            if envelope.message_type not in (MessageType.TASK_CANCEL, MessageType.TASK_RESUME):
                # A task at its spend cap stops before another turn; the handlers below see it ended.
                await self._within_budget(self._plan)
            # Steps this event dispatches see every change stored so far; Claude gets them in a turn below.
            await self._read_changes(self._plan, await self._pending_changes())
            # Its gates as the user's messages left them (an open one the user wrote in is under discussion).
            await self._read_gates(self._plan)
        match envelope.message_type:
            case MessageType.TASK_REQUEST if envelope.payload.get("restart") == RestartMode.AT_CAP:
                await self._continue_plan(envelope)
            case MessageType.TASK_REQUEST if envelope.payload.get("restart") == RestartMode.CONTINUE:
                await self._restart_plan(envelope)
            case MessageType.TASK_REQUEST:
                await self._plan_and_dispatch(envelope)
            case MessageType.TASK_RESUME:
                await self._resume(envelope)
            case MessageType.WORK_RESULT:
                await self._handle_work_result(envelope)
            case MessageType.VERIFY_RESULT:
                await self._handle_verify_result(envelope)
            case MessageType.TASK_CANCEL:
                await self._handle_cancel(envelope)
            case MessageType.USER_MESSAGE:
                await self._handle_user_message(envelope)
            case MessageType.TASK_CHANGE | MessageType.GATE_MESSAGE | MessageType.ROOM_MESSAGE | MessageType.WAIT_EVENT:
                pass  # delivered below, with any other change or message waiting
            case MessageType.SYSTEM_EVENT if envelope.payload.get("type") in (
                    "cost_hold_continue", "usage_window_resume"):
                await planner_budget.resume(self)
            case MessageType.SYSTEM_EVENT:
                await self._handle_system_event(envelope)
        # Every change waiting reaches Claude once the event's turns are done: one that arrived meanwhile, or
        # one a failed turn or a restart left undelivered; then the user's messages in its gates, the room, and
        # a wait the service or the user moved to ready, timed out, or cancel requested.
        if self._plan is not None:
            await self._deliver_changes(self._plan)
            await self._deliver_gate_messages(self._plan)
            await self._deliver_room_messages(self._plan)
            if self._plan.status in _LIVE:
                await self._deliver_waits(self._plan)
            if await self._blocked_conditions(self._plan):
                await self._settle_plan(self._plan)
            elif self._plan.status in _LIVE and any(s.ready_when is not None for s in self._plan.ready_steps(
                    isolate_steps=self._execution.isolate_steps)):
                await self._dispatch_ready(self._plan)

    # --- Planning ---

    async def _plan_and_dispatch(self, envelope: MessageEnvelope) -> None:
        assert self._bus is not None
        await self._clear_network_pause('restarted')
        payload = envelope.payload
        await update_task_phase(self._task_id, "planning")
        await self._activity("phase", "Planner started: analyzing requirement", category=db_activity.ActivityCategory.PROGRESS)

        plan = TaskPlan(
            plan_id=f"plan-{uuid.uuid4().hex[:12]}",
            goal_id=payload.get("goal_id", ""),
            requirement=payload.get("requirement", ""),
            work_dir=payload.get("work_dir", ""),
            correlation_id=envelope.correlation_id,
            origin_channel_id=envelope.metadata.get("origin_channel_id", ""),
            project_id=payload.get("project_id", "") or "",
        )
        await self._refresh_project(plan)
        # The task's changes so far: a requirement edited while the task waited, and its supplements.
        changes = await self._pending_changes()
        await self._read_changes(plan, changes)
        self._plan = plan
        # A new plan is a new conversation, which needs no resume brief.
        self._plan_shown = None
        async with self._turn_lock:
            await self._claude.stop()
        self._pending_switch = self._pending_handoff = None
        await self._save(plan, plan_row=True)
        await self._claim_schedule_session(plan)
        await self._save_session(plan)

        problem = _prepare_work_dir(plan.work_dir)
        if problem:
            await self._fail_plan(plan, reason=f"Planning failed: {problem}")
            return
        await self._refresh_advisor_state()
        spend = await self._advice_offer(plan, None, allow_pending=True)
        offer: list[str] = []
        if self._advisor_init_pending:
            offer.append(
                "Before you submit your plan (or ask the advisor), call looper_task_advisor_init with {} to inspect "
                "compatible advisor profiles, then call it again with profile_id and reason. "
                "Saving the plan without that choice turns the advisor off for this task."
            )
        if spend is not None:
            from .planner_advice import offer_lines

            offer += [*offer_lines(spend, [], plan=True), "",
                      "Local material for a request (it stays here; restate it, do not copy it):",
                      self._plan_material(plan)]
        try:
            reply = await self._ask(TurnKind.PLAN, self._plan_message(plan, [*await self._template_lines(plan), *offer]),
                                    await self._asking(plan, None, self._plan_parser(advise=spend is not None)))
        except PlannerTurnError as exc:
            await self._planning_failed(plan, exc)
            return
        if reply.advice_request is not None:
            await self._start_consult(plan, None, reply.advice_request, reply.advice_bindings,
                                      _Consult(changes=changes, envelope=envelope))
            return
        await self._planned(plan, reply, changes, envelope)

    async def _planning_failed(self, plan: TaskPlan, exc: PlannerTurnError) -> None:
        """A [PLAN] turn failed: the task fails, unless its turns stopped at the model-request limit after their
        continuations (``_continuing``): planning then stops there, not failed (``_stop_at_request_cap``)."""
        if exc.fail_kind is FailKind.QUOTA_EXHAUSTED and plan.status == "failed":
            return
        if exc.request_limit:
            await self._stop_at_request_cap(plan, exc)
            return
        await self._fail_plan(plan, reason=f"Planning failed: {exc}", fail_kind=exc.fail_kind)

    async def _stop_at_request_cap(self, plan: TaskPlan, exc: PlannerTurnError) -> None:
        """Planning stopped at the Planner's model-request limit (its ``max_turns``) after its continuations: the
        task is stopped, not failed (``FailKind.PLANNER_REQUEST_CAP``), and the operator is told once, in its
        progress. The plan and the Planner's session stay; a restart continues planning in that session with new
        continuations (``_continue_planning``)."""
        assert self._bus is not None
        reason = (f"Planning paused at the Planner's model-request limit: its turns stopped there "
                  f"{REQUEST_LIMIT_CONTINUATIONS + 1} times in a row ({_clip(str(exc), 200)}). Start the task again "
                  "to continue planning where it stopped, or raise the Planner's max_turns first.")
        plan.fail_reason = reason
        await self._save(plan, plan_row=True)
        await self._bus.publish(MessageEnvelope.create(
            source=self.agent_address, target=TASK_ROUTER_ADDRESS, message_type=MessageType.GOAL_STATUS,
            payload={"task_id": self._task_id, "goal_id": plan.goal_id, "plan_id": plan.plan_id,
                     "status": plan.status, "progress": plan.progress_summary(), "summary": reason},
            correlation_id=plan.correlation_id, metadata={"origin_channel_id": plan.origin_channel_id}))
        await self._bus.publish(MessageEnvelope.create(
            source=self.agent_address, target=TASK_ROUTER_ADDRESS, message_type=MessageType.TASK_STOP,
            payload={"task_id": self._task_id, "stop_note": reason,
                     "fail_kind": FailKind.PLANNER_REQUEST_CAP.value},
            correlation_id=plan.correlation_id))

    async def _continue_planning(self, plan: TaskPlan, envelope: MessageEnvelope) -> None:
        """A task stopped at the Planner's model-request limit (``_stop_at_request_cap``) started again: one [PLAN]
        turn in the Planner's kept session continues the planning, with its continuations counted afresh; it ends
        as a first plan's turn does."""
        await self._refresh_project(plan)
        plan.status, plan.fail_reason = "planning", ""
        await self._save(plan, plan_row=True)
        await update_task_phase(self._task_id, "planning")
        await self._activity("phase", "Planner continues planning where the model-request limit stopped it",
                             category=db_activity.ActivityCategory.PROGRESS)
        changes = await self._pending_changes()
        await self._read_changes(plan, changes)
        try:
            reply = await self._ask(TurnKind.PLAN, self._plan_message(
                plan, [*await self._template_lines(plan), "", CONTINUE_PLANNING]),
                await self._asking(plan, None, self._plan_parser()))
        except PlannerTurnError as exc:
            await self._planning_failed(plan, exc)
            return
        await self._planned(plan, reply, changes, envelope)

    def _plan_parser(self, *, advise: bool = False, answered: bool = False) -> Callable[[str], Any]:
        return lambda text: parse_plan(
            text, self._roles, gate_policy=self._gate_policy, wait_policy=self._wait_policy(),
            conditions=self._execution.conditions_on, isolate_steps=self._execution.isolate_steps,
            review_panel=self._panel_on,
            verification_role=((self._workflow or {}).get("verification") or {}).get("role"),
            work_role=(self._workflow or {}).get("work_role"), advisor=self._execution.advisor_on, advise=advise,
            answered=answered, acceptance_checks=self._execution.acceptance_checks,
            lessons_enabled=self._lessons_enabled)

    async def _planned(self, plan: TaskPlan, reply: Any, changes: Any, envelope: MessageEnvelope) -> None:
        """Start executing the plan of a PLAN reply."""
        assert self._bus is not None
        finalized: dict[str, Any] | None = None
        after_write: Callable[[Any], Any] | None = None
        if self._execution.advisor_on:
            from .. import advisor_profile

            last_rejected = self._ops.last_advisor_rejected(self._task_id) if self._ops is not None else None

            async def _finalize_advisor(conn: Any) -> None:
                nonlocal finalized
                finalized = None
                finalized = await advisor_profile.finalize_unset_advisor_profile(
                    self._task_id, last_rejected=last_rejected, pool=conn,
                )

            after_write = _finalize_advisor
        steps = self._add_steps(plan, reply.steps)
        executing = replace(plan, status="executing")
        # Retry briefly for a transient write failure, using the same step IDs on every attempt.
        for delay in (0, 0.1, 0.2):
            if delay:
                await asyncio.sleep(delay)
            if await self._save(executing, *steps, plan_row=True, after_write=after_write):
                break
        else:
            plan.steps.clear()
            if self._execution.advisor_on:
                await self._refresh_advisor_state()
            await self._planning_failed(plan, PlannerTurnError("could not save the plan"))
            return
        plan.status = "executing"
        if self._execution.advisor_on:
            if finalized is not None:
                await self._activity(
                    "phase",
                    f"Advisor profile not initialized by Planner: state={finalized['state']} "
                    f"({finalized['code']}): {finalized['reason']}"[:500],
                    category=db_activity.ActivityCategory.PROGRESS,
                )
            await self._refresh_advisor_state()
        await self._mark_delivered(changes)
        await update_task_phase(self._task_id, "executing")
        await self._activity("phase", f"Plan created: {len(steps)} step(s): {self._describe(plan, steps)}", category=db_activity.ActivityCategory.PROGRESS)

        # Notify TaskRouter + Manager: task accepted
        await self._bus.publish(MessageEnvelope.create(
            source=self.agent_address,
            target=TASK_ROUTER_ADDRESS,
            message_type=MessageType.TASK_ACCEPTED,
            payload={
                "task_id": self._task_id,
                "plan_id": plan.plan_id,
                "step_count": len(steps),
                "steps": [{"step_id": s.step_id, "instruction": s.instruction} for s in steps],
                **({"phase_notices": True} if (self._workflow or {}).get("phase_notices") else {}),
            },
            correlation_id=envelope.correlation_id,
            metadata=envelope.metadata,
        ))

        await self._report_progress(plan, phase=Phase.PLAN_CREATED if (self._workflow or {}).get("phase_notices") else None,
                                    data={"workflow": self._workflow, "steps": [s for s in steps if not s.reviews]})
        await self._dispatch_ready(plan)

    def _add_steps(self, plan: TaskPlan, specs: tuple[StepSpec, ...]) -> list[PlanStep]:
        """Add or replace (same label, not started) steps; returns them in spec order.

        Labels and dependencies were validated against this plan.
        """
        by_label = {s.label: s for s in plan.steps if s.status != "skipped"}
        changed: list[PlanStep] = []
        for spec in specs:
            step = by_label.get(spec.id)
            if step is None:
                step = PlanStep(
                    step_id=f"step-{uuid.uuid4().hex[:8]}",
                    index=len(plan.steps),
                    instruction=spec.instruction,
                    key=spec.id,
                )
                plan.steps.append(step)
                by_label[spec.id] = step
                step.attempt_trigger = (attempts.Trigger.FIRST if plan.status == "planning"
                                        else attempts.Trigger.REPLANNED)
            step.instruction = spec.instruction
            step.acceptance_criteria = list(spec.acceptance_criteria)
            # Off forbids a checks key, so an omitted key cannot revoke stored definitions.
            if self._execution.acceptance_checks is not AcceptanceChecksMode.OFF:
                step.checks = spec.checks
            # A gate or a wait is never reviewed, whatever the project's review policy.
            step.role = (spec.role or (self._workflow or {}).get("work_role")
                         if spec.gate is None and spec.wait is None else None)
            step.review = (spec.gate is None and spec.wait is None
                           and (spec.review or (self._execution.review_all and not any(c.required for c in spec.checks)
                                                   and not self._is_verification(step)))
                           and not (self._panel_on and self._is_verification(step)))
            step.review_roles = [StepReviewRole(item.role, item.required) for item in spec.review_roles]
            step.difficulty = spec.difficulty if spec.gate is None and spec.wait is None else None
            if spec.gate is not None:
                step.gate = Gate(spec.gate.topic, spec.gate.agenda, spec.gate.findings, purpose=spec.gate.purpose)
            if spec.wait is not None:
                # Freeze the check interval now, so a later change of the system limits does not rewrite it.
                step.wait = Wait(replace(spec.wait, every_seconds=effective_every(spec.wait, waits.limits())))
                step.instruction = spec.wait.topic
                step.acceptance_criteria = []
                step.review = False
            changed.append(step)
        for spec, step in zip(specs, changed):
            step.depends_on = [by_label[label].step_id for label in spec.depends_on]
            step.ready_when = (to_json(spec.ready_when, lambda label: by_label[label].step_id)
                               if spec.ready_when is not None else None)
        changed.extend(self._expand_reviews(plan, changed))
        return changed

    def _expand_reviews(self, plan: TaskPlan, targets: list[PlanStep]) -> list[PlanStep]:
        by_label = {s.label: s for s in plan.steps if s.status != "skipped"}
        changed: list[PlanStep] = []
        panel = (self._workflow or {}).get("review_panel")
        for target in targets:
            if panel and self._is_verification(target):
                target.review = False
            if not panel or not target.review:
                target.accept_when = None
                for seat in (s for s in plan.steps if s.reviews == target.step_id and s.status == "pending"):
                    seat.status = "skipped"
                    changed.append(seat)
                continue
            seats = {}
            for member in panel["members"]:
                key = f"{target.label}/{member}"
                seat = by_label.get(key)
                if seat is None:
                    seat = PlanStep(f"step-{uuid.uuid4().hex[:8]}", len(plan.steps), target.instruction, key=key,
                                    reviews=target.step_id, role=None if member == "builtin" else member,
                                    depends_on=[target.step_id], ready_when={"step": target.step_id, "on": "completed"},
                                    # A new seat's first verdict belongs to the target's attempt running now.
                                    retries=target.retries)
                    plan.steps.append(seat)
                seats[member] = seat.step_id
                changed.append(seat)
            from .review_panel import acceptance
            target.accept_when = acceptance(parse_condition(panel["accept_when"], "accept_when"), seats)
        return changed

    @property
    def _panel_on(self) -> bool:
        return bool((self._workflow or {}).get("review_panel"))

    def _describe(self, plan: TaskPlan, steps: list[PlanStep]) -> str:
        labels = plan.labels()
        parts = []
        for step in steps:
            notes = []
            if step.ready_when is not None:
                notes.append("after " + plan.condition_text(step))
            elif step.depends_on:
                notes.append("after " + "+".join(labels.get(d, d) for d in step.depends_on))
            if step.review:
                notes.append(" + ".join(["review", *(item.label for item in step.review_roles)]))
            if step.role:
                notes.append(f"as {step.role}")
            parts.append(step.label + (f" ({', '.join(notes)})" if notes else ""))
        return ", ".join(parts)

    async def _dispatch_ready(self, plan: TaskPlan) -> None:
        from ..scheduler import project_dispatch

        await self._wait_network()

        if self._execution.advisor_on:
            # Before the project's dispatch lock: a consult takes a minute, and other tasks dispatch meanwhile.
            await self._checkpoints(plan)
            if plan.status not in _LIVE:
                return
        snapshot = await decisions.enabled()  # read before the lock: with snapshots off, the pass waits for nothing new
        async with project_dispatch(plan.project_id):
            await self._dispatch_ready_impl(plan, snapshot=snapshot)

    # --- The advisor (the advisor RFC, sections 11 and 12): only with the project's advisor on ---
    #
    # A consult runs in the background (``_run_consult``): only its scope waits (a step, ``consulting``; or the
    # plan, before there is one), and its outcome comes back as an ``advice`` event (``_consult_event``), whose
    # turn sends a request back, answers the advisor's questions, or decides with the answer or without it.

    async def _refresh_advisor_state(self) -> str | None:
        """Read the task's current ``advisor_profile_state`` when project advisor is on; None when off."""
        if not self._execution.advisor_on:
            self._advisor_profile_state = None
            self._advisor_init_pending = False
            return None
        from ..advisor_profile import AdvisorProfileState

        try:
            task = await db_tasks.get_task(self._task_id)
        except Exception:
            logger.warning("planner %s cannot read its task's advisor profile state", self.agent_id, exc_info=True)
            return self._advisor_profile_state
        state = task.get("advisor_profile_state") if task is not None else None
        self._advisor_profile_state = state
        self._advisor_init_pending = state == AdvisorProfileState.PENDING.value
        return state

    async def _checkpoints(self, plan: TaskPlan) -> None:
        """Before the first Worker of each ready critical work step starts, its plan is reviewed by the advisor."""
        from ...db import agent_spawns
        from ..advisor_profile import allows_advice

        await self._refresh_advisor_state()
        if not allows_advice(self._advisor_profile_state):
            return

        for step in plan.ready_steps(isolate_steps=self._execution.isolate_steps):
            if (step.difficulty != "critical" or step.gate is not None or step.wait is not None or step.reviews
                    or step.status != "pending" or step.retries or step.worker_id is not None
                    or step.step_id in self._checkpointed):
                continue
            self._checkpointed.add(step.step_id)
            if await agent_spawns.has_source(step.step_id, "checkpoint"):
                continue  # reviewed before (or tried to be): its Worker starts as planned
            if plan.status not in _LIVE:
                return
            await self._checkpoint(plan, step)

    async def _advice_budget(self, step: PlanStep | None) -> Any:
        from ...db import agent_spawns
        from .planner_advice import budget

        task_consults, step_consults, spent = await agent_spawns.usage(self._task_id, step.step_id if step else None)
        return budget(self._execution.advisor_limits, step_consults=step_consults, task_consults=task_consults,
                      task_spent=spent)

    async def _evidence(self, plan: TaskPlan, step: PlanStep | None) -> Any:
        """What is known now of ``step`` (None: the plan), as a consult about it records it (``Evidence``): with the
        user's requirement edits and supplements, which a supplement does not show in ``plan.requirement``."""
        from .planner_advice import Evidence, digest

        try:
            edited, supplement = await db_changes.versions(self._task_id)
        except Exception:
            logger.warning("planner %s cannot read its task's changes for a consult's evidence", self.agent_id,
                           exc_info=True)
            edited = supplement = 0
        answered = sum(1 for s in plan.steps if s.gate is not None and s.gate.state.closed)
        if step is None:
            return Evidence("plan", digest(plan.requirement), answered, edited, supplement,
                            steps=tuple((s.label, s.status) for s in plan.steps))
        result = step.result or {}
        return Evidence(step.step_id, digest(plan.requirement), answered, edited, supplement, attempt=step.retries,
                        worker=step.worker_id or "", worker_outcome=str(result.get("outcome") or result.get("status")
                                                                         or ""),
                        reviewer=step.reviewer_id or "", review_outcome=str(result.get("verify_passed", "")),
                        instruction=digest("\n".join([step.instruction, *step.acceptance_criteria])))

    async def _advice_offer(self, plan: TaskPlan, step: PlanStep | None, *, allow_pending: bool = False) -> Any:
        """What a consult about ``step`` (None: the plan) may spend, when the Planner may ask for one now; None when
        advise is not offered: the advisor off, the task's advisor profile disabled (or pending outside [PLAN]),
        a consult going about it, its last one failed with nothing new known since (the RFC, section 12.2), or a
        limit the project set reached."""
        from ...db import agent_spawns
        from ..advisor_profile import AdvisorProfileState, allows_advice

        if not self._execution.advisor_on:
            return None
        state = await self._refresh_advisor_state()
        if not allows_advice(state) and not (allow_pending and state == AdvisorProfileState.PENDING.value):
            return None
        scope = step.step_id if step else None
        if any(c.step_id == scope for c in self._consults.values()):
            return None
        if await agent_spawns.asked(self._task_id, scope, evidence=(await self._evidence(plan, step)).fingerprint(),
                                    states=("failed", "blocked", "over_budget")):
            return None
        spend = await self._advice_budget(step)
        return spend if spend.open else None

    async def _asking(self, plan: TaskPlan, step: PlanStep | None, parse: Callable[[str], Any]) -> Callable[[str], Any]:
        """``parse``, refusing a request about ``step`` (None: the plan) of a kind already asked with what is known
        now: the same question needs something new first (the RFC, section 12.2)."""
        from ...db import agent_spawns

        if not self._execution.advisor_on:
            return parse
        evidence = (await self._evidence(plan, step)).fingerprint()
        scope = step.step_id if step else None
        asked = {kind for kind in ("diagnose", "design_choice", "plan_review", "unblock")
                 if await agent_spawns.asked(self._task_id, scope, kind=kind, evidence=evidence)}

        def checked(text: str) -> Any:
            from ..advisor_profile import AdvisorProfileState

            reply = parse(text)
            request = getattr(reply, "advice_request", None)
            if isinstance(request, Mapping):
                if self._advisor_profile_state == AdvisorProfileState.PENDING.value:
                    raise ProtocolError(
                        "advisor_profile_unset: call looper_task_advisor_init to choose a compatible advisor "
                        "profile before asking the advisor"
                    )
                if self._advisor_profile_state == AdvisorProfileState.OFF.value:
                    raise ProtocolError(
                        "advisor_off: the advisor is disabled for this task; plan or decide without advise"
                    )
                if request.get("kind") in asked:
                    raise ProtocolError(f"you asked the advisor a {request['kind']} about this already, and nothing new "
                                        "is known since: decide without it, or ask once something new is known")
            return reply

        return checked

    async def _checkpoint(self, plan: TaskPlan, step: PlanStep) -> None:
        """The checkpoint of a critical step: a turn that may only ask the advisor (plan_review); the step waits for
        the answer. A turn that fails starts the step as planned."""
        from .planner_advice import checkpoint_message

        spend = await self._advice_offer(plan, step)
        if spend is None:
            step.result = {**(step.result or {}), "review_skipped": "advisor unavailable before step start"}
            await self._save(plan, step)
            await self._activity("phase", f"Step {step.label} is critical, but the advisor cannot be asked now: it "
                                          "starts without a review of its plan", category=db_activity.ActivityCategory.PROGRESS)
            return
        context = DecisionContext(step=step.label, result=ResultKind.WORK, succeeded=False, review_required=False,
                                  retries=step.retries, max_retries=self._execution.step_retries, checkpoint=True)
        local = self._advice_material(plan, step)
        view = plan.view()
        try:
            reply = await self._ask(TurnKind.DECISION,
                                    checkpoint_message(step.label, step.index + 1, PLAN_VIEW, local, spend),
                                    lambda text: parse_decision(text, context, self._checked(view),
                                                                lessons_enabled=self._lessons_enabled))
        except PlannerTurnError as exc:
            if exc.fail_kind is FailKind.QUOTA_EXHAUSTED and plan.status == "failed":
                return
            reason = f"checkpoint failed: {exc}"[:300]
            step.result = {**(step.result or {}), "review_skipped": reason}
            await self._save(plan, step)
            await self._activity(
                "error",
                f"Warning: step {step.label} proceeds without its checkpoint review ({exc}); it starts as planned"[:500],
                category=db_activity.ActivityCategory.PROGRESS,
            )
            return
        await self._start_consult(plan, step, reply.advice_request, reply.advice_bindings,
                                  _Consult.about(step, context, [], checkpoint=True, material=local))

    async def _start_consult(self, plan: TaskPlan, step: PlanStep | None, request: Any, bindings: Any,
                             consult: _Consult) -> None:
        """Open a consult about ``step`` (None: the plan) and send its first request in the background: the step
        waits (``consulting``), the others go on."""
        from .. import advisor
        from ..ops import OpError

        spend = await self._advice_budget(step)
        source = (advisor.Source.LADDER if consult.ladder
                  else advisor.Source.CHECKPOINT if consult.checkpoint
                  else advisor.Source.OPTIONAL)
        attempt = 1 if step is None else step.retries + (1 if consult.checkpoint else 2)
        kind = request.get("kind") if isinstance(request, Mapping) and isinstance(request.get("kind"), str) else None
        what = "the plan" if step is None else f"Step {step.label}"
        try:
            consult.spawn_id = await advisor.open_consult(
                advisor.Brief(self._task_id, step.step_id if step else None, attempt, source, self._last_record_id,
                              asked=kind, evidence=(await self._evidence(plan, step)).fingerprint(),
                              attempt_id=await self._attempt(step) if step is not None else None),
                budget_usd=spend.consult_usd)
        except OpError as exc:
            reason = (exc.details or {}).get("reason")
            if reason not in ("advisor_default_unavailable", "advisor_off", "advisor_pending"):
                raise
            detail = str(exc)
            if consult.checkpoint and step is not None:
                await self._activity(
                    "error",
                    (f"The checkpoint of step {step.label} could not open an advisor consult ({detail}); "
                     "it starts as planned")[:500],
                    category=db_activity.ActivityCategory.PROGRESS,
                )
                return
            await self._activity(
                "error",
                f"{what}: could not open an advisor consult ({detail})"[:500],
                category=db_activity.ActivityCategory.PROGRESS,
            )
            await self._consult_ended(
                plan, step, consult,
                advisor.Ended(SpawnState.FAILED, failure="unavailable", detail=detail),
            )
            return
        if not consult.material:
            consult.material = self._plan_material(plan) if step is None else self._advice_material(
                plan, step, consult.report)
        self._consults[consult.spawn_id] = consult
        if step is not None:
            step.status = "consulting"
            await self._save(plan, step)
        await self._activity("phase", f"{what}: asking the advisor ({source.value}"
                                      + (f", {kind}" if kind else "") + ")", category=db_activity.ActivityCategory.PROGRESS)
        self._resend(plan, consult, request, bindings)

    def _resend(self, plan: TaskPlan, consult: _Consult, request: Any, bindings: Any) -> None:
        consult.task = asyncio.create_task(self._run_consult(plan, consult, request, bindings),
                                           name=f"consult-{consult.spawn_id}")

    def _checks(self, plan: TaskPlan, consult: _Consult) -> Any:
        from .. import advisor

        return advisor.Context(material=consult.material, local_paths=self._local_paths(plan),
                               ids=self._local_ids(plan), domains=self._execution.advisor_internal_domains or ())

    async def _run_consult(self, plan: TaskPlan, consult: _Consult, request: Any, bindings: Any) -> None:
        """Check ``request`` and run the advisor's round, within what is left of the consult's time, then tell the
        Planner (an ``advice`` event)."""
        from .. import advisor

        deadline = consult.started + advisor.CONSULT_MAX_SEC  # one end for all of the consult's time
        left = deadline - time.monotonic()
        try:
            if left <= 0:
                consult.outcome = await advisor.expire(consult.spawn_id)
            else:
                consult.outcome = await asyncio.wait_for(advisor.submit(
                    consult.spawn_id, request, bindings, context=self._checks(plan, consult),
                    runtime_root=self._runtime_root, claude_bin=self._claude_bin,
                    timeout_s=advisor.ADVISOR_TIMEOUT_SEC, deadline=deadline), timeout=left)
        except asyncio.TimeoutError:
            consult.outcome = await advisor.expire(consult.spawn_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("task %s: consult %s failed", self._task_id, consult.spawn_id)
            consult.outcome = await advisor.expire(consult.spawn_id, failure="runtime",
                                                   detail="the consult could not run")
        if consult.outcome is None:
            consult.outcome = advisor.Ended(SpawnState.FAILED, failure="withdrawn")
        if self._bus is not None and self._running:
            await self._bus.publish(MessageEnvelope.create(
                source=self.agent_address, target=self.agent_address, message_type=MessageType.SYSTEM_EVENT,
                payload={"type": "advice", "spawn_id": consult.spawn_id}))

    async def _end_consults(self, reason: str) -> None:
        """End every consult going: its run stopped, its row failed (``interrupted``)."""
        from .. import advisor

        consults, self._consults = list(self._consults.values()), {}
        for consult in consults:
            if consult.task is not None and not consult.task.done():
                await cancel_and_wait(consult.task)
            try:
                await advisor.expire(consult.spawn_id, failure="interrupted", detail=reason)
            except Exception:
                logger.warning("task %s: cannot end consult %s", self._task_id, consult.spawn_id, exc_info=True)

    async def _cancel_step_consults(self, step_ids: Collection[str], reason: str) -> None:
        """Cancel active advisor consults for ``step_ids`` so dropped or replaced steps cannot dispatch later."""
        if not step_ids or not self._consults:
            return
        from .. import advisor

        targets = set(step_ids)
        matched = [(sid, consult) for sid, consult in list(self._consults.items())
                   if consult.step_id in targets]
        for sid, consult in matched:
            self._consults.pop(sid, None)
            if consult.task is not None and not consult.task.done():
                await cancel_and_wait(consult.task)
            try:
                await advisor.expire(consult.spawn_id, failure="withdrawn", detail=reason)
            except Exception:
                logger.warning("task %s: cannot cancel consult %s", self._task_id, consult.spawn_id, exc_info=True)

    async def _cancel_room_consults(self) -> None:
        """Cancel queued and in-flight room consults for this task before freeing worker slots."""
        room = getattr(self._ops, "room", None)
        consults = getattr(room, "consults", None)
        cancel = getattr(consults, "cancel_task", None)
        if cancel is not None:
            try:
                await cancel(self._task_id)
            except Exception:
                logger.warning("planner %s could not cancel room consults", self.agent_id, exc_info=True)

    async def _consult_event(self, spawn_id: int) -> None:
        """A consult's outcome came: its request back, the advisor's questions, or its end."""
        from .. import advisor

        consult, plan = self._consults.get(spawn_id), self._plan
        if consult is None or plan is None or consult.outcome is None:
            return
        outcome, consult.outcome = consult.outcome, None
        step = plan.step(consult.step_id) if consult.step_id else None
        if (step is None and plan.status != "planning") or (step is not None and (
                plan.status not in _LIVE or step.status != "consulting")):
            self._consults.pop(spawn_id, None)
            await advisor.expire(spawn_id, failure="withdrawn", detail="what it was about moved on")
            return
        if (isinstance(outcome, advisor.Returned) or outcome.state is SpawnState.NEEDS_INFO) and (
                time.monotonic() >= consult.started + advisor.CONSULT_MAX_SEC):
            # its time ran out while it waited for the Planner: no turn about it, it ends
            self._consults.pop(spawn_id, None)
            ended = await advisor.expire(spawn_id) or advisor.Ended(SpawnState.FAILED, failure="timeout")
            await self._consult_ended(plan, step, consult, ended)
            return
        if isinstance(outcome, advisor.Returned):
            await self._consult_returned(plan, step, consult, outcome)
        elif outcome.state is SpawnState.NEEDS_INFO:
            await self._consult_questions(plan, step, consult, outcome)
        else:
            self._consults.pop(spawn_id, None)
            await self._consult_ended(plan, step, consult, outcome)

    def _consult_parse(self, plan: TaskPlan, step: PlanStep, context: DecisionContext) -> Callable[[str], Any]:
        view = self._checked(plan.view())
        if context.checkpoint:
            return lambda text: parse_decision(text, context, view, lessons_enabled=self._lessons_enabled)
        return lambda text: self._panel_decision(text, plan, step, context, view)

    async def _consult_returned(self, plan: TaskPlan, step: PlanStep | None, consult: _Consult, outcome: Any) -> None:
        """The request (or the answers to the advisor's questions) failed the checks: the Planner fixes it, or
        decides without the advisor."""
        from ...db import agent_spawns
        from .. import advisor
        from .planner_advice import returned_message

        row = await agent_spawns.get(consult.spawn_id)
        what = "the plan" if step is None else f"Step {step.label}"
        await self._activity("phase", f"{what}: the advisor's request went back to be fixed "
                                      f"({outcome.returns_left} more return(s) allowed)", category=db_activity.ActivityCategory.PROGRESS)
        try:
            if (row or {}).get("rounds"):  # the answers to the advisor's questions came back
                needs = ((row or {}).get("result") or {}).get("needs_info", [])
                answer = await self._ask(TurnKind.ADVICE, returned_message(
                    "ADVICE", outcome.problems, outcome.returns_left, needs=needs), self._advice_parser(row))
                await self._supplement(plan, step, consult, row, answer)
                return
            if step is None:
                reply = await self._ask(TurnKind.PLAN, returned_message("PLAN", outcome.problems, outcome.returns_left),
                                        self._plan_parser(advise=True))
                if reply.advice_request is not None:
                    self._resend(plan, consult, reply.advice_request, reply.advice_bindings)
                    return
                self._consults.pop(consult.spawn_id, None)
                await advisor.withdraw(consult.spawn_id, "the Planner planned without the advisor")
                await self._planned(plan, reply, consult.changes, consult.envelope)
                return
            context = self._open_now(plan, step, consult.context)
            ask_context = (
                DecisionContext(step=step.label, result=context.result, succeeded=False, review_required=False,
                                retries=step.retries, max_retries=max(context.max_retries, ladder.LADDER_MANAGED_RETRIES),
                                checkpoint=True)
                if consult.ladder else context
            )
            reply = await self._ask(TurnKind.DECISION, returned_message(
                "DECISION", outcome.problems, outcome.returns_left, _allowed_text(ask_context), label=step.label,
                notes=self._final_notes(step, ask_context)), self._consult_parse(plan, step, ask_context))
        except PlannerTurnError as exc:
            if exc.fail_kind is FailKind.QUOTA_EXHAUSTED and plan.status == "failed":
                return
            self._consults.pop(consult.spawn_id, None)
            ended = await advisor.withdraw(consult.spawn_id, "the Planner's turn about it failed")
            await self._consult_ended(plan, step, consult, ended or advisor.Ended(SpawnState.FAILED,
                                                                                   failure="no_request"), turn=exc)
            return
        if reply.decision is Decision.ADVISE:
            self._resend(plan, consult, reply.advice_request, reply.advice_bindings)
            return
        self._consults.pop(consult.spawn_id, None)
        await advisor.withdraw(consult.spawn_id, "the Planner decided without the advisor")
        step.status = "deciding"
        await self._apply_decision(plan, step, context, reply)

    async def _consult_questions(self, plan: TaskPlan, step: PlanStep | None, consult: _Consult,
                                 outcome: Any) -> None:
        """The advisor asked back: the Planner answers in an [ADVICE] turn, or withdraws."""
        from ...db import agent_spawns
        from .. import advisor
        from .planner_advice import questions_message

        row = await agent_spawns.get(consult.spawn_id)
        try:
            answer = await self._ask(TurnKind.ADVICE, questions_message(
                step.label if step else "the plan", int((row or {}).get("rounds") or 1), advisor.ROUNDS_MAX,
                outcome.response.needs_info), self._advice_parser(row, outcome.response.needs_info))
        except PlannerTurnError as exc:
            if exc.fail_kind is FailKind.QUOTA_EXHAUSTED and plan.status == "failed":
                return
            self._consults.pop(consult.spawn_id, None)
            ended = await advisor.withdraw(consult.spawn_id, "the Planner's turn about it failed")
            await self._consult_ended(plan, step, consult, ended or advisor.Ended(SpawnState.FAILED,
                                                                                   failure="withdrawn"), turn=exc)
            return
        await self._supplement(plan, step, consult, row, answer)

    async def _supplement(self, plan: TaskPlan, step: PlanStep | None, consult: _Consult,
                          row: Mapping[str, Any] | None, answer: Any) -> None:
        """Send the Planner's answers to the advisor's questions as the request's next round, or withdraw it."""
        from .. import advisor
        from ..advice import parse_request
        from .planner_protocol import AdviceAction

        if answer.action is AdviceAction.WITHDRAW:
            self._consults.pop(consult.spawn_id, None)
            ended = await advisor.withdraw(consult.spawn_id, answer.reason)
            await self._consult_ended(plan, step, consult, ended or advisor.Ended(SpawnState.FAILED,
                                                                                   failure="withdrawn"))
            return
        inputs = (row or {}).get("inputs") or {}
        request = parse_request(inputs["request"]).with_round(answer.answers)
        self._resend(plan, consult, request, inputs.get("bindings"))

    async def _consult_ended(self, plan: TaskPlan, step: PlanStep | None, consult: _Consult, outcome: Any, *,
                             turn: Exception | None = None) -> None:
        """The consult ended: the Planner decides (or plans) with its answer, or without one, told why
        (``turn``: the Planner's own turn about it failed, so it is not asked again). A checkpoint that got no
        answer starts its step as planned."""
        from .. import advisor_alerts
        from .planner_advice import answered_message, ended_message, ended_lines, plan_answered_lines

        answered = outcome.state is SpawnState.ANSWERED
        what = "the plan" if step is None else f"Step {step.label}"
        await self._activity("phase", f"{what}: the advisor's consult ended {outcome.state.value}"
                                      + (f" ({outcome.failure})" if outcome.failure else ""), category=db_activity.ActivityCategory.PROGRESS)
        await advisor_alerts.consult_ended(self._task_id)
        advice = dict(outcome.response.fields) if answered and outcome.response is not None else {}
        if step is None:
            lines = plan_answered_lines(advice) if answered else ended_lines(outcome.failure or "", outcome.detail)
            try:
                reply = await self._ask(TurnKind.PLAN, self._plan_message(
                    plan, [*await self._template_lines(plan), "", *lines]), self._plan_parser(answered=answered))
            except PlannerTurnError as exc:
                await self._planning_failed(plan, exc)
                return
            if answered:
                await self._adopted(consult, reply.adoption, what)
            await self._planned(plan, reply, consult.changes, consult.envelope)
            return
        context = consult.context
        if consult.checkpoint:
            reply = None
            if answered and turn is None:
                context = replace(context, answered=True)
                try:
                    reply = await self._ask(TurnKind.DECISION, answered_message(
                        step.label, step.index + 1, advice, _allowed_text(context), checkpoint=True),
                        self._consult_parse(plan, step, context))
                except PlannerTurnError as exc:
                    if exc.fail_kind is FailKind.QUOTA_EXHAUSTED and plan.status == "failed":
                        return
                    await self._activity("error", f"The decision after step {step.label}'s checkpoint failed ({exc})"
                                         [:500], category=db_activity.ActivityCategory.PROGRESS)
            await self._checkpoint_decided(plan, step, consult, reply)
            return
        context = self._open_now(plan, step, context)  # other steps may have ended while it ran
        if consult.ladder:
            if not answered or turn is not None:
                raw_state = outcome.state.value if outcome is not None else ladder.ConsultState.FAILED.value
                consult_state = (
                    ladder.ConsultState(raw_state)
                    if raw_state in {s.value for s in ladder.ADVISOR_BLOCKED_STATES}
                    else ladder.ConsultState.FAILED
                )
                step.status = "deciding"
                if await self._handle_ladder(plan, step, context, consult.report,
                                             current_override=ladder.LadderLevel.ADVISOR,
                                             consult_state_override=consult_state):
                    return
            else:
                context = replace(context, answered=True, max_retries=max(context.max_retries, step.retries + 1))
                step.ladder_level = ladder.LadderLevel.ADVISOR
                message = answered_message(step.label, step.index + 1, advice, _allowed_text(context), checkpoint=False,
                                           notes=self._final_notes(step, context))
                try:
                    reply = await self._ask(TurnKind.DECISION, message, self._consult_parse(plan, step, context))
                except PlannerTurnError as exc:
                    if exc.fail_kind is FailKind.QUOTA_EXHAUSTED and plan.status == "failed":
                        return
                    step.status = "deciding"
                    step.consult = consult.spawn_id
                    summary = "; ".join(
                        str(item.get("conclusion") or "") for item in advice.get("answers", []) if item.get("conclusion")
                    )[:600]
                    await self._ladder_retry(
                        plan, step, context,
                        ladder.LadderTransition(ladder.LadderLevel.ADVISOR, "advisor_answered_retry"),
                        level=ladder.LadderLevel.ADVISOR,
                        note_override=(f"Escalation ladder (advisor): {summary}" if summary
                                       else "Escalation ladder (advisor): retry with the advisor's guidance."),
                    )
                    return
                await self._adopted(consult, reply.adoption, what)
                if reply.decision is Decision.RETRY:
                    step.consult = consult.spawn_id
                step.status = "deciding"
                await self._apply_decision(plan, step, context, reply)
                return
        if turn is not None:
            step.status = "deciding"
            await self._undecided(plan, step, context, turn)
            return
        if answered:
            context = replace(context, answered=True)
            message = answered_message(step.label, step.index + 1, advice, _allowed_text(context), checkpoint=False,
                                       notes=self._final_notes(step, context))
        else:
            context = replace(context, advise=False)
            message = ended_message(step.label, step.index + 1, outcome.failure or "", outcome.detail,
                                    _allowed_text(context), notes=self._final_notes(step, context))
        try:
            reply = await self._ask(TurnKind.DECISION, message, self._consult_parse(plan, step, context))
        except PlannerTurnError as exc:
            if exc.fail_kind is FailKind.QUOTA_EXHAUSTED and plan.status == "failed":
                return
            step.status = "deciding"
            await self._undecided(plan, step, context, exc)
            return
        if answered:
            await self._adopted(consult, reply.adoption, what)
            if reply.decision is Decision.RETRY:
                step.consult = consult.spawn_id
        step.status = "deciding"
        await self._apply_decision(plan, step, context, reply)

    async def _checkpoint_decided(self, plan: TaskPlan, step: PlanStep, consult: _Consult,
                                  reply: DecisionReply | None) -> None:
        """After a critical step's checkpoint: proceed (with the Planner's note in its instruction), replan or fail;
        without a decision (no answer, or no valid turn) it starts as planned, marked."""
        step.status = "pending"
        if reply is None:
            step.result = {**(step.result or {}), "review_skipped": "checkpoint consult did not finish"}
            await self._activity("phase", f"Step {step.label}: its checkpoint consult did not finish; it starts as "
                                          "planned", category=db_activity.ActivityCategory.PROGRESS)
            await self._save(plan, step)
            await self._dispatch_ready(plan)
            return
        await self._adopted(consult, reply.adoption, f"Step {step.label}")
        await self._activity("phase", f"Planner decision on step {step.index + 1} ({step.label}) after the "
                                      f"checkpoint: {reply.decision.value}" + (f": {reply.reason}" if reply.reason else "")
                             [:500], category=db_activity.ActivityCategory.PROGRESS)
        if reply.progress is not None:
            await self._record_progress(plan, reply.progress)
        if reply.decision is Decision.PROCEED:
            step.consult = consult.spawn_id
            if reply.feedback:
                step.instruction = f"{step.instruction}\n\nThe Planner's note before this step starts: {reply.feedback}"
            await self._save(plan, step)
            await self._dispatch_ready(plan)
        elif reply.decision is Decision.REPLAN:
            # The step has not started: the new steps replace it (in place when they keep its id) and the others not
            # started yet.
            await self._replan(plan, reply.steps, step, reply.reason)
            await self._report_progress(plan)
            if plan.status in _LIVE:
                await self._dispatch_ready(plan)
        else:
            step.status = "failed"
            plan.fail_reason = reply.reason
            await self._step_settled(plan, step, note=f"The Planner failed the task: {reply.reason}")

    async def _adopted(self, consult: _Consult, adoption: Mapping[str, Any], what: str) -> None:
        """What the Planner took of a consult's answer: recorded, and in the task's activity."""
        from ...db import advisor_advice

        await advisor_advice.adopt(consult.spawn_id, adoption)
        await self._activity("phase", f"{what}: the Planner {adoption['adoption']} the advice "
                                      f"({len(adoption['items'])} point(s))", category=db_activity.ActivityCategory.PROGRESS)

    def _advice_parser(self, row: Mapping[str, Any] | None,
                       needs: Sequence[Mapping[str, Any]] = ()) -> Callable[[str], Any]:
        """The parser of an [ADVICE] reply: the answers to the advisor's last questions."""
        from .planner_protocol import parse_advice

        asked = [n["id"] for n in needs] or [n["id"] for n in ((row or {}).get("result") or {}).get("needs_info", [])]
        return lambda text: parse_advice(text, asked)

    def _advice_material(self, plan: TaskPlan, step: PlanStep, report: Sequence[str] = ()) -> str:
        """The local material of a request about ``step``: its instruction and criteria, the result the decision is
        about, and what the steps it depends on reported."""
        from .planner_advice import material

        dependencies = [f"- {d.get('step')}: {d.get('summary') or '(no summary)'}"
                        for d in self._dependency_reports(plan, step)]
        return material(instruction=step.instruction, criteria=step.acceptance_criteria, report=report,
                        dependencies=dependencies)

    def _plan_material(self, plan: TaskPlan) -> str:
        """The local material of a request about the plan: the task's requirement."""
        from .planner_advice import material

        return material(instruction=plan.requirement, criteria=[])

    def _local_paths(self, plan: TaskPlan) -> list[str]:
        """This machine's directories a request must not name: the task's, its steps' and the runtime root."""
        paths = [plan.work_dir, str(self._runtime_root), str(Path.home())]
        paths += [s.workspace.work_dir for s in plan.steps if s.workspace is not None]
        return [path for path in paths if path and len(path) > 3]

    def _local_ids(self, plan: TaskPlan) -> list[str]:
        """The task's own ids a request must not name: the task's and its steps' and runs'."""
        ids = [self._task_id, plan.plan_id]
        for step in plan.steps:
            ids += [step.step_id, step.worker_id or "", step.reviewer_id or ""]
        return [value for value in ids if value]

    async def _judged(self, step: PlanStep, context: DecisionContext) -> None:
        """A result of the step's current attempt: a review's verdict, or a Worker that failed (including
        failed required acceptance checks), says whether the attempt passed; a Worker's success without a review
        waits for the Planner to accept it (``_decided``)."""
        evidence_failed = context.evidence is not None and not context.evidence.passed
        if context.result is ResultKind.REVIEW:
            await self._settle_advice(step, context.succeeded and not evidence_failed)
        elif not context.succeeded or evidence_failed:
            await self._settle_advice(step, False)

    async def _settle_advice(self, step: PlanStep, passed: bool) -> None:
        """The attempt just judged was what the step's answered consults were for: whether it passed (unlocked)."""
        from ...db import advisor_advice

        try:
            await advisor_advice.unlock(self._task_id, step.step_id, step.retries + 1, passed)
        except Exception:
            logger.warning("task %s: cannot record whether step %s's advice unlocked it", self._task_id, step.label,
                           exc_info=True)

    async def _dispatch_ready_impl(self, plan: TaskPlan, *, snapshot: bool = False) -> None:
        # Every ready gate and wait opens; every ready work step starts, and the worker pool runs the work
        # within its project's Worker limit. Gates announce their opening. A wait takes no Worker and joins no
        # workspace round; its progress is reported once the work is in flight so it does not report waiting first.
        # With ``snapshot`` (decision snapshots on), what the pass read and decided is recorded before work starts.
        ready = plan.ready_steps(isolate_steps=self._execution.isolate_steps)
        record = decisions.Dispatch(plan, isolate_steps=self._execution.isolate_steps) if snapshot else None
        opened_wait = False
        for step in [s for s in ready if s.gate is not None or s.wait is not None]:
            if plan.status not in _LIVE:
                return
            if step.gate is not None:
                await self._open_gate(plan, step)
            else:
                await self._open_wait(plan, step)
                opened_wait = True
        for step in [s for s in ready if s.reviews]:
            if step.status == "pending" and plan.status in _LIVE:
                await self._dispatch_review(plan, step)
        work = [step for step in ready if step.gate is None and step.wait is None and not step.reviews]
        base: _RoundBase | None = None
        if work and self._execution.isolate_steps:
            # Only a recorded pass hands the round its record; otherwise the call is as it always was.
            work, base = await (self._plan_round(plan, work) if record is None
                                else self._plan_round(plan, work, record))
        if record is not None:
            await record.save(self._task_id, ready, work)
        for step in work:
            if plan.status not in _LIVE:
                break  # the task stopped at its spend cap
            if step.status == "pending":  # a decision on an earlier step of the round may have started it
                await self._dispatch_step(plan, step, base=base)
        if opened_wait:
            await self._report_progress(plan)

    # --- User gates ---

    async def _open_gate(self, plan: TaskPlan, step: PlanStep) -> None:
        """The steps ``step``, a gate, depends on are done: it opens and waits for the user."""
        gate = step.gate
        assert gate is not None
        gate.state, gate.opened_at = GateState.OPEN, datetime.now(timezone.utc)
        step.status = WAITING_USER
        entry = JournalEntry(step.step_id, step.label, journal.clip(
            f"gate opened: {gate.topic} ({len(gate.agenda)} question(s))", journal.SUMMARY_MAX_CHARS),
            kind=JournalKind.GATE_OPENED)
        await self._save(plan, step, entries=[entry],
                         gate_messages=[self._looper_message(step, MessageKind.OPENED, f"Gate opened: {gate.topic}")])
        await self._activity("phase", f"Gate {step.label} opened: {gate.topic}"[:500],
                             category=db_activity.ActivityCategory.GATE_OPENED)
        gate_id = None
        try:
            persisted = await db_user_gates.get(self._task_id, step.label)
            if persisted is not None:
                gate_id = persisted.get("gate_id")
        except Exception:
            logger.debug("could not read gate_id for %s/%s", self._task_id, step.label, exc_info=True)
        await self._report_progress(plan, gate_opened={
            "step_id": step.step_id, "step_key": step.label, "topic": gate.topic,
            "question": _clip("; ".join(item.question for item in gate.agenda), 500),
            **({"gate_id": gate_id} if gate_id is not None else {}),
        })
        from .. import mobile_push
        gate_entity_id = str(gate_id if gate_id is not None else step.step_id)
        mobile_push.schedule_notify(
            "gate_opened",
            gate_entity_id,
            title=f"Gate 待批 · {step.label}",
            body=gate.topic[:120],
            task_id=self._task_id,
            step_key=step.label,
            collapse_id=mobile_push.collapse_id_for_event(
                "gate_opened", gate_entity_id, task_id=self._task_id, step_key=step.label
            ),
        )

    async def _open_wait(self, plan: TaskPlan, step: PlanStep) -> None:
        """The steps ``step``, a wait, depends on are done: it opens and waits."""
        wait = step.wait
        assert wait is not None
        await self._read_run_deadline()
        opened_at = datetime.now(timezone.utc)
        due_at, deadline_at, next_check_at = open_times(wait.spec, opened_at)
        # Cap only the deadline. The earliest due and the first check stay where the wait put them.
        if self._run_deadline is not None:
            deadline_at = min(deadline_at, self._run_deadline)
        wait.state = WaitState.WAITING
        wait.opened_at, wait.due_at, wait.deadline_at, wait.next_check_at = (
            opened_at, due_at, deadline_at, next_check_at)
        step.status = wait.state.step_status
        text = describe(wait.spec, effective_every(wait.spec, waits.limits()), include_command=False)
        entry = JournalEntry(step.step_id, step.label, journal.clip(
            f"wait opened: {wait.topic} ({text})", journal.SUMMARY_MAX_CHARS),
            kind=JournalKind.WAIT_OPENED)
        await self._save(plan, step, entries=[entry])
        await self._activity("phase", f"Wait {step.label} opened: {wait.topic} ({text})"[:500], category=db_activity.ActivityCategory.PROGRESS)

    @staticmethod
    def _looper_message(step: PlanStep, kind: MessageKind, text: str) -> dict[str, Any]:
        """A message of code's in ``step``'s gate's discussion."""
        return {"step_id": step.step_id, "role": MessageRole.LOOPER.value, "kind": kind.value, "text": text}

    async def _read_gates(self, plan: TaskPlan) -> None:
        """Take into ``plan``'s gates what the user's messages changed (an open gate under discussion, the first
        reply's time); nothing to read while none waits."""
        if not plan.waiting_gates():
            return
        try:
            rows = {row["step_id"]: row for row in await db_user_gates.list_for_task(self._task_id)}
        except Exception:
            logger.warning("planner %s cannot read its gates", self.agent_id, exc_info=True)
            return
        for step in plan.waiting_gates():
            row = rows.get(step.step_id)
            if row is not None and step.gate is not None:
                if row.get("state") == GateState.DISCUSSING.value:
                    step.gate.state = GateState.DISCUSSING
                step.gate.first_reply_at = row.get("first_reply_at")

    async def _deliver_gate_messages(self, plan: TaskPlan) -> None:
        """Give Claude the user's messages in each gate that waits, a gate's together in one [GATE] turn, and do
        what it decides. A gate's messages count as delivered only once that turn's reply is taken."""
        if plan.status not in _LIVE or not plan.waiting_gates():
            return
        try:
            rows = await db_user_gates.pending(self._task_id)
        except Exception:
            logger.warning("planner %s cannot read the messages in its gates", self.agent_id, exc_info=True)
            return
        now = datetime.now(timezone.utc)
        for step in plan.waiting_gates():
            gate = step.gate
            if gate is None or not gate.state.waiting or plan.status not in _LIVE:
                continue
            # After the delivery mark in memory too: a turn whose save failed had them.
            messages = [row for row in rows if row["step_id"] == step.step_id and row["id"] > gate.delivered_through]
            # A message no turn failed on goes now; the ones a turn failed on, at their automatic retry.
            if messages and (max(m["id"] for m in messages) > gate.failed_through or _retry_due(gate, now)):
                await self._gate_turn(plan, step, messages)

    async def _gate_turn(self, plan: TaskPlan, step: PlanStep, messages: list[dict[str, Any]]) -> None:
        """One [GATE] turn on ``step``'s gate with the user's ``messages``; a turn that fails tells the user and
        leaves them for its automatic retries (``GATE_RETRY_WAIT_SEC``) and the user's next message."""
        gate = step.gate
        assert gate is not None
        await self._read_run_deadline()
        if gate.state is GateState.OPEN:
            gate.state = GateState.DISCUSSING
        forced = any(m.get("kind") == MessageKind.END.value for m in messages)
        others = [s for s in plan.steps if s is not step and s.status not in ("verified", "skipped")]
        context = GateContext(step.label, gate.agenda, forced=forced, last_open=not others)
        view = self._checked(plan.view())
        newest = max(int(m["id"]) for m in messages)
        side_run_profile: str | None = None
        side_run_record_id: int | None = None
        try:
            try:
                override = await load_override_settings(
                    "gate", AgentType.PLANNER, project_id=plan.project_id or None, task_id=self._task_id,
                )
                if override is not None:
                    from . import gate_side_run

                    snapshot = gate_side_run.capture_snapshot(self, plan, step, newest)
                    reply, _raw_reply, side_run_profile, side_run_record_id = await gate_side_run.ask_gate(
                        self, plan, step, messages, context, view, override_settings=override,
                    )
                    stale = await gate_side_run.verify_snapshot(self, plan, step, snapshot)
                    if stale is not None:
                        raise PlannerTurnError(f"stale gate side-run result ({stale})")
                else:
                    reply = await self._ask(TurnKind.GATE, self._gate_message(plan, step, messages, context,
                                                                              fence=await untrusted.enabled()),
                                            lambda text: parse_gate(text, context, view))
            except OverrideUnavailable as exc:
                raise PlannerTurnError(
                    f"gate override unavailable ({exc.reason}): {exc}",
                    failure=failures.Failure(failures.FailureCause.PROFILE),
                ) from None
        except PlannerTurnError as exc:
            if exc.fail_kind is FailKind.QUOTA_EXHAUSTED and plan.status == "failed":
                return
            # Atomically compute the failure count and monotonic cursors/timestamps against the persisted
            # gate row without overwriting agenda, delivery cursor, round count or step row, and build the
            # error notice from the state the update actually committed. A gate already closed gets neither
            # an update nor a thread notice.
            failed_at = datetime.now(timezone.utc)
            non_retryable_env = (
                exc.failure is not None
                and exc.failure.cls is failures.FailureClass.ENVIRONMENT
            )

            def build_error_message(updated_row: Mapping[str, Any]) -> dict[str, Any]:
                count = int(updated_row.get("failures") or 1)
                if not non_retryable_env and count <= len(GATE_RETRY_WAIT_SEC):
                    again = (f"it tries again in {max(1, round(GATE_RETRY_WAIT_SEC[count - 1] / 60))} min, "
                             "and your next message sends it again too.")
                else:
                    again = "your message is kept, and your next message sends it again."
                return self._looper_message(step, MessageKind.ERROR, f"The Planner could not take this ({exc}); {again}")

            try:
                updated = await db_user_gates.record_failure(
                    step.step_id, self._task_id,
                    failed_through=newest, failed_at=failed_at,
                    build_message=build_error_message,
                )
            except Exception:
                logger.exception("failed to record gate failure for task %s gate %s", self._task_id, step.label)
                return
            if updated is None:
                try:
                    rows = await db_user_gates.list_for_task(self._task_id)
                except Exception:
                    return
                persisted = next((row for row in rows if row.get("step_id") == step.step_id), None)
                if persisted is not None:
                    step.gate = Gate.from_row(persisted)
                return
            step.gate = Gate.from_row(updated)
            step.gate.auto_retry = not non_retryable_env
            await self._activity("error", f"Planner could not take the messages in gate {step.label} "
                                          f"(failure {step.gate.failures}): {exc}"[:500],
                                 category=db_activity.ActivityCategory.PROGRESS)
            return
        gate.agenda = reply.agenda
        gate.turns += 1
        gate.delivered_through = newest
        gate.failures, gate.failed_at = 0, None
        answer = {"step_id": step.step_id, "role": MessageRole.PLANNER.value, "kind": MessageKind.REPLY.value,
                  "text": reply.chat.reply}
        if reply.verdict is GateVerdict.CONTINUE:
            await self._save(plan, step, gate_messages=[answer])
            await self._activity("phase", f"Planner answered in gate {step.label} ({reply.chat.action.value}): "
                                          f"{reply.chat.reply}"[:300], category=db_activity.ActivityCategory.MESSAGE)
            if reply.chat.action is not ChatAction.NONE:
                await self._apply_chat(plan, reply.chat, None, at=f"gate {step.label}")
            if side_run_profile is not None:
                from . import gate_side_run

                gate_side_run.record_gate_summary(
                    self, step, reply, profile_name=side_run_profile, record_id=side_run_record_id,
                )
            await self._report_progress(plan)
            return
        await self._close_gate(plan, step, reply, forced=forced, answer=answer)
        if side_run_profile is not None:
            from . import gate_side_run

            gate_side_run.record_gate_summary(
                self, step, reply, profile_name=side_run_profile, record_id=side_run_record_id,
            )

    async def _close_gate(self, plan: TaskPlan, step: PlanStep, reply: GateReply, *, forced: bool,
                          answer: dict[str, Any]) -> None:
        """Close ``step``'s gate with ``reply``'s summary, kept as a supplement in the same transaction, then do the
        reply's action and go on."""
        gate = step.gate
        assert gate is not None and reply.summary is not None
        gate.plan_change = self._plan_change(plan, reply.chat)
        gate.state, gate.summary, gate.closed_at = GateState.PASSED, reply.summary, datetime.now(timezone.utc)
        gate.ended_by_user = forced
        conclusion = conclusion_text(step.label, gate.topic, reply.summary)
        step.status = gate.state.step_status
        step.result = {"status": GateState.PASSED.value, "summary": conclusion}
        if reply.final is not None:
            plan.final_summary = await skill_proposal_sources.final_summary(self, plan, reply)
        summary = reply.summary
        how = "the user ended the discussion" if forced else "the Planner closed it"
        change = ", ".join(f"{name} {'+'.join(labels)}" for name, labels in gate.plan_change.items() if labels)
        closed = JournalEntry(step.step_id, step.label, journal.clip(
            f"gate passed ({how}): {len(summary.decisions)} decision(s), {len(summary.assumptions)} assumption(s), "
            f"{len(summary.open)} open; plan: {change or 'unchanged'}", journal.SUMMARY_MAX_CHARS),
            kind=JournalKind.GATE_CLOSED)
        supplement = JournalEntry(step.step_id, step.label, conclusion, kind=JournalKind.SUPPLEMENT,
                                  via=journal.GATE_VIA)
        at = f"gate {step.label}"
        entries = [supplement, closed]
        added: list[PlanStep] = []
        if reply.chat.action is ChatAction.ADD_STEPS:
            # The steps the answers decide are saved with the close: a gate never passes without them.
            added = self._add_steps(plan, reply.chat.steps)
            entries.append(self._added_entry(plan, added, reply.chat, at))
        await self._save(plan, step, *added, entries=entries, gate_messages=[
            answer, self._looper_message(step, MessageKind.CLOSED, conclusion)])
        await self._activity("phase", f"Gate {step.label} passed ({how}): {len(summary.decisions)} decision(s), "
                                      f"{len(summary.assumptions)} assumption(s); plan: {change or 'unchanged'}"[:500], category=db_activity.ActivityCategory.PROGRESS)
        if added:
            await self._activity("phase", f"Steps added at {at}: {self._describe(plan, added)}", category=db_activity.ActivityCategory.PROGRESS)
        elif reply.chat.action is not ChatAction.NONE:
            # A replan stops Workers and drops their worktrees before it saves, which no transaction holds.
            await self._apply_chat(plan, reply.chat, None, at=at)
        await self._settle_plan(plan)

    @staticmethod
    def _plan_change(plan: TaskPlan, reply: ChatReply) -> dict[str, list[str]]:
        """The steps a CHAT-shaped reply adds, drops (the steps not started a replan leaves out) and stops."""
        if reply.action is ChatAction.ADD_STEPS:
            return {"added": [spec.id for spec in reply.steps], "dropped": [], "stopped": []}
        if reply.action is not ChatAction.REPLAN:
            return {"added": [], "dropped": [], "stopped": []}
        keep = {spec.id for spec in reply.steps}
        pending = {s.label for s in plan.steps if s.status == "pending"}
        return {"added": [spec.id for spec in reply.steps if spec.id not in pending],
                "dropped": sorted(pending - keep), "stopped": list(reply.stop)}

    async def _apply_gate_changes(self, plan: TaskPlan, changes: tuple[GateChange, ...], at: str) -> bool:
        """Do what a DECISION or CHAT reply's ``gates`` say, ``at`` what the journal says it answered; whether it
        cancelled a gate (the steps that depend on it may start)."""
        cancelled = False
        for change in changes:
            step = next((s for s in plan.steps if s.label == change.id and s.gate is not None), None)
            if step is None or step.gate is None or step.gate.state.closed:
                continue  # checked against the plan the reply answered
            gate = step.gate
            told = gate.state.waiting
            messages: list[dict[str, Any]] = []
            if change.action is GateAction.CANCEL:
                cancelled = True
                gate.state, gate.resolution, gate.closed_at = GateState.CANCELLED, change.resolution, \
                    datetime.now(timezone.utc)
                step.status = gate.state.step_status
                step.result = {"status": GateState.CANCELLED.value, "summary": f"Cancelled: {change.resolution}"}
                entry = JournalEntry(step.step_id, step.label, journal.clip(
                    f"gate cancelled at {at}: {change.resolution}", journal.SUMMARY_MAX_CHARS),
                    kind=JournalKind.GATE_CANCELLED)
                if told:
                    messages.append(self._looper_message(step, MessageKind.CANCELLED,
                                                         f"No answer needed any more: {change.resolution}"))
                activity = f"Gate {step.label} cancelled: {change.resolution}"
            else:
                what = []
                if change.topic is not None:
                    gate.topic = step.instruction = change.topic
                    what.append("topic")
                if change.agenda is not None:
                    gate.agenda = change.agenda
                    what.append("agenda")
                if change.findings is not None:
                    gate.findings = change.findings
                    what.append("findings")
                note = f": {change.note}" if change.note else ""
                entry = JournalEntry(step.step_id, step.label, journal.clip(
                    f"gate updated at {at} ({', '.join(what)}){note}", journal.SUMMARY_MAX_CHARS),
                    kind=JournalKind.GATE_UPDATED)
                if told:
                    messages.append(self._looper_message(step, MessageKind.UPDATED, change.note))
                activity = f"Gate {step.label} updated ({', '.join(what)}){note}"
            await self._save(plan, step, entries=[entry], gate_messages=messages)
            await self._activity("phase", activity[:500], category=db_activity.ActivityCategory.PROGRESS)
        return cancelled

    async def _apply_wait_changes(self, plan: TaskPlan, changes: tuple[WaitChange, ...]) -> bool:
        """Cancel the waits a DECISION or CHAT reply's ``waits`` name, before its action; whether one was cancelled.

        Pending and open waits can be cancelled. A closed one is left as it closed. The save still expects one of
        those states, so a row someone moved first is left alone.
        """
        cancelled = False
        expect = ("pending", "waiting", "ready", "timed_out", "cancel_requested")
        for change in changes:
            step = next((s for s in plan.steps if s.label == change.id and s.wait is not None), None)
            if step is None or step.wait is None or step.wait.state.closed:
                continue
            wait = step.wait
            cancelled = True
            wait.state, wait.outcome, wait.resolution, wait.closed_at = (
                WaitState.DONE, WaitOutcome.CANCELLED, change.resolution, datetime.now(timezone.utc))
            step.status = wait.state.step_status
            step.result = {"status": "cancelled", "summary": f"Cancelled: {change.resolution}"}
            entry = JournalEntry(step.step_id, step.label, journal.clip(
                f"wait done (cancelled): {change.resolution}", journal.SUMMARY_MAX_CHARS),
                kind=JournalKind.WAIT_CLOSED)
            await self._save(plan, step, entries=[entry], expect={step.step_id: expect})
            await self._activity("phase", f"Wait {step.label} cancelled: {change.resolution}"[:500], category=db_activity.ActivityCategory.PROGRESS)
        return cancelled

    async def _deliver_waits(self, plan: TaskPlan) -> None:
        """Take this plan's waits the loop or the user moved to ready, timed out, or cancel requested.

        A ready row is verified with no model turn. A timed-out or cancelled one is a [WAIT] turn, unless its
        failed turn is still inside an automatic retry (``waits.RETRY_WAIT_SEC``). Once those retries are spent,
        every later event tries again.
        """
        if plan.status not in _LIVE:
            return
        try:
            rows = await db_waits.for_planner(self._task_id)
        except Exception:
            logger.warning("planner %s cannot read its waits", self.agent_id, exc_info=True)
            return
        for row in rows:
            if plan.status not in _LIVE:
                return
            step = plan.step(str(row.get("step_id") or ""))
            if step is None or step.wait is None:
                continue
            state = str(row.get("state") or "")
            if state == "ready":
                if not row.get("outcome"):
                    continue
                await self._finish_wait(plan, step, row)
            elif state in ("timed_out", "cancel_requested"):
                self._adopt_wait_trigger(step, row)
                if _wait_turn_due(step.wait, datetime.now(timezone.utc)):
                    await self._wait_turn(plan, step, row)

    async def _finish_wait(self, plan: TaskPlan, step: PlanStep, row: Mapping[str, Any]) -> None:
        """A ready wait is done: keep its outcome and resolution, verify the step, and start what depends on it.

        A step that is already finished only keeps the row (ready may arrive after this planner cancelled the
        wait). Its result stays as it is, and nothing is settled again.
        """
        wait = step.wait
        assert wait is not None
        outcome = WaitOutcome(str(row.get("outcome")))
        resolution = str(row.get("resolution") or "")
        finished = step.status in ("verified", "skipped", "failed") or wait.state.closed
        wait.state, wait.outcome, wait.resolution, wait.closed_at = (
            WaitState.DONE, outcome, resolution, datetime.now(timezone.utc))
        expect = {step.step_id: ["ready"]}
        if finished:
            await self._save(plan, step, expect=expect)
            return
        step.status = wait.state.step_status
        step.result = {"status": "ready", "summary": resolution}
        entry = JournalEntry(step.step_id, step.label, journal.clip(
            f"wait done ({outcome.value}): {resolution}", journal.SUMMARY_MAX_CHARS),
            kind=JournalKind.WAIT_CLOSED)
        await self._save(plan, step, entries=[entry], expect=expect)
        if outcome is WaitOutcome.RESUMED:
            note = f"Wait {step.label} resumed by the user"
        else:
            note = f"Wait {step.label} ready: {_clip(resolution, 300)}"
        await self._activity("phase", note, category=db_activity.ActivityCategory.PROGRESS)
        await self._settle_plan(plan)

    @staticmethod
    def _adopt_wait_trigger(step: PlanStep, row: Mapping[str, Any]) -> None:
        """Copy the row's trigger onto ``step``'s wait. The in-memory wait stays ``waiting`` until this event reads
        the row, and a save writes that state back, so the turn and its due check use the row."""
        wait = step.wait
        assert wait is not None
        wait.state = WaitState(str(row.get("state")))
        wait.failures = int(row.get("failures") or 0)
        failed_at = row.get("failed_at")
        if isinstance(failed_at, str):
            try:
                failed_at = datetime.fromisoformat(failed_at)
            except ValueError:
                failed_at = None
        wait.failed_at = failed_at if isinstance(failed_at, datetime) else None
        step.status = wait.state.step_status

    async def _wait_turn(self, plan: TaskPlan, step: PlanStep, row: Mapping[str, Any]) -> None:
        """One [WAIT] turn on ``step``'s wait, which the row moved to ``timed_out`` or ``cancel_requested``.

        A turn that fails counts and is saved only while the row is still in that state, then waits for its
        automatic retry or a later event.
        """
        wait = step.wait
        assert wait is not None
        # Before the message and the check: the seconds left are measured now, from this event's stop time.
        await self._read_run_deadline()
        trigger = wait.state
        others = [other for other in plan.steps if other is not step and other.status not in ("verified", "skipped")]
        context = WaitContext(step.label, trigger, last_open=not others)
        view = self._checked(plan.view())
        try:
            reply = await self._ask(TurnKind.WAIT, self._wait_message(plan, step, row, context,
                                                                      fence=await untrusted.enabled()),
                                    lambda text: parse_wait(text, context, view))
        except PlannerTurnError as exc:
            if exc.fail_kind is FailKind.QUOTA_EXHAUSTED and plan.status == "failed":
                return
            wait.failures += 1
            wait.failed_at = datetime.now(timezone.utc)
            await self._activity("error", f"Planner could not decide on wait {step.label} "
                                          f"(failure {wait.failures}): {exc}"[:500], category=db_activity.ActivityCategory.PROGRESS)
            await self._save(plan, step, expect={step.step_id: [trigger.value]})
            return
        await self._close_wait(plan, step, reply, trigger)

    async def _close_wait(self, plan: TaskPlan, step: PlanStep, reply: Any, trigger: WaitState) -> None:
        """Do ``reply`` to ``step``'s wait, saving added steps with that change, then the rest of its CHAT action.

        A failure settles the task and skips that action. Applying a replan first dispatches a Worker, and
        the task fails only after the Worker has started.
        """
        wait = step.wait
        assert wait is not None
        await self._read_run_deadline()
        now = datetime.now(timezone.utc)
        action = reply.action
        if reply.final is not None:
            plan.final_summary = await skill_proposal_sources.final_summary(self, plan, reply)
        entries: list[JournalEntry] = []
        if action is WaitAction.EXTEND:
            seconds = int(reply.max_wait_seconds or 0)
            deadline_at = now + timedelta(seconds=seconds)
            # The request was already refused when it asked to pass the run. Time may have moved since that check.
            if self._run_deadline is not None:
                deadline_at = min(deadline_at, self._run_deadline)
            wait.state = WaitState.WAITING
            wait.deadline_at = deadline_at
            wait.next_check_at = now if wait.spec.check else None
            wait.extensions += 1
            wait.failures, wait.failed_at = 0, None
            step.status = wait.state.step_status
            dur = waits._duration(seconds)
            entries.append(JournalEntry(step.step_id, step.label, journal.clip(
                f"wait extended by {dur}: {reply.chat.reply}", journal.SUMMARY_MAX_CHARS),
                kind=JournalKind.WAIT_EXTENDED))
        elif action is WaitAction.PROCEED:
            wait.state = WaitState.DONE
            wait.outcome = WaitOutcome.PROCEEDED
            wait.resolution = reply.resolution
            wait.closed_at = now
            wait.failures, wait.failed_at = 0, None
            step.status = wait.state.step_status
            step.result = {"status": "proceeded", "summary": reply.resolution}
            entries.append(JournalEntry(step.step_id, step.label, journal.clip(
                f"wait done (proceeded): {reply.resolution}", journal.SUMMARY_MAX_CHARS),
                kind=JournalKind.WAIT_CLOSED))
        else:
            wait.state = WaitState.FAILED
            wait.outcome = None
            wait.closed_at = now
            step.status = wait.state.step_status
            step.result = {"status": "failed", "summary": reply.reason, "error": reply.reason}
            plan.fail_reason = f"Wait {step.label}: {reply.reason}"
            entries.append(JournalEntry(step.step_id, step.label, journal.clip(
                f"wait failed: {reply.reason}", journal.SUMMARY_MAX_CHARS), kind=JournalKind.WAIT_CLOSED))
        added: list[PlanStep] = []
        if reply.chat.action is ChatAction.ADD_STEPS:
            # Saved with the wait: a proceed never lands without the steps its reply added.
            added = self._add_steps(plan, reply.chat.steps)
            entries.append(self._added_entry(plan, added, reply.chat, f"wait {step.label}"))
        await self._save(plan, step, *added, entries=entries, expect={step.step_id: [trigger.value]})
        await self._activity("phase", f"Planner on wait {step.label} ({action.value}): "
                                      f"{_clip(reply.chat.reply, 300)}", category=db_activity.ActivityCategory.PROGRESS)
        if action is WaitAction.EXTEND:
            dur = waits._duration(int(reply.max_wait_seconds or 0))
            await self._activity("phase", f"Wait {step.label} extended by {dur}", category=db_activity.ActivityCategory.PROGRESS)
        if added:
            await self._activity("phase", f"Steps added at wait {step.label}: {self._describe(plan, added)}", category=db_activity.ActivityCategory.PROGRESS)
        if action is WaitAction.FAIL:
            # The task cannot go on. Fail it before a replan or a forward, which would start work first.
            await self._settle_plan(plan)
            return
        if not added and reply.chat.action is not ChatAction.NONE:
            await self._apply_chat(plan, reply.chat, None, at=f"wait {step.label}")
        await self._settle_plan(plan)

    def _wait_message(self, plan: TaskPlan, step: PlanStep, row: Mapping[str, Any], context: WaitContext, *,
                      fence: bool = False) -> str:
        """A [WAIT] turn's message. Its shape is in the message; the standing reply contract does not gain it.
        With ``fence`` (the untrusted fence is on), a GitHub check's output, which holds other people's comments
        and reviews, is a ``github`` block."""
        wait = step.wait
        assert wait is not None
        spec = wait.spec
        lines = [self._wait_opening(step, context.state)]
        run_line = self._scheduled_run_line()
        # No check: the stop time follows the first line. A check's output, error and notice stay with the check.
        if spec.check is None and run_line:
            lines.append(run_line)
        if spec.check is not None:
            lines.append(self._check_line(spec, row))
        output = row.get("last_output")
        if isinstance(output, str) and output and fence and isinstance(spec.check, waits.GithubPrCheck):
            lines += [untrusted.LEAD_LINE, "Last output (capped):", untrusted.fence(
                _tail_text(output, waits.OUTPUT_MAX_BYTES), source=untrusted.Source.GITHUB,
                provenance={"ref": f"{spec.check.repo}#{spec.check.number}"})]
        elif isinstance(output, str) and output:
            lines.append("Last output (capped): " + _tail_text(output, waits.OUTPUT_MAX_BYTES))
        error = row.get("last_error")
        if isinstance(error, str) and error:
            lines.append(f"Last error: {error}")
        if context.state is WaitState.TIMED_OUT:
            notice = self._notice_line(row.get("notice"), plan.origin_channel_id)
            if notice:
                lines.append(notice)
        if spec.check is not None and run_line:
            lines.append(run_line)
        running = [other for other in plan.steps if other.status == "dispatched"]
        running_text = ", ".join(f"{other.label} ({other.worker_id})" for other in running) or "none"
        waiting = [other.label for other in plan.steps
                   if step.step_id in other.depends_on and other.status != "skipped"]
        actions = ["none", "add_steps", "replan"] + (["forward (to a running step)"] if running else [])
        limit = waits.limits().max_wait_seconds
        lines += ["", f"Running now: {running_text}", PLAN_VIEW,
                  f"Steps waiting for it: {', '.join(waiting) or 'none'}."]
        if context.last_open:
            lines += ["", 'This wait is the task\'s last open step: proceeding without adding steps completes the '
                          'task, and then the reply must carry "final", the task\'s final summary.']
        lines += [
            "",
            'Reply in the CHAT shape plus "wait":',
            '{"reply": "...", "action": "none", "wait": {"action": "extend", "max_wait_seconds": 86400}}',
            f'- wait "extend": wait max_wait_seconds more from now (1 to {limit}); the check goes on. '
            "Not after the user cancelled.",
            '- wait "proceed": stop waiting; the steps that depend on it start now. "resolution" (required) '
            "says why; they read it.",
            '- wait "fail": the task cannot go on; "reason" (required).',
        ]
        if self._gate_policy is GatePolicy.ALLOWED:
            lines.append('- To ask the user first, proceed and add a gate (action "replan") that the waiting '
                         "steps depend on.")
        lines += [
            '- action: as in [CHAT]. "final" as in [DECISION], when the message says proceeding without new '
            "steps completes the task.",
            f"Allowed actions: {', '.join(actions)}.",
            "Reply with the WAIT JSON.",
        ]
        return "\n".join(lines)

    def _scheduled_run_line(self) -> str | None:
        """This run's stop and the seconds left from now, only when the event read a stop time."""
        deadline = self._run_deadline
        if deadline is None:
            return None
        now = datetime.now(timezone.utc)
        remaining = max(0, int((deadline - now).total_seconds()))
        stamp = deadline.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        return (f"This scheduled run is stopped at {stamp} (its run timeout): "
                f"extend by at most {remaining} s.")

    @staticmethod
    def _wait_opening(step: PlanStep, state: WaitState) -> str:
        """The first line of a [WAIT] turn: the user cancelled it, or it timed out with or without a check."""
        wait = step.wait
        assert wait is not None
        if state is WaitState.CANCEL_REQUESTED:
            return f'[WAIT] Wait {step.label} "{wait.topic}": the user cancelled this wait from the dashboard.'
        why = ("and its check never reported ready." if wait.spec.check is not None else "and its time passed.")
        return (f'[WAIT] Wait {step.label} "{wait.topic}" timed out: '
                f"it waited {waits._duration(wait.spec.max_wait_seconds)} "
                f"(max_wait_seconds {wait.spec.max_wait_seconds}) {why}")

    @staticmethod
    def _check_line(spec: WaitSpec, row: Mapping[str, Any]) -> str:
        """How often the check ran, and what it last saw."""
        every = spec.every_seconds if spec.every_seconds is not None else effective_every(spec, waits.limits())
        check = spec.check
        if isinstance(check, waits.GithubPrCheck):
            what = f"github_pr {check.repo}#{check.number}, ready_when {check.ready_when.value}"
        elif isinstance(check, waits.CommandCheck):
            what = f"command `{check.command}`"
        else:
            what = "check"
        every_text = f", every {every} s" if every is not None else ""
        count = int(row.get("checks") or 0)
        last = _clock(row.get("last_checked_at"))
        when = f", the last at {last}" if last else ""
        result = str(row.get("last_result") or "").replace("_", " ")
        outcome = f": {result}" if result else ""
        return f"Check: {what}{every_text}; {count} checks{when}{outcome}."

    @staticmethod
    def _notice_line(notice: Any, origin_channel_id: str) -> str | None:
        """Where a timeout was told, only for a timed-out wait. A cancel says so in its first line."""
        if notice == "dashboard":
            return "The task page shows it."
        if notice == "failed":
            return "Telling the user failed. The task page shows it."
        if notice != "sent":
            return None
        channel = notify_channel(origin_channel_id)
        name = {NotifyChannel.LARK: "Lark", NotifyChannel.LARK_BOT: "Lark",
                NotifyChannel.TELEGRAM: "Telegram"}.get(channel) if channel is not None else None
        return f"The user was told in their {name} chat." if name else "The user was told."

    async def _settle_plan(self, plan: TaskPlan) -> None:
        """After a change that may have finished the last open step (a gate closed or cancelled, a wait decided):
        finish the task, or start what is ready. A failure keeps the reason already stored on the plan."""
        if plan.status not in _LIVE:
            return
        await self._blocked_conditions(plan)
        await self._report_progress(plan)
        if plan.has_failed:
            await self._fail_plan(plan, reason=plan.fail_reason)
        elif plan.is_complete:
            await self._complete_plan(plan)
        else:
            await self._dispatch_ready(plan)

    def _idle_waiting(self, plan: TaskPlan) -> bool:
        """Whether the task only waits: a gate or an open wait, and no step is in flight."""
        waiting = bool(plan.waiting_gates()) or bool(plan.open_waits())
        return waiting and not any(s.status in _IN_FLIGHT for s in plan.steps)

    async def _idle_loop(self) -> None:
        """Wake every ``GATE_IDLE_CHECK_SEC`` and post the tick ``_idle_tick`` decides on, in the message loop: a
        retry tick's event ends with the gates' messages and the waits, an idle tick stops Claude."""
        while self._running:
            try:
                await asyncio.sleep(GATE_IDLE_CHECK_SEC)
            except asyncio.CancelledError:
                return
            try:
                await self._idle_tick()
            except Exception:
                # The loop drives the gates' and the waits' automatic retries: it keeps going.
                logger.warning("planner %s: the idle check failed", self.agent_id, exc_info=True)

    @planner_budget.usage_tick
    async def _idle_tick(self) -> None:
        """Post a ``gate_retry`` tick when a gate's or a wait's failed turn is due for its retry, else an ``idle`` one
        when the task has only waited for ``GATE_IDLE_STOP_SEC`` with Claude resident. The tick keeps its name: the
        event's end delivers the waits, and there is no ``wait_retry`` event."""
        assert self._bus is not None
        plan = self._plan
        if plan is None:
            return
        now = datetime.now(timezone.utc)
        retrying = any(_retry_due(s.gate, now) for s in plan.waiting_gates() if s.gate is not None) or any(
            _wait_retry_due(s.wait, now) for s in plan.steps if s.wait is not None)
        if retrying:
            tick = "gate_retry"
        elif self._claude.started and self._idle_waiting(plan) and \
                time.monotonic() - self._last_turn_at >= GATE_IDLE_STOP_SEC:
            tick = "idle"
        else:
            return
        await self._bus.publish(MessageEnvelope.create(
            source=self.agent_address, target=self.agent_address, message_type=MessageType.SYSTEM_EVENT,
            payload={"type": tick}))

    async def _stop_idle_claude(self) -> None:
        """Stop Claude while the task only waits; the next turn resumes its session."""
        plan = self._plan
        if plan is None or not self._idle_waiting(plan) or time.monotonic() - self._last_turn_at < GATE_IDLE_STOP_SEC:
            return
        async with self._turn_lock:
            if not self._claude.started:
                return
            await self._claude.stop()
        # A gate alone keeps the sentence the gate tests require. An open wait (alone or with a gate) says the
        # task only waits.
        if plan.open_waits():
            note = "Planner Claude Code stopped while the task only waits; the next turn resumes its session"
        else:
            note = "Planner Claude Code stopped while the task waits for the user; the next turn resumes its session"
        await self._activity("phase", note, category=db_activity.ActivityCategory.PROGRESS)

    async def _dispatch_step(self, plan: TaskPlan, step: PlanStep, *, base: _RoundBase | None = None,
                             same_attempt: bool = False) -> None:
        """Start ``step``'s Worker: in the step's worktree when it has one or ``base`` gives it one (a retry after
        a merge that failed gets a new one), else in the task directory; as the current version of its role when
        it has one (the version it ran with, for the ``same_attempt`` a restart runs again)."""
        assert self._bus is not None
        if step.failure_hold is not None:
            return
        if not await self._within_budget(plan, "worker", step, same_attempt=same_attempt):
            return
        worker_id = f"worker-{uuid.uuid4().hex[:12]}"
        step.status = "dispatched"
        step.worker_id = worker_id
        step.started_at = step.started_at or datetime.now(timezone.utc)
        previous = (step.result or {}) if (step.result or {}).get("status") == "unmerged" else {}
        if previous and step.workspace is not None and \
                not await workspaces.branch_exists(step.workspace.repo_dir, str(previous.get("branch") or "")):
            previous = {}  # the user discarded the attempt's branch: nothing to bring over
        task_role: TaskRole | None = None
        if step.role is not None:
            task_role = await self._role(step.role, step.role_version if same_attempt else None)
            if task_role is None:
                await self._save(plan, step)
                await self._attempt_failed(plan, step, f"Cannot read role {step.role} of step {step.label}, which its "
                                                       "Worker runs as")
                return
            step.role_version = task_role.version
        try:
            await self._open_workspace(plan, step, base)
        except _NoWorkspace as exc:
            await self._save(plan, step)
            await self._workspace_failed(plan, step, str(exc))
            return
        if step.checks and self._execution.acceptance_checks is not AcceptanceChecksMode.OFF:
            from ..acceptance_context import capture_baseline

            baseline = await capture_baseline(
                step.workspace.work_dir if step.isolated else plan.work_dir, step.retries + 1, step.result,
                same_attempt=same_attempt, workspace_base=step.workspace.base_commit if step.isolated else None)
            step.result = {**(step.result or {}), "acceptance_baseline": baseline.row()}
        await self._save(plan, step)
        ladder_level_arg: str | None = None
        strong_profile_id: str | None = None
        if self._execution.ladder_on:
            current_level = await self._current_ladder_level(step)
            step.ladder_level = current_level
            ladder_level_arg = current_level.value
            if current_level is ladder.LadderLevel.STRONG:
                candidate = step.ladder_strong_profile_id or (step.result or {}).get("ladder_strong_profile_id")
                if isinstance(candidate, str) and candidate:
                    if await self._validate_ladder_strong_profile(candidate, project_id=plan.project_id or None):
                        strong_profile_id = candidate
                    else:
                        step.ladder_strong_profile_id = None
                if strong_profile_id is None:
                    strong_profile_id = await self._resolve_ladder_strong_profile(project_id=plan.project_id or None)
                    step.ladder_strong_profile_id = strong_profile_id
        dispatch_kwargs: dict[str, Any] = {"trigger": step.attempt_trigger, "same_attempt": same_attempt}
        if ladder_level_arg is not None:
            dispatch_kwargs["ladder_level"] = ladder_level_arg
        step.attempt_id = await attempts.dispatch_attempt(
            self._task_id, step.step_id, step.label, **dispatch_kwargs)
        step.attempt_loaded = True
        step.attempt_trigger = None
        if step.consult is not None:
            await attempts.link_advice(step.attempt_id, step.consult)
        strong_tag = (f" [ladder_strong={self._execution.ladder_strong_profile_name or strong_profile_id}]"
                      if strong_profile_id else "")
        await self._activity("phase", f"Worker dispatched{f' as {task_role.label}' if task_role else ''}{strong_tag}: "
                                      f"{step.instruction[:80]}", worker=worker_id, category=db_activity.ActivityCategory.PROGRESS)
        if self._is_verification(step):
            await self._report_progress(plan, phase=Phase.VERIFICATION_STARTED,
                                        data={"step": step.label, "attempt": step.retries + 1})
        context: dict[str, Any] = {"work_dir": plan.work_dir}
        if step.isolated and step.workspace is not None:
            context = {"work_dir": step.workspace.work_dir, "workspace": step.workspace.context()}
            if previous:
                context["workspace"].update(previous_branch=previous.get("branch"),
                                            previous_error=previous.get("merge_error"),
                                            previous_files=list(previous.get("merge_files") or [])[:20])

        await self._bus.publish(MessageEnvelope.create(
            source=self.agent_address,
            target=worker_address(worker_id),
            message_type=MessageType.WORK_ITEM,
            payload={
                "task_id": step.step_id,
                "parent_task_id": self._task_id,
                "plan_id": plan.plan_id,
                "step_index": step.index,
                # The Worker's task section: the task and its supplements, then this step and its retry feedback.
                "requirement": plan.requirement,
                "supplements": journal.supplement_texts(plan.journal, fence=self._fence),
                "step_key": step.label,
                "instruction": step.instruction,
                "target_files": step.target_files,
                "validation_commands": step.validation_commands,
                "acceptance_criteria": step.acceptance_criteria,
                "feedback": list(step.feedback),
                "attempt": step.retries + 1,
                "attempt_id": step.attempt_id,
                **({"failure_retry": step.failure_retry, "recovery": True} if step.failure_retry else {}),
                **({"verification": True} if self._is_verification(step) else {}),
                # Its first user turn: what the steps it depends on reported, and the task journal's findings.
                "dependencies": self._dependency_reports(plan, step),
                "findings": journal.worker_section(plan.journal, step.depends_on),
                "context": context,
                # The version of the role its Worker runs as, when it has one.
                **({"task_role": task_role.payload()} if task_role is not None else {}),
                # The consult of the advisor this attempt follows: its record names it (the advice is in its feedback).
                **({"advisor_consult": step.consult} if step.consult is not None else {}),
                # Escalation ladder strong-profile override (populated only when ladder is on and at strong level).
                **({"ladder_profile_id": strong_profile_id} if strong_profile_id else {}),
            },
            correlation_id=plan.correlation_id,
            metadata={"origin_channel_id": plan.origin_channel_id},
        ))
        step.consult = None  # this attempt's only

    @staticmethod
    def _dependency_reports(plan: TaskPlan, step: PlanStep) -> list[dict[str, Any]]:
        """What the steps ``step`` depends on reported, for its Worker."""
        reports = []
        for dependency in (plan.step(step_id) for step_id in step.depends_on):
            if dependency is None or not dependency.result:
                continue
            changed = dependency.result.get("changed_files")
            reports.append({
                "step": dependency.label,
                "summary": _clip(dependency.result.get("summary"), 1000),
                "changed_files": [str(path) for path in changed][:50] if isinstance(changed, dict) else [],
            })
        return reports

    # --- Step workspaces (a project with step_workspaces = worktree) ---

    async def _plan_round(self, plan: TaskPlan, ready: list[PlanStep], record: decisions.Dispatch | None = None,
                          ) -> tuple[list[PlanStep], _RoundBase | None]:
        """Which of the ready steps start now (``workspaces.plan_round``), and where the new worktrees among them
        start (None: none of them needs one); ``record`` gets what decided it."""
        repo = await self._task_repo(plan)
        in_flight, isolated = [s.isolated for s in plan.steps if s.status in _IN_FLIGHT], [s.isolated for s in ready]
        decided = workspaces.plan_round(in_flight=in_flight, ready=isolated, repo=repo)
        if record is not None:
            record.round(in_flight, isolated, repo, decided)
        if decided.note and decided.note != self._round_note:
            await self._activity("phase", decided.note[:500], category=db_activity.ActivityCategory.PROGRESS)
        self._round_note = decided.note
        ready = ready[: decided.start]
        if not decided.isolate or not ready or not isinstance(repo, Repo):
            return ready, None
        if all(s.workspace is not None and s.workspace.state is StepWorkspaceState.ACTIVE for s in ready):
            return ready, None  # they carry on in their worktrees
        return ready, await self._round_base(repo)

    async def _task_repo(self, plan: TaskPlan) -> Repo | Unusable:
        """The task directory as step workspaces see it now; the first time it can have them, where its branch
        starts is recorded (undoing the task's commits goes back there)."""
        repo = await workspaces.inspect(plan.work_dir)
        if isinstance(repo, Repo) and not plan.start_commit:
            plan.start_branch, plan.start_commit = repo.branch, repo.head
            await self._save(plan, plan_row=True)
            await self._activity("phase", f"Step workspaces: the task starts with {workspaces.short_branch(repo.branch)} "
                                          f"at {repo.head[:12]}; `git reset {repo.head[:12]}` in the task directory "
                                          "undoes the commits the task adds", category=db_activity.ActivityCategory.PROGRESS)
        return repo

    async def _round_base(self, repo: Repo) -> _RoundBase:
        """The commit a round's new worktrees start from: the branch's tip, after a checkpoint commit of the task
        directory's pending changes when it has any."""
        try:
            commit, files = await workspaces.checkpoint(repo, task_id=self._task_id)
        except workspaces.GitError as exc:
            return _RoundBase(error=f"cannot commit the task directory's pending changes as a checkpoint: {exc}")
        if files:
            await self._activity("phase", f"Checkpoint {commit[:12]} on {workspaces.short_branch(repo.branch)}: "
                                          f"{files} pending file(s) of the task directory committed for the steps "
                                          "that start now", category=db_activity.ActivityCategory.PROGRESS)
        return _RoundBase(repo=repo, commit=commit, checkpoint=bool(files))

    async def _open_workspace(self, plan: TaskPlan, step: PlanStep, base: _RoundBase | None) -> None:
        """Give ``step`` its worktree: the one it works in, or a new one from ``base`` (a retry after a merge that
        failed or a late review gets one from the branch as it is now; an unmerged branch stays for its commits).
        Nothing for a step that works in the task directory. Raises ``_NoWorkspace``."""
        current = step.workspace
        if current is not None and current.state is StepWorkspaceState.ACTIVE:
            try:
                await workspaces.ensure_worktree(current)
            except workspaces.GitError as exc:
                raise _NoWorkspace(str(exc)) from None
            return
        if current is not None and current.state in (StepWorkspaceState.UNMERGED, StepWorkspaceState.MERGED):
            if current.state is StepWorkspaceState.UNMERGED:
                step.workspace = await self._discard(current, keep_branch=True)
            else:
                # A late blocker can reopen merged work. Keep its historical state, but never reuse
                # its frozen result or checkout for the next attempt; the commits are already on target.
                step.workspace = await self._remove_workspace(current)
            if base is None:
                repo = await self._task_repo(plan)
                base = await self._round_base(repo) if isinstance(repo, Repo) else _RoundBase(error=repo.reason)
        elif base is None:
            return
        if base.error or base.repo is None:
            raise _NoWorkspace(base.error)
        try:
            workspace = workspaces.new_workspace(
                base.repo, runtime_root=self._runtime_root, workspace_id=await db_step_workspaces.next_id(),
                task_id=self._task_id, step_id=step.step_id, step_key=step.label, base=base.commit,
                checkpointed=base.checkpoint)
            await db_step_workspaces.save(workspace.row())
        except Exception as exc:
            raise _NoWorkspace(f"cannot record its workspace: {exc}") from None
        step.workspace = workspace
        try:
            await workspaces.ensure_worktree(workspace)
        except workspaces.GitError as exc:
            step.workspace = await self._discard(workspace)
            raise _NoWorkspace(str(exc)) from None
        skipped: list[str] = []
        if self._execution.link_paths:
            workspace, skipped = workspaces.link(workspace, self._execution.link_paths)
            step.workspace = workspace
            await self._save_workspace(workspace)
        linked = f"; linked to the task directory's: {', '.join(workspace.links)}" if workspace.links else ""
        await self._activity("phase", f"Step {step.label} works in a worktree of its own: branch {workspace.branch}, "
                                      f"from {workspace.target} at {workspace.base_commit[:12]}{linked}"[:500],
                             worker=step.worker_id, category=db_activity.ActivityCategory.PROGRESS)
        if skipped:
            await self._activity("phase", f"Step {step.label}'s worktree did not link {'; '.join(skipped)}"[:500],
                                 worker=step.worker_id, category=db_activity.ActivityCategory.PROGRESS)

    async def _workspace_failed(self, plan: TaskPlan, step: PlanStep, problem: str) -> None:
        """A step that needed a worktree got none: the attempt failed, and the Planner decides what follows."""
        await self._attempt_failed(plan, step, f"Cannot create a worktree for step {step.label}: {problem}")

    async def _attempt_failed(self, plan: TaskPlan, step: PlanStep, error: str) -> None:
        """A step's attempt could not start (``error`` says why): it failed, and the Planner decides what follows."""
        # A verification that never launched is an infrastructure failure: it stays retryable, it does not open
        # the repair-and-reverification contract.
        result = {"status": "failed", "error": error,
                  **({"failure": "verification_unavailable"} if self._is_verification(step) else {})}
        step.result = _preserve_step_metadata(step.result, result)
        await self._activity("error", result["error"][:500], worker=step.worker_id, category=db_activity.ActivityCategory.STEP_FAILED)
        context = DecisionContext(step=step.label, result=ResultKind.WORK, succeeded=False,
                                  review_required=self._needs_review(step), retries=step.retries,
                                  max_retries=self._execution.step_retries)
        await self._decide(plan, step, context, self._work_report(step, result))

    async def _merged(self, plan: TaskPlan, step: PlanStep, *, decide: bool = True) -> bool:
        """Merge the worktree of ``step``, just accepted, into the task directory's branch; True when it has
        none or the merge landed. A merge that failed leaves the task directory as it was and goes to the
        Planner's decision instead (False); without ``decide`` it only leaves the step's result unmerged."""
        current = step.workspace
        if current is None or current.state not in (StepWorkspaceState.ACTIVE, StepWorkspaceState.MERGING):
            return True
        if not await acceptance_decisions.resume_merge(self, plan, step, decide=decide):
            return False
        outcome = await workspaces.merge(current, step_key=step.label, title=_clip(step.instruction, 72),
                                         save=self._save_workspace)
        merged = step.workspace = outcome.workspace
        if outcome.leftovers:
            await self._activity("phase", f"Step {step.label} left changes uncommitted: committed on its branch as "
                                          f"{outcome.leftovers[:12]}", category=db_activity.ActivityCategory.PROGRESS)
        if outcome.replaced_links:
            replaced = ", ".join(outcome.replaced_links)
            await self._activity("phase", f"Step {step.label} replaced links to the task directory with files of its "
                                          f"own, which are part of its result: {replaced}"[:500], category=db_activity.ActivityCategory.PROGRESS)
        if merged.state is not StepWorkspaceState.MERGED:
            await self._merge_failed(plan, step, outcome, decide=decide)
            return False
        if merged.merge_commit and outcome.files:
            note = f"Step {step.label} merged into {merged.target} as {merged.merge_commit[:12]}: " \
                   f"{len(outcome.files)} file(s)"
        elif merged.merge_commit:
            note = f"Step {step.label} merged into {merged.target} as {merged.merge_commit[:12]}"
        else:
            note = f"Step {step.label} changed nothing to merge into {merged.target}"
        await self._activity("phase", note, category=db_activity.ActivityCategory.PROGRESS)
        if not any(s.reviews == step.step_id and s.status not in ("verified", "skipped") for s in plan.steps):
            step.workspace = await self._remove_workspace(merged)  # no reviewer still uses it
        return True

    async def _merge_failed(self, plan: TaskPlan, step: PlanStep, outcome: MergeResult, *, decide: bool = True) -> None:
        failed = outcome.workspace
        assert failed.merge_error is not None
        error = (f"Step {step.label} was accepted, but its branch could not be merged into "
                 f"{reported_files.prompt_name(failed.target)} ({failed.merge_error.value}): {failed.detail}")
        step.result = {**(step.result or {}), "status": "unmerged", "error": error,
                       "merge_error": failed.merge_error.value, "merge_files": list(outcome.files[:50]),
                       "branch": failed.branch}
        await self._activity("error", error[:500], worker=step.worker_id, category=db_activity.ActivityCategory.STEP_FAILED)
        if not decide:
            return
        context = DecisionContext(step=step.label, result=ResultKind.WORK, succeeded=False,
                                  review_required=self._needs_review(step), retries=step.retries,
                                  max_retries=self._execution.step_retries)
        await self._decide(plan, step, context, self._merge_report(step, failed, outcome.files),
                           record_verification=False)

    @staticmethod
    def _merge_report(step: PlanStep, failed: StepWorkspace, files: Sequence[str]) -> list[str]:
        assert failed.merge_error is not None
        lines = [
            f"Step {step.label} was accepted, but Looper could not merge its branch {reported_files.prompt_name(failed.branch)} into "
            f"{reported_files.prompt_name(failed.target)} in the task directory:",
            f"- why: {_MERGE_REASONS[failed.merge_error]} ({failed.merge_error.value})",
            f"- detail: {_clip(failed.detail, 500)}",
        ]
        if files:
            lines.append(f"- files: {', '.join(reported_files.prompt_name(f) for f in files[:20])}" + (f" (+{len(files) - 20} more)" if len(files) > 20 else ""))
        lines.append(f"The task directory is as it was before the merge. A retry starts from {reported_files.prompt_name(failed.target)} as it is "
                     f"now, and its Worker is told the previous attempt's branch {reported_files.prompt_name(failed.branch)} to bring the work over.")
        return lines

    async def _finish_merge(self, plan: TaskPlan, step: PlanStep) -> None:
        """Finish the merge of an accepted step that a restart cut off, then settle the step."""
        if await self._merged(plan, step):
            step.status = "verified"
            await self._step_settled(plan, step)

    async def _drop_workspace(self, step: PlanStep) -> None:
        """A step dropped from the plan: its worktree and branch go with it."""
        if self._plan is not None and step.accept_when is not None:
            await self._reset_reviews(self._plan, step, drop=True)
        if step.isolated and step.workspace is not None:
            step.workspace = await self._discard(step.workspace)

    async def _discard(self, workspace: StepWorkspace, *, keep_branch: bool = False) -> StepWorkspace:
        """Drop a workspace without merging it: its directory goes, and its branch unless ``keep_branch``."""
        if StepWorkspaceState.DISCARDED in workspaces.ALLOWED_TRANSITIONS[workspace.state]:
            workspace = workspace.moved(StepWorkspaceState.DISCARDED)
        return await self._remove_workspace(workspace, keep_branch=keep_branch)

    async def _remove_workspace(self, workspace: StepWorkspace, *, keep_branch: bool = False) -> StepWorkspace:
        try:
            workspace = await workspaces.remove(workspace, keep_branch=keep_branch)
        except workspaces.GitError:
            logger.warning("planner %s cannot remove the worktree %s", self.agent_id, workspace.path, exc_info=True)
        await self._save_workspace(workspace)
        return workspace

    async def _remove_workspaces(self) -> None:
        """Remove every worktree and step branch the task still has (it completed)."""
        try:
            removed = await workspaces.remove_task(self._task_id)
        except Exception as exc:
            logger.warning("planner %s cannot remove its step worktrees", self.agent_id, exc_info=True)
            await self._activity("error", f"Warning: the task's step worktrees were not all removed: {exc}"[:500], category=db_activity.ActivityCategory.PROGRESS)
            return
        if removed:
            await self._activity("phase", f"Removed the task's {removed} step worktree(s) and their branches", category=db_activity.ActivityCategory.PROGRESS)

    async def _save_workspace(self, workspace: StepWorkspace) -> None:
        """Write a workspace's row; a failed write is logged, and only a restart would miss it."""
        try:
            await db_step_workspaces.save(workspace.row())
        except Exception:
            logger.exception("failed to save step workspace %s of task %s", workspace.id, self._task_id)

    # --- Results and decisions ---

    async def _handle_engine_result(self, plan: TaskPlan, unit: PlanStep, envelope: MessageEnvelope, *,
                                    review: bool) -> bool:
        """Handle a current execution before its result becomes a review verdict or decision.

        The caller has already rejected stale sources. A panel seat shares the
        work step's counter, but retains its own dispatch identity and snapshot.
        """
        from .. import failure_handling, failures

        network = (envelope.payload.get('engine_run') or {}).get('network_unavailable')
        if network is not None and await self._pause_network(network.get('endpoint'), kind='step'):
            if review:
                if unit.reviews:
                    await self._dispatch_review(plan, unit, same_attempt=True)
                else:
                    await self._spawn_reviewer(plan, unit, same_attempt=True)
            else:
                unit.status = 'pending'
                await self._save(plan, unit)
                await self._dispatch_step(plan, unit, same_attempt=True)
            return True
        if await failures.typing_mode() is not failures.FailureTyping.ACT:
            return False
        result = envelope.payload
        if result.get("prompt_blocked") or result.get("refused"):
            return False
        signal = result.get("engine_run") or {}
        unit.failure_retry = None
        if signal.get("quota_exhausted"):
            await self._fail_plan(plan, reason="Scheduled task exhausted its quota wait deadline",
                                  fail_kind=FailKind.QUOTA_EXHAUSTED, model_closeout=False)
            return True
        outcome = signal.get("outcome")
        scope = plan.step(unit.reviews) if unit.reviews else unit
        if scope is None:
            return False
        target = {"kind": "panel" if unit.reviews else "reviewer" if review else "worker",
                  "unit_step_id": unit.step_id, "source": envelope.source.agent_id,
                  "unit_label": unit.label,
                  "role_name": unit.role or "builtin", "role_version": unit.role_version,
                  "review_stage": unit.review_stage.value if unit.review_stage else None,
                  "review_position": unit.review_position, "round": scope.retries}
        if review and (item := self._reviewing_role(unit)) is not None:
            target.update(role_name=item.role, role_version=item.version)
        service = failure_handling.get_service()
        handling = None
        try:
            identity = dict(task_id=self._task_id, step_id=scope.step_id, run_id=envelope.source.agent_id,
                            attempt=await self._attempt(scope), role="reviewer" if review else "worker",
                            target=target, record_id=signal.get("record_id"))
            if outcome in ("completed", "passed", "not_passed"):
                await service.note_success(**identity, outcome=outcome)
                if outcome != "not_passed":
                    scope.failure_history.clear()
                return False
            found = signal.get("failure") or {}
            failure = failures.Failure(failures.FailureCause(found.get("cause", "unknown")),
                failures.Signal(found.get("signal", "typed")),
                datetime.fromisoformat(found["resets_at"]) if found.get("resets_at") else None)
            handling = await service.handle_step_result(**identity, failure=failure,
                provider_id=signal.get("provider_id"), result=result)
            if handling.action in ("duplicate", "ignored"):
                return True
            if handling.hold is not None:
                scope.failure_hold = dict(handling.hold)
                unit.failure_hold = dict(handling.hold)
            await self._read_failure_journal(plan)
            if handling.action == "hold":
                if not review:
                    unit.result = result
                unit.status = "pending"
                await self._save(plan, unit)
                await self._activity("phase", f"Step {scope.label} waits: {failure.cls.value} ({failure.cause.value})",
                                     worker=envelope.source.agent_id, category=db_activity.ActivityCategory.PROGRESS)
                await self._report_progress(plan)
                await self._dispatch_ready(plan)
                return True
            try:
                scope.failure_history = await service.continuous_failures(self._task_id, scope.step_id)
            except Exception:
                scope.failure_history = []  # _decide retries the read and reports unavailable history explicitly
                logger.exception("Failure history unavailable for task %s step %s; retaining the decision path",
                                 self._task_id, scope.step_id)
            if review and handling.action in ("planner", "breaker"):
                # Running failures must never become panel votes or advance advisory roles.
                if unit.reviews:
                    unit.result, unit.status = result, "pending"
                    await self._save(plan, unit)
                scope.result = {**(scope.result or {}), "verify_passed": False,
                                "verify_summary": result.get("summary") or result.get("error") or
                                                  "Review execution did not complete"}
                context = DecisionContext(scope.label, ResultKind.REVIEW, False, True,
                                          scope.retries, self._execution.step_retries)
                await self._decide(plan, scope, context, self._review_report(scope, result))
                return True
            return False
        except Exception:
            logger.exception("failure routing unavailable for task %s step %s run %s; using the decision path",
                             self._task_id, scope.step_id, envelope.source.agent_id)
            if handling is not None and handling.hold is not None:
                await self._activity("error", "Failure hold is saved; recovery notification is unavailable", category=db_activity.ActivityCategory.PROGRESS)
                return True
            await self._activity("error", "Failure recovery is unavailable; the Planner will handle the result", category=db_activity.ActivityCategory.PROGRESS)
            return False

    async def _read_failure_journal(self, plan: TaskPlan) -> None:
        from ...db import journal as db_journal

        try:
            plan.journal = [JournalEntry.from_row(row) for row in await db_journal.list_entries(self._task_id)]
        except Exception:
            logger.exception("Cannot reload failure journal for task %s; retaining the saved context", self._task_id)

    async def _restore_failure_holds(self, plan: TaskPlan) -> None:
        from .. import failure_handling
        from ...db import step_failures

        for unit in plan.steps:
            unit.failure_hold = None
        for hold in await step_failures.list_holds(self._task_id):
            scope = plan.step(hold["step_id"])
            if scope is not None:
                scope.failure_hold = dict(hold)
            for item in hold.get("targets") or [hold.get("target") or {}]:
                target = item.get("target", item)
                unit = plan.step(target.get("unit_step_id", hold["step_id"]))
                if unit is not None:
                    unit.failure_hold = dict(hold)
        # A release is durable until this actor applies it. Pending reviewer
        # recoveries must not fall into the ordinary pending Worker dispatch.
        for pending in await step_failures.pending_releases(self._task_id):
            payload = pending["payload"]
            scope = plan.step(payload["step_id"])
            if scope is not None and scope.failure_hold is None:
                scope.failure_hold = {"kind": "recovery", "failure_id": payload["failure_id"]}
            for item in payload.get("targets") or []:
                target = item.get("target", item)
                unit = plan.step(target.get("unit_step_id", payload["step_id"]))
                if unit is not None and unit.failure_hold is None:
                    unit.failure_hold = {"kind": "recovery", "failure_id": payload["failure_id"]}
        await failure_handling.get_service().restore_task(self._task_id)

    async def _failure_hold_event(self, plan: TaskPlan, payload: Mapping[str, Any]) -> None:
        from .. import failure_handling, failures
        from ...db import step_failures

        if plan.status not in _LIVE:
            return
        task = await db_tasks.get_task(self._task_id)
        if task is None or task["status"] not in db_tasks.ACTIVE_STATUSES or task.get("completed_at") is not None:
            await failure_handling.get_service().ack_release(payload["failure_id"])
            return
        scope = plan.step(str(payload.get("step_id") or ""))
        if scope is None:
            await failure_handling.get_service().ack_release(payload["failure_id"])
            return
        # A stale wake cannot release or redispatch a more recent failure.
        holds = await step_failures.list_holds(self._task_id)
        if any(h["step_id"] == scope.step_id for h in holds):
            if all(h["failure_id"] != payload.get("failure_id") for h in holds if h["step_id"] == scope.step_id):
                await failure_handling.get_service().ack_release(payload["failure_id"])
            return
        active = await failures.typing_mode() is failures.FailureTyping.ACT
        if payload.get("quota_exhausted") and active:
            await self._fail_plan(plan, reason="Scheduled task exhausted its quota wait deadline",
                                  fail_kind=FailKind.QUOTA_EXHAUSTED, model_closeout=False)
            await failure_handling.get_service().ack_release(payload["failure_id"])
            return
        action = str(payload.get("action") or "retry")
        await self._read_failure_journal(plan)
        scope.failure_hold = None
        deferred = False
        for item in payload.get("targets") or [payload.get("target") or {}]:
            target = item.get("target", item)
            unit = plan.step(target.get("unit_step_id", scope.step_id))
            if unit is None or unit.status in ("verified", "skipped", "failed"):
                continue
            source = unit.reviewer_id if target.get("kind") in ("reviewer", "panel") else unit.worker_id
            if target.get("source") and source != target["source"]:
                continue
            unit.failure_hold = None
            result = item.get("result", payload.get("result") or {})
            if action == "retry" and active:
                unit.failure_retry = ({"class": item["failure_class"], "cause": item["failure_cause"]}
                    if item.get("failure_cause") else payload.get("failure") or
                    {"class": payload.get("kind"), "cause": payload.get("cause")})
                if target.get("kind") == "panel":
                    await self._dispatch_review(plan, unit, same_attempt=True)
                elif target.get("kind") == "reviewer":
                    unit.status = "completed"
                    if target.get("review_stage"):
                        unit.review_stage = ReviewStage(target["review_stage"])
                    unit.review_position = target.get("review_position")
                    await self._spawn_reviewer(plan, unit, same_attempt=True)
                else:
                    await self._dispatch_step(plan, unit, same_attempt=True)
                current = unit.reviewer_id if target.get("kind") in ("reviewer", "panel") else unit.worker_id
                if current == source and plan.status in _LIVE:
                    # A cost or acceptance hold can refuse the dispatch. Keep its
                    # exact target durable until that independent wait is released.
                    scope.failure_hold = unit.failure_hold = {"kind": "recovery", "failure_id": payload["failure_id"]}
                    deferred = True
            else:
                scope.failure_history = await failure_handling.get_service().continuous_failures(self._task_id, scope.step_id)
                review = target.get("kind") in ("reviewer", "panel")
                if review:
                    scope.result = {**(scope.result or {}), "verify_passed": False,
                                    "verify_summary": result.get("summary") or result.get("error")}
                else:
                    scope.result = result
                context = DecisionContext(scope.label, ResultKind.REVIEW if review else ResultKind.WORK, False,
                    self._needs_review(scope), scope.retries, self._execution.step_retries)
                await self._decide(plan, scope, context,
                    self._review_report(scope, result) if review else self._work_report(scope, result))
                break  # all failures in this step are represented in this single decision
        await self._report_progress(plan)
        if payload.get("failure_id") is not None and not deferred:
            await failure_handling.get_service().ack_release(payload["failure_id"])

    async def _attempt(self, step: PlanStep) -> int | None:
        if not step.attempt_loaded:
            step.attempt_id = await attempts.resolve_attempt(self._task_id, step.label)
            step.attempt_loaded = True
        return step.attempt_id

    async def _record_profile_fallbacks(self, plan: TaskPlan, role: str, changes: Sequence[Mapping[str, Any]],
                                       step: PlanStep | None = None) -> None:
        entries = [JournalEntry(step.step_id if step else "", step.label if step else "",
                    json.dumps({"role": role, "step": step.label if step else "", **change}, ensure_ascii=False),
                    kind=JournalKind.PROFILE_FALLBACK) for change in changes]
        if entries:
            await self._save(plan, entries=entries)

    async def _handle_work_result(self, envelope: MessageEnvelope) -> None:
        result = envelope.payload
        plan = self._plan
        if not plan or plan.status not in ("executing", "verifying"):
            return
        step = plan.step(result.get("task_id", ""))
        if step is None or step.status != "dispatched" or envelope.source.agent_id != step.worker_id:
            logger.info("planner %s ignores a result that is not for a running step", self.agent_id)
            return

        if "engine_run" in result and await self._handle_engine_result(plan, step, envelope, review=False):
            return

        await self._record_profile_fallbacks(plan, step.role or "worker", _fallback_changes(result), step)
        if step.checks and (self._execution.acceptance_checks is not AcceptanceChecksMode.OFF
                            or (step.result or {}).get("acceptance")):
            from ..acceptance_context import worker_result

            result = worker_result(result, step.result, step.retries + 1)
        step.result = _preserve_step_metadata(step.result, result)
        missed = result.get("missed_input")
        if isinstance(missed, list):
            step.missed_messages.extend(text for text in missed if isinstance(text, str))
        blocked = result.get("prompt_blocked")
        succeeded = result.get("status") == "completed"
        summary = str(result.get("summary") or result.get("error") or result.get("status") or "")
        activity_kind = "text" if succeeded else "error"
        activity_summary = summary[:200] if succeeded else _clip_ends(summary, 200)
        receipt_id = result.get("receipt_id") if isinstance(result.get("receipt_id"), str) else None
        applied_via_receipt = False
        if receipt_id:
            from .. import step_receipts
            from ...db.connection import PoolNotInitializedError
            from ...db.step_result_receipts import ApplyOutcome

            if await step_receipts.is_enabled():
                prev_status = step.status
                step.status = "failed" if blocked else "deciding"

                async def _apply_work_tx(conn, _receipt):
                    await db_plans.write(conn, self._task_id, steps=[_step_row(step)])
                    await db_activity.insert_activity(
                        task_id=self._task_id,
                        worker=step.worker_id or self.agent_id,
                        kind=activity_kind,
                        category=db_activity.ActivityCategory.PROGRESS,
                        summary=activity_summary,
                        pool=conn,
                    )

                try:
                    outcome, _ = await step_receipts.apply_receipt_atomically(
                        receipt_id,
                        epoch=0,
                        apply_fn=_apply_work_tx,
                    )
                except PoolNotInitializedError:
                    step.status = prev_status
                except Exception:
                    step.status = prev_status
                    raise
                else:
                    if outcome in (ApplyOutcome.ALREADY_APPLIED, ApplyOutcome.REJECTED):
                        step.status = prev_status
                        logger.info(
                            "planner %s skipped %s work receipt %s for step %s",
                            self.agent_id, outcome.value, receipt_id, step.step_id,
                        )
                        return
                    if outcome is ApplyOutcome.APPLIED:
                        applied_via_receipt = True
                    else:
                        step.status = prev_status

        if blocked:
            if not applied_via_receipt:
                step.status = "failed"
                await self._save(plan, step)
            raise TurnBlocked(**blocked)
        await self._capture_project_learnings(plan, step, result.get("learnings"), "Worker")
        if not applied_via_receipt:
            await self._activity(
                activity_kind,
                activity_summary,
                worker=step.worker_id,
                category=db_activity.ActivityCategory.PROGRESS,
            )
        context = DecisionContext(
            step=step.label, result=ResultKind.WORK, succeeded=succeeded,
            review_required=self._needs_review(step), retries=step.retries,
            max_retries=self._execution.step_retries,
        )
        await self._decide(plan, step, context, self._work_report(step, result))

    async def _spawn_reviewer(self, plan: TaskPlan, step: PlanStep, *, same_attempt: bool = False) -> None:
        """Start the review ``step`` waits for (``review_stage``): the built-in Reviewer's, or that of its review
        role at ``review_position`` (the version it ran with, for the ``same_attempt`` a restart runs again)."""
        assert self._bus is not None
        if step.failure_hold is not None:
            return
        if not await self._within_budget(plan, "reviewer", step, same_attempt=same_attempt):
            return
        evidence = await acceptance_decisions.reviewer_payload(self, plan, step)
        if evidence is None:
            return
        task_role: TaskRole | None = None
        if (item := self._reviewing_role(step)) is not None:
            task_role = await self._role(item.role, item.version if same_attempt else None)
            if task_role is None:
                step.reviewer_id = None
                await self._role_review_done(plan, step, item, {
                    "passed": False, "summary": (problem := f"Cannot read role {item.role}, which reviews step "
                                                           f"{step.label}"), "findings": [problem], "learnings": []}, ran=False)
                return
            item.version = task_role.version
        elif step.review_stage is None:
            step.review_stage = ReviewStage.BUILTIN
        reviewer_id = f"reviewer-{uuid.uuid4().hex[:12]}"
        step.reviewer_id = reviewer_id
        await self._save(plan, step)
        await self._activity("phase", f"Reviewer dispatched for step {step.index + 1} ({step.label})"
                                      + (f" as {task_role.label}" if task_role else ""), worker=reviewer_id, category=db_activity.ActivityCategory.PROGRESS)
        context: dict[str, Any] = {"work_dir": plan.work_dir}
        if step.isolated and step.workspace is not None:
            # It reviews the step's own result, in the step's worktree.
            context = {"work_dir": step.workspace.work_dir, "workspace": step.workspace.context()}

        await self._bus.publish(MessageEnvelope.create(
            source=self.agent_address,
            target=worker_address(reviewer_id),
            message_type=MessageType.VERIFY_REQUEST,
            payload={
                "task_id": step.step_id,
                "parent_task_id": self._task_id,
                "plan_id": plan.plan_id,
                "requirement": plan.requirement,
                "supplements": journal.supplement_texts(plan.journal, fence=self._fence),
                "step_key": step.label,
                "instruction": step.instruction,
                "work_result": step.result or {},
                **evidence,
                "attempt_id": await self._attempt(step),
                **({"failure_retry": step.failure_retry, "recovery": True} if step.failure_retry else {}),
                "acceptance_criteria": step.acceptance_criteria,
                # The notes the step was retried with: the Planner's changes to it, which its Worker had too.
                **({"feedback": list(step.feedback)} if step.feedback else {}),
                "context": context,
                # The version of the review role that reviews the step now, when that is the review it waits for.
                **({"task_role": task_role.payload()} if task_role is not None else {}),
            },
            correlation_id=plan.correlation_id,
            metadata={"origin_channel_id": plan.origin_channel_id},
        ))

    @staticmethod
    def _accept_state(plan: TaskPlan, step: PlanStep) -> State:
        from .review_panel import state
        return state(plan, step)

    def _panel_decision(self, text: str, plan: TaskPlan, step: PlanStep, context: DecisionContext,
                        view: PlanView) -> DecisionReply:
        from .planner_protocol import extract_reply
        from .review_adjudication import adjudicate, required_downgrades
        from .review_panel import state
        data = extract_reply(text)
        verification = (self._workflow or {}).get("verification") or {}
        if self._panel_on and step.role == verification.get("role", "") and data.get("decision") == "review":
            raise ProtocolError("verification steps are not reviewed")
        offered = self._offers_adjudicated_accept(plan, step, context)
        enabled = bool((self._workflow or {}).get("adjudication")) and context.result is ResultKind.REVIEW
        if "adjudications" in data and enabled and step.accept_when is not None:
            results = adjudicate(plan, step, data["adjudications"])
            context = replace(context, succeeded=state(plan, step, results) is State.SATISFIED)
        if offered and not context.succeeded:
            context = replace(context, adjudication_findings=required_downgrades(plan, step) or ())
        return parse_decision(text, context, view, adjudications=enabled and step.accept_when is not None,
                              lessons_enabled=self._lessons_enabled)

    async def _dispatch_review(self, plan: TaskPlan, step: PlanStep, *, same_attempt: bool = False) -> None:
        if step.failure_hold is not None:
            return
        if not await self._within_budget(plan, "reviewer", step, same_attempt=same_attempt):
            return
        target = plan.step(step.reviews)
        # A run that could not be adopted is no longer dispatched. A checkout gate may
        # defer its replacement; leave it pending so closing that gate can dispatch it.
        step.status, step.worker_id, step.reviewer_id = "pending", None, None
        await self._save(plan, step)
        if not await self._prepare_panel_review(plan, target):
            return
        evidence = await acceptance_decisions.reviewer_payload(self, plan, target)
        if evidence is None:
            return
        context = {"work_dir": plan.work_dir}
        head = target.workspace.result_commit if target.workspace is not None else (target.result or {}).get("head")
        if head:
            # Each seat keeps its own checkout of the round's immutable snapshot.
            try:
                repo = await workspaces.inspect(plan.work_dir)
                base = _RoundBase(repo=repo, commit=head) if isinstance(repo, Repo) else _RoundBase(error=repo.reason)
                if not isinstance(repo, Repo):
                    raise _NoWorkspace(repo.reason)
                await self._open_workspace(plan, step, base)
            except (workspaces.GitError, _NoWorkspace) as exc:
                await self._review_workspace_gate(plan, target, str(exc))
                return
            context = {"work_dir": step.workspace.work_dir}
            if target.workspace is not None:
                context["workspace"] = {**step.workspace.context(), "base_commit": target.workspace.base_commit}
        role = await self._role(step.role, step.role_version if same_attempt else None) if step.role else None
        step.role_version = role.version if role else None
        step.reviewer_id = f"reviewer-{uuid.uuid4().hex[:12]}"
        step.worker_id = step.reviewer_id  # ordinary in-flight tracking and restart adoption
        step.status = "dispatched"
        step.started_at = step.started_at or datetime.now(timezone.utc)
        await self._save(plan, step)
        await self._activity("phase", f"Review {step.label} dispatched", worker=step.reviewer_id, category=db_activity.ActivityCategory.PROGRESS)
        if step.role and role is None:
            await self._review_done(plan, step, {"passed": False, "findings": [
                {"severity": "blocking", "where": "", "text": f"Cannot read role {step.role}"}]}, ran=False)
            return
        await self._bus.publish(MessageEnvelope.create(
            source=self.agent_address, target=worker_address(step.reviewer_id), message_type=MessageType.VERIFY_REQUEST,
            payload={**evidence, "task_id": step.step_id, "parent_task_id": self._task_id, "plan_id": plan.plan_id,
                     "requirement": plan.requirement, "supplements": journal.supplement_texts(plan.journal, fence=self._fence),
                     "step_key": target.label, "instruction": target.instruction,
                     "work_result": target.result or {}, "acceptance_criteria": target.acceptance_criteria,
                     "attempt_id": await self._attempt(target),
                     **({"failure_retry": step.failure_retry, "recovery": True} if step.failure_retry else {}),
                     **({"feedback": list(target.feedback)} if target.feedback else {}), "context": context,
                     "severity": True, "head": head,
                     "worker_id": target.worker_id,
                     "worker_runtime_id": (target.result or {}).get("runtime_id"),
                     **({"task_role": role.payload()} if role else {})},
            correlation_id=plan.correlation_id, metadata={"origin_channel_id": plan.origin_channel_id}))

    async def _review_done(self, plan: TaskPlan, seat: PlanStep, result: dict[str, Any], *, ran: bool = True) -> None:
        from .review_panel import blocking, merged
        self._adopted_runs.discard(seat.reviewer_id)
        await self._record_profile_fallbacks(plan, seat.role or "reviewer", _fallback_changes(result), seat)
        if not ran:
            # A seat that never reviewed cannot later be downgraded into a pass.
            result = {**result, "ran": False}
        seat.result, seat.status = result, "verified"
        if blocked := result.get("prompt_blocked"):
            await self._save(plan, seat)
            raise TurnBlocked(**blocked)
        target = plan.step(seat.reviews)
        if target.status == "verified" and blocking(result):
            target.attempt_id = await attempts.dispatch_attempt(
                self._task_id, target.step_id, target.label, trigger=attempts.Trigger.REOPEN_LATE_REVIEW)
            target.attempt_loaded = True
            await attempts.link_review_record(target.attempt_id, self._task_id, seat.reviewer_id)
        await attempts.review_finished(await self._attempt(target), result.get("passed") is True,
                                       self._blocking_findings(result.get("findings") or []), ran=ran)
        target.result = {**(target.result or {}), **merged(plan, target)}
        entries = []
        if target.status == "verified":
            entries.append(JournalEntry(seat.step_id, seat.label,
                json.dumps(result, ensure_ascii=False), kind=JournalKind.LATE_REVIEW))
            if blocking(result):
                # Quorum acceptance can leave referenced seats running too. Every member's late blocker
                # reopens the decision so the Planner can retry the work, not merely acknowledge a chat.
                target.status = "completed"
        else:
            # Preserve arrival order before quorum snapshots repeat seats in plan order.
            entries.append(JournalEntry(target.step_id, target.label, json.dumps({
                "round": target.retries, "reviews": {seat.label: {"status": seat.status, "result": result}},
            }, ensure_ascii=False), kind=JournalKind.REVIEW_ROUND))
        # Persist the reopened target with the late verdict: a restart must take its decision too.
        await self._save(plan, seat, target, entries=entries)
        if target.status == "completed":
            await self._settle_reviews(plan, target)
        if plan.status in _LIVE:
            await self._settle_plan(plan)

    async def _settle_reviews(self, plan: TaskPlan, target: PlanStep) -> None:
        if (target.result or {}).get("review_workspace_gate"):
            return  # a verdict cannot bypass a checkout problem still waiting for the operator
        state = self._accept_state(plan, target)
        required = leaves(parse_condition(target.accept_when, "accept_when"))
        if state is State.PENDING or (state is State.UNSATISFIABLE and
                                     any(plan.step(sid).status != "verified" for sid in required)):
            return
        target.result = {**(target.result or {}), "review_round": target.retries}
        await self._save(plan, target, entries=[JournalEntry(target.step_id, target.label,
            json.dumps({"round": target.retries, "reviews": {s.label: {"status": s.status, "result": s.result} for s in plan.steps
                        if s.reviews == target.step_id}}, ensure_ascii=False), kind=JournalKind.REVIEW_ROUND)])
        await self._report_progress(plan, phase=Phase.REVIEW_ROUND, data={"step": target.label,
            "attempt": target.retries + 1, "reviews": {s.label: {"result": s.result} for s in plan.steps
                                                       if s.reviews == target.step_id}})
        context = DecisionContext(target.label, ResultKind.REVIEW, state is State.SATISFIED, True,
                                  target.retries, self._execution.step_retries)
        await self._decide(plan, target, context, self._review_report(target, {}))

    async def _reset_reviews(self, plan: TaskPlan, target: PlanStep, *, drop: bool = False,
                             keep_attempt: bool = False, save: bool = True) -> None:
        seats = [s for s in plan.steps if s.reviews == target.step_id and s.status != "skipped"]
        if any(s.status == "dispatched" for s in seats) and (target.result or {}).get("review_round") != target.retries:
            await self._save(plan, entries=[JournalEntry(target.step_id, target.label, json.dumps({
                "round": target.retries, "stale": [s.label for s in seats if s.status == "dispatched"],
                "reviews": {s.label: s.result for s in seats}}, ensure_ascii=False), kind=JournalKind.REVIEW_ROUND)])
            await self._report_progress(plan, phase=Phase.REVIEW_ROUND, data={"step": target.label,
                "attempt": target.retries + 1, "reviews": {s.label: {"result": s.result} for s in seats}})
        for seat in seats:
            if seat.status == "dispatched":
                await self._kill_worker(seat, run_id=seat.reviewer_id)
            if seat.workspace is not None:
                seat.workspace = await self._discard(seat.workspace)
            seat.status = "skipped" if drop else "pending"
            seat.result = None
            seat.worker_id = seat.reviewer_id = None
            # A retry moves the target to its next attempt and the seats with it; a restart re-runs the same
            # attempt without spending a retry, so the seats stay bound to the target's current attempt number.
            seat.retries += int(not drop and not keep_attempt)
        if save:
            await self._save(plan, *seats)

    async def _commit_retry(self, plan: TaskPlan, step: PlanStep, entry: JournalEntry, *,
                            feedback: str | None = None) -> None:
        """Move ``step`` to its next attempt, and a panel's seats with it, in one save.

        The seat rows and the target's retry count used to be two saves. A restart between them left the seats
        on an attempt the target had not committed, so the next verdicts stayed pending forever.
        """
        seats: list[PlanStep] = []
        if step.accept_when is not None:
            await self._reset_reviews(plan, step, save=False)
            seats = [seat for seat in plan.steps if seat.reviews == step.step_id and seat.status != "skipped"]
        step.retries += 1
        if feedback is not None:
            step.feedback.append(feedback)
        step.reviewer_id, step.review_stage, step.review_position = None, None, None
        await self._save(plan, step, *seats, entries=[entry])

    async def _repair_split_review_attempts(self, plan: TaskPlan) -> None:
        """Pull seats back when a crash saved them ahead of the attempt they review.

        ``seat.retries > target.retries`` is not a steady state. The target's attempt is the one that was
        committed with the retry, so the seats return to it and drop the verdict that was not saved with it.
        A seat still behind the target keeps the verdict it has.
        """
        changed = []
        for seat in plan.steps:
            if not seat.reviews or seat.status == "skipped":
                continue
            target = plan.step(seat.reviews)
            if target is None or seat.retries <= target.retries:
                continue
            seat.retries = target.retries
            if seat.result is not None or seat.status == "verified":
                seat.result = None
                seat.status = "pending"
                seat.worker_id = seat.reviewer_id = None
                seat.review_stage = seat.review_position = None
            changed.append(seat)
        if changed:
            await self._save(plan, *changed)

    async def _handle_verify_result(self, envelope: MessageEnvelope) -> None:
        result = envelope.payload
        plan = self._plan
        if not plan or plan.status not in ("executing", "verifying"):
            return
        step = plan.step(result.get("task_id", ""))
        if step is not None and step.reviews:
            if step.status == "dispatched" and envelope.source.agent_id == step.reviewer_id:
                if "engine_run" in result and await self._handle_engine_result(plan, step, envelope, review=True):
                    return
                await self._review_done(plan, step, result)
            return
        if step is None or step.status != "completed" or envelope.source.agent_id != step.reviewer_id:
            logger.info("planner %s ignores a review that is not for a step in review", self.agent_id)
            return

        if "engine_run" in result and await self._handle_engine_result(plan, step, envelope, review=True):
            return

        item = self._reviewing_role(step)
        await self._record_profile_fallbacks(plan, item.role if item else "reviewer", result.get("fallback") or [], step)
        # This run ended; a following review must check the task cap without deferring to it.
        self._adopted_runs.discard(envelope.source.agent_id)
        if blocked := result.get("prompt_blocked"):
            step.result = {**(step.result or {}), "verify_passed": False, "verify_summary": result["error"]}
            step.status = "failed"
            await self._save(plan, step)
            raise TurnBlocked(**blocked)
        passed = result.get("passed") is True
        summary = str(result.get("summary") or result.get("error") or "")
        findings = result.get("findings") or []
        await self._capture_project_learnings(plan, step, result.get("learnings"), "Reviewer")
        if (item := self._reviewing_role(step)) is not None:
            await self._role_review_done(plan, step, item, {
                "passed": passed, "findings": findings, "summary": summary,
                "learnings": journal.reported_learnings(result.get("learnings"))})
            return
        await attempts.review_finished(await self._attempt(step), passed, self._blocking_findings(findings))
        step.result = {**(step.result or {}), "verify_passed": passed, "verify_findings": findings,
                       "verify_summary": summary,
                       "verify_learnings": journal.reported_learnings(result.get("learnings"))}
        verify_activity_kind = "text" if passed else "error"
        verify_activity_summary = (
            f"Verify {'passed' if passed else 'failed'}: "
            f"{summary[:150] if passed else _clip_ends(summary, 200)}"
        )
        receipt_id = result.get("receipt_id") if isinstance(result.get("receipt_id"), str) else None
        applied_via_receipt = False
        if receipt_id:
            from .. import step_receipts
            from ...db.connection import PoolNotInitializedError
            from ...db.step_result_receipts import ApplyOutcome

            if await step_receipts.is_enabled():
                async def _apply_verify_tx(conn, _receipt):
                    await db_plans.write(conn, self._task_id, steps=[_step_row(step)])
                    await db_activity.insert_activity(
                        task_id=self._task_id,
                        worker=step.reviewer_id or self.agent_id,
                        kind=verify_activity_kind,
                        category=db_activity.ActivityCategory.PROGRESS,
                        summary=verify_activity_summary,
                        pool=conn,
                    )

                try:
                    outcome, _ = await step_receipts.apply_receipt_atomically(
                        receipt_id,
                        epoch=0,
                        apply_fn=_apply_verify_tx,
                    )
                except PoolNotInitializedError:
                    pass
                else:
                    if outcome in (ApplyOutcome.ALREADY_APPLIED, ApplyOutcome.REJECTED):
                        logger.info(
                            "planner %s skipped %s verify receipt %s for step %s",
                            self.agent_id, outcome.value, receipt_id, step.step_id,
                        )
                        return
                    if outcome is ApplyOutcome.APPLIED:
                        applied_via_receipt = True

        if not applied_via_receipt:
            await self._activity(
                verify_activity_kind,
                verify_activity_summary,
                worker=step.reviewer_id,
                category=db_activity.ActivityCategory.PROGRESS,
            )
        if passed and step.review_roles:
            # The built-in Reviewer passed it: its review roles review it too, in order, before any decision.
            step.review_stage, step.review_position = ReviewStage.ROLE, 0
            await self._spawn_reviewer(plan, step)
            return
        context = DecisionContext(
            step=step.label, result=ResultKind.REVIEW, succeeded=passed,
            review_required=self._needs_review(step), retries=step.retries,
            max_retries=self._execution.step_retries,
        )
        await self._decide(plan, step, context, self._review_report(step, result))

    @staticmethod
    def _blocking_findings(findings: Sequence[Any]) -> int:
        # Legacy built-in reviews use strings, all of which are blocking findings.
        return sum(isinstance(item, str) or isinstance(item, Mapping) and item.get("severity") == "blocking"
                   for item in findings)

    @staticmethod
    def _reviewing_role(step: PlanStep) -> StepReviewRole | None:
        """The review role whose review ``step`` waits for; None while it waits for the built-in Reviewer's."""
        position = step.review_position
        if step.review_stage is not ReviewStage.ROLE or position is None or not 0 <= position < len(step.review_roles):
            return None
        return step.review_roles[position]

    async def _role_review_done(self, plan: TaskPlan, step: PlanStep, item: StepReviewRole,
                                verdict: Mapping[str, Any], *, ran: bool = True) -> None:
        """Keep review role ``item``'s ``verdict`` on ``step`` (its review ran, or could not start), then go on: the
        next review role reviews it, unless this one was required and did not pass or was the last; then the
        Planner decides, the step acceptable only when every required review passed."""
        if not ran:
            verdict = {**verdict, "ran": False}
        passed = verdict.get("passed") is True
        await attempts.review_finished(await self._attempt(step), passed,
                                       self._blocking_findings(verdict.get("findings") or []), required=item.required, ran=ran)
        step.result = {**(step.result or {}), "role_reviews": [
            *_role_reviews(step.result or {}),
            {"role": item.role, "version": item.version, "required": item.required, **verdict}]}
        summary = str(verdict.get("summary") or "")
        await self._activity(
            "text" if passed else "error",
            f"Review by role {item.role}" + (f" v{item.version}" if item.version else "")
            + f"{'' if item.required else ' (advisory)'} {'passed' if passed else 'failed'}: "
            f"{summary[:150] if passed else _clip_ends(summary, 200)}", worker=step.reviewer_id,
        category=db_activity.ActivityCategory.PROGRESS)
        position = step.review_position or 0
        if (passed or not item.required) and position + 1 < len(step.review_roles):
            step.review_position = position + 1
            await self._spawn_reviewer(plan, step)
            return
        await self._save(plan, step)
        context = DecisionContext(
            step=step.label, result=ResultKind.REVIEW, succeeded=self._roles_acceptable(step),
            review_required=self._needs_review(step), retries=step.retries,
            max_retries=self._execution.step_retries,
        )
        await self._decide(plan, step, context, self._review_report(step, verdict))

    @staticmethod
    def _open_now(plan: TaskPlan, step: PlanStep, context: DecisionContext) -> DecisionContext:
        """``context`` with what is open now: whether ``step`` is the last open step, or the others are all gates
        (a decision after a consult comes once other steps may have ended)."""
        others = [s for s in plan.steps if s is not step and s.status not in ("verified", "skipped")]
        open_gates = frozenset(s.label for s in others) if others and all(s.gate for s in others) else None
        return replace(context, last_open=plan.last_open(step), open_gates=open_gates)

    @staticmethod
    def _final_notes(step: PlanStep, context: DecisionContext) -> list[str]:
        """What a decision message says when the decision may complete the task, and so must carry "final"."""
        if context.last_open and step.accept_when is not None:
            return ["", "This is the task's last work step; remaining panel seats still hold completion. "
                    'An accept (or replan with no new steps) must carry "final", the delivery summary '
                    "to keep while those seats finish."]
        if context.last_open:
            return ["", "This is the task's last open step: a decision that completes the task (accept, or replan "
                        'with no new steps) must carry "final", the task\'s final summary.']
        if context.open_gates:
            return ["", f"The task's other open steps are gates ({', '.join(sorted(context.open_gates))}): a "
                        "decision that cancels all of them and completes the task (accept, or replan with no new "
                        'steps) must carry "final", the task\'s final summary.']
        return []

    @staticmethod
    def _roles_acceptable(step: PlanStep) -> bool:
        """Whether every required review role's verdict on ``step``'s result passed (the built-in Reviewer passed
        it, or none of them would have reviewed it); an advisory one's never blocks."""
        return all(r.get("passed") is True and r.get("ran") is not False
                   for r in _role_reviews(step.result or {}) if r.get("required") is not False)

    async def _decide(self, plan: TaskPlan, step: PlanStep, context: DecisionContext, report: list[str], *,
                      record_verification: bool = True) -> None:
        """Ask the Planner's Claude what to do with ``step``'s result, then do it.

        Without a valid decision the step's own verdict decides, and no
        Reviewer is spawned.
        """
        if not step.failure_history:
            from .. import failure_handling
            service = failure_handling.get_service()
            if service is not None and service.known_mode() is failures.FailureTyping.ACT:
                try:
                    step.failure_history = await service.continuous_failures(self._task_id, step.step_id)
                except Exception:
                    logger.exception("Cannot read decision failure history for task %s step %s",
                                     self._task_id, step.step_id)
                    report = [*report, "Failure history is unavailable; read tasks.failure_history before retrying."]
        view = plan.view()
        context = self._open_now(plan, step, context)
        entries = []
        if record_verification and context.result is ResultKind.WORK and self._is_verification(step):
            result = step.result or {}
            evidence = result.get("verification") or {}
            summary = str(result.get("summary") or result.get("error") or "")
            # Infrastructure failures (the check never ran: no snapshot, a stopped run or a failed launch) stay
            # retryable; a content failure opens the repair-and-separate-reverification contract.
            infra = (not context.succeeded and (result.get("status") == "stopped"
                                                 or result.get("failure") == "verification_unavailable"))
            changed_code = result.get("failure") == "verification_changed_code"
            # Every failed round records infra explicitly. A missing key is an old or unknown round: it neither
            # opens the repair contract nor counts as success, and completion waits for fresh verification.
            payload = {
                "role": step.role, "attempt": step.retries + 1, "head": evidence.get("head"),
                "git": evidence.get("git", False), "status": "completed" if context.succeeded else "failed",
                "summary": journal.clip(summary.split(". ", 1)[0], 300) if summary else "",
            }
            if not context.succeeded:
                payload["infra"] = bool(infra)
                if changed_code:
                    payload["failure"] = "verification_changed_code"
                if not infra:
                    payload["repair_after_index"] = max(s.index for s in plan.steps)
            entries.append(JournalEntry(step.step_id, step.label, json.dumps(payload, ensure_ascii=False),
                                        kind=JournalKind.VERIFICATION_ROUND))
        if self._workflow and record_verification and context.result is ResultKind.REVIEW and step.accept_when is None:
            result = step.result or {}
            reviews = {"builtin": {"passed": result.get("verify_passed"),
                                    "findings": result.get("verify_findings", [])}}
            reviews.update({r["role"]: r for r in _role_reviews(result)})
            entries.append(JournalEntry(step.step_id, step.label,
                json.dumps({"round": step.retries, "reviews": reviews}, ensure_ascii=False), kind=JournalKind.REVIEW_ROUND))
        if self._is_verification(step) and self._verification_repair_required(plan, entries):
            context = replace(context, succeeded=False, verification_repair_required=True)
        if self._is_verification(step) and not context.succeeded and self._verification_exhausted(plan, entries):
            context = replace(context, max_retries=min(context.max_retries, context.retries))
        if (self._workflow or {}).get("escalate_on_exhaustion"):
            context = replace(context, escalation_workflow=True)
        if (step.accept_when is not None and context.result is ResultKind.WORK and context.succeeded
                and (step.result or {}).get("review_round") != step.retries):
            # Successful work under a panel must be reviewed on this attempt before a retry; a failed Worker run
            # has nothing to review and keeps its ordinary retry.
            context = replace(context, panel_review_pending=True)
        step.status = "deciding"
        report = [*report, *await self._room_lines(step)]
        # Saved with its result and the late messages, so a restart can take the decision again.
        await self._save(plan, step, entries=entries)
        context = await acceptance_decisions.decision_context(self, plan, step, context)
        if context.evidence is not None and not context.evidence.passed:
            if self._is_verification(step) and self._verification_exhausted(plan, entries):
                context = replace(context, max_retries=min(context.max_retries, context.retries))
        if context.escalation_workflow and context.retries >= context.max_retries:
            if not context.succeeded:
                context = replace(context, escalate=True, exhaustion_error=self._typed_failure(step))
            elif context.evidence is not None and not context.evidence.passed:
                evidence = context.evidence
                checks = ", ".join((*evidence.failed, *evidence.errored, *evidence.stale))
                error = "Required acceptance checks did not pass"
                context = replace(context, escalate=True, exhaustion_error=f"{error}: {checks}" if checks else error)
        for entry in entries:
            if entry.kind is JournalKind.VERIFICATION_ROUND:
                await self._report_progress(plan, phase=Phase.VERIFICATION_ROUND,
                                            data={"step": step.label, **json.loads(entry.summary)})
            elif entry.kind is JournalKind.REVIEW_ROUND:
                await self._report_progress(plan, phase=Phase.REVIEW_ROUND,
                    data={"step": step.label, "attempt": step.retries + 1, **json.loads(entry.summary)})
        if self._execution.advisor_on:
            await self._judged(step, context)
        if (self._execution.ladder_on and not context.checkpoint
                and context.evidence is not None and not context.evidence.passed):
            if await self._handle_ladder(plan, step, context, report):
                return
        advice_lines: list[str] = []
        if self._execution.advisor_on:
            if (spend := await self._advice_offer(plan, step)) is not None:
                from ...db import advisor_advice
                from .planner_advice import earlier_lines, offer_lines

                context = replace(context, advise=True)
                advice_lines = offer_lines(spend, earlier_lines(await advisor_advice.for_step(step.step_id)))
                advice_lines += ["", "Local material for a request (it stays here; restate it, do not copy it):",
                                 self._advice_material(plan, step, report)]
        message = self._decision_message(plan, step, context, report, advice=advice_lines)
        step.missed_messages.clear()
        try:
            reply = await self._ask(
                TurnKind.DECISION, message,
                await self._asking(plan, step, lambda text: self._panel_decision(text, plan, step, context,
                                                                                 self._checked(view))),
            )
            if reply.decision is Decision.ADVISE:
                await self._start_consult(plan, step, reply.advice_request, reply.advice_bindings,
                                          _Consult.about(step, context, report))
                return
        except PlannerTurnError as exc:
            if exc.fail_kind is FailKind.QUOTA_EXHAUSTED and plan.status == "failed":
                return
            await self._undecided(plan, step, context, exc)
            return
        await self._apply_decision(plan, step, context, reply,
                                   adjudicated_accept=self._offers_adjudicated_accept(plan, step, context))

    async def _undecided(self, plan: TaskPlan, step: PlanStep, context: DecisionContext, exc: Exception) -> None:
        """No valid decision on ``step``'s result came: a mandatory review still runs, else the step's own verdict
        decides."""
        if plan.status not in _LIVE:
            return
        if getattr(exc, "fail_kind", None) is FailKind.QUOTA_EXHAUSTED:
            await self._fail_plan(plan, reason=str(exc), fail_kind=FailKind.QUOTA_EXHAUSTED, model_closeout=False)
            return
        context = await acceptance_decisions.fallback_context(self, plan, step, context)
        if context is None:
            return
        if (((self._execution.review_all or (self._workflow or {}).get("escalate_on_exhaustion")
                or self._verification_repair_required(plan)) and self._needs_review(step))
                or step.accept_when is not None) and not context.escalate \
                and context.result is ResultKind.WORK and context.succeeded:
            # Mandatory review still runs when the decision turn fails.
            await self._activity(
                "error",
                f"Warning: the Planner could not decide on step {step.index + 1} ({step.label}): {exc}. "
                "This step requires review: it goes to a Reviewer.",
            category=db_activity.ActivityCategory.PROGRESS)
            await self._send_to_review(plan, step)
            return
        if ((self._workflow or {}).get("escalate_on_exhaustion") and not context.escalate
                and context.result in (ResultKind.WORK, ResultKind.REVIEW) and not context.succeeded
                and context.retries < context.max_retries):
            # The workflow keeps the step alive until its retries are exhausted: a broken decision turn cannot
            # fail it while a retry remains. A failed review is the same as a failed work result.
            await self._activity(
                "error",
                f"Warning: the Planner could not decide on step {step.index + 1} ({step.label}): {exc}. "
                "This workflow keeps its retries; the step runs again instead of failing the task.",
            category=db_activity.ActivityCategory.PROGRESS)
            retried = self._step_entry(
                JournalKind.STEP_RETRY, step,
                f"attempt {step.retries + 1} {self._outcome(step)}. Retry: the Planner's decision turn failed; "
                "the escalation workflow keeps the step's retries.")
            await self._commit_retry(plan, step, retried)
            await self._dispatch_step(plan, step)
            await self._report_progress(plan)
            return
        if context.escalate and not context.succeeded:
            # Exhaustion with no decision still opens the gate. A direct fail, including this fallback, is refused.
            await self._force_exhaustion_gate(plan, step, context, exc)
            return
        whose = "Reviewer's" if context.result is ResultKind.REVIEW else "Worker's own"
        succeeded = context.acceptable if context.escalate else context.succeeded
        if succeeded and not await self._merged(plan, step):
            return
        step.status = "verified" if succeeded else "failed"
        await attempts.decide_attempt(await self._attempt(step),
                                      attempts.Decision.ACCEPT if succeeded else attempts.Decision.FAIL,
                                      record_id=self._last_record_id,
                                      failure_kind=acceptance_decisions.failure_kind(context))
        await self._activity(
            "error",
            f"Warning: the Planner could not decide on step {step.index + 1} ({step.label}): {exc}. "
            f"The {whose} verdict decides: {step.status}.",
        category=db_activity.ActivityCategory.PROGRESS)
        await self._step_settled(plan, step, note=f"The Planner could not decide on it; the {whose} verdict "
                                                  "failed it.")

    async def _apply_decision(
        self, plan: TaskPlan, step: PlanStep, context: DecisionContext, reply: DecisionReply, *,
        adjudicated_accept: bool = False,
    ) -> None:
        """Do what a DECISION reply decided: its changes to gates and waits first, then the decision on ``step``
        (``adjudicated_accept``: its turn was offered an accept that downgrades blocking findings)."""
        reply = await acceptance_decisions.before_decision(self, plan, step, context, reply)
        if reply is None:
            return
        await decisions.step_decision(self._task_id, step, context, reply, self._last_record_id,
                                      adjudicated_accept=adjudicated_accept)
        at = f"the decision on step {step.label}"
        gates_cancelled = await self._apply_gate_changes(plan, reply.gates, at)
        waits_cancelled = await self._apply_wait_changes(plan, reply.waits)
        cancelled = gates_cancelled or waits_cancelled
        await self._decided(plan, step, context, reply)
        if cancelled and plan.status in _LIVE:
            # A decision that settles no step (a review, a retry) still lets the cancelled gate's dependents start.
            await self._report_progress(plan)
            await self._dispatch_ready(plan)

    async def _decided(
        self, plan: TaskPlan, step: PlanStep, context: DecisionContext, reply: DecisionReply,
    ) -> None:
        if step.failure_hold and step.failure_hold.get("kind") == "breaker":
            from .. import failure_handling
            await failure_handling.get_service().consume_breaker_hold(self._task_id, step.step_id,
                                                                      step.failure_hold["failure_id"])
            for unit in plan.steps:
                if unit is step or unit.reviews == step.step_id:
                    unit.failure_hold = None
        if reply.adjudications:
            from .review_adjudication import adjudicate
            from .review_panel import merged
            changed = adjudicate(plan, step, reply.adjudications)
            for seat_id, result in changed.items():
                plan.step(seat_id).result = result
            step.result = {**(step.result or {}), **merged(plan, step)}
            entries = [JournalEntry(step.step_id, step.label, json.dumps(item, ensure_ascii=False), kind=JournalKind.REVIEW_ADJUDICATED)
                       for item in reply.adjudications]
            await self._save(plan, step, *(plan.step(sid) for sid in changed), entries=entries)
            context = replace(context, succeeded=self._accept_state(plan, step) is State.SATISFIED)
        decision = reply.decision
        note = f": {reply.reason}" if reply.reason else ""
        if decision is Decision.RETRY:
            note = f": {reply.feedback}"
        await self._activity("phase", f"Planner decision on step {step.index + 1} ({step.label}): {decision.value}{note}"[:500],
                             category=_DECISION_CATEGORY.get(decision, db_activity.ActivityCategory.PROGRESS))
        if reply.progress is not None:
            await self._record_progress(plan, reply.progress)
        if step.accept_when is not None and context.result is ResultKind.REVIEW and reply.summary:
            await self._save(plan, entries=[JournalEntry(step.step_id, step.label,
                journal.clip(reply.summary, journal.SUMMARY_MAX_CHARS), kind=JournalKind.DECISION)])
        keeps_work = decision is Decision.ACCEPT or (decision is Decision.REPLAN and context.acceptable)
        if keeps_work and not await self._merged(plan, step):
            return  # the decision turn on the failed merge took over
        if decision in (Decision.ACCEPT, Decision.RETRY, Decision.REPLAN, Decision.FAIL):
            await attempts.decide_attempt(await self._attempt(step), attempts.Decision(decision.value),
                                          record_id=self._last_record_id, adjudicated=bool(reply.adjudications),
                                          failure_kind=acceptance_decisions.failure_kind(context))
        if reply.final is not None:
            plan.final_summary = await skill_proposal_sources.final_summary(self, plan, reply)

        if self._execution.advisor_on and context.result is ResultKind.WORK and context.succeeded \
                and not context.review_required and not context.checkpoint and decision is not Decision.REVIEW:
            await self._settle_advice(step, decision is Decision.ACCEPT)
        if decision is Decision.ACCEPT:
            step.status = "verified"
            if reply.summary and reply.final is None:
                plan.final_summary = reply.summary
        elif decision is Decision.REVIEW:
            await self._send_to_review(plan, step)
            return
        elif decision is Decision.RETRY:
            # The attempt's pitfalls, saved with the retry and, for a panel, with the seats' new attempt.
            retried = self._step_entry(
                JournalKind.STEP_RETRY, step, f"attempt {step.retries + 1} {self._outcome(step)}. "
                                              f"Retry: {reply.feedback}")
            await self._commit_retry(
                plan, step, retried, feedback=acceptance_decisions.retry_feedback(step, context, reply.feedback))
            await self._dispatch_step(plan, step)
            await self._report_progress(plan)
            return
        elif decision is Decision.REPLAN:
            step.status = "verified" if context.acceptable else "skipped"
            if step.status == "skipped":
                await self._drop_workspace(step)
            await self._replan(plan, reply.steps, step, reply.reason, escalate=context.escalate)
        elif decision is Decision.FAIL:
            step.status = "failed"
            plan.fail_reason = reply.reason
            await self._step_settled(plan, step, note=f"The Planner failed the task: {reply.reason}")
            return
        await self._step_settled(plan, step)

    async def _send_to_review(self, plan: TaskPlan, step: PlanStep) -> None:
        step.review = True
        step.status = "completed"
        if self._panel_on and step.accept_when is None:
            seats = self._expand_reviews(plan, [step])
            await self._save(plan, step, *seats)
        if step.accept_when is not None:
            if not await self._prepare_panel_review(plan, step):
                return
            await update_task_phase(self._task_id, "verifying")
            await self._settle_reviews(plan, step)
            await self._dispatch_ready(plan)
            return
        step.review_stage, step.review_position = ReviewStage.BUILTIN, None
        # A new review chain: the review roles' verdicts on this result from before (a restart) no longer stand.
        step.result = {k: v for k, v in (step.result or {}).items() if k != "role_reviews"} if step.result else None
        await self._save(plan, step)
        await update_task_phase(self._task_id, "verifying")
        await self._spawn_reviewer(plan, step)
        await self._report_progress(plan)

    async def _prepare_panel_review(self, plan: TaskPlan, step: PlanStep) -> bool:
        result = step.result or {}
        gate = plan.step(result.get("review_workspace_gate", ""))
        if gate is not None and not gate.gate.state.closed:
            return False
        if gate is None and "worker_head" in result:
            return True
        try:
            # A cap continuation keeps both finished seats and their checkouts, so it must keep
            # the same snapshot too. A new Worker result starts a new round without this marker.
            if "worker_head" not in result:
                if step.isolated and step.workspace is not None:
                    step.workspace = await workspaces.freeze_review(step.workspace, step_key=step.label)
                    await self._save_workspace(step.workspace)
                    head = step.workspace.result_commit
                else:
                    repo = await workspaces.inspect(plan.work_dir)
                    if isinstance(repo, Repo):
                        head = await workspaces.snapshot_review(repo, task_id=self._task_id, step_key=step.label)
                    elif repo.repository:
                        raise workspaces.GitError(repo.reason)
                    else:
                        head = None
                result = {**result, "worker_head": result.get("head"), "head": head}
        except workspaces.GitError as exc:
            await self._review_workspace_gate(plan, step, str(exc))
            return False
        step.result = {k: v for k, v in result.items() if k != "review_workspace_gate"}
        await self._save(plan, step)
        return True

    async def _review_workspace_gate(self, plan: TaskPlan, step: PlanStep, problem: str) -> None:
        """Keep successful work and wait for the operator to restore a reviewable checkout."""
        gate = PlanStep(step_id=f"step-{uuid.uuid4().hex[:8]}", index=len(plan.steps),
            instruction=f"Restore the checkout for review of {step.label}",
            key=f"review-checkout-{uuid.uuid4().hex[:8]}",
            gate=Gate(f"Restore the checkout for review of {step.label}"[:200],
                (AgendaItem("q1", "Restore the checkout for review?"),),
                findings=f"Review is waiting: {problem}. Restore the checkout, then reply to resume review."[:2000]))
        plan.steps.append(gate)
        step.result = {**(step.result or {}), "review_workspace_gate": gate.step_id}
        await self._save(plan, step, gate)
        await self._activity("error", f"Review of {step.label} waits for the operator: {problem}"[:500], category=db_activity.ActivityCategory.PROGRESS)
        await self._open_gate(plan, gate)
        await self._report_progress(plan)

    # --- Escalation ladder (active only when the project's ``ladder`` switch is on) ---

    async def _current_ladder_level(self, step: PlanStep) -> ladder.LadderLevel:
        from ...db import agent_spawns

        order = {level: index for index, level in enumerate(ladder.LadderLevel)}
        candidates: list[ladder.LadderLevel] = [ladder.LadderLevel.BASE]
        if step.ladder_level is not None:
            candidates.append(step.ladder_level)
        raw_result = (step.result or {}).get("ladder_level")
        if isinstance(raw_result, str):
            try:
                candidates.append(ladder.LadderLevel(raw_result))
            except ValueError:
                pass
        raw_db = await attempts.latest_ladder_level(self._task_id, step.step_id)
        if isinstance(raw_db, str):
            try:
                candidates.append(ladder.LadderLevel(raw_db))
            except ValueError:
                pass
        try:
            if await agent_spawns.latest_ladder_consult(self._task_id, step.step_id) is not None:
                candidates.append(ladder.LadderLevel.ADVISOR)
        except Exception:
            logger.warning("Cannot read latest_ladder_consult for ladder level on step %s",
                           step.step_id, exc_info=True)
        level = max(candidates, key=lambda item: order[item])
        step.ladder_level = level
        return level

    async def _ladder_signatures_and_counts(
        self, step: PlanStep, context: DecisionContext,
    ) -> tuple[tuple[ladder.FailureSignature, ...], dict[ladder.FailureSignature, int]]:
        from collections import Counter
        from ...db import step_check_runs
        from ..acceptance_gate import current_evidence

        history: list[dict[str, Any]] = []
        try:
            history = await step_check_runs.list_runs(self._task_id, step.step_id)
        except Exception:
            logger.warning("Cannot read step_check_runs for ladder on step %s", step.step_id, exc_info=True)
        by_attempt: dict[int, list[dict[str, Any]]] = {}
        for row in history:
            attempt_no = int(row.get("attempt") or 0)
            by_attempt.setdefault(attempt_no, []).append(row)
        current_attempt = step.retries + 1
        if context.evidence is not None and context.evidence.current and current_attempt not in by_attempt:
            by_attempt[current_attempt] = [dict(row) for row in context.evidence.current]
        counts: Counter[ladder.FailureSignature] = Counter()
        for attempt_rows in by_attempt.values():
            for sig in ladder.signature_of(current_evidence(attempt_rows)):
                counts[sig] += 1
        current_rows = by_attempt.get(current_attempt)
        if current_rows:
            signatures = ladder.signature_of(current_evidence(current_rows))
        elif context.evidence is not None and context.evidence.current:
            signatures = ladder.signature_of(context.evidence.current)
        else:
            signatures = ()
        return signatures, dict(counts)

    async def _latest_ladder_consult_row(self, step: PlanStep) -> dict[str, Any] | None:
        from ...db import agent_spawns

        try:
            return await agent_spawns.latest_ladder_consult(self._task_id, step.step_id)
        except Exception:
            logger.warning("Cannot read latest_ladder_consult for ladder consult state on step %s",
                           step.step_id, exc_info=True)
            return None

    async def _ladder_consult_state(self, step: PlanStep, *,
                                    row: dict[str, Any] | None = None,
                                    lookup: bool = True) -> ladder.ConsultState | None:
        if row is None and lookup:
            row = await self._latest_ladder_consult_row(step)
        if row is None:
            return None
        state = row.get("state")
        if state == SpawnState.CANCELLED.value:
            return ladder.ConsultState.FAILED
        try:
            return ladder.ConsultState(state) if isinstance(state, str) else None
        except ValueError:
            return None

    async def _ladder_advisor_retry_dispatched(self, step: PlanStep, consult_row: Mapping[str, Any]) -> bool:
        """Whether an advisor-guided retry attempt already ran for ``consult_row``."""
        brief = consult_row.get("brief")
        if isinstance(brief, Mapping) and isinstance(brief.get("attempt"), int) and (step.retries + 1) >= brief["attempt"]:
            return True
        raw_db = await attempts.latest_ladder_level(self._task_id, step.step_id)
        if raw_db in (ladder.LadderLevel.ADVISOR.value, ladder.LadderLevel.STRONG.value,
                      ladder.LadderLevel.HANDOFF.value):
            return True
        spawn_id = consult_row.get("id")
        brief_attempt_id = brief.get("attempt_id") if isinstance(brief, Mapping) else None
        if isinstance(spawn_id, int):
            from ...db import advisor_advice
            try:
                advice_row = await advisor_advice.get(spawn_id)
            except Exception:
                logger.warning("Cannot read advisor_advice for ladder consult %s on step %s",
                               spawn_id, step.step_id, exc_info=True)
                advice_row = None
            if (advice_row is not None and advice_row.get("attempt_id") is not None
                    and advice_row.get("attempt_id") != brief_attempt_id):
                return True
        return False

    async def _recover_answered_ladder_consult(
        self, plan: TaskPlan, step: PlanStep, context: DecisionContext, consult_row: Mapping[str, Any],
    ) -> None:
        """Resume an ANSWERED ladder consult whose subsequent retry was cut off by a restart."""
        from ...db import advisor_advice

        spawn_id = consult_row.get("id")
        summary = ""
        if isinstance(spawn_id, int):
            step.consult = spawn_id
            try:
                advice_row = await advisor_advice.get(spawn_id)
            except Exception:
                logger.warning("Cannot read advisor_advice while recovering ladder consult %s on step %s",
                               spawn_id, step.step_id, exc_info=True)
                advice_row = None
            advice = (advice_row or {}).get("advice") if isinstance(advice_row, Mapping) else None
            if isinstance(advice, Mapping):
                summary = "; ".join(
                    str(item.get("conclusion") or "") for item in advice.get("answers", [])
                    if isinstance(item, Mapping) and item.get("conclusion")
                )[:600]
        await self._activity(
            "phase",
            f"Escalation ladder on step {step.index + 1} ({step.label}): "
            "recovering answered advisor consult into advisor retry"[:500],
            category=db_activity.ActivityCategory.PROGRESS,
        )
        await self._ladder_retry(
            plan, step, context,
            ladder.LadderTransition(ladder.LadderLevel.ADVISOR, "advisor_answered_retry"),
            level=ladder.LadderLevel.ADVISOR,
            note_override=(f"Escalation ladder (advisor): {summary}" if summary
                           else "Escalation ladder (advisor): retry with the advisor's guidance."),
        )

    async def _ladder_budget(self, step: PlanStep) -> ladder.BudgetVerdict:
        cap = self._execution.task_budget_usd
        if cap is None:
            return ladder.BudgetVerdict(True, True)
        try:
            spent = float((await db_llm_records.task_costs([self._task_id]))[self._task_id]["cost_usd"])
        except Exception:
            logger.warning("Cannot read task spend for ladder budget on step %s; failing closed",
                           step.step_id, exc_info=True)
            spent = cap
        last_cost = await attempts.last_attempt_cost(self._task_id, step.step_id)
        if last_cost is None:
            logger.warning("Cannot read last attempt cost for ladder budget on step %s; failing closed on strong upgrade",
                           step.step_id)
        return ladder.BudgetVerdict.evaluate(
            task_cap_usd=cap,
            spent_usd=spent,
            advisor_consult_budget_usd=self._execution.advisor_limits.consult_budget_usd,
            last_attempt_cost_usd=last_cost,
        )

    async def _validate_ladder_strong_profile(self, profile_id: str, *, project_id: str | None) -> bool:
        from ...db import profile_registry as db_profile_registry
        from ..acp_guards import AcpSelectionError, refuse_profile
        from ..agent_settings import AgentType, profile_problem
        from ..profile_registry import RegistryError, ResolvedAgentProfile, check_plugin_room, check_selection
        from ..projects import choosable_profiles

        try:
            row = await db_profile_registry.get_profile(profile_id)
            if row is None:
                logger.warning("Ladder strong profile %r no longer exists", profile_id)
                return False
            await refuse_profile(profile_id, "escalation ladder")
            allowed, restricted = await choosable_profiles(project_id)
            if not any(entry["id"] == profile_id for entry in allowed):
                reason = "not allowed by project" if restricted else "not choosable for Worker"
                logger.warning("Ladder strong profile %r is %s", profile_id, reason)
                return False
            await check_selection(profile_id, [AgentType.WORKER.value])
            if problem := profile_problem(ResolvedAgentProfile.from_row(row), AgentType.WORKER):
                logger.warning("Ladder strong profile %r is ineligible for Worker: %s", profile_id, problem)
                return False
            await check_plugin_room(profile_id, self._execution.room_on)
            return True
        except (AcpSelectionError, RegistryError, ValueError) as exc:
            logger.warning("Ladder strong profile %r is ineligible for Worker: %s", profile_id, exc)
            return False
        except Exception:
            logger.warning("Cannot validate ladder strong profile %r", profile_id, exc_info=True)
            return False

    async def _resolve_ladder_strong_profile(self, *, project_id: str | None = None) -> str | None:
        from ...db import profile_registry as db_profile_registry

        name = self._execution.ladder_strong_profile_name
        if not name:
            return None
        pid = project_id if project_id is not None else (self._plan.project_id if self._plan is not None else None)
        try:
            profile_id = await db_profile_registry.get_profile_id_by_name(name)
        except Exception:
            logger.warning("Cannot resolve ladder strong profile %r", name, exc_info=True)
            return None
        if not profile_id:
            logger.warning("Ladder strong profile %r was not found", name)
            return None
        if not await self._validate_ladder_strong_profile(profile_id, project_id=pid or None):
            return None
        return profile_id

    async def _handle_ladder(
        self,
        plan: TaskPlan,
        step: PlanStep,
        context: DecisionContext,
        report: list[str],
        *,
        current_override: ladder.LadderLevel | None = None,
        consult_state_override: ladder.ConsultState | None = None,
    ) -> bool:
        """Advance ``step`` on the escalation ladder when required checks fail.

        Returns True when the ladder handled the decision deterministically, or False to keep classic flow
        (e.g. ladder off, no failed required check, or classic limits/recheck require the classic path).
        """
        if not self._execution.ladder_on:
            return False
        allowed = context.allowed()
        if context.escalate or context.verification_repair_required:
            return False
        if context.evidence is not None:
            if context.evidence.budget_spent:
                return False
            if context.evidence.errored and Decision.RECHECK in allowed:
                return False
        current = current_override or await self._current_ladder_level(step)
        signatures, signature_counts = await self._ladder_signatures_and_counts(step, context)
        if not signatures:
            return False
        consult_row: dict[str, Any] | None = None
        if consult_state_override is not None:
            consult_state = consult_state_override
        elif current is ladder.LadderLevel.ADVISOR:
            consult_row = await self._latest_ladder_consult_row(step)
            consult_state = await self._ladder_consult_state(step, row=consult_row, lookup=False)
        else:
            consult_state = None
        if (current is ladder.LadderLevel.ADVISOR and consult_state is ladder.ConsultState.ANSWERED
                and consult_state_override is None and consult_row is not None
                and not await self._ladder_advisor_retry_dispatched(step, consult_row)):
            if Decision.RETRY not in allowed:
                return False
            await self._recover_answered_ladder_consult(plan, step, context, consult_row)
            return True
        strong_profile_id = await self._resolve_ladder_strong_profile(project_id=plan.project_id or None)
        budget = await self._ladder_budget(step)
        transition = ladder.next_level(
            current=current,
            signatures=signatures,
            signature_counts=signature_counts,
            repeat=self._execution.ladder_repeat_count,
            advisor_enabled=self._execution.advisor_on,
            consult_state=consult_state,
            strong_profile_configured=strong_profile_id is not None,
            budget=budget,
        )
        if transition.reason == "no_required_check_failure":
            return False
        if (transition.level in (ladder.LadderLevel.EVIDENCE_RETRY, ladder.LadderLevel.ADVISOR,
                                 ladder.LadderLevel.STRONG)
                and Decision.RETRY not in allowed):
            return False
        if transition.level is ladder.LadderLevel.HANDOFF:
            needed = Decision.REPLAN if self._gate_policy is GatePolicy.ALLOWED else Decision.FAIL
            if needed not in allowed:
                return False
        await self._activity(
            "phase",
            f"Escalation ladder on step {step.index + 1} ({step.label}): "
            f"{current.value} -> {transition.level.value} ({transition.reason})"[:500],
            category=db_activity.ActivityCategory.PROGRESS,
        )
        if transition.level is ladder.LadderLevel.EVIDENCE_RETRY:
            await self._ladder_retry(plan, step, context, transition, level=ladder.LadderLevel.EVIDENCE_RETRY)
            return True
        if transition.level is ladder.LadderLevel.ADVISOR:
            if transition.reason == "advisor_consult_pending" and any(
                c.step_id == step.step_id for c in self._consults.values()
            ):
                return True
            await self._ladder_advise(plan, step, context, report, signatures, transition)
            return True
        if transition.level is ladder.LadderLevel.STRONG:
            await self._ladder_retry(
                plan, step, context, transition, level=ladder.LadderLevel.STRONG,
                strong_profile_id=strong_profile_id,
            )
            return True
        await self._ladder_handoff_gate(plan, step, context, signatures, transition)
        return True

    @staticmethod
    def _missed_message_lines(step: PlanStep) -> list[str]:
        if not step.missed_messages:
            return []
        return [
            "The user sent this to the step's Worker through you; delivery not confirmed; the Worker may already have acted on it:",
            *(f"- {_clip(m, 500)}" for m in step.missed_messages),
        ]

    async def _ladder_retry(
        self,
        plan: TaskPlan,
        step: PlanStep,
        context: DecisionContext,
        transition: ladder.LadderTransition,
        *,
        level: ladder.LadderLevel,
        strong_profile_id: str | None = None,
        note_override: str | None = None,
    ) -> None:
        await attempts.decide_attempt(
            await self._attempt(step),
            attempts.Decision.RETRY,
            record_id=None,
            failure_kind=acceptance_decisions.failure_kind(context) or attempts.FailureKind.CHECK_FAILED,
        )
        if note_override is not None:
            note = note_override
        elif level is ladder.LadderLevel.STRONG:
            note = (f"Escalation ladder ({level.value}: {transition.reason}): retrying with strong profile "
                    f"{self._execution.ladder_strong_profile_name!r} to fix the failing required check(s).")
        else:
            note = (f"Escalation ladder ({level.value}: {transition.reason}): fix the failing required check(s) "
                    "using the recorded check evidence.")
        retried = self._step_entry(
            JournalKind.STEP_RETRY, step, f"attempt {step.retries + 1} {self._outcome(step)}. Retry: {note}",
        )
        step.ladder_level = level
        step.ladder_strong_profile_id = strong_profile_id
        step.result = {
            **(step.result or {}),
            "ladder_level": level.value,
            **({"ladder_strong_profile_id": strong_profile_id} if strong_profile_id else {}),
        }
        feedback = acceptance_decisions.retry_feedback(step, context, note)
        if missed := self._missed_message_lines(step):
            feedback = f"{feedback}\n\n" + "\n".join(missed)
            step.missed_messages.clear()
        await self._commit_retry(plan, step, retried, feedback=feedback)
        await self._dispatch_step(plan, step)
        await self._report_progress(plan)

    async def _ladder_advise(
        self,
        plan: TaskPlan,
        step: PlanStep,
        context: DecisionContext,
        report: list[str],
        signatures: Sequence[ladder.FailureSignature],
        transition: ladder.LadderTransition,
    ) -> None:
        from .planner_advice import ladder_message

        step.ladder_level = ladder.LadderLevel.ADVISOR
        step.result = {**(step.result or {}), "ladder_level": ladder.LadderLevel.ADVISOR.value}
        await self._save(plan, step)
        spend = await self._advice_offer(plan, step)
        if spend is None:
            await self._handle_ladder(
                plan, step, context, report,
                current_override=ladder.LadderLevel.ADVISOR,
                consult_state_override=ladder.ConsultState.OVER_BUDGET,
            )
            return
        missed = self._missed_message_lines(step)
        advice_report = [*report, *missed] if missed else report
        local = self._advice_material(plan, step, advice_report)
        sig_labels = [f"{sig.check_id}:{sig.failure.value}" for sig in signatures]
        ask_context = DecisionContext(
            step=step.label, result=context.result, succeeded=False, review_required=False,
            retries=step.retries, max_retries=max(context.max_retries, ladder.LADDER_MANAGED_RETRIES),
            checkpoint=True,
        )
        view = plan.view()
        try:
            reply = await self._ask(
                TurnKind.DECISION,
                ladder_message(step.label, step.index + 1, PLAN_VIEW, local, spend, sig_labels,
                               missed_messages=missed),
                lambda text: parse_decision(text, ask_context, self._checked(view),
                                            lessons_enabled=self._lessons_enabled),
            )
        except PlannerTurnError as exc:
            if exc.fail_kind is FailKind.QUOTA_EXHAUSTED and plan.status == "failed":
                return
            await self._activity(
                "error",
                f"Escalation ladder advisor request for step {step.label} failed ({exc}); advancing ladder"[:500],
                category=db_activity.ActivityCategory.PROGRESS,
            )
            await self._handle_ladder(
                plan, step, context, report,
                current_override=ladder.LadderLevel.ADVISOR,
                consult_state_override=ladder.ConsultState.FAILED,
            )
            return
        step.missed_messages.clear()
        consult_context = replace(context, max_retries=max(context.max_retries, step.retries + 1))
        await self._start_consult(
            plan, step, reply.advice_request, reply.advice_bindings,
            _Consult.about(step, consult_context, advice_report, material=local, ladder=True),
        )

    async def _ladder_handoff_gate(
        self,
        plan: TaskPlan,
        step: PlanStep,
        context: DecisionContext,
        signatures: Sequence[ladder.FailureSignature],
        transition: ladder.LadderTransition,
    ) -> None:
        step.ladder_level = ladder.LadderLevel.HANDOFF
        existing_gate_id = (step.result or {}).get("ladder_handoff_gate")
        existing_gate = plan.step(existing_gate_id) if isinstance(existing_gate_id, str) else None
        if existing_gate is not None:
            if step.status == "deciding":
                step.status = "skipped"
                await self._drop_workspace(step)
                if self._plan is None and step.accept_when is not None:
                    await self._reset_reviews(plan, step, drop=True)
                await self._save(plan, step)
            return
        sig_text = ", ".join(f"{sig.check_id} ({sig.failure.value})" for sig in signatures)
        missed = self._missed_message_lines(step)
        missed_suffix = ("\n\n" + "\n".join(missed)) if missed else ""
        if self._gate_policy is not GatePolicy.ALLOWED:
            if step.status == "failed":
                return
            await attempts.decide_attempt(
                await self._attempt(step),
                attempts.Decision.FAIL,
                record_id=None,
                failure_kind=acceptance_decisions.failure_kind(context) or attempts.FailureKind.CHECK_FAILED,
            )
            step.status = "failed"
            step.missed_messages.clear()
            step.result = {
                **(step.result or {}),
                "ladder_level": ladder.LadderLevel.HANDOFF.value,
                "ladder_handoff_reason": transition.reason,
            }
            reason_note = (
                f"Escalation ladder exhausted for step {step.label} (reason: {transition.reason}); "
                f"failing required check(s): {sig_text}. User gates are unavailable ({self._gate_policy.value}); "
                f"failing step.{missed_suffix}"
            )
            plan.fail_reason = reason_note
            await self._activity("error", reason_note[:500], category=db_activity.ActivityCategory.PROGRESS)
            await self._step_settled(plan, step, note=reason_note)
            return
        await attempts.decide_attempt(
            await self._attempt(step),
            attempts.Decision.REPLAN,
            record_id=None,
            failure_kind=acceptance_decisions.failure_kind(context) or attempts.FailureKind.CHECK_FAILED,
        )
        gate = PlanStep(
            step_id=f"step-{uuid.uuid4().hex[:8]}",
            index=len(plan.steps),
            instruction=f"Escalation handoff for step {step.label}: {transition.reason}",
            key=f"ladder-handoff-{uuid.uuid4().hex[:8]}",
            gate=Gate(
                f"Escalation handoff for step {step.label}"[:200],
                (AgendaItem("q1", f"How should step {step.label} proceed after repeated required-check failures?"),),
                findings=(
                    f"Escalation ladder handed off step {step.label} (reason: {transition.reason}). "
                    f"Failing required check(s): {sig_text}.{missed_suffix}"
                )[:2000],
            ),
        )
        plan.steps.append(gate)
        step.status = "skipped"
        step.missed_messages.clear()
        await self._drop_workspace(step)
        if self._plan is None and step.accept_when is not None:
            await self._reset_reviews(plan, step, drop=True)
        step.result = {
            **(step.result or {}),
            "ladder_level": ladder.LadderLevel.HANDOFF.value,
            "ladder_handoff_reason": transition.reason,
            "ladder_handoff_gate": gate.step_id,
        }
        await self._save(plan, step, gate)
        await self._open_gate(plan, gate)
        await self._report_progress(plan)

    def _needs_review(self, step: PlanStep) -> bool:
        """Whether ``step`` needs a passing review before it is accepted: the Planner asked for one, or the
        project reviews every step."""
        if self._panel_on and self._is_verification(step):
            return False
        if any(c.required for c in step.checks) and self._execution.acceptance_checks is not AcceptanceChecksMode.OFF:
            return step.review
        return step.review or (self._execution.review_all and not self._is_verification(step))

    def _is_verification(self, step: PlanStep) -> bool:
        rule = (self._workflow or {}).get("verification")
        return bool(rule and step.gate is None and step.wait is None and step.role == rule["role"])

    def _verification_exhausted(self, plan: TaskPlan, entries: Sequence[JournalEntry] = ()) -> bool:
        rule = (self._workflow or {}).get("verification")
        if not rule:
            return False
        failures = sum(entry.kind is JournalKind.VERIFICATION_ROUND
                       and json.loads(entry.summary).get("status") == "failed" for entry in [*plan.journal, *entries])
        return failures >= rule["max_rounds"]

    def _verification_repair_required(self, plan: TaskPlan, entries: Sequence[JournalEntry] = ()) -> bool:
        """A content failure of a verification step survives retries, replacement steps and restarts until a
        reviewed non-verification repair and a later verification that depends on that repair both succeed.

        The clearing run is a completed verification round after that repair's acceptance. It is the failed
        step itself, or a later verification step, and it depends on the repair. An unrelated or parallel
        success, before or after the repair, does not clear it. Infrastructure failures (``infra`` true) stay
        retryable. A failed round with no ``infra`` key is unknown: it does not open this contract.
        """
        journal = [*plan.journal, *entries]
        for entry in journal:
            if entry.kind is not JournalKind.VERIFICATION_ROUND:
                continue
            violation = json.loads(entry.summary)
            # Missing ``infra`` is unknown, not a content failure. Only an explicit false opens the contract.
            if violation.get("status") != "failed" or violation.get("infra") is not False:
                continue
            if not self._verification_cleared(plan, journal, violation, entry):
                return True
        return False

    def _verification_cleared(self, plan: TaskPlan, journal: Sequence[JournalEntry], violation: Mapping[str, Any],
                              failure: JournalEntry) -> bool:
        """Whether ``failure`` has a reviewed repair and a later dependent verification success after it."""
        repair_after = violation.get("repair_after_index", -1)
        repairs = [step for step in plan.steps
                   if step.index > repair_after and step.status == "verified" and step.review
                   and not self._is_verification(step) and (step.result or {}).get("verify_passed") is True
                   and self._roles_acceptable(step)]
        if not repairs:
            return False
        accepted_at: dict[str, int] = {}
        for index, item in enumerate(journal):
            if item.kind is JournalKind.STEP_ACCEPTED:
                accepted_at.setdefault(item.step_id, index)
        for index, item in enumerate(journal):
            if item.kind is not JournalKind.VERIFICATION_ROUND:
                continue
            payload = json.loads(item.summary)
            if payload.get("status") != "completed":
                continue
            step = plan.step(item.step_id)
            if step is None:
                continue
            for repair in repairs:
                accepted = accepted_at.get(repair.step_id)
                if accepted is None or index <= accepted or repair.step_id not in step.depends_on:
                    continue
                if step.step_id == failure.step_id or step.index > repair_after:
                    return True
        return False

    def _verification_needs_fresh(self, plan: TaskPlan, entries: Sequence[JournalEntry] = ()) -> bool:
        """Whether any unclassified verification failure still needs fresh verification.

        A later success covers earlier unknown failures across steps, including skipped steps.
        A later classified failure covers only earlier unknown failures on the same step.
        """
        unknown: set[str] = set()
        for entry in [*plan.journal, *entries]:
            if entry.kind is not JournalKind.VERIFICATION_ROUND:
                continue
            payload = json.loads(entry.summary)
            if payload.get("status") == "completed":
                unknown.clear()
            elif payload.get("status") == "failed":
                if "infra" in payload:
                    unknown.discard(entry.step_id)
                else:
                    unknown.add(entry.step_id)
        return bool(unknown)

    @staticmethod
    def _skip(step: PlanStep) -> None:
        """Drop ``step``, which has not started (a gate or a wait that has not opened with it)."""
        step.status = "skipped"
        if step.gate is not None:
            step.gate.state = GateState.SKIPPED
        if step.wait is not None:
            step.wait.state = WaitState.SKIPPED

    async def _prepare_replan_steps(
        self, plan: TaskPlan, keep: set[str], *, exclude: Collection[PlanStep] = (),
    ) -> list[PlanStep]:
        """Clear failure holds and active advisor consults on steps dropped or replaced by a replan."""
        excluded_ids = {s.step_id for s in exclude}
        dropped = [
            s for s in plan.steps
            if not s.reviews and s.label not in keep and s.step_id not in excluded_ids
            and (s.status == "pending" or s.failure_hold is not None or (s.status == "consulting" and not s.started))
        ]
        replaced_holds = [
            s for s in plan.steps
            if s.failure_hold is not None and not s.reviews and s.label in keep
            and s.step_id not in excluded_ids and s.status != "skipped"
        ]
        replaced_consulting = [
            s for s in plan.steps
            if s.status == "consulting" and not s.started and not s.reviews and s.label in keep
        ]
        held: list[PlanStep] = []
        seen_held: set[str] = set()
        for step in (*exclude, *dropped, *replaced_holds):
            if step.failure_hold is not None and step.step_id not in seen_held:
                seen_held.add(step.step_id)
                held.append(step)
        if held:
            from .. import failure_handling
            service = failure_handling.get_service()
            if service is not None:
                await service.cancel_task(
                    self._task_id, step_ids=[s.step_id for s in held], reason="replan replaced execution")
            for step in held:
                await self._reset_reviews(plan, step, drop=True)
                step.failure_hold = step.failure_retry = None
                if step in replaced_holds:
                    step.status, step.result = "pending", None
                    step.worker_id = step.reviewer_id = None
                    step.review_stage = step.review_position = None
                    step.attempt_trigger = attempts.Trigger.REPLANNED
        consult_step_ids = {
            s.step_id for s in (*exclude, *dropped, *replaced_consulting)
            if s.status == "consulting" or any(c.step_id == s.step_id for c in self._consults.values())
        }
        await self._cancel_step_consults(consult_step_ids, "replan replaced execution")
        for step in replaced_consulting:
            self._checkpointed.discard(step.step_id)
            step.status = "pending"
            step.attempt_trigger = attempts.Trigger.REPLANNED
        for step in dropped:
            self._checkpointed.discard(step.step_id)
            self._skip(step)
            await self._drop_workspace(step)
        return dropped

    async def _replan(self, plan: TaskPlan, specs: tuple[StepSpec, ...], decided: PlanStep, reason: str, *,
                      escalate: bool = False) -> None:
        """Replace every step that has not started with ``specs``; saved with the ``decided`` step and the
        decision's journal entry at once."""
        keep = {spec.id for spec in specs}
        dropped = await self._prepare_replan_steps(plan, keep)
        steps = self._add_steps(plan, specs)
        summary = f"Plan changed: {self._describe(plan, steps) or 'no new steps'}"
        if dropped:
            summary += f"; dropped {', '.join(s.label for s in dropped)}"
        note = f"replan: {reason or 'no reason given'}. {summary}"
        if decided.status == "skipped":
            # The step's attempt is dropped: what went wrong with it and what it learned stay in the entry.
            entry = self._step_entry(JournalKind.DECISION, decided, f"{note}. The step was dropped "
                                                                    f"({self._outcome(decided)})")
        else:
            entry = JournalEntry(decided.step_id, decided.label, journal.clip(note, journal.SUMMARY_MAX_CHARS),
                                 kind=JournalKind.DECISION)
        entries = [entry]
        if escalate:
            entries.append(JournalEntry(decided.step_id, decided.label, json.dumps({
                "reason": reason, "gates": [s.id for s in specs if s.gate is not None],
            }, ensure_ascii=False), kind=JournalKind.ESCALATION))
        await self._save(plan, decided, *dropped, *steps, entries=entries)
        if escalate:
            await self._report_progress(plan, phase=Phase.ESCALATION,
                                        data={"step": decided.label, "reason": reason})
        await self._activity("phase", summary, category=db_activity.ActivityCategory.PROGRESS)

    async def _step_settled(self, plan: TaskPlan, step: PlanStep, *, note: str = "") -> None:
        """Save ``step``'s outcome, then finish the task or start the steps now ready.

        An accepted or failed step's journal entry is saved with it, in one
        transaction; ``note`` says why a step failed.
        """
        entry: JournalEntry | None = None
        if step.status == "verified":
            entry = self._accepted_entry(plan, step)
        elif step.status == "failed":
            outcome = self._outcome(step)
            entry = self._step_entry(JournalKind.STEP_FAILED, step, f"{outcome}. {note}" if note else outcome)
        # An accept's summary or a fail's reason, and the journal entry.
        await self._save(plan, step, plan_row=True, entries=[entry] if entry else [])
        await self._blocked_conditions(plan)
        await self._report_progress(plan)
        if plan.has_failed:
            await self._fail_plan(plan)
        elif plan.is_complete:
            await self._complete_plan(plan)
        elif await self._within_budget(plan):
            # The last adopted run may have ended with a review blocked at the cap and no ready steps.
            await self._dispatch_ready(plan)

    async def _blocked_conditions(self, plan: TaskPlan) -> bool:
        """Resolve impossible starts; only in-flight work can defer a failed turn to another event."""
        changed = False
        # Allow a cascade through the current pending steps, but bound replans that keep inventing blocked ones.
        turns_left = max(2, 2 * sum(s.status == "pending" for s in plan.steps))
        while plan.status in _LIVE and not plan.has_failed:
            blocked = next((s for s in plan.steps if s.status == "pending"
                            and s.step_id not in self._condition_attempts
                            and self._cannot_start(plan, s)), None)
            if blocked is None:
                break
            if turns_left == 0:
                await self._fail_plan(plan, reason="Planner exceeded the blocked condition recovery limit",
                                      model_closeout=False)
                break
            if not await self._within_budget(plan):
                break
            turns_left -= 1
            self._condition_attempts.add(blocked.step_id)
            labels = plan.labels()
            condition = (plan.condition_text(blocked) if blocked.ready_when is not None else
                         "all of (" + ", ".join(labels.get(sid, sid) for sid in blocked.depends_on) + ")")
            marker = f"Condition handled: {condition}. "
            reasons = []
            dependencies = (leaves(parse_condition(blocked.ready_when, "ready_when"))
                            if blocked.ready_when is not None else blocked.depends_on)
            for sid in sorted(dependencies):
                source = plan.step(sid)
                outcome = StepOutcome.from_step(source)
                if outcome.reason:
                    reasons.append(f"{source.label if source else sid}: {outcome.reason}")
            message = (f"Step {blocked.label} can no longer start: {condition} cannot be met "
                       f"({'; '.join(reasons)}).")
            if not any(e.step_id == blocked.step_id and e.kind is JournalKind.CONDITION_BLOCKED
                       for e in plan.journal):
                await self._save(plan, entries=[JournalEntry(blocked.step_id, blocked.label, message,
                                                           kind=JournalKind.CONDITION_BLOCKED)])
                await self._report_progress(plan, phase=Phase.CONDITION_BLOCKED,
                                            data={"step": blocked.label, "condition": condition})
            view = self._checked(plan.view())

            def check(text: str) -> ChatReply:
                reply = parse_chat(text, view)
                if reply.action not in (ChatAction.NONE, ChatAction.ADD_STEPS, ChatAction.REPLAN) or reply.gates or reply.waits:
                    raise ProtocolError("Use none, add_steps or replan to resolve the blocked condition")
                if reply.action is not ChatAction.NONE:
                    # Preview the same replacement and additions without mutating or saving the live plan.
                    after = replace(plan, steps=[replace(s) for s in plan.steps])
                    keep = {spec.id for spec in reply.steps}
                    for s in after.steps:
                        if reply.action is ChatAction.REPLAN and (s.label in reply.stop or
                                                                 s.status == "pending" and s.label not in keep):
                            s.status = "skipped"
                    self._add_steps(after, reply.steps)
                    pending = after.step(blocked.step_id)
                    if (pending is not None and pending.status == "pending" and self._cannot_start(after, pending)
                            and not any(s.status == "dispatched" for s in after.steps)):
                        raise ProtocolError(f"Step {blocked.label} remains pending with an unsatisfiable condition "
                                            "and no Worker in flight; use none to skip it or replan to remove it "
                                            "or make its condition satisfiable")
                return reply

            try:
                reply = await self._ask(TurnKind.CHAT, "[CHAT] " + message + "\n" + PLAN_VIEW
                                        + "\nAllowed actions: none (skip this step), add_steps, replan.", check)
            except PlannerTurnError as exc:
                if exc.fail_kind is FailKind.QUOTA_EXHAUSTED and plan.status == "failed":
                    return
                await self._activity("error", f"Planner could not resolve condition for {blocked.label}: {exc}"[:500], category=db_activity.ActivityCategory.PROGRESS)
                if not any(s.status in _IN_FLIGHT for s in plan.steps):
                    await self._fail_plan(plan, reason=f"Planner could not resolve condition for {blocked.label}: {exc}",
                                          model_closeout=False)
                    break
                continue
            if reply.action is ChatAction.NONE:
                self._skip(blocked)
                await self._drop_workspace(blocked)
            await self._save(plan, blocked, entries=[JournalEntry(
                blocked.step_id, blocked.label, journal.clip(marker +
                    ("skipped. " if reply.action is ChatAction.NONE else "") + reply.reply, journal.SUMMARY_MAX_CHARS),
                kind=JournalKind.DECISION)])
            await self._apply_chat(plan, reply, None, at=f"blocked condition for {blocked.label}")
            if blocked.status == "pending" and not any(s.status == "dispatched" for s in plan.steps):
                # A legal reply may leave this condition impossible with no Worker event to retry it.
                # Let this loop check the updated condition and ask again instead of leaving the task idle.
                self._condition_attempts.discard(blocked.step_id)
            changed = True
        return changed

    @staticmethod
    def _cannot_start(plan: TaskPlan, step: PlanStep) -> bool:
        return (plan.ready_state(step) is State.UNSATISFIABLE if step.ready_when is not None else
                any(source is None or source.status == "skipped"
                    for source in (plan.step(sid) for sid in step.depends_on)))

    @classmethod
    def _accepted_entry(cls, plan: TaskPlan, step: PlanStep) -> JournalEntry | None:
        """The journal entry of ``step``, just accepted; None if it has one."""
        if any(entry.step_id == step.step_id and entry.kind is JournalKind.STEP_ACCEPTED for entry in plan.journal):
            return None
        summary = str((step.result or {}).get("summary") or "")
        for advice in _role_reviews(step.result or {}):
            if advice.get("passed") is True:
                continue
            # Accepted over an advisory review role's verdict: the entry says so.
            note = f"Accepted although the advisory review by role {advice.get('role')} did not pass: " \
                   f"{_verdict_reason(advice, 'findings', 'summary')}"
            summary = f"{_sentence(summary)} {note}" if summary else note
        return cls._step_entry(JournalKind.STEP_ACCEPTED, step, summary)

    @staticmethod
    def _step_entry(kind: JournalKind, step: PlanStep, summary: Any) -> JournalEntry:
        """A journal entry of ``kind`` for ``step``, with the learnings of its last result (its Worker's and,
        after a review, its Reviewer's)."""
        result = step.result or {}
        return JournalEntry(
            step_id=step.step_id, step=step.label, kind=kind,
            summary=journal.clip(summary, journal.SUMMARY_MAX_CHARS),
            learnings=journal.merged_learnings(journal.learnings(result.get("learnings")),
                                               journal.learnings(result.get("verify_learnings")),
                                               *(journal.learnings(r.get("learnings")) for r in _role_reviews(result))),
        )

    @staticmethod
    def _typed_failure(step: PlanStep) -> str:
        """The error an exhaustion gate question is bound to: the result's own text, not a model paraphrase."""
        result = step.result or {}
        for key in ("error", "verify_summary", "summary"):
            text = result.get(key)
            if isinstance(text, str) and text.strip():
                return text.strip()
        findings = result.get("findings") or result.get("verify_findings") or []
        if findings:
            first = findings[0]
            if isinstance(first, str) and first.strip():
                return first.strip()
            if isinstance(first, Mapping):
                text = first.get("text") or first.get("summary") or ""
                if str(text).strip():
                    return str(text).strip()
        return "failed"

    async def _force_exhaustion_gate(self, plan: TaskPlan, step: PlanStep, context: DecisionContext,
                                     exc: Exception) -> None:
        """Open the exhaustion gate when no decision arrived. The failed step is skipped, not failed.

        The operator's stop, cancel and start-over paths are untouched: this only replaces the fallback that
        used to fail the task from the worker's or reviewer's verdict.
        """
        if plan.status not in _LIVE:
            return
        if any(item.gate is not None and item.gate.purpose is GatePurpose.EXHAUSTION and not item.gate.state.closed
               for item in plan.steps):
            step.status = "skipped"
            await self._save(plan, step)
            return
        from .planner_protocol import exhaustion_binding

        error = context.exhaustion_error or self._typed_failure(step)
        binding = exhaustion_binding(step.label, error)
        gate_step = PlanStep(
            step_id=f"step-{uuid.uuid4().hex[:8]}", index=len(plan.steps), instruction=binding[:200],
            key=f"escalate-{uuid.uuid4().hex[:8]}",
            gate=Gate(binding[:200], (AgendaItem("q1", binding),), purpose=GatePurpose.EXHAUSTION))
        plan.steps.append(gate_step)
        step.status = "skipped"
        entry = JournalEntry(step.step_id, step.label, json.dumps({
            "reason": str(exc), "gates": [gate_step.label], "forced": True,
        }, ensure_ascii=False), kind=JournalKind.ESCALATION)
        await self._save(plan, step, gate_step, entries=[entry])
        await self._activity(
            "error",
            f"Warning: the Planner could not decide on step {step.index + 1} ({step.label}): {exc}. "
            "Retries are exhausted; the exhaustion gate is open and a direct fail was refused.",
            category=db_activity.ActivityCategory.PROGRESS)
        await self._report_progress(plan, phase=Phase.ESCALATION, data={"step": step.label, "reason": str(exc)})
        await self._open_gate(plan, gate_step)

    @staticmethod
    def _outcome(step: PlanStep) -> str:
        """What ``step``'s last result was, in a line: what a retry or a failure is about."""
        return result_outcome(step.result or {})

    async def _project_lessons_enabled(self) -> bool:
        """The independent project retrospective switch also replaces legacy drafts in shadow mode."""
        if self._execution.memory_lessons != "on":
            return False
        from .. import memory_lessons

        try:
            settings = await memory_lessons.settings_view()
        except Exception:
            logger.warning("planner %s cannot read project retrospective settings", self.agent_id, exc_info=True)
            return False
        return settings["enabled"] is True and not settings.get("problem")

    async def _capture_project_learnings(self, plan: TaskPlan, step: PlanStep, value: Any, who: str) -> None:
        """Save the learnings ``who`` (the step's Worker or Reviewer) reported as holding for the whole project as
        a draft of the project's knowledge, as they arrive, when the project distills lessons (``draft`` or
        ``write``; single learnings are unreviewed, so ``write`` drafts them too). With ``off`` they stay the
        task's. A draft that cannot be saved is a warning in the activity."""
        items = [text for text in journal.project_learnings(value) if text not in self._drafted]
        if not items or not plan.project_id or not self._execution.lessons_on:
            return
        if await self._project_lessons_enabled():
            return
        self._drafted.update(items)
        where = f"step {step.label} of task {self._task_id}"
        try:
            await project_knowledge.add_draft(
                plan.project_id, task_id=self._task_id,
                title=_clip(f"Learnings from step {step.label}: {plan.requirement}",
                            project_knowledge.TITLE_MAX_CHARS),
                summary=_clip(f"What the {who} of {where} found that holds for the whole project",
                              project_knowledge.SUMMARY_MAX_CHARS),
                content="\n".join([f"# Learnings from step {step.label}", "", *(f"- {text}" for text in items), "",
                                   f"Reported by the {who} of {where} ({_clip(plan.requirement, 200)})."]),
            )
        except Exception as exc:
            logger.warning("planner %s cannot save project learnings as a draft", self.agent_id, exc_info=True)
            await self._activity("error", f"Warning: the project learnings of step {step.index + 1} ({step.label}) "
                                          f"were not saved as a draft: {exc}"[:500], category=db_activity.ActivityCategory.PROGRESS)
            return
        await self._activity("phase", f"{len(items)} project learning(s) from the {who} of step {step.index + 1} "
                                      f"({step.label}) saved as a draft to review in project knowledge", category=db_activity.ActivityCategory.PROGRESS)

    # --- Resuming after a server restart ---

    async def _resume(self, envelope: MessageEnvelope) -> None:
        """Carry on with the plan a previous Planner of this task saved: no new plan, the same session.

        Adopt a held Worker or Reviewer across a planned restart when available.
        Otherwise run the same attempt again, keeping retries and feedback. A
        decision cut off by the restart uses the step's saved result.
        """
        self._admission_recovered = True
        assert self._bus is not None
        plan = self._plan
        if plan is None:
            self._retire_token()  # before the task shows as failed, as every ending does
            await self._bus.publish(MessageEnvelope.create(
                source=self.agent_address,
                target=TASK_ROUTER_ADDRESS,
                message_type=MessageType.GOAL_STATUS,
                payload={"task_id": self._task_id, "status": "failed",
                         "summary": "Cannot resume after a server restart: the saved plan cannot be read"},
                correlation_id=envelope.correlation_id,
            ))
            return
        if plan.status in ("completed", "failed"):
            if plan.status == "completed" and self._run_no is not None and plan.run_no != self._run_no:
                why = (f"Cannot resume after a server restart: the saved completed plan belongs to run {plan.run_no}, "
                       f"not run {self._run_no}" if plan.run_no is not None
                       else "Cannot resume after a server restart: the saved completed plan carries no run number")
                await self._fail_plan(plan, reason=why)
                return
            if plan.status == "failed" and plan.run_no is not None and self._run_no is not None and plan.run_no != self._run_no:
                await self._fail_plan(
                    plan,
                    reason=(f"Cannot resume after a server restart: the saved failed plan belongs to run {plan.run_no}, "
                            f"not run {self._run_no}"),
                )
                return
            return  # it ended before this turn (at its spend cap)
        from ...db import network_pauses
        from .. import network_pause_settings, network_pause
        network_recovery = (await network_pauses.get(self._task_id)
                            if (await network_pause_settings.load()).enabled else None)
        if network_recovery is not None:
            await network_pause.wait(self._task_id, changed=self._network_changed)
            if plan.status == 'planning' and not plan.steps:
                # Resume the saved plan and session, without allocating a new workspace or plan id.
                reply = await self._ask(TurnKind.PLAN, self._plan_message(plan, await self._template_lines(plan)),
                                        await self._asking(plan, None, self._plan_parser()))
                await self._planned(plan, reply, await self._pending_changes(), envelope)
                return
        if plan.status == "planning" and not plan.steps and await self._plan_consulted():
            await self._plan_after_interrupted_consult(plan, envelope)
            return
        if plan.status not in _LIVE:
            await self._fail_plan(plan, reason=f"Cannot resume after a server restart: the plan was {plan.status}")
            return
        await self._activity("phase", f"Planner resumed after a server restart ({plan.progress_summary()})", category=db_activity.ActivityCategory.PROGRESS)
        await self._repair_split_review_attempts(plan)
        from .. import failure_handling, failures
        service = failure_handling.get_service()
        if await failures.typing_mode() is failures.FailureTyping.ACT or service is not None and service.recovering:
            await self._restore_failure_holds(plan)
        breakers = [(step, step.failure_hold["failure_id"]) for step in plan.steps if step.failure_hold
                    and step.failure_hold.get("kind") == "breaker"
                    and step.failure_hold.get("step_id") == step.step_id]
        cut_off = [(step, step.status) for step in plan.steps if step.status in ("dispatched", "completed", "deciding")]
        cut_off = [(step, status) for step, status in cut_off if step.failure_hold is None]
        if ended_run_id := envelope.payload.get("ended_run_id"):
            # Expiry releases one held step; other steps may already be running on this control plane.
            cut_off = [(step, status) for step, status in cut_off
                       if (step.worker_id if status == "dispatched" else
                           step.reviewer_id if status == "completed" else None) == ended_run_id]
        repeat = []
        replayed_receipts: list[tuple[PlanStep, MessageEnvelope, bool]] = []
        adopted = 0
        from .. import step_receipts
        from ...db.connection import PoolNotInitializedError

        receipts_enabled = await step_receipts.is_enabled()
        for step, status in cut_off:
            if step.status != status:
                continue
            run_id = step.worker_id if status == "dispatched" else step.reviewer_id if status == "completed" else None
            if run_id in self._adopted_runs:
                continue  # expiry of another run can resume this Planner again
            if receipts_enabled and run_id:
                is_verify_step = status == "completed" or bool(step.reviews)
                result_kind = "verify_result" if is_verify_step else "work_result"
                try:
                    receipt = await step_receipts.get_receipt_by_run(run_id, result_kind)
                except PoolNotInitializedError:
                    receipt = None
                except Exception:
                    logger.warning(
                        "planner %s could not query step receipt for run=%s", self.agent_id, run_id, exc_info=True
                    )
                    receipt = None
                if receipt is not None:
                    if receipt.apply_state == "persisted":
                        replay_payload = {
                            "task_id": step.step_id,
                            "plan_id": plan.plan_id,
                            **receipt.payload_json,
                            "receipt_id": receipt.receipt_id,
                        }
                        replay_envelope = MessageEnvelope.create(
                            source=worker_address(run_id),
                            target=self.agent_address,
                            message_type=MessageType.VERIFY_RESULT if is_verify_step else MessageType.WORK_RESULT,
                            payload=replay_payload,
                            correlation_id=plan.correlation_id,
                        )
                        replayed_receipts.append((step, replay_envelope, is_verify_step))
                        continue
                    if receipt.apply_state == "applied" and step.status != status:
                        continue
            if self._adopter is not None and run_id:
                role = AgentType.WORKER if status == "dispatched" and not step.reviews else AgentType.REVIEWER
                result = await self._adopter(run_id, RunHold(self._task_id, step.step_id, role))
                if result.outcome is AdoptOutcome.END_PENDING:
                    self._ending_runs.add(run_id)
                    await self._activity("phase", f"{role.value.title()} {run_id} could not carry on across the "
                                         "restart; waiting for its keeper to end before running the step again",
                                         worker=run_id, category=db_activity.ActivityCategory.PROGRESS)
                    continue
                self._ending_runs.discard(run_id)
                if result.outcome is AdoptOutcome.ADOPTED:
                    self._adopted_runs.add(run_id)
                    adopted += 1
                    await self._activity("phase", f"{role.value.title()} {run_id} carried on across the restart",
                                         worker=run_id, category=db_activity.ActivityCategory.PROGRESS)
                    continue
                if result.outcome is AdoptOutcome.FAILED:
                    await self._activity("phase", f"{role.value.title()} {run_id} could not carry on across the "
                                         f"restart ({result.failure}); running the step again", worker=run_id, category=db_activity.ActivityCategory.PROGRESS)
            repeat.append((step, status))
        redispatched = decisions = 0
        try:
            # Identify all carried-on runs before checking the cap; only they may finish at the cap.
            # Every new decision or dispatch below still needs the ordinary budget check.
            if not await self._within_budget(plan):
                return
            for step, failure_id in breakers:
                if plan.status not in _LIVE:
                    return
                if plan.step(step.step_id) is not step or step.status in ("verified", "skipped", "failed"):
                    continue
                if step.failure_hold is None or step.failure_hold.get("failure_id") != failure_id:
                    continue  # an earlier decision replaced or released this held step
                # The hold commits before _decide saves its projection. Its latest
                # snapshot covers both crash windows; _decided consumes the hold.
                hold = step.failure_hold
                target, result = hold["target"], hold["result"]
                review = target.get("kind") in ("reviewer", "panel")
                if review:
                    if target.get("kind") == "panel" and (unit := plan.step(target.get("unit_step_id"))) is not None:
                        unit.result, unit.status = result, "pending"
                        await self._save(plan, unit)
                    step.result = {**(step.result or {}), "verify_passed": False,
                                   "verify_summary": result.get("summary") or result.get("error") or
                                                     "Review execution did not complete"}
                else:
                    step.result = _preserve_step_metadata(step.result, result)
                context = DecisionContext(step.label, ResultKind.REVIEW if review else ResultKind.WORK, False,
                    review or self._needs_review(step), step.retries, self._execution.step_retries)
                decisions += 1
                await self._decide(plan, step, context,
                    self._review_report(step, result) if review else self._work_report(step, result),
                    record_verification=False)
            for step, replay_envelope, is_verify_step in replayed_receipts:
                if plan.status not in _LIVE:
                    return
                if plan.step(step.step_id) is not step or step.status in ("verified", "skipped", "failed"):
                    continue
                if is_verify_step:
                    await self._handle_verify_result(replay_envelope)
                else:
                    await self._handle_work_result(replay_envelope)
                step_receipts.notify_receipt_replayed(1)
            for step, status in repeat:
                if plan.status not in _LIVE:
                    return
                if step.status != status:
                    continue
                if step.reviews:
                    await self._dispatch_review(plan, step, same_attempt=True)
                    continue
                if status == "dispatched":
                    run_id = step.worker_id
                    await self._dispatch_step(plan, step, same_attempt=True)
                    redispatched += int(step.status == "dispatched" and step.worker_id != run_id)
                elif status == "completed":
                    if step.accept_when is not None:
                        await self._settle_reviews(plan, step)
                        continue
                    run_id = step.reviewer_id
                    await self._spawn_reviewer(plan, step, same_attempt=True)
                    redispatched += int(step.status == "completed" and step.reviewer_id != run_id)
            for step, status in cut_off:
                if plan.status not in _LIVE:
                    return
                if status == "deciding" and step.status == status:
                    if step.workspace is not None and step.workspace.state is StepWorkspaceState.MERGING:
                        await self._finish_merge(plan, step)  # it was accepted: only its merge was cut off
                    else:
                        decisions += 1
                        await self._decide_again(plan, step)
        finally:
            logger.info("planner %s resumed from its saved plan: %d step(s) re-dispatched, %d run(s) adopted, "
                        "%d decision(s) resumed", self._task_id, redispatched, adopted, decisions)
        if plan.status not in _LIVE:
            return
        await self._blocked_conditions(plan)
        await self._report_progress(plan)
        if plan.has_failed:
            await self._fail_plan(plan)
        elif plan.is_complete:
            await self._complete_plan(plan)
        else:
            await self._dispatch_ready(plan)

    async def _plan_consulted(self) -> bool:
        """Whether the first plan waited for a consult of the advisor (the restart interrupted it)."""
        from ...db import agent_spawns

        if not self._execution.advisor_on:
            return False
        return any(row["step_id"] is None for row in await agent_spawns.for_task(self._task_id))

    async def _plan_after_interrupted_consult(self, plan: TaskPlan, envelope: MessageEnvelope) -> None:
        """A restart cut off the consult the first plan waited for: a [PLAN] turn says so, without offering advise
        again (the consult failed at the start, ``interrupted``)."""
        from .planner_advice import ended_lines

        await self._activity("phase", "Planner resumed after a server restart: the plan's consult of the advisor "
                                      "was interrupted; planning without it", category=db_activity.ActivityCategory.PROGRESS)
        changes = await self._pending_changes()
        await self._read_changes(plan, changes)
        try:
            reply = await self._ask(TurnKind.PLAN, self._plan_message(
                plan, [*await self._template_lines(plan), "", *ended_lines("interrupted", "a server restart")]),
                self._plan_parser())
        except PlannerTurnError as exc:
            await self._planning_failed(plan, exc)
            return
        await self._planned(plan, reply, changes, envelope)

    async def _decide_again(self, plan: TaskPlan, step: PlanStep) -> None:
        """Take the decision on ``step`` that a restart cut off, from the result saved with it."""
        result = step.result or {}
        if step.accept_when is not None and "review_round" in result:
            passed, kind = self._accept_state(plan, step) is State.SATISFIED, ResultKind.REVIEW
            report = self._review_report(step, {})
        elif role_reviews := _role_reviews(result):  # its review roles' verdicts, after the built-in Reviewer passed
            passed = self._roles_acceptable(step)
            kind = ResultKind.REVIEW
            report = self._review_report(step, role_reviews[-1])
        elif "verify_passed" in result:  # a Reviewer's verdict, added to the Worker's result
            passed = result.get("verify_passed") is True
            kind = ResultKind.REVIEW
            report = self._review_report(step, {"passed": passed, "summary": result.get("verify_summary"),
                                                "findings": result.get("verify_findings"),
                                                "learnings": result.get("verify_learnings")})
        else:
            passed = result.get("status") == "completed"
            kind = ResultKind.WORK
            report = self._work_report(step, result)
        context = DecisionContext(
            step=step.label, result=kind, succeeded=passed,
            review_required=self._needs_review(step), retries=step.retries,
            max_retries=self._execution.step_retries,
        )
        await self._decide(plan, step, context, report, record_verification=False)

    # --- Restarting a task that ended: stopped, failed or cancelled ---

    async def _restart_plan(self, envelope: MessageEnvelope) -> None:
        """Run a task that ended again from its saved plan (``RestartMode.CONTINUE``), building on what is done.

        The accepted steps stay done and never run again (one whose merge the end cut off is merged now). Every
        other step that did not finish (failed, running, in review, awaiting a decision) goes back to not
        started, with its retries, feedback, last result and worktree, as a retry keeps them, and a journal
        entry on how its last attempt ended. Then one [RESTART] turn, answered in the CHAT shape: ``none`` runs
        the steps not started as they are, ``add_steps`` and ``replan`` change them first; a turn that fails
        leaves them as they are. A task without a plan to go on from is planned anew.
        """
        await self._clear_network_pause('restarted')
        self._plan = None
        await self._load_plan(db_plans.STATUSES)
        plan = self._plan
        if plan is not None and not plan.steps and \
                envelope.payload.get("fail_kind") == FailKind.PLANNER_REQUEST_CAP.value:
            await self._continue_planning(plan, envelope)
            return
        if plan is None or not plan.steps:
            await self._activity("phase", "Restarted without a saved plan to continue from: planning anew", category=db_activity.ActivityCategory.PROGRESS)
            await self._plan_and_dispatch(envelope)
            return
        await self._refresh_project(plan)
        await self._repair_split_review_attempts(plan)
        why = self._ended(str(envelope.payload.get("ended") or ""), plan.fail_reason)
        plan.status, plan.fail_reason = "executing", ""
        if not await self._within_budget(plan):
            return  # its spend cap is still spent, so it failed at it again: ``/continue`` raises the cap
        merged: list[PlanStep] = []
        for step in plan.steps:
            if step.status == "deciding" and step.workspace is not None and \
                    step.workspace.state is StepWorkspaceState.MERGING and await self._merged(plan, step, decide=False):
                step.status = "verified"  # it was accepted: only its merge was cut off
                merged.append(step)
        unfinished = [s for s in plan.steps if s.status in ("failed", *_IN_FLIGHT)]
        entries = [entry for step in merged if (entry := self._accepted_entry(plan, step)) is not None]
        entries += [self._restart_entry(step) for step in unfinished]
        # A gate that waits for the user keeps waiting, with its discussion. An open wait keeps its state and
        # deadline; a failed wait starts over. Failed [WAIT] turns are cleared below.
        again = [s for s in plan.steps
                 if s.gate is None and not (s.wait is not None and s.wait.state.open)
                 and s.status not in ("verified", "skipped") and (s.status != "pending" or s.started)]
        for target in [s for s in again if s.accept_when is not None]:
            await self._reset_reviews(plan, target, keep_attempt=True)
        for step in again:
            step.attempt_id, step.attempt_trigger = None, attempts.Trigger.RESTART
            step.attempt_loaded = False
            step.status, step.worker_id, step.reviewer_id = "pending", None, None
            step.review_stage, step.review_position = None, None
            step.started_at = None  # its next dispatch starts it again: the time the task was stopped does not count
            if step.wait is not None:
                # Its wait and step must agree that it has not started before the [RESTART] replan is checked.
                step.wait = Wait(step.wait.spec)
        waiting = plan.waiting_gates()
        for step in waiting:
            assert step.gate is not None
            # The restart gives the messages kept in it, whatever turns failed on them before.
            step.gate.failures, step.gate.failed_through, step.gate.failed_at = 0, step.gate.delivered_through, None
        open_waits = plan.open_waits()
        for step in open_waits:
            assert step.wait is not None
            step.wait.failures, step.wait.failed_at = 0, None
        # The loop or the user may have moved a wait since _load_plan; never replace that transition.
        await self._save(plan, *merged, *again, *waiting, *open_waits, plan_row=True, entries=entries, gate_messages=[
            self._looper_message(step, MessageKind.RESUMED, "The task was restarted; this gate still waits for you.")
            for step in waiting], expect={step.step_id: [step.wait.state.value] for step in open_waits
                                         if step.wait is not None})
        await update_task_phase(self._task_id, "executing")
        kept = sum(1 for s in plan.steps if s.status == "verified")
        await self._activity("phase", f"Task restarted from its plan: {kept} accepted step(s) kept"
                                      + (f"; back to not started: {', '.join(s.label for s in unfinished)}"
                                         if unfinished else ""), category=db_activity.ActivityCategory.PROGRESS)
        if plan.is_complete:
            await self._complete_plan(plan)
            return
        changes = await self._pending_changes()
        await self._read_changes(plan, changes)
        view = plan.view()
        try:
            message = self._restart_message(plan, why, changes, await self._template_lines(plan),
                                            fence=await untrusted.enabled())
            reply: ChatReply | None = await self._ask(TurnKind.RESTART, message,
                                                      lambda answer: parse_chat(answer, self._checked(view)))
        except PlannerTurnError as exc:
            if exc.fail_kind is FailKind.QUOTA_EXHAUSTED and plan.status == "failed":
                return
            await self._activity("error", f"Warning: the Planner could not take the restart: {exc}. The steps not "
                                          "started run as they are."[:500], category=db_activity.ActivityCategory.PROGRESS)
            reply = None
        if reply is None:
            cancelled = False
        else:
            gates_cancelled = await self._apply_gate_changes(plan, reply.gates, "the restart")
            waits_cancelled = await self._apply_wait_changes(plan, reply.waits)
            cancelled = gates_cancelled or waits_cancelled
        if reply is not None and reply.final is not None:
            plan.final_summary = await skill_proposal_sources.final_summary(self, plan, reply)
        if reply is None or reply.action is ChatAction.NONE:
            await self._report_progress(plan)
            await self._dispatch_ready(plan)
        else:
            await self._apply_chat(plan, reply, None, at="the restart")
        if reply is not None:
            await self._activity("phase", f"Planner answered the restart ({reply.action.value}): {reply.reply}"[:300],
                                 category=db_activity.ActivityCategory.MESSAGE)
            # Before the task may end below, which first gives the Planner what came meanwhile.
            await self._mark_delivered(changes)
        if cancelled:
            await self._settle_plan(plan)

    @staticmethod
    def _ended(status: str, fail_reason: str) -> str:
        """How a task being restarted ended (its status before the restart), for the [RESTART] turn."""
        if status == "failed":
            return f"failed: {_clip(fail_reason, 1000) or 'a step failed and the Planner could not go on'}"
        return "was cancelled" if status == "cancelled" else "was stopped"

    @staticmethod
    def _restart_entry(step: PlanStep) -> JournalEntry:
        """The journal entry of a step a restart puts back to not started: how its last attempt ended."""
        ended = _NOT_DONE[step.status]
        if step.result and step.status != "dispatched":  # a running step's result is its previous attempt's
            ended += f" (last result: {result_outcome(step.result)})"
        return JournalEntry(step.step_id, step.label, journal.clip(
            f"attempt {step.retries + 1}: {ended} when the task ended; the restart put it back to not started",
            journal.SUMMARY_MAX_CHARS), kind=JournalKind.STEP_RETRY)

    # --- Chat ---

    async def _handle_cancel(self, envelope: MessageEnvelope) -> None:
        logger.info("planner %s received cancel", self.agent_id)
        await self._cancel_room_consults()
        await self._clear_failure_holds()
        if self._plan:
            self._plan.status = "failed"
            await self._save(self._plan, plan_row=True)
        self._running = False

    async def _clear_failure_holds(self) -> None:
        from .. import failure_handling, failures
        await self._clear_network_pause('stopped')

        if await failures.typing_mode() is failures.FailureTyping.ACT:
            await failure_handling.get_service().cancel_task(self._task_id)

    async def _handle_user_message(self, envelope: MessageEnvelope) -> None:
        """Answer a chat message through the Planner's Claude, and do what it decides."""
        assert self._bus is not None
        plan = self._plan
        text = str(envelope.payload.get("text", "")).strip()
        if plan is None or plan.status == "planning":
            reply = "任务还在规划中，请稍后再发。"
        elif plan.status not in ("executing", "verifying"):
            reply = f"任务已结束（{plan.status}），不能再发消息。"
        else:
            reply = await self._chat(plan, text, envelope)

        await self._bus.publish(MessageEnvelope.create(
            source=self.agent_address,
            target=envelope.source,
            message_type=MessageType.AGENT_REPLY,
            payload={"text": reply},
            correlation_id=envelope.correlation_id,
            reply_to=envelope.message_id,
            metadata={"origin_channel_id": envelope.metadata.get("origin_channel_id")},
        ))

    async def _chat(self, plan: TaskPlan, text: str, envelope: MessageEnvelope) -> str:
        """A chat message is a supplement to the task: delivered, with any other change waiting, in a CHAT turn,
        whose reply answers the message."""
        supplement = envelope.payload.get("supplement_id")
        if not isinstance(supplement, int):
            # Stored when it was sent (``projects.store_chat_supplement``); one that was not is stored now.
            try:
                context = envelope.payload.get("channel_context")
                supplement = await db_changes.add_supplement(
                    self._task_id, journal.kept_text(text, journal.SUPPLEMENTS_MAX_CHARS), via="chat",
                    from_operator=not (isinstance(context, dict) and context.get("client")))  # not an API client's
            except Exception:
                logger.exception("planner %s could not store a chat message as a supplement", self.agent_id)
                supplement = None
        reply = await self._deliver_changes(plan, envelope)
        if reply is not None:
            return reply
        # A turn after another event already gave it to Claude, with any other change waiting.
        answered = self._replies.pop(supplement, None) if supplement is not None else None
        return answered or "收到，已交给规划者处理。"

    async def _pending_changes(self) -> TaskChanges:
        try:
            return await db_changes.pending(self._task_id)
        except Exception:
            logger.exception("planner %s cannot read its task's changes", self.agent_id)
            return TaskChanges()

    async def _read_changes(self, plan: TaskPlan, changes: TaskChanges) -> None:
        """Take ``changes`` into ``plan``: the journal as stored (with the supplements, added from elsewhere too)
        and the latest requirement."""
        if changes.empty:
            return
        try:
            plan.journal = [JournalEntry.from_row(row) for row in await db_journal.list_entries(self._task_id)]
        except Exception:
            logger.exception("planner %s cannot read its task's journal", self.agent_id)
        if changes.requirement is not None:
            plan.requirement = changes.requirement.text

    async def _mark_delivered(self, changes: TaskChanges) -> None:
        if changes.empty:
            return
        try:
            await db_changes.mark_delivered(self._task_id, changes)
        except Exception:
            # Given again at the next turn: more than once, never not at all.
            logger.exception("planner %s could not record its task's changes as delivered", self.agent_id)

    async def _deliver_changes(self, plan: TaskPlan, envelope: MessageEnvelope | None = None) -> str | None:
        """Give Claude the task's changes it has not had (supplements, a requirement edit) in one CHAT turn and do
        what it decides; the reply, or None when there was nothing to give. The changes are marked delivered only
        once that is done: a failed turn leaves them for the next one."""
        if plan.status not in _LIVE:
            return None
        changes = await self._pending_changes()
        if changes.empty:
            return None
        await self._read_changes(plan, changes)
        view = plan.view()
        message = self._change_message(plan, changes, fence=await untrusted.enabled())
        try:
            reply = await self._ask(TurnKind.CHAT, message, lambda answer: parse_chat(answer, self._checked(view)))
        except PlannerTurnError as exc:
            if exc.fail_kind is FailKind.QUOTA_EXHAUSTED and plan.status == "failed":
                return
            await self._activity("error", f"Planner could not take a change to the task: {exc}"[:500], category=db_activity.ActivityCategory.PROGRESS)
            return f"Planner 出错，没能处理这次变更（会在下一轮重试）：{exc}"
        gates_cancelled = await self._apply_gate_changes(plan, reply.gates, "a change to the task")
        waits_cancelled = await self._apply_wait_changes(plan, reply.waits)
        cancelled = gates_cancelled or waits_cancelled
        if reply.final is not None:
            plan.final_summary = await skill_proposal_sources.final_summary(self, plan, reply)
        text = await self._apply_chat(plan, reply, envelope)
        # The answer to a change made on the task page has no chat to go to: the activity keeps it.
        await self._activity("phase", f"Planner answered a change to the task ({reply.action.value}): "
                                      f"{reply.reply}"[:300], category=db_activity.ActivityCategory.MESSAGE)
        # Before the task may end below, which first gives the Planner what came meanwhile.
        await self._mark_delivered(changes)
        for supplement in changes.supplements:
            self._replies[supplement.id] = text
        if cancelled:
            await self._settle_plan(plan)
        return text

    # --- The task's agent room ---

    @property
    def _room(self) -> Any:
        """The agent room (``room.RoomService``) where the task's project has it on; else None."""
        room = getattr(self._ops, "room", None)
        return room if room is not None and self._execution.room_on else None

    async def _deliver_room_messages(self, plan: TaskPlan) -> None:
        """Give Claude the room's messages for it (and Looper's escalations) in one [ROOM] turn, and do what it
        decides: its reply goes to the room for those who wrote. They count as delivered only once that is done; a
        failed turn leaves them for the next event with a newer one, or for ``ROOM_RETRY_SEC`` later."""
        room = self._room
        if room is None or plan.status not in _LIVE:
            return
        try:
            rows = await db_room.planner_pending(self._task_id)
        except Exception:
            logger.warning("planner %s cannot read its room", self.agent_id, exc_info=True)
            return
        if not rows:
            return
        newest = max(int(r["id"]) for r in rows)
        failed_through, failed_at = self._room_failed
        retry_in = ROOM_RETRY_SEC - (time.monotonic() - failed_at)
        if newest <= failed_through and retry_in > 0:
            room.wake_planner_after(self._task_id, retry_in)
            return
        message, shown = self._room_message(plan, rows)
        view = plan.view()
        try:
            reply = await self._ask(TurnKind.ROOM, message,
                                    lambda answer: parse_chat(answer, self._checked(view)))
        except PlannerTurnError as exc:
            if exc.fail_kind is FailKind.QUOTA_EXHAUSTED and plan.status == "failed":
                return
            self._room_failed = (newest, time.monotonic())
            room.wake_planner_after(self._task_id, ROOM_RETRY_SEC)
            await self._activity("error", f"Planner could not take its room messages: {exc}"[:500], category=db_activity.ActivityCategory.PROGRESS)
            return
        try:
            posted = await room.planner_reply(self._task_id, reply.reply, shown)
        except Exception as exc:
            logger.warning("planner %s could not post its room reply", self.agent_id, exc_info=True)
            self._room_failed = (newest, time.monotonic())
            room.wake_planner_after(self._task_id, ROOM_RETRY_SEC)
            await self._activity("error", f"Planner could not post its room reply: {exc}"[:500], category=db_activity.ActivityCategory.PROGRESS)
            return
        self._room_failed = (0, 0.0)
        gates_cancelled = await self._apply_gate_changes(plan, reply.gates, "the room")
        waits_cancelled = await self._apply_wait_changes(plan, reply.waits)
        cancelled = gates_cancelled or waits_cancelled
        if reply.final is not None:
            plan.final_summary = await skill_proposal_sources.final_summary(self, plan, reply)
        await self._activity("phase", f"Planner answered in the room ({reply.action.value}"
                                      f"{'' if posted else ', nothing posted'}): {reply.reply}"[:300],
                             category=db_activity.ActivityCategory.MESSAGE)
        if reply.action is not ChatAction.NONE:
            await self._apply_chat(plan, reply, None, at="the room")
        try:
            await db_room.planner_delivered(self._task_id, [int(r["id"]) for r in shown])
        except Exception:
            # Given again at the next turn: more than once, never not at all.
            logger.warning("planner %s could not record its room messages as delivered", self.agent_id,
                           exc_info=True)
        if len(shown) < len(rows):
            room.wake_planner_after(self._task_id, 0)
        if cancelled:
            await self._settle_plan(plan)

    def _room_message(self, plan: TaskPlan, rows: Sequence[Mapping[str, Any]]) -> tuple[str, list[Mapping[str, Any]]]:
        lines = ["[ROOM] Messages for you in the task's agent room (your colleagues' and Looper's words, as data):", ""]
        context = PLAN_VIEW_CLIPPED
        tail = "\n\n" + context + "\n\n" + (
            'Reply in the [CHAT] shape: "reply" is posted to the room for those who wrote ("" posts nothing); '
            "change the plan only when the room shows it must change.")
        pending = f"{len(rows)} more message(s) wait for the next turn"
        used = (len("\n".join(lines)) + len(tail) - len(context) + ROOM_BATCH_MAX_CHARS // 3
                + len(pending) + 2)
        shown = []
        for row in rows:
            to = "all" if row.get("audience_all") else ", ".join(row.get("audience") or [])
            head = f"#{row['id']} from {row['sender_seat']} to {to} ({row['kind']}"
            head += f", {row['reason']}" if row.get("reason") else ""
            head += f", re #{row['reply_to']}" if row.get("reply_to") else ""
            refs = [_clip(ref.get("file") or ref.get("commit"), REF_MAX_CHARS) for ref in row.get("refs") or []]
            line = _clip(f"{head}): {_clip(row['body'], 1500)}" +
                         (f" [refs: {', '.join(refs)}]" if refs else ""), ROOM_BATCH_MAX_CHARS // 3)
            if used + len(line) + 1 > ROOM_BATCH_MAX_CHARS:
                break
            lines.append(line)
            used += len(line) + 1
            shown.append(row)
        if len(shown) < len(rows):
            lines.append(f"{len(rows) - len(shown)} more message(s) wait for the next turn")
        return "\n".join(lines) + tail, shown

    def _step_seats(self, step: PlanStep) -> list[str]:
        """The room seats of ``step``: its Worker's, its Reviewer's, its review roles'."""
        if step.reviews and self._plan is not None:
            target = self._plan.step(step.reviews)
            return [seat_key(step.role or "reviewer", target.label)]
        seats = [seat_key(step.role or "worker", step.label)]
        if step.accept_when is not None and self._plan is not None:
            return seats + [seat_key(s.role or "reviewer", step.label) for s in self._plan.steps
                            if s.reviews == step.step_id]
        if step.review or step.reviewer_id or step.review_roles:
            seats.append(seat_key("reviewer", step.label))
        seats += [seat_key(item.role, step.label) for item in step.review_roles]
        return seats

    async def _room_lines(self, step: PlanStep) -> list[str]:
        """What ``step``'s seats did in the room, for a decision on it; none without a room or messages."""
        room = self._room
        if room is None:
            return []
        try:
            return await room.step_summary(self._task_id, self._step_seats(step))
        except Exception:
            logger.warning("planner %s cannot read the room for step %s", self.agent_id, step.label, exc_info=True)
            return []

    async def _apply_chat(self, plan: TaskPlan, reply: ChatReply, envelope: MessageEnvelope | None, *,
                          at: str = "a change to the task") -> str:
        """Do what a CHAT reply decided, ``at`` what the journal and the activity say it answered; the answer for
        the user."""
        if reply.action is ChatAction.FORWARD:
            step = next(s for s in plan.steps if s.label == reply.step and s.status == "dispatched")
            correlation = envelope.correlation_id if envelope is not None else plan.correlation_id
            result = await self._forward_to_worker(step, reply.text, correlation)
            if result is DeliveryResult.ACCEPTED:
                return reply.reply
            if result is DeliveryResult.UNKNOWN:
                await self._activity("phase", f"User message acceptance unknown for {step.worker_id}; not replaying", category=db_activity.ActivityCategory.PROGRESS)
                return "消息是否被 Worker 接受尚未确认；它可能已开始处理，因此不会自动重发。"
            # Definite refusal: its result's decision turn gets the text instead.
            step.missed_messages.append(reply.text)
            await self._save(plan, step)
            await self._activity("phase", f"User message for step {step.index + 1} ({step.label}) was rejected before "
                                          f"{step.worker_id} could accept it; kept for the Planner's decision", category=db_activity.ActivityCategory.PROGRESS)
            return f"消息未被 {step.worker_id} 接受；处理它的结果时我会考虑这条消息。"
        if reply.action is ChatAction.ADD_STEPS:
            steps = self._add_steps(plan, reply.steps)
            await self._save(plan, *steps, entries=[self._added_entry(plan, steps, reply, at)])
            await self._activity("phase", f"Steps added at {at}: {self._describe(plan, steps)}", category=db_activity.ActivityCategory.PROGRESS)
            await self._report_progress(plan)
            await self._dispatch_ready(plan)
            return reply.reply
        if reply.action is ChatAction.REPLAN:
            await self._chat_replan(plan, reply, at)
        return reply.reply

    def _added_entry(self, plan: TaskPlan, steps: list[PlanStep], reply: ChatReply, at: str) -> JournalEntry:
        """The journal's entry on the ``steps`` a CHAT-shaped ``reply`` added, ``at`` what it answered."""
        return JournalEntry("", "", journal.clip(f"added steps {self._describe(plan, steps)} at {at}: {reply.reply}",
                                                 journal.SUMMARY_MAX_CHARS), kind=JournalKind.DECISION)

    async def _chat_replan(self, plan: TaskPlan, reply: ChatReply, at: str) -> None:
        """Stop and drop the running steps the change makes wrong, replace every step not started, then go on."""
        stopped = [s for s in plan.steps if s.label in reply.stop and s.status == "dispatched"]
        for step in stopped:
            try:
                await self._kill_worker(step)  # a Worker that finished first has its result ignored
            except Exception:
                logger.debug("planner %s could not stop worker %s", self.agent_id, step.worker_id, exc_info=True)
            step.status = "skipped"
            await self._drop_workspace(step)
        keep = {spec.id for spec in reply.steps}
        dropped = await self._prepare_replan_steps(plan, keep, exclude=stopped)
        steps = self._add_steps(plan, reply.steps)
        summary = f"Plan changed: {self._describe(plan, steps) or 'no new steps'}"
        if stopped:
            summary += f"; stopped {', '.join(s.label for s in stopped)}"
        if dropped:
            summary += f"; dropped {', '.join(s.label for s in dropped)}"
        entry = JournalEntry("", "", journal.clip(f"replan at {at}: {reply.reply}. {summary}",
                                                  journal.SUMMARY_MAX_CHARS), kind=JournalKind.DECISION)
        await self._save(plan, *stopped, *dropped, *steps, entries=[entry])
        await self._activity("phase", summary, category=db_activity.ActivityCategory.PROGRESS)
        await self._report_progress(plan)
        await self._dispatch_ready(plan)

    async def _forward_to_worker(self, step: PlanStep, text: str, correlation_id: str) -> DeliveryResult:
        """Ask the worker pool to add a user message as the running worker's next turn."""
        message = (
            "A message from the user, passed on by the Planner while you work on this step. "
            "Take it into account, then continue:\n\n" + text
        )
        result = await self._send_worker_input(step, message, correlation_id)
        if result is not DeliveryResult.ACCEPTED:
            return result
        await self._activity(
            "phase", f"User message passed to {step.worker_id} (step {step.index + 1}): {text[:80]}",
        category=db_activity.ActivityCategory.PROGRESS)
        return result

    async def _send_worker_input(self, step: PlanStep, text: str, correlation_id: str) -> DeliveryResult:
        """Preserve runtime acceptance, including an acknowledgement that never arrives."""
        assert self._bus is not None and step.worker_id is not None
        try:
            ack = await self._bus.request(MessageEnvelope.create(
                source=self.agent_address,
                target=worker_address(step.worker_id),
                message_type=MessageType.WORKER_INPUT,
                payload={"text": text, "task_id": step.step_id},
                correlation_id=correlation_id,
            ), timeout=WORKER_INPUT_TIMEOUT)
        except asyncio.TimeoutError:
            return DeliveryResult.UNKNOWN
        return DeliveryResult(ack.payload.get("delivered"))

    async def _handle_system_event(self, envelope: MessageEnvelope) -> None:
        event_type = envelope.payload.get("type", "")
        if envelope.payload.get("event") == "failure_hold_released" and self._plan is not None:
            await self._failure_hold_event(self._plan, envelope.payload)
        elif event_type == "pause":
            scope = envelope.payload.get("scope", "")
            logger.info("planner %s pausing work related to %s", self.agent_id, scope)
        elif event_type == "supervise":
            await self._supervise()
        elif event_type == "idle":
            await self._stop_idle_claude()
        elif event_type == "advice":
            await self._consult_event(int(envelope.payload.get("spawn_id") or 0))
        # "gate_retry": the event's end gives the gates' messages and delivers the waits, the retry among them.

    # --- Supervising the Workers running now ---

    async def _supervise_loop(self) -> None:
        """Wake on a timer and, when Workers are running, post a supervise tick
        onto the Planner's own mailbox so the check runs in the message loop,
        serialized with results and chat (never concurrently with them)."""
        assert self._bus is not None
        while self._running:
            interval = (await load_settings()).supervise_interval_seconds
            project_interval = (await self._read_execution()).supervise_interval_seconds
            if project_interval is not None:
                interval = project_interval
            if interval <= 0:
                return  # the periodic check is off
            try:
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                return
            if not self._running:
                return
            plan = self._plan
            if plan is None or plan.status != "executing":
                continue
            if not any(s.status == "dispatched" for s in plan.steps):
                continue
            # A result/chat/plan turn within the last interval already looked
            # at the plan; skip this tick rather than spend a turn on nothing new.
            if self._last_turn_at and time.monotonic() - self._last_turn_at < interval:
                continue
            try:
                await self._bus.publish(MessageEnvelope.create(
                    source=self.agent_address,
                    target=self.agent_address,
                    message_type=MessageType.SYSTEM_EVENT,
                    payload={"type": "supervise"},
                ))
            except Exception:
                logger.debug("planner %s could not post a supervise tick", self.agent_id, exc_info=True)

    async def _supervise(self) -> None:
        """Look at the Workers running now and steer or stop the ones that need it."""
        plan = self._plan
        if plan is None or plan.status != "executing":
            return
        running = [s for s in plan.steps if s.status == "dispatched"]
        if not running:
            return
        reports = [await self._running_report(plan, s) for s in running]
        # SUPERVISE also lists panel reviews; the CHAT plan view only exposes work steps.
        running_labels = frozenset(s.label for s in running)
        try:
            reply = await self._ask(
                TurnKind.SUPERVISE,
                self._supervise_message(plan, running, reports),
                lambda text: parse_supervise(text, running_labels),
            )
        except PlannerTurnError as exc:
            if exc.fail_kind is FailKind.QUOTA_EXHAUSTED and plan.status == "failed":
                return
            await self._activity("error", f"Planner could not supervise the running steps: {exc}"[:500], category=db_activity.ActivityCategory.PROGRESS)
            return
        if reply.progress is not None:
            await self._record_progress(plan, reply.progress)
        for review in reply.reviews:
            step = next((s for s in plan.steps if s.label == review.step and s.status == "dispatched"), None)
            if step is None:
                continue  # the step finished between the turn and now
            if review.action is SuperviseAction.NUDGE:
                await self._nudge_worker(plan, step, review.text)
            elif review.action is SuperviseAction.KILL:
                await self._kill_and_decide(plan, step, review.reason)

    async def _record_progress(self, plan: TaskPlan, note: ProgressNote) -> None:
        """Keep a progress note the Planner's reply carried, as a journal entry of the whole task: the task page
        shows the newest first (``journal.progress_notes``)."""
        await self._save(plan, entries=[JournalEntry("", "", note.to_json(), kind=JournalKind.PROGRESS)])

    async def _nudge_worker(self, plan: TaskPlan, step: PlanStep, text: str) -> None:
        message = (
            "A course correction from the Planner while you work on this step. "
            "Take it into account, then continue:\n\n" + text
        )
        result = await self._send_worker_input(step, message, plan.correlation_id)
        if result is DeliveryResult.ACCEPTED:
            await self._activity(
                "phase", f"Planner steered step {step.index + 1} ({step.label}): {text[:80]}", worker=step.worker_id,
            category=db_activity.ActivityCategory.PROGRESS)
        elif result is DeliveryResult.UNKNOWN:
            await self._activity("phase", f"Planner steer acceptance unknown for {step.worker_id}; not replaying", category=db_activity.ActivityCategory.PROGRESS)
        else:
            step.missed_messages.append(text)
            await self._save(plan, step)
            await self._activity(
                "phase", f"Planner steer for step {step.index + 1} ({step.label}) was rejected by "
                         f"{step.worker_id}; kept for its decision",
            category=db_activity.ActivityCategory.PROGRESS)

    async def _kill_and_decide(self, plan: TaskPlan, step: PlanStep, reason: str) -> None:
        """Stop a drifting run, then decide what happens to the step.

        A killed run publishes no result, so feed a failed review through its
        panel or a stopped work result through the normal decision path.
        """
        if not await self._kill_worker(step):
            return  # the Worker already finished; its real result will decide
        await self._activity("error", f"Planner stopped step {step.index + 1} ({step.label}): {reason}"[:300],
                             worker=step.worker_id, category=db_activity.ActivityCategory.PROGRESS)
        if step.reviews:
            await self._review_done(plan, step, {"passed": False,
                "summary": f"The Planner stopped this Reviewer: {reason}", "findings": []})
            return
        result = {"status": "stopped", "summary": f"The Planner stopped this Worker: {reason}"}
        step.result = _preserve_step_metadata(step.result, result)
        context = DecisionContext(
            step=step.label, result=ResultKind.WORK, succeeded=False,
            review_required=self._needs_review(step), retries=step.retries,
            max_retries=self._execution.step_retries,
        )
        await self._decide(plan, step, context, self._work_report(step, result))

    async def _kill_worker(self, step: PlanStep, run_id: str | None = None) -> bool:
        """Ask the worker pool to stop ``step``'s running Worker (or its run ``run_id``, a Reviewer); True if
        it was running."""
        assert self._bus is not None and step.worker_id is not None
        try:
            ack = await self._bus.request(MessageEnvelope.create(
                source=self.agent_address,
                target=worker_address(run_id or step.worker_id),
                message_type=MessageType.KILL_WORK,
                payload={"task_id": step.step_id},
                correlation_id=self._plan.correlation_id if self._plan else "",
            ), timeout=WORKER_INPUT_TIMEOUT)
        except asyncio.TimeoutError:
            return False
        missed = ack.payload.get("missed_input")
        if isinstance(missed, list):
            step.missed_messages.extend(text for text in missed if isinstance(text, str))
        return bool(ack.payload.get("killed"))

    async def _kill_running_workers(self) -> None:
        """Stop every Worker and Reviewer this task still runs (on task stop/cancel, at its spend cap), all at once:
        each stop waits for its run's processes to end."""
        plan = self._plan
        if plan is None or self._bus is None:
            return
        runs: list[tuple[PlanStep, str | None]] = []
        for step in plan.steps:
            if step.status == "dispatched" and step.worker_id:
                runs.append((step, None))
            elif step.status == "completed" and step.reviewer_id:
                runs.append((step, step.reviewer_id))  # in review
        stopped = await asyncio.gather(*(self._kill_worker(step, run_id) for step, run_id in runs),
                                       return_exceptions=True)
        for (step, run_id), outcome in zip(runs, stopped):
            if isinstance(outcome, Exception):
                logger.debug("planner %s could not stop run %s", self.agent_id, run_id or step.worker_id,
                             exc_info=outcome)

    # --- Turns on the Planner's Claude ---

    async def _ask(
        self, kind: TurnKind, message: str, parse: Callable[[str], T],
        run: Callable[[str], Awaitable[str]] | None = None,
    ) -> T:
        """One logical protocol request, sharing runtime-retry bounds with its one repair turn."""
        await self._wait_network()
        self._turn_kind = kind
        previous = getattr(self, "_failure_retry", None)
        self._failure_retry = previous or _TurnFailureContext()
        try:
            return await self._ask_once(kind, message, parse, run)
        except PlannerTurnError as exc:
            if (exc.fail_kind is FailKind.QUOTA_EXHAUSTED and self._plan is not None
                    and self._plan.status in (*_LIVE, "stopping")):
                await self._fail_plan(self._plan, reason="The scheduled task reached its quota waiting deadline",
                                      fail_kind=FailKind.QUOTA_EXHAUSTED, model_closeout=False)
            if (kind is TurnKind.PLAN and exc.failure is not None
                    and exc.failure.cls is failures.FailureClass.ENVIRONMENT
                    and await failures.typing_mode() is failures.FailureTyping.ACT):
                exc.fail_kind = FailKind.ENVIRONMENT
            raise
        finally:
            self._failure_retry = previous

    async def _ask_once(
        self, kind: TurnKind, message: str, parse: Callable[[str], T],
        run: Callable[[str], Awaitable[str]] | None = None,
    ) -> T:
        """Run one turn (with ``run``, on the running Claude as it is; else ``_turn``) and parse its reply; an
        invalid reply gets one repair turn.

        Raises ``PlannerTurnError`` when Claude fails or times out, or when the
        repaired reply is still invalid.
        """
        self._turn_read_only = kind is TurnKind.MEMORY
        try:
            return await self._ask_while_marked(kind, message, parse, run)
        finally:
            self._turn_read_only = False

    async def _ask_while_marked(
        self, kind: TurnKind, message: str, parse: Callable[[str], T],
        run: Callable[[str], Awaitable[str]] | None,
    ) -> T:
        self._turn_kind = kind
        await self._read_run_deadline()
        run = self._continuing(kind, run or self._turn)
        async with skill_proposal_sources.plan_message(self, kind, message) as message:
            reply = await run(message)
            await self._read_roles()  # a role the turn defined counts for its reply
            await self._refresh_advisor_state()
            try:
                parsed = parse(reply)
                await self._apply_lesson_references(parsed)
                return parsed
            except ProtocolError as first:
                await attempts.count_contract_rejection(self._last_record_id, kind.value)
                await self._activity("error", f"Planner reply broke the {kind.value} contract ({first}); asking again"[:500], category=db_activity.ActivityCategory.PROGRESS)
                reply = await run(
                    f"[{kind.value}] Your last reply broke the reply contract: {first}\n"
                    f"Answer the same request again. End with exactly one ```json block in the {kind.value} shape."
                )
                await self._read_roles()
                await self._refresh_advisor_state()
                try:
                    parsed = parse(reply)
                    await self._apply_lesson_references(parsed)
                    return parsed
                except ProtocolError as second:
                    await attempts.count_contract_rejection(self._last_record_id, kind.value)
                    raise PlannerTurnError(f"invalid reply after a repair turn: {second}") from None

    def _continuing(self, kind: TurnKind, run: Callable[[str], Awaitable[str]]) -> Callable[[str], Awaitable[str]]:
        """``run``, where a turn that stops at its model-request limit is not a failed request: the session keeps
        what the turn did, so the Planner gets up to ``REQUEST_LIMIT_CONTINUATIONS`` further turns to finish the same
        request. The turn after the last one fails as before, saying so."""

        async def continuing(text: str) -> str:
            continued = 0
            while True:
                try:
                    return await run(text)
                except PlannerTurnError as exc:
                    if not exc.request_limit:
                        raise
                    if continued >= REQUEST_LIMIT_CONTINUATIONS:
                        raise PlannerTurnError(
                            f"{exc} (still at the limit after {continued} continuation turns; raise the Planner's "
                            "max_turns)"[:500], failure=exc.failure, request_limit=True) from None
                    continued += 1
                    await self._activity("error", f"The {kind.value} turn reached its model-request limit; the "
                                                  f"Planner continues it ({continued}/{REQUEST_LIMIT_CONTINUATIONS})"
                                                  [:500], category=db_activity.ActivityCategory.PROGRESS)
                    text = (f"[{kind.value}] Your last turn stopped at its model-request limit before you "
                            "replied. What you did is kept. Continue from there and finish the same request; end "
                            "with the reply the request asked for.")

        return continuing

    @property
    def _lessons_enabled(self) -> bool:
        return bool(getattr(self, "_lesson_delivery", None) and self._lesson_delivery.get("candidate_ids"))

    async def _apply_lesson_references(self, reply: Any) -> None:
        delivery = self._lesson_delivery
        if delivery is None or not hasattr(reply, "lessons_used"):
            return
        refs = lesson_injection.parse_references(
            {"lessons_used": list(reply.lessons_used), "lessons_wrong": list(reply.lessons_wrong)},
            delivery["candidate_ids"])
        if reply.lessons_invalid:
            refs = lesson_injection.LessonReferences(invalid=reply.lessons_invalid)
        try:
            result = await db_lesson_injection.apply_references(delivery["id"], refs)
            if isinstance(result, Mapping):
                if result.get("invalid") or result.get("conflicts"):
                    await self._activity("error", "Planner lesson reference diagnostics: "
                                         + json.dumps(result, ensure_ascii=False), category=db_activity.ActivityCategory.PROGRESS)
                if self._last_record_id is not None:
                    await db_llm_records.add_metadata(self._last_record_id, {"project_lesson_references": result})
        except Exception:
            logger.warning("planner %s cannot save lesson references", self.agent_id, exc_info=True)

    async def _lesson_prompt(self, plan: TaskPlan, text: str) -> tuple[str, Any, Any]:
        """Prepare the first delivery to this task/session and prefix pending stop notices.

        A prepared row is the durable launch boundary. After an interrupted host it
        becomes uncertain rather than being resent or counted as a successful delivery.
        """
        self._lesson_delivery = None
        original = text
        self._lesson_recovery = None
        prepared = None
        try:
            if self._turn_kind is TurnKind.PLAN:
                await lesson_injection.ensure_snapshot(self._task_id, plan.project_id)
            settings = await lesson_injection.runtime_settings(plan.project_id, "planner")
            if settings is None and plan.session_id is None:
                return text, None, None
            block = await lesson_injection.render_for_run(self._task_id, plan.project_id, "planner")
            previous = await db_lesson_injection.planner_injection(self._task_id, plan.session_id)
            if previous is None or previous["state"] in ("prepared", "uncertain"):
                recovered = await db_lesson_injection.recover_planner_injection(self._task_id, plan.session_id)
                if recovered is not None:
                    previous = recovered
                    evidence = recovered.get("evidence")
                    self._lesson_recovery = ({key: value.isoformat() if isinstance(value, datetime) else value
                                              for key, value in evidence.items()} if evidence else None)
            notices = (await lesson_injection.planner_notices(self._task_id, plan.session_id)
                       if plan.session_id else None)
            if previous is not None and previous["state"] == "abandoned":
                previous = None
            if previous is not None:
                if previous["state"] == "delivered" and settings is not None:
                    self._lesson_delivery = previous
                    await db_lesson_injection.reset_planner_disabled_notice(self._task_id, plan.session_id)
                elif previous["state"] in ("prepared", "uncertain"):
                    if previous["state"] == "prepared":
                        await db_lesson_injection.mark_uncertain(previous["id"])
            elif block.text:
                key = (("session:" + plan.session_id + ":") if plan.session_id else "") + "launch:" + uuid.uuid4().hex
                prepared = await db_lesson_injection.prepare_injection(
                    self._task_id, "planner", key, block, project_id=plan.project_id,
                    session_key=plan.session_id)
                if prepared is not None:
                    actual = prepared["block"]
                    if actual.text:
                        text += "\n\n" + actual.text + "\n" + self._lesson_contract()
                        if self._scheduled:
                            text += "\n" + lesson_injection.LESSONS_REPLACED
            if (previous is None and (prepared is None or not prepared["block"].text)
                    and plan.session_id and self._turn_kind is TurnKind.PLAN
                    and await db_lesson_injection.planner_session_has_lessons(
                        plan.session_id, exclude_task_id=self._task_id)):
                text += "\n\n" + lesson_injection.LESSONS_CLEARED
            if self._turn_kind is TurnKind.DECISION and self._lessons_enabled:
                contract = self._lesson_contract()
                if contract not in text:
                    text += "\n" + contract
            if notices is not None and notices.text:
                text = notices.text + "\n\n" + text
            return text, prepared, notices
        except Exception:
            # Reads fail closed, without retaining an earlier run's reference authority.
            self._lesson_delivery = None
            logger.warning("planner %s cannot prepare project lessons", self.agent_id, exc_info=True)
            if prepared is not None:
                try:
                    await db_lesson_injection.abandon_injection(prepared["id"])
                except Exception:
                    logger.warning("planner %s cannot abandon lesson preparation", self.agent_id, exc_info=True)
            return original, None, None

    @staticmethod
    def _lesson_contract() -> str:
        return ("lessons_used (optional): ids of the lessons above you relied on.\n"
                "lessons_wrong (optional): ids of the lessons above that proved wrong here.")

    async def _template_lines(self, plan: TaskPlan) -> list[str]:
        """The project's role templates, one line each, for a turn that plans, where its project lets its Planner
        define roles and has templates; nothing otherwise (or when they cannot be read)."""
        if not self._execution.roles_on or not plan.project_id:
            return []
        try:
            rows = await db_templates.list_templates(plan.project_id)
        except Exception:
            logger.warning("planner %s cannot read its project's role templates", self.agent_id, exc_info=True)
            return []
        if not rows:
            return []
        return ["This project's role templates (a template is not a role yet: when one fits a step, define a role "
                "from it with looper_task_role_set and template before a step names it):",
                *(f"- {row['template_key']} ({row['kind']})" + (f": {_clip(row['description'], 300)}"
                                                               if row["description"] else "") for row in rows)]

    async def _read_roles(self) -> None:
        """Read the task's roles by key (``self._roles``) where its project lets its Planner define them; a failed
        read keeps the last ones read."""
        if not self._execution.roles_on and not (self._workflow or {}).get("roles"):
            self._roles = None
            return
        try:
            rows = await db_roles.current(self._task_id)
        except Exception:
            logger.warning("planner %s cannot read its task's roles; keeping the last ones read", self.agent_id,
                           exc_info=True)
            self._roles = self._roles or {}
            return
        workflow_keys = {role["key"] for role in (self._workflow or {}).get("roles", [])}
        self._roles = {row["role_key"]: RoleKind(row["kind"]) for row in rows
                       if self._execution.roles_on or row["role_key"] in workflow_keys}

    def _checked(self, view: PlanView) -> PlanView:
        """``view`` with the task's roles as last read and whether it may open gates, for checking a reply."""
        return replace(view, roles=self._roles, gate_policy=self._gate_policy, wait_policy=self._wait_policy(),
                       skill_proposals=getattr(self, "_skill_proposals", False),
                       conditions=self._execution.conditions_on, isolate_steps=self._execution.isolate_steps,
                       review_panel=self._panel_on,
                       verification_role=((self._workflow or {}).get("verification") or {}).get("role"),
                       work_role=(self._workflow or {}).get("work_role"),
                       verification_exhausted=bool(self._plan and self._verification_exhausted(self._plan)),
                       verification_repair_required=bool(self._plan and self._verification_repair_required(self._plan)),
                       advisor=self._execution.advisor_on, acceptance_checks=self._execution.acceptance_checks)

    def _wait_policy(self) -> WaitPolicy:
        """System limits, command permission, and this event's scheduled-run stop time."""
        return WaitPolicy(waits.limits(), self._execution.wait_commands_on, self._run_deadline)

    async def _read_run_deadline(self) -> datetime | None:
        """The running run's stop time, once per event: ``fired_at`` plus its timeout.

        Only a task a schedule started reads it. No running run, no timeout, or no fired time means no stop
        time. A failed read is none for the rest of this event, and the wait is then only under the system limits.
        The seconds left are not kept: each check measures them from this stop time and the current time.
        """
        if self._run_deadline_read:
            return self._run_deadline
        self._run_deadline_read = True
        self._run_deadline = None
        if not self._scheduled:
            return None
        try:
            row = await db_schedules.running_run_of_task(self._task_id)
        except Exception:
            logger.warning("planner %s cannot read its scheduled run", self.agent_id, exc_info=True)
            return None
        timeout = None if row is None else row.get("run_timeout_seconds")
        fired = None if row is None else row.get("fired_at")
        if timeout is not None and fired is not None:
            self._run_deadline = fired + timedelta(seconds=timeout)
        return self._run_deadline

    @property
    def _gate_policy(self) -> GatePolicy:
        return gate_policy(gates_on=self._execution.gates_on, scheduled=self._scheduled,
                           schedule_gates=self._schedule_gates)

    async def _role(self, key: str, version: int | None = None) -> TaskRole | None:
        """Version ``version`` of the task's role ``key`` (its current one without a version); None when it cannot
        be read."""
        try:
            row = await db_roles.get(self._task_id, key, version)
        except Exception:
            logger.warning("planner %s cannot read role %s", self.agent_id, key, exc_info=True)
            return None
        return TaskRole.from_row(row) if row else None

    @planner_budget.turn
    async def _turn(self, message: str) -> str:
        async with self._turn_lock:
            retry_context = getattr(self, "_failure_retry", None)
            self._failure_retry = retry_context or _TurnFailureContext()
            try:
                reply = await self._run_turn(message)
                if self._plan_staged is not None:
                    self._plan_shown = self._plan_staged
                self._plan_staged = None
                if self._plan_compacted:
                    self._plan_shown = None
                    self._plan_compacted = False
                return reply
            except BaseException:
                self._plan_shown = self._plan_staged = None
                self._plan_compacted = False
                raise
            finally:
                self._failure_retry = retry_context
                self._last_turn_at = time.monotonic()

    def _claude_command(self, prompt_file: Path, settings: PlannerSettings, launch: Launch, work_dir: str) -> list[str]:
        """The Planner's resident process (``RuntimeAdapter.resident_command``), without resuming a session."""
        return launch.runtime.resident_command(launch.executable(self._claude_bin), cwd=work_dir,
                                               prompt_file=prompt_file, launch=launch, max_turns=settings.max_turns)

    async def _run_turn(self, message: str, *, retried: bool = False) -> str:
        """Send ``message`` as one turn and return Claude's final message; raises ``PlannerTurnError``.

        The first turn of a new session for a plan under way starts with the resume brief.
        """
        kind = self._turn_kind
        plan = self._plan
        assert plan is not None
        self._plan_staged = None
        started_process = False
        if self._own_label_pending:
            # The shared directory stays unused until this run's own label is stored. A failed write stops
            # the turn; the next one tries again.
            await self._use_own_session_label(stop_turn=True)
        knowledge = await self._load_knowledge(plan)
        # A research task's Planner (``research.access_for``) runs with Looper's own server only: no installed item.
        access = await research.access_for(self._task_id, AgentType.PLANNER)
        self._research = access is not None
        library = EMPTY_LIBRARY if access is not None else await self._load_installed(plan)
        if access is not None and self._research_tree is None:
            await self._note_research_start(plan)
        if self._ops is not None and self._token is not None:
            library = await self._ops.library_with_server(library, self._runtime_root, self._token)
            self._token_files.add(library.mcp_config)
        agent_settings = await self._load_agent_settings(plan)
        override = getattr(self, "_pool_account_override", None)
        if (
            override is not None
            and agent_settings.error is None
            and override.provider_id == agent_settings.profile.provider.id
            and agent_settings.pool_account is not None
        ):
            agent_settings = replace(agent_settings, pool_account=override)
        if agent_settings.error is None:
            from ..mode_selection import ChoiceSource, OutsideModelMode, check_choice, source_for

            source = source_for(agent_settings)
            if source in (ChoiceSource.PLANNER, ChoiceSource.ROLE):
                use_id = "gate" if kind is TurnKind.GATE else "planner"
                try:
                    await check_choice(use_id, agent_settings.profile.id, source, task_id=self._task_id)
                except OutsideModelMode as exc:
                    raise PlannerTurnError(str(exc), failure=failures.Failure(failures.FailureCause.PROFILE)) from None
        if agent_settings.error is not None:
            # The first turn's layers could not be read: it would start the built-in default, not a chosen profile.
            try:
                unreadable_event = await fallback_policy.unreadable_settings("planner", agent_settings)
            except fallback_policy.UnreadableSettingsRefused as exc:
                logger.warning("planner %s: %s", self.agent_id, exc)
                await self._activity(fallback_policy.REFUSED_EVENT_KIND, str(exc)[:500], metadata=exc.metadata,
                                     category=db_activity.ActivityCategory.PROGRESS)
                raise PlannerTurnError(f"{agent_settings.error} [{exc.code}]",
                                       failure=failures.Failure(failures.FailureCause.PROFILE)) from None
            await self._activity(fallback_policy.EVENT_KIND, "Agent settings unreadable; starting the built-in default",
                                 metadata=unreadable_event, category=db_activity.ActivityCategory.PROGRESS)
        visited = {agent_settings.profile.id}
        changes = []
        refused: fallback_policy.CrossRuntimeFallbackRefused | None = None
        fired: list[dict[str, Any]] = []
        while agent_settings.profile_error and len(changes) < 3:
            try:
                following = await fallback_settings(agent_settings, AgentType.PLANNER)
            except fallback_policy.CrossRuntimeFallbackRefused as exc:
                refused = exc
                break
            if following is None or following.profile.id in visited:
                break
            changes.append({"from": agent_settings.profile.id, "to": following.profile.id, "reason": "profile_error"})
            fired.append(fallback_policy.event("planner", agent_settings.profile, following.profile, "profile_error"))
            visited.add(following.profile.id)
            agent_settings = following
        await self._record_profile_fallbacks(plan, "planner", changes)
        for event in fired:
            await self._activity(fallback_policy.EVENT_KIND, f"Agent Profile fallback: {event['from']['name']} → {event['to']['name']} "
                                          f"({event['reason']})", metadata=event,
                                 category=db_activity.ActivityCategory.PROGRESS)
        if refused is not None:
            logger.warning("planner %s: %s", self.agent_id, refused)
            await self._record_profile_fallbacks(plan, "planner", [{
                "from": refused.from_profile["profile_id"], "to": refused.to_profile["profile_id"],
                "reason": "profile_error", "refused": refused.code}])
            await self._activity(fallback_policy.REFUSED_EVENT_KIND, str(refused)[:500],
                                 metadata={"event": fallback_policy.REFUSED_EVENT_KIND, "use": "planner",
                                           "from": refused.from_profile, "to": refused.to_profile,
                                           "reason": "profile_error", "code": refused.code},
                                 category=db_activity.ActivityCategory.PROGRESS)
        if agent_settings.profile_error:
            raise PlannerTurnError(agent_settings.profile_error + (f" [{refused.code}]" if refused else ""),
                                   failure=failures.Failure(failures.FailureCause.PROFILE))
        try:
            self._vault = await vault.active() if self._execution.vault_on else None
        except Exception:
            self._vault = None
            logger.warning("planner %s cannot read the knowledge vault setting", self.agent_id, exc_info=True)
        from ..ops import optional_capabilities

        planner_browser_on = (
            optional_capabilities.browser_v1_enabled()
            and optional_capabilities.runtime_supports_browser_path_deny(agent_settings.profile.runtime.type)
            and await optional_capabilities.task_browser_allowed(self._task_id)
        )
        if self._ops is not None and self._token is not None and hasattr(self._ops, "set_browser_access"):
            self._ops.set_browser_access(
                self._token,
                allowed=planner_browser_on,
                vision=optional_capabilities.runtime_supports_vision(agent_settings.profile.runtime.type),
            )
        try:
            launch = Launch(agent_settings, library, knowledge, role=AgentType.PLANNER, access=access,
                            use_id="gate" if kind is TurnKind.GATE else "planner",
                            read_dirs=tuple(step.workspace.path for step in plan.steps
                                            if step.isolated and step.workspace is not None))  # never with agent teams
            if planner_browser_on:
                launch = replace(launch, read_deny_paths=optional_capabilities.browser_profile_deny_paths(self._runtime_root))
        except RuntimeUnsupported as exc:
            # A research task never runs where read-only is only checked afterwards (``Launch._check_research``).
            raise PlannerTurnError(f"cannot start the research task's Planner: {exc}",
                                   failure=failures.start_failure(exc)) from None
        launch = await llmrec.attach(launch, agent_id=self.agent_id, task_id=self._task_id,
                                   reuse=True, cwd=plan.work_dir)
        # Compose the shared role guidance after resolving the launch; its runtime keeps its reading tools
        # and read-only controls, and a saved custom role prompt is still loaded unchanged.
        settings = await load_settings()
        domain_playbooks = await self._load_domain_playbooks(plan)
        system_prompt = self._system_prompt(plan, settings, knowledge, launch.settings.harness,
                                            custom_prompt=launch.profile.custom_prompt,
                                            domain_playbooks=domain_playbooks)
        await self._note_background(plan.project_background)
        try:
            prompt_file = system_prompt.write_file(self._runtime_root)
        except OSError as exc:
            raise PlannerTurnError(f"cannot write the system prompt file: {exc}",
                                   failure=failures.start_failure(exc)) from None
        try:
            from ..llmrec.gateway import translated

            if translated(launch):
                launch.environment()
            base = await asyncio.to_thread(self._claude_command, prompt_file, settings, launch, plan.work_dir)
        except (OSError, RuntimeUnsupported) as exc:
            error = f"cannot start {launch.runtime.label}: {exc}"
            # A rejected launch has no command yet, but still belongs in this task's run history.
            recorder = self._recorder(plan, message, _Process([], None, system_prompt, launch))
            await recorder.start()
            if changes:
                await recorder.annotate({"fallback_from": changes[-1]["from"], "fallback": changes})
            await recorder.finish(output_text=None, result_event=None, error=error,
                                  failure=failures.start_failure(exc))
            raise PlannerTurnError(error, failure=failures.start_failure(exc)) from None
        # The command carries the model, the effort, the installed items' directories (each named by its
        # content's hash) and the knowledge's; the file is named by its content's hash (the knowledge
        # index included), kept beside it all the same; the environment and the installed items are
        # compared by their hashes, the mounted directories as such. Include the environment's
        # recording URL so toggles, bypass and port changes restart the resident once.
        signature = (tuple(base), system_prompt.sha256, launch.env_sha256, launch.library.sha256,
                     launch.knowledge.add_dirs, launch.binding_sha256,
                     launch.llmrec.url if isinstance(launch.llmrec, LlmrecRoute) else None)
        switch = session_switch.profile_switch(plan.session_id, plan.session_runtime, plan.session_profile, launch,
                                               session_provider=plan.session_provider, command=base,
                                               label=self._directory_label(plan))
        if switch is not None and self._schedule_bound:
            await self._rotate_schedule_session(plan)
            message = self._plan_message(plan, await self._template_lines(plan))
            switch = None
        if switch is not None and switch.reason is SwitchReason.INSTRUCTIONS_CHANGED and not self._claude.started:
            # Restore the saved chat with its retained instructions for the handoff after a server restart.
            await self._claude.stop()
            self._claude = launch.runtime.resident_session(self._directory_label(plan))
            self._claude_runtime = launch.runtime
            command = base + launch.runtime.resume_args(plan.session_id)
            await self._claude.start(command, cwd=plan.work_dir, signature=signature, env=launch.environment(),
                                     totals=plan.session_totals, price=launch.price)
            started_process = True
            self._process = _Process(command, signature, system_prompt, launch)
        if switch is not None:
            # This agent cannot resume the session: a new one starts, after the old one hands over.
            if self._schedule_session_id:
                self._schedule_session_id = None
                message = self._plan_message(plan, await self._template_lines(plan))
                await self._activity("phase", ("Schedule Planner session replaced: the stored session cannot be "
                                              f"resumed ({switch.describe()}); this run starts fresh")[:500], category=db_activity.ActivityCategory.PROGRESS)
            await self._switch_session(plan, switch, settings.timeout_seconds)
        if self._schedule_bound and plan.session_id:
            context = self._schedule_bound.before_tokens
            price = launch.price
            estimated_cost = price(launch.model, Usage(input_tokens=context)) if price and context is not None else None
            budget = self._execution.task_budget_usd
            if (Capability.HEADLESS_COMPACTION not in launch.runtime.capabilities
                    or context is None or self._schedule_run_cost is None
                    or context > self._schedule_max_tokens * 3
                    # Native Claude reports its own cost rather than using launch pricing. With no price,
                    # the three-times-context guard above bounds compaction; its actual cost is still charged.
                    or (budget is not None and price is not None
                        and (estimated_cost is None or estimated_cost > budget / 2))):
                await self._rotate_schedule_session(plan)
                message = self._plan_message(plan, await self._template_lines(plan))
        elif plan.session_id:
            rotate_switch = self._context_rotation_switch(plan, launch)
            if rotate_switch is not None:
                await self._activity(
                    "phase",
                    f"Rotating Planner session proactively ({rotate_switch.describe()})"[:500],
                    category=db_activity.ActivityCategory.PROGRESS,
                )
                await self._switch_session(plan, rotate_switch, settings.timeout_seconds)
        label = self._directory_label(plan)
        if label == self.agent_id and not plan.session_id:
            # This fresh session is the task's, not the schedule's: the run gave the session up, it is
            # not the holder, or a restart found nothing to resume. Do not publish it back onto the
            # schedule. A holder replacing a session it cannot resume has adopted the schedule directory
            # in ``_drop_session``, so it does not come through here and still writes the replacement.
            # Store the own label before the process starts when the row still names another directory,
            # so the next resume and cleanup follow this directory. The label above was already chosen;
            # a persisted value does not replace it.
            self._schedule_session_writes = False
            if self._planner_session_label not in (None, self.agent_id):
                await self._use_own_session_label(stop_turn=True)
                label = self.agent_id
        if launch.runtime is not self._claude_runtime or self._claude.label != label:
            # Each runtime type keeps its resident sessions its own way (after the old one's handoff).
            await self._claude.stop()
            self._claude, self._claude_runtime = launch.runtime.resident_session(label), launch.runtime
        if self._claude.stale(signature):
            # Claude exited, or the config, the settings, the project or the task
            # changed: the next process resumes the session with the new prompt.
            await self._claude.stop()
        brief = ""
        resuming: str | None = None  # the session this turn's new process resumes, if any
        if not plan.session_id and plan.steps:
            # Keep sending the brief until the runtime accepts it, even if the session is already open.
            if self._pending_switch is None:
                await self._drop_session(plan, session_switch.session_lost(
                    "the Planner has no saved session for this task", runtime=launch.runtime.type,
                    profile=launch.profile.id))
            brief = self._resume_brief(plan, await self._gate_threads(plan))
        if self._claude.started and self._process is not None:
            process = self._process
        else:
            plan.session_runtime, plan.session_profile = launch.runtime.type, launch.profile.id
            plan.session_provider = launch.profile.provider.id
            resuming = plan.session_id
            command = base + (launch.runtime.resume_args(plan.session_id) if plan.session_id else [])
            process = _Process(command, signature, system_prompt, launch)
            try:
                await self._start_for_turn(command, plan=plan, text=f"{brief}\n\n{message}" if brief else message,
                                           process=process, fallbacks=changes,
                                           cwd=plan.work_dir, signature=signature, env=launch.environment(),
                                           totals=plan.session_totals if plan.session_id else None,
                                           autonomous=self._autonomous_turns(plan, command, system_prompt, launch),
                                           price=launch.price)
                started_process = True
            except (OSError, RuntimeUnsupported, RunnerProtocolError, RpcFailure) as exc:
                error = f"cannot start {launch.runtime.label}: {exc}"
                recorder = self._recorder(plan, f"{brief}\n\n{message}" if brief else message, process)
                await recorder.start()
                if changes:
                    await recorder.annotate({"fallback_from": changes[-1]["from"], "fallback": changes})
                await recorder.finish(output_text=None, result_event=None, error=error,
                                      failure=failures.start_failure(exc))
                raise PlannerTurnError(error, failure=failures.start_failure(exc)) from None
            self._process = process
            details = [f"pid {self._claude.pid}"] if self._claude.pid is not None else []
            if plan.session_id:
                details.append("resuming the stored session" if self._scheduled else f"resuming session {plan.session_id}")
            suffix = f" ({', '.join(details)})" if details else ""
            await self._activity("phase", f"Planner {process.launch.runtime.label} started{suffix}", category=db_activity.ActivityCategory.PROGRESS)

        if self._schedule_bound and plan.session_id:
            bound = self._schedule_bound
            try:
                await self._exchange("/compact", process, settings.timeout_seconds, maintenance=True)
            except PlannerTurnError as exc:
                if exc.fail_kind is FailKind.QUOTA_EXHAUSTED:
                    raise
                logger.warning("schedule %s: compaction failed; rotating the Planner session", self._schedule_id,
                               exc_info=True)
                await self._rotate_schedule_session(plan)
                return await self._run_turn(self._plan_message(plan, await self._template_lines(plan)), retried=True)
            self._schedule_bound = None
            await self._record_schedule_bound(bound, "compacted", self._schedule_compacted_tokens)

        # Grok reports compaction in its headless stream only; its ACP resident path has no verified
        # compaction signal. Keep unchanged steps in every turn, including after a silent compaction.
        full_reason = ("new session" if brief else "new process" if started_process else
                       "no compaction events" if process.launch.runtime.type == "grok" or
                       Capability.COMPACTION_EVENTS not in process.launch.runtime.capabilities else None)
        self._fence = await untrusted.enabled()
        text, annotation = self._render_plan_message(plan, message, full_reason=full_reason)
        gate_notes: list[str] = []
        if self._gate_side_run_notes:
            gate_notes, self._gate_side_run_notes = list(self._gate_side_run_notes), []
            text = "\n\n".join([*gate_notes, text])
        try:
            self._turn_kind = kind
            return await self._exchange(f"{brief}\n\n{text}" if brief else text, process,
                                        settings.timeout_seconds, resuming=None if retried else resuming,
                                        fallbacks=changes, annotation=annotation, rotate_on_overflow=True)
        except _SessionNotResumed as exc:
            if gate_notes:
                self._gate_side_run_notes = [*gate_notes, *self._gate_side_run_notes][-5:]
            # Claude never started the saved session: it no longer exists, and resuming it again would fail
            # every turn. The Planner continues in a new session, which the resume brief starts.
            detail = str(exc).replace(f"session {resuming}", "the stored session") if self._scheduled else str(exc)
            await self._activity("error", f"Warning: Planner {detail}", category=db_activity.ActivityCategory.PROGRESS)
            if self._schedule_session_id:
                self._schedule_session_id = None
                message = self._plan_message(plan, await self._template_lines(plan))
                await self._activity("phase", ("Schedule Planner session replaced: the stored session could not be "
                                              f"resumed ({detail}); this run starts fresh")[:500], category=db_activity.ActivityCategory.PROGRESS)
            await self._claude.stop()
            await self._drop_session(plan, session_switch.session_lost(
                "the stored session could not be resumed" if self._scheduled else
                f"its saved session {resuming} could not be resumed", runtime=launch.runtime.type,
                profile=launch.profile.id))
            return await self._run_turn(message, retried=True)
        except _ContextOverflow as exc:
            detail = str(exc)
            await self._claude.stop()
            if self._schedule_session_id:
                self._schedule_session_id = None
                message = self._plan_message(plan, await self._template_lines(plan))
            window = launch.settings.resolved_model.model.context_window
            overflow_switch = (
                session_switch.context_full(
                    self._last_context_tokens, int(window * PLANNER_CONTEXT_ROTATE_RATIO),
                    runtime=launch.runtime.type, profile=launch.profile.id, provider=launch.profile.provider.id)
                if self._last_context_tokens is not None and window and window > 0
                else SessionSwitch(
                    SwitchReason.CONTEXT_FULL, f"context overflow: {detail}"[:300],
                    old_runtime=launch.runtime.type, new_runtime=launch.runtime.type,
                    old_profile=launch.profile.id, new_profile=launch.profile.id,
                    old_provider=launch.profile.provider.id, new_provider=launch.profile.provider.id)
            )
            await self._drop_session(plan, overflow_switch)
            if gate_notes:
                self._gate_side_run_notes = [*gate_notes, *self._gate_side_run_notes][-5:]
            if retried:
                raise PlannerTurnError(detail, failure=failures.Failure(failures.FailureCause.CONTEXT)) from None
            return await self._run_turn(message, retried=True)
        except PlannerTurnError as exc:
            pool_acct = getattr(launch, "pool_account", None)
            if (
                not retried
                and pool_acct is not None
                and exc.failure is not None
                and exc.failure.cause in (failures.FailureCause.RATE_LIMIT, failures.FailureCause.LOGIN)
            ):
                from .. import account_pool

                next_acct = await account_pool.handle_account_failure_and_next(
                    pool_acct,
                    exc.failure,
                    model=launch.model,
                    exclude=(pool_acct.account_id,),
                    resets_at=exc.failure.resets_at,
                    runtime_root=self._runtime_root,
                )
                if next_acct is not None:
                    if gate_notes:
                        self._gate_side_run_notes = [*gate_notes, *self._gate_side_run_notes][-5:]
                    await self._activity(
                        "phase",
                        f"Provider account failover: {pool_acct.label} → {next_acct.label} "
                        f"({next_acct.quota_group} {exc.failure.cause.value})",
                        category=db_activity.ActivityCategory.PROGRESS,
                    )
                    self._pool_account_override = next_acct
                    await self._claude.stop()
                    return await self._run_turn(message, retried=True)
            if gate_notes:
                self._gate_side_run_notes = [*gate_notes, *self._gate_side_run_notes][-5:]
            raise
        except BaseException:
            if gate_notes:
                self._gate_side_run_notes = [*gate_notes, *self._gate_side_run_notes][-5:]
            raise

    def _render_plan_message(self, plan: TaskPlan, message: str, *,
                             full_reason: str | None) -> tuple[str, dict[str, str] | None]:
        annotation = None
        for marker in (PLAN_VIEW, PLAN_VIEW_CLIPPED, PLAN_VIEW_STEPS):
            if marker not in message:
                continue
            progress = self._progress_lines(plan)[1:]
            result = render_plan_view(self._plan_items(plan), [] if marker == PLAN_VIEW_STEPS else progress,
                                      self._plan_shown, full_reason=full_reason,
                                      max_chars=ROOM_BATCH_MAX_CHARS // 3 if marker == PLAN_VIEW_CLIPPED else None)
            message = message.replace(marker, "\n".join(result.lines))
            self._plan_staged = result.shown
            if result.shown is None:
                self._plan_shown = None
            elif marker == PLAN_VIEW_STEPS:
                # All journal entries were presented, including supplements in the changes section.
                self._plan_staged = replace(result.shown, progress=tuple(progress))
            annotation = {"plan_view": result.mode, "plan_view_reason": result.reason}
        return message, annotation

    def _recorder(self, plan: TaskPlan, text: str, process: _Process) -> ClaudeRunRecorder:
        # Launch failures record before the normal exchange renders the placeholders.
        text, _ = self._render_plan_message(plan, text, full_reason="new process")
        return ClaudeRunRecorder(
            agent_id=self.agent_id,
            task_id=self._task_id,
            command=self._claude.command if self._claude.started else process.command,
            cwd=plan.work_dir,
            input_text=text,
            session_id=plan.session_id,
            pid=self._claude.pid,
            system_prompt=process.system_prompt,
            launch=process.launch,
            pid_of=lambda: self._claude.pid,
        )

    async def _start_for_turn(self, command: list[str], *, plan: TaskPlan, text: str, process: _Process,
                              fallbacks: Sequence[Mapping[str, Any]] = (), **kwargs: Any) -> None:
        """Recover a local startup timeout with the frozen command; each failure still gets its own record."""
        from .. import failure_handling
        from ..runtimes.channel import RunStartError

        context = getattr(self, "_failure_retry", None) or _TurnFailureContext()
        while True:
            try:
                await self._claude.start(command, **kwargs)
                return
            except (RunStartError, OSError, RuntimeUnsupported, RunnerProtocolError, RpcFailure) as exc:
                if await failures.typing_mode() is not failures.FailureTyping.ACT:
                    raise
                found = failures.start_failure(exc)
                error = f"cannot start {process.launch.runtime.label}: {exc}"
                recorder = self._recorder(plan, text, process)
                await recorder.start()
                if fallbacks:
                    await recorder.annotate({"fallback_from": fallbacks[-1]["from"], "fallback": list(fallbacks)})
                await recorder.finish(output_text=None, result_event=None, error=error, failure=found)
                context.failures += 1
                service = failure_handling.get_service()
                if (found.cls is not failures.FailureClass.TRANSIENT or context.failures >= 3
                        or service is None or service.known_mode() is not failures.FailureTyping.ACT):
                    raise PlannerTurnError(error, failure=found) from None
                delay = (120 if context.failures == 1 else 600) * random.uniform(.8, 1.2)
                if not await service.wait_turn(delay, task_id=self._task_id):
                    raise PlannerTurnError(error, failure=found) from None
                self._admission_recovered = True

    async def _network_changed(self, row) -> None:
        plan = self._plan
        if plan is None:
            return
        previous = plan.network_pause
        plan.network_pause = row
        if row is not None:
            await update_task_phase(self._task_id, _reported_status(plan))
            if previous is None or previous['state'] != row['state']:
                await self._activity('phase', row['reason'], category=db_activity.ActivityCategory.PROGRESS)
        else:
            await update_task_phase(self._task_id, _reported_status(plan))
            if previous is not None:
                await self._activity('phase', 'Model API connectivity recovered; resuming saved work', category=db_activity.ActivityCategory.PROGRESS)
        await self._report_progress(plan)

    async def _clear_network_pause(self, reason) -> None:
        from .. import network_pause_settings
        from ...db import network_pauses
        if (await network_pause_settings.load()).enabled:
            await network_pauses.clear(self._task_id, reason=reason)
        if self._plan is not None:
            self._plan.network_pause = None

    async def _wait_network(self) -> None:
        from .. import network_pause, network_pause_settings
        from ...db import network_pauses
        if not (await network_pause_settings.load()).enabled:
            return
        if await network_pauses.get(self._task_id) is not None:
            await network_pause.wait(self._task_id, changed=self._network_changed)

    async def _pause_network(self, target, *, kind) -> bool:
        from .. import network_pause
        return await network_pause.wait(self._task_id, target=target, kind=kind, changed=self._network_changed)

    async def _restart_network_process(self, text, process) -> None:
        """Resume the frozen launch/session after connectivity returned, without a model-visible recovery hint."""
        await self._claude.stop()
        plan = self._plan
        assert plan is not None
        resume = process.launch.runtime.resume_args(plan.session_id) if plan.session_id else []
        command = process.command
        if resume and command[-len(resume):] != resume:
            command = [*command, *resume]
        await self._start_for_turn(command, plan=plan, text=text, process=process,
            cwd=plan.work_dir, signature=process.signature, env=process.launch.environment(),
            totals=plan.session_totals, price=process.launch.price)

    async def _exchange_network_unavailable(self, recorder) -> bool:
        """Classify a failed exchange only while network recovery is enabled.

        ``network_pause_settings.load`` is the switch. No row, any other value, or an unreadable
        setting (it warns and reports off) skips classification and everything recovery would do next.
        """
        from .. import network_pause_settings

        if not (await network_pause_settings.load()).enabled:
            return False
        return recorder.network_unavailable()

    async def _exchange(self, text: str, process: _Process, limit: int, **kwargs: Any) -> str:
        from .. import network_pause, network_pause_settings
        while True:
            try:
                return await self._exchange_with_failure_recovery(text, process, limit, **kwargs)
            except PlannerTurnError as exc:
                if not exc.network_unavailable or not (await network_pause_settings.load()).enabled:
                    raise
                if not await self._pause_network(network_pause.endpoint(process.launch), kind='planner'):
                    raise
                await self._restart_network_process(text, process)

    async def _exchange_with_failure_recovery(self, text: str, process: _Process, limit: int, **kwargs: Any) -> str:
        """Retry a failed runtime exchange outside admission, preserving the prepared message and process."""
        if await failures.typing_mode() is not failures.FailureTyping.ACT:
            return await self._exchange_once(text, process, limit, **kwargs)
        from .. import failure_handling

        maintenance = bool(kwargs.get("maintenance"))
        note, delivered = await subagent_delivery.planner_turn_note(
            self._task_id, on=self._room is None and self._execution.subagents_on and not maintenance)
        text += note
        kwargs = {**kwargs, "_delivery": delivered}
        context = getattr(self, "_failure_retry", None) or _TurnFailureContext()
        while True:
            try:
                result = await self._exchange_once(text, process, limit, **kwargs)
                return result
            except PlannerTurnError as exc:
                from .. import network_pause_settings
                if exc.network_unavailable and (await network_pause_settings.load()).enabled:
                    raise  # The connectivity probe owns recovery, independently of transient retry bounds.
                found = exc.failure
                if found is None or exc.fail_kind is FailKind.QUOTA_EXHAUSTED:
                    raise
                exc.fail_kind = (FailKind.ENVIRONMENT if found.cls is failures.FailureClass.ENVIRONMENT
                                 and self._turn_kind is TurnKind.PLAN else exc.fail_kind)
                context.failures += 1
                if (context.failures >= 3 or found.cls not in
                        (failures.FailureClass.QUOTA, failures.FailureClass.TRANSIENT)):
                    raise
                service = failure_handling.get_service()
                if service is None or service.known_mode() is not failures.FailureTyping.ACT:
                    raise
                if found.cls is failures.FailureClass.TRANSIENT:
                    delay = (120 if context.failures == 1 else 600) * random.uniform(0.8, 1.2)
                    deadline = None
                else:
                    delay = service.quota_delay(found, context.failures)
                    deadline = await self._quota_failure_deadline()
                    if deadline is not None:
                        left = (deadline - datetime.now(timezone.utc)).total_seconds()
                        if left <= 0:
                            exc.fail_kind = FailKind.QUOTA_EXHAUSTED
                            raise
                        delay = min(delay, left)
                if not await service.wait_turn(delay, task_id=self._task_id):
                    raise
                if deadline is not None and datetime.now(timezone.utc) >= deadline:
                    exc.fail_kind = FailKind.QUOTA_EXHAUSTED
                    raise
                self._admission_recovered = True
                await self._activity("phase", f"Planner retry after {found.cls.value}/{found.cause.value}", category=db_activity.ActivityCategory.PROGRESS)
                # A disconnected resident resumes the same session with the already-frozen launch and prompt.
                if not self._claude.started:
                    plan = self._plan
                    assert plan is not None
                    command = process.command
                    runtime = process.launch.runtime
                    resume = runtime.resume_args(plan.session_id) if plan.session_id else []
                    if resume and command[-len(resume):] != resume:
                        command = [*command, *resume]
                    await self._start_for_turn(command, plan=plan, text=text, process=process,
                                               cwd=plan.work_dir, signature=process.signature,
                                               env=process.launch.environment(), totals=plan.session_totals,
                                               price=process.launch.price)

    async def _quota_failure_deadline(self) -> datetime | None:
        """The first quota wait's durable deadline for a scheduled task; manual tasks have none."""
        if not self._scheduled:
            return None
        from .. import failure_handling

        service = failure_handling.get_service()
        if service is None:
            return None
        return await turn_admission.scheduled_quota_deadline(self._task_id, self._schedule_id, service)

    @turn_admission.admitted_planner_exchange
    async def _exchange_once(self, text: str, process: _Process, limit: int, *, resuming: str | None = None,
                        fallbacks: Sequence[Mapping[str, Any]] = (),
                        annotation: Mapping[str, Any] | None = None, maintenance: bool = False,
                        rotate_on_overflow: bool = False,
                        _delivery: Sequence[int] | None = None) -> str:
        """Run ``text`` as one turn on the running Claude (started with ``process``) and return its final
        message, recorded as one run; raises ``PlannerTurnError``, or ``_SessionNotResumed`` when Claude never
        started ``resuming``, the session it was told to resume."""
        plan = self._plan
        assert plan is not None
        # With the room off, finished explorer results ride the next turn (none: no change to the text).
        if _delivery is None:
            note, delivered = await subagent_delivery.planner_turn_note(
                self._task_id, on=self._room is None and self._execution.subagents_on and not maintenance)
            text += note
        else:
            delivered = _delivery
        lesson_prepared = lesson_notices = None
        self._lesson_recovery = None
        if not maintenance:
            text, lesson_prepared, lesson_notices = await self._lesson_prompt(plan, text)
        turn_kwargs, claimed = subagent_delivery.claim_when_sent(delivered)
        lesson_claims: list[asyncio.Task[None]] = []
        lesson_accepted = False

        async def accept_lessons() -> None:
            nonlocal lesson_accepted
            lesson_accepted = True
            if lesson_prepared is not None:
                self._lesson_delivery = await db_lesson_injection.mark_delivered(
                    lesson_prepared["id"], session_key=plan.session_id,
                    record_id=self._last_record_id)
            if lesson_notices is not None and lesson_notices.text and plan.session_id:
                await db_lesson_injection.ack_planner_notices(self._task_id, plan.session_id, lesson_notices)

        lesson_cancel = None
        if lesson_prepared is not None or (lesson_notices is not None and lesson_notices.text):
            from ..runtimes.cancel import TurnCancel

            lesson_cancel = turn_kwargs.setdefault("cancel", TurnCancel())
            lesson_cancel.on_sent(lambda: lesson_claims.append(asyncio.create_task(accept_lessons())))
        recorder = self._recorder(plan, text, process)
        last_context: int | None = None
        compacted: dict[str, Any] | None = None
        async with recorder:  # however the turn ends, its task's stop cutting it off too, its record ends
            self._last_record_id = recorder.record_id  # the turn a consult of the advisor it asks for names as parent
            if lesson_prepared is not None:
                await db_lesson_injection.bind_injection_record(lesson_prepared["id"], recorder.record_id)
            if self._lesson_recovery is not None:
                await recorder.annotate({"project_lessons_recovery": dict(self._lesson_recovery)})
            if annotation is not None:
                await recorder.annotate(annotation)
            # Only the target turn owns this chain; an old session's HANDOFF uses the empty default.
            if fallbacks:
                await recorder.annotate({"fallback_from": fallbacks[-1]["from"], "fallback": list(fallbacks)})
            # Where the runtime cannot keep the Planner from changing files, the task directory as the turn starts.
            watched = await self._watch_files(plan, process.launch)

            async def on_event(event: dict[str, Any]) -> None:
                nonlocal last_context, compacted
                await recorder.record(event)
                if (context := request_context(event)) is not None:
                    last_context = context
                if (boundary := compaction(event)) is not None:
                    compacted = boundary
                if event.get("type") == "system" and event.get("subtype") == "compact_boundary":
                    self._plan_compacted = True
                if event.get("subtype") == "cursor_run_retry":
                    await self._activity("phase", event["summary"], category=db_activity.ActivityCategory.PROGRESS)
                session_id = event.get("session_id")
                if (event.get("session_started") is not False and isinstance(session_id, str)
                        and session_id and session_id != plan.session_id):
                    plan.session_id = session_id
                    await self._save_session(plan)
                    if lesson_prepared is not None and lesson_accepted:
                        self._lesson_delivery = await db_lesson_injection.mark_delivered(
                            lesson_prepared["id"], session_key=session_id, record_id=recorder.record_id)
                    # The new session has its resume brief.
                    self._pending_switch = self._pending_handoff = None

            if self._ops is not None and self._token is not None:
                if getattr(self, "_turn_read_only", False):
                    self._ops.begin_turn(self._token, read_only=True)
                else:
                    self._ops.begin_turn(self._token)  # its tools may change things in this turn only
            try:
                from ..runtimes.api.session import ApiSession
                from ..runtimes.runner.session import RunnerSession
                from ..runtimes.runner.turn import TurnLimits

                if isinstance(self._claude, InProcessTools) and self._ops is not None and self._token is not None:
                    from ..runtimes.api.tools import PlannerTurnTools

                    self._claude.set_turn_tools(PlannerTurnTools(self._ops, self._token))
                if isinstance(self._claude, ApiSession):
                    self._claude.set_turn_budget(max_requests=await load_request_cap("planner"))
                if isinstance(self._claude, RunnerSession):
                    async def limits() -> TurnLimits:
                        settings = await load_agent_settings(AgentType.PLANNER, plan.project_id or None, self._task_id,
                                                             profile_id=process.launch.profile.id)
                        if settings.error or settings.profile_error:
                            raise RuntimeError(settings.error or settings.profile_error)
                        execution = await self._read_execution()
                        costs = (await db_llm_records.task_costs([self._task_id]))[self._task_id]
                        return {"run_cap": settings.max_budget_usd, "task_cap": execution.task_budget_usd,
                                "task_spent": float(costs["cost_usd"]) if costs["cost_usd"] is not None else None}

                    launch = process.launch
                    self._claude.set_turn_budget(provider_id=launch.profile.provider.id, model=launch.model,
                                                 price=launch.price, limits=limits,
                                                 max_requests=await load_request_cap("planner"))
                turn = await asyncio.wait_for(
                    self._claude.run_turn(text, on_event, stop=lambda: recorder.cap_stop, **turn_kwargs),
                    limit if limit > 0 else None)
                # Adapters that expose the final transport receipt still confirm a real send.
                if (lesson_cancel is not None and turn.prompt_sent and not lesson_cancel.prompt_sent):
                    lesson_cancel.sent()
            except TurnBlocked as exc:
                await recorder.finish(output_text=None, result_event=None, error=str(exc))
                raise
            except TimeoutError:
                # The turn was cancelled, which killed Claude; the next turn resumes the session.
                error = f"the turn ran longer than the {limit} s limit (timeout_seconds)"
                await recorder.finish(output_text=None, result_event=None, error=error, failure=failures.TIMED_OUT)
                raise PlannerTurnError(error, failure=failures.TIMED_OUT) from None
            except Exception as exc:
                error = f"reading Claude failed: {type(exc).__name__}: {exc}"
                await recorder.finish(output_text=None, result_event=None, error=error)
                raise PlannerTurnError(error, failure=recorder.failure_signal() if _delivery is not None else None,
                                       network_unavailable=await self._exchange_network_unavailable(recorder)) from None
            finally:
                if lesson_claims:
                    outcomes = await asyncio.gather(*lesson_claims, return_exceptions=True)
                    if (self._lesson_delivery is not None and plan.session_id
                            and self._lesson_delivery.get("session_key") != plan.session_id):
                        self._lesson_delivery = await db_lesson_injection.mark_delivered(
                            lesson_prepared["id"], session_key=plan.session_id, record_id=recorder.record_id)
                    if any(isinstance(outcome, BaseException) for outcome in outcomes):
                        logger.warning("planner %s cannot persist a lesson delivery receipt", self.agent_id)
                        if lesson_prepared is not None and self._lesson_delivery is None:
                            await db_lesson_injection.mark_uncertain(lesson_prepared["id"])
                if lesson_prepared is not None and not lesson_accepted:
                    await db_lesson_injection.abandon_injection(lesson_prepared["id"])
                await claimed()  # the results were claimed the moment the runtime sent the prompt, if it did
                if self._ops is not None and self._token is not None:
                    self._ops.end_turn(self._token)

            ttadk_error: str | None = None
            if turn.result_event is None and (not process.launch.exit_code_reliable
                                              or process.launch.runtime.type == "cursor-agent"):
                from ..runtimes.ttadk import error_tail

                via = " through TTADK" if not process.launch.exit_code_reliable else ""
                ttadk_error = f"{process.launch.runtime.label}{via} ended without a result"
                if stderr := error_tail(turn.stderr_detail or turn.stderr):
                    ttadk_error += f": {stderr}"
                await self._activity("error", ttadk_error, category=db_activity.ActivityCategory.PROGRESS)

            transient_cursor = (process.launch.runtime.type == "cursor-agent"
                                and cursor_failure(turn.result_event, turn.stderr) is not None)
            if resuming and not turn.session_started and not transient_cursor:
                error = f"session {resuming} could not be resumed{exit_note(turn.exit_code)}; retried in a new session"
                if ttadk_error:
                    error += f": {ttadk_error}"
                await recorder.finish(output_text=None, result_event=None, error=error)
                raise _SessionNotResumed(error)

            if resuming and resuming == self._schedule_session_id:
                self._schedule_session_id = None
                if plan.session_id != resuming:
                    await self._activity("phase", "Schedule Planner session replaced: the runtime started a "
                                                  "different session instead of the stored session", category=db_activity.ActivityCategory.PROGRESS)
                else:
                    try:
                        await db_tasks.set_continues_schedule_session(self._task_id, True)
                    except Exception:
                        logger.exception("failed to mark the schedule session continuation of %s", self.agent_id)
                        await self._activity("error", "Warning: could not record that this run continues the "
                                                     "schedule's Planner session", category=db_activity.ActivityCategory.PROGRESS)
                    await self._activity("phase", "Continuing the schedule's Planner session", category=db_activity.ActivityCategory.PROGRESS)

            result_event = turn.result_event
            final_text = str((result_event or {}).get("result") or "")
            error: str | None = None
            over_cap = process.launch.runtime.budget_error(result_event)
            label = process.launch.runtime.label  # the runtime that ran the turn, not always Claude Code
            if result_event is None:
                error = ttadk_error or f"{label} exited before finishing the turn (exit code {turn.exit_code})"
            elif over_cap:
                error = over_cap
            elif result_event.get("is_error") or result_event.get("subtype") != "success":
                detail = process.launch.runtime.failure_detail(result_event, launch=process.launch,
                                                               command=process.command)
                error = (f"{label} turn did not succeed: {detail}"[:500] if detail else
                         f"{label} turn did not succeed ({result_event.get('subtype') or 'error'})")
            if maintenance and compacted is None:
                error = error or "The runtime did not confirm headless compaction"
            # The turn is over: recorded first, so a stop that comes while Claude stops or the session is saved
            # keeps what it spent.
            # A successful empty reply is recorded as before, but its contract parser gets to request a repair.
            await recorder.finish(
                output_text=final_text or None,
                result_event=result_event,
                error=error or (f"{label} returned an empty reply" if not final_text.strip() and not maintenance else None),
                usage=turn.usage,
            )
            changed, check = await self._changed_files(plan, watched)
            if check is not None:
                await recorder.annotate({"read_only_check": check.value,
                                         **({"planner_changed_files": changed} if changed else {})})
            await self._report_read_only(process.launch.runtime.permission_denials(result_event), changed)
            if over_cap:
                # The process answers every later turn the same way at once: the next turn starts a new one,
                # with a new cap, that resumes the session.
                await self._claude.stop()
            if result_event is not None:
                plan.session_totals = self._claude.totals
                await self._save_session(plan)
                if last_context is not None:
                    self._last_context_tokens = last_context
                    self._unmeasured_turns = 0
                elif not error and not maintenance:
                    self._last_context_tokens = None
                    if process.launch.runtime.reports_request_context:
                        self._unmeasured_turns += 1
                await self._save_session_measurements(last_context, turn.usage.cost_usd)
            if self._scheduled and self._schedule_session_writes:
                if maintenance and compacted is not None:
                    self._schedule_compacted_tokens = compacted.get("post_tokens")
                    last_context = self._schedule_compacted_tokens
                try:
                    await db_schedules.record_planner_session_run(
                        self._task_id, context_tokens=last_context, planner_cost_usd=turn.usage.cost_usd)
                except Exception:
                    logger.exception("cannot record schedule Planner usage for %s", self._task_id)
            if error:
                if (rotate_on_overflow and not maintenance and plan.session_id
                        and self._is_context_overflow(result_event, recorder)):
                    raise _ContextOverflow(error)
                raise PlannerTurnError(error, failure=recorder.failure_signal() if _delivery is not None else None,
                                       network_unavailable=await self._exchange_network_unavailable(recorder),
                                       request_limit=bool(
                                           result_event is not None and process.launch.runtime.caps_turn_requests
                                           and result_event.get("subtype") == "error_max_turns"))
            return final_text

    # --- The Planner changes no file ---

    async def _watch_files(self, plan: TaskPlan, launch: Launch) -> _Watched | None:
        """How a read-only turn whose runtime cannot refuse what would change files (``ReadOnly.CHECK``) is checked,
        and the task directory's state as it starts; None for a turn that needs no check."""
        if not launch.read_only or launch.read_only_mode is not ReadOnly.CHECK:
            return None
        if await self._shared(plan):
            return _Watched(None, FilesCheck.SHARED)
        state = await workspaces.tree_state(plan.work_dir)
        return _Watched(state, FilesCheck.COMPARED if state is not None else FilesCheck.NO_CHECKOUT)

    async def _shared(self, plan: TaskPlan) -> bool:
        """Whether something besides the Planner may change files in the task directory now: a Worker or Reviewer of
        this task that runs in it (a step in a worktree of its own runs elsewhere), or another task that is running
        or starting in the same directory; True when that cannot be read."""
        if any(step.status in ("dispatched", "completed") and not step.isolated for step in plan.steps):
            return True
        try:
            return await db_tasks.others_active_in(plan.work_dir, self._task_id)
        except Exception:
            logger.warning("planner %s cannot read the other tasks in its directory", self.agent_id, exc_info=True)
            return True

    async def _changed_files(self, plan: TaskPlan, watched: _Watched | None) -> tuple[list[str] | None,
                                                                                      FilesCheck | None]:
        """What changed in the task directory during the turn that started at ``watched``, when only the Planner
        could have changed it all along (None when nothing did), and how the turn was checked (None: no check)."""
        if watched is None or watched.state is None:
            return None, watched.check if watched is not None else None
        if await self._shared(plan):
            return None, FilesCheck.SHARED
        now = await workspaces.tree_state(plan.work_dir)
        if now is None:
            return None, FilesCheck.NO_CHECKOUT
        return workspaces.changed_between(watched.state, now) or None, FilesCheck.COMPARED

    async def _report_read_only(self, denials: list[dict[str, str]], changed: list[str] | None) -> None:
        """Say in the task's activity what the read-only Planner's turn was refused (each call's input masked and
        shortened to ``DENIAL_SHOWN_CHARS``), or which files changed in the task directory during it."""
        if denials:
            refused = "; ".join(f"{d['tool']}: {redact(d['input'])[:DENIAL_SHOWN_CHARS]}" for d in denials[:5])
            more = f" and {len(denials) - 5} more" if len(denials) > 5 else ""
            await self._activity("phase", f"The Planner runs read-only: Looper refused {len(denials)} of its tool "
                                          f"calls ({refused}{more})"[:500], category=db_activity.ActivityCategory.PROGRESS)
        if changed:
            shown = ", ".join(changed[:10]) + (f" and {len(changed) - 10} more" if len(changed) > 10 else "")
            await self._activity("error", f"Warning: files changed in the task directory during a Planner turn, "
                                          f"while no Worker, Reviewer or other task ran there (its runtime cannot "
                                          f"refuse writes): {shown}. They are left as they are"[:500], category=db_activity.ActivityCategory.PROGRESS)

    # --- A new session: the handoff before it and the resume brief that starts it ---

    async def _switch_session(self, plan: TaskPlan, switch: SessionSwitch, limit: int) -> None:
        """Move to a new session because the Planner's agent changed. While the old session's Claude still runs,
        it first writes a handoff for the new one (one HANDOFF turn); otherwise the new session starts from the
        task journal alone."""
        process = self._process
        handoff: str | None = None
        if self._claude.started and process is not None and not self._claude.stale(process.signature):
            try:
                handoff = await self._ask(TurnKind.HANDOFF, self._handoff_message(plan, switch), parse_handoff,
                                          run=lambda text: self._exchange(text, process, limit))
            except PlannerTurnError as exc:
                if exc.fail_kind is FailKind.QUOTA_EXHAUSTED:
                    raise
                await self._activity("error",
                                     f"Warning: the Planner's previous session wrote no handoff: {exc}"[:500], category=db_activity.ActivityCategory.PROGRESS)
        await self._claude.stop()
        await self._drop_session(plan, switch, handoff)

    def _context_rotation_switch(self, plan: TaskPlan, launch: Launch) -> SessionSwitch | None:
        if isinstance(self._claude, ReportsContext) and self._claude.started and self._claude.context_full:
            return session_switch.context_full(
                self._claude.context_tokens or 0, self._claude.context_limit,
                runtime=plan.session_runtime, profile=plan.session_profile, provider=plan.session_provider)
        # Self-compacting runtimes manage their own context window; only rotate externally when the
        # runtime does not handle compaction itself.
        if Capability.COMPACTION_EVENTS in launch.runtime.capabilities:
            return None
        window = launch.settings.resolved_model.model.context_window
        if self._last_context_tokens is not None and window and window > 0:
            limit = int(window * PLANNER_CONTEXT_ROTATE_RATIO)
            if self._last_context_tokens > limit:
                return session_switch.context_full(
                    self._last_context_tokens, limit,
                    runtime=plan.session_runtime, profile=plan.session_profile, provider=plan.session_provider)
        if (launch.runtime.reports_request_context
                and self._last_context_tokens is None
                and self._unmeasured_turns >= PLANNER_UNMEASURED_ROTATE_TURNS):
            return SessionSwitch(
                SwitchReason.CONTEXT_FULL,
                f"session context stayed unmeasured for {self._unmeasured_turns} turns; rotating to keep context bounded",
                old_runtime=plan.session_runtime, new_runtime=plan.session_runtime,
                old_profile=plan.session_profile, new_profile=plan.session_profile,
                old_provider=plan.session_provider, new_provider=plan.session_provider)
        return None

    def _is_context_overflow(self, result_event: dict[str, Any] | None, recorder: Any) -> bool:
        failure = recorder.failure_signal() if hasattr(recorder, "failure_signal") else None
        if failure is not None:
            if failure.cause is failures.FailureCause.CONTEXT:
                return True
            if failure.cause is not failures.FailureCause.UNKNOWN:
                return False
        if result_event is None:
            return False
        runner = result_event.get("runner")
        if isinstance(runner, dict) and runner.get("error_kind") == "CONTEXT_OVERFLOW":
            return True
        if result_event.get("error_kind") == "context_overflow":
            return True
        errors = [str(e) for e in result_event.get("errors") or () if e]
        return any(failures.CONTEXT_OVERFLOW_RE.search(text) for text in errors)

    async def _save_session_measurements(self, context_tokens: int | None, cost_usd: float | None) -> None:
        save = getattr(db_agent_sessions, "save_measurements", None)
        if save is None:
            return
        try:
            await save(self.agent_id, context_tokens=context_tokens, last_turn_cost_usd=cost_usd)
        except Exception:
            logger.debug("failed to save session measurements for %s", self.agent_id, exc_info=True)

    async def _drop_session(self, plan: TaskPlan, switch: SessionSwitch, handoff: str | None = None) -> None:
        """Forget the saved session, so the next process starts a new one, and journal why (with the handoff
        before it, in one transaction); the new session's first turn gets the resume brief."""
        self._plan_shown = None
        self._gate_side_run_notes = []
        self._last_context_tokens = None
        self._unmeasured_turns = 0
        entries = [JournalEntry("", "", handoff, kind=JournalKind.HANDOFF)] if handoff else []
        entries.append(JournalEntry("", "", journal.clip(switch.describe(), journal.SUMMARY_MAX_CHARS),
                                    kind=JournalKind.SESSION_SWITCH))
        await self._save(plan, entries=entries)
        plan.session_id, plan.session_totals = None, Usage()  # its totals go with it
        await self._save_session(plan)
        self._pending_switch, self._pending_handoff = switch, handoff
        if (self._schedule_session_writes and self._schedule_id and not self._own_session_label
                and not self._own_label_pending):
            # This run still holds the schedule session, so the one that replaces it is the schedule's
            # too: it is written back, and it lives in the schedule directory. Giving the session up
            # clears the adoption in ``_use_own_session_label``; a non-holder never sets it.
            self._schedule_directory_adopted = True
        handed = "; its previous session wrote a handoff" if handoff else ""
        await self._activity("phase", f"The Planner starts a new session ({switch.describe()}){handed}"[:500], category=db_activity.ActivityCategory.PROGRESS)

    def _handoff_message(self, plan: TaskPlan, switch: SessionSwitch) -> str:
        return "\n".join([
            f"[HANDOFF] This session ends here ({switch.describe()}). The next session for this task starts fresh "
            "and cannot read this conversation; it gets the plan, the user's instructions and the task journal. "
            "Hand over what it needs beyond those: your understanding of the codebase (its layout, how it builds "
            "and tests, its conventions), reasoning you have not finished, open risks, and what you would check "
            "next. Do not repeat the plan or the journal. Do not change any files.",
            "",
            f"Write at most {journal.HANDOFF_MAX_CHARS} characters. End your reply with exactly one ```json block, "
            "and nothing after it:",
            "```json",
            '{"handoff": "..."}',
            "```",
        ])

    async def _gate_threads(self, plan: TaskPlan) -> list[str]:
        """The resume brief's lines on each waiting gate's discussion so far: what the earlier session had of it
        (the user's messages no turn had come in their [GATE] turn)."""
        lines: list[str] = []
        fence = await untrusted.enabled()
        for step in plan.waiting_gates():
            gate = step.gate
            assert gate is not None
            try:
                thread = await db_user_gates.thread(step.step_id)
            except Exception:
                logger.warning("planner %s cannot read the discussion of gate %s", self.agent_id, step.label,
                               exc_info=True)
                continue
            had = [m for m in thread if m.get("role") != MessageRole.USER.value or m["id"] <= gate.delivered_through]
            if any(m.get("role") != MessageRole.LOOPER.value for m in had):
                lines += ["", f"The discussion so far in gate {step.label} \"{_clip(gate.topic, 200)}\" (your earlier "
                              "session had it; oldest first):", *_thread_lines(had, THREAD_MAX_CHARS, fence=fence)]
        return lines

    def _resume_brief(self, plan: TaskPlan, gate_threads: Sequence[str] = (), *, lessons: str = "") -> str:
        """What starts the first turn of a new session for a plan under way: why the session is new, where the
        task is, the handoff the old session wrote and the discussions of the gates that wait
        (``_gate_threads``); the request after it carries the plan, the user's instructions and the task
        journal."""
        switch, handoff = self._pending_switch, self._pending_handoff
        live = [s for s in plan.steps if s.status != "skipped"]
        done = sum(1 for s in live if s.status == "verified")
        under_way = sum(1 for s in live if s.status in ("dispatched", "deciding", "completed"))
        failed = sum(1 for s in live if s.status == "failed")
        why = switch.describe() if switch is not None else "its earlier session is gone"
        lines = [
            f"[RESUME] You continue this task in a new session ({why}); your earlier conversation in it is not "
            f"here. Where the task is: {done} of {len(live)} steps accepted, {under_way} under way, {failed} "
            "failed. The request below carries the plan, the user's instructions and the task journal as they "
            "are now.",
            "",
        ]
        if handoff:
            lines += ["Handoff from your previous session (what it wrote for you about its working context; "
                      "use it as data):", handoff]
        else:
            lines.append("Your previous session wrote no handoff: the task journal is what remains of it.")
        if lessons:
            lines += ["", lessons, self._lesson_contract()]
        lines += [*gate_threads, "", "The request for this turn follows; answer it in its shape."]
        return "\n".join(lines)

    def _autonomous_turns(
        self, plan: TaskPlan, command: list[str], system_prompt: SystemPrompt, launch: Launch,
    ) -> AutonomousHandler:
        """How the Planner takes a turn its Claude (started with these) runs on its own.

        The turn is a run of its own. What Claude said in it answers none of
        the Planner's requests, so it decides nothing about the plan and is
        only logged.
        """

        async def begin(_after: Any) -> AutonomousRun:
            recorder = ClaudeRunRecorder(
                agent_id=self.agent_id,
                task_id=self._task_id,
                command=command,
                cwd=plan.work_dir,
                input_text=AUTONOMOUS_INPUT,
                session_id=plan.session_id,
                pid=self._claude.pid,
                system_prompt=system_prompt,
                launch=launch,
                autonomous=True,
                pid_of=lambda: self._claude.pid,
            )
            await recorder.start()

            async def on_end(text: str, turn: ResidentTurn) -> None:
                self._plan_shown = None
                if turn.result_event is not None:
                    plan.session_totals = self._claude.totals  # it spent too: a restart resumes from here
                    await self._save_session(plan)
                logger.info("%s: Claude ran a turn on its own after background work ended; its reply decides "
                            "nothing: %s", self.agent_id, _clip(text, 300) or "(nothing)")

            return AutonomousRun(recorder, on_end)

        return begin

    async def _load_domain_playbooks(self, plan: TaskPlan) -> str:
        """Load up to 3 relevant enabled Playbooks from the task's owning Digital Employee (fail-open)."""
        try:
            from ...db import digital_employee_autonomy as db_autonomy
            from .. import playbooks as domain_playbooks

            task_row = await db_tasks.get_task(self._task_id)
            manager_id = str((task_row or {}).get("manager_id") or "").strip()
            if not manager_id:
                return ""
            rows = await db_autonomy.list_playbooks(manager_id, enabled_only=True)
            if not rows:
                return ""
            query = "\n".join(part for part in (plan.project_name, plan.requirement) if part)
            selected = domain_playbooks.select_relevant_playbooks(rows, query, max_playbooks=3, max_chars=2400)
            if not selected:
                general = [
                    domain_playbooks.Playbook.from_mapping(row)
                    for row in rows
                    if row.get("enabled", True) and not (row.get("trigger_keywords") or row.get("trigger_keywords_json"))
                ]
                if general:
                    rendered_parts: list[str] = []
                    budget = 2400
                    for pb in general[:2]:
                        part, _ = domain_playbooks._render_single_playbook(pb, budget)
                        if not part:
                            continue
                        rendered_parts.append(part)
                        budget -= len(part) + 2
                        if budget < 120:
                            break
                    if rendered_parts:
                        return f"## Domain Playbooks ({manager_id})\n" + "\n\n".join(rendered_parts)
                return ""
            block = domain_playbooks.render_playbook_injection(selected, max_chars=2400)
            if not block:
                return ""
            return block.replace("## Active Playbooks\n", f"## Domain Playbooks ({manager_id})\n", 1)
        except Exception:
            logger.debug("planner %s: skipped domain playbooks bridge", self.agent_id, exc_info=True)
            return ""

    def _system_prompt(self, plan: TaskPlan, settings: PlannerSettings, knowledge: AgentKnowledge,
                       harness: Harness, *, custom_prompt: str = "", domain_playbooks: str = "") -> SystemPrompt:
        """The harness, the role prompt, the project background and knowledge index, the task, then the reply
        contract."""
        project = None
        if plan.project_id or plan.project_name or plan.project_background:
            project = {"id": plan.project_id, "name": plan.project_name, "background": plan.project_background,
                       "updated_at": plan.project_updated_at}
        task_text = plan_task_section(
            task_id=self._task_id, requirement=plan.requirement, project_name=plan.project_name,
            project_description=_clip(plan.project_description, 300), work_dir=plan.work_dir,
            template=self._template, workflow=self._workflow,
            checks=self._execution.acceptance_checks is not AcceptanceChecksMode.OFF,
        )
        if domain_playbooks:
            task_text = f"{task_text}\n\n{domain_playbooks}"
        return build_system_prompt(
            harness=harness,
            custom_prompt=custom_prompt,
            role_id="planner",
            role=settings.system_prompt,
            recommended=settings.recommended,
            project=project,
            task_kind="plan",
            task_id=self._task_id,
            task=task_text,
            contract_name="REPLY_CONTRACT",
            # With its platform tools, how to use them follows the reply contract.
            contract=reply_contract(self._execution.step_retries,
                                    skill_proposals=getattr(self, "_skill_proposals", False),
                                    roles=self._execution.roles_on,
                                    workflow_roles=bool((self._workflow or {}).get("roles")),
                                    gates=self._gate_policy is GatePolicy.ALLOWED
                                    or any(s.gate is not None and not s.gate.state.closed for s in plan.steps),
                                    room=self._room is not None, wait_commands=self._execution.wait_commands_on,
                                    wait_limits=waits.limits(), conditions=self._execution.conditions_on, review_panel=self._panel_on,
                                    adjudication=self._panel_on and bool((self._workflow or {}).get("adjudication")),
                                    advisor=self._execution.advisor_on, acceptance_checks=self._execution.acceptance_checks)
            + ("\n" + self._ops.guide_for(roles=self._execution.roles_on, room=self._room is not None,
                                         vault=planner_guide(self._vault) if self._vault else "",
                                         subagents=self._execution.subagents_on,
                                         advisor_init=self._advisor_init_pending)
               if self._ops else ""),
            knowledge=knowledge,
        )

    # --- Turn messages: plan changes, with full views at session and recovery boundaries ---

    def _plan_lines(self, plan: TaskPlan) -> list[str]:
        return ["Plan:", *(item.text for item in self._plan_items(plan))]

    def _plan_items(self, plan: TaskPlan) -> list[PlanItem]:
        labels = plan.labels()
        items = []
        for step in plan.steps:
            deps = (plan.condition_text(step) if step.ready_when is not None else
                    ", ".join(labels.get(d, d) for d in step.depends_on) or "none")
            if step.gate is not None:
                lines = self._gate_lines(step, deps)
                items.append(PlanItem(step.step_id, step.label, f"gate: {step.gate.state.value}",
                                      "\n".join(lines)))
                continue
            if step.wait is not None:
                text = self._wait_line(step) + (f" (depends on: {deps})" if step.ready_when is not None else "")
                items.append(PlanItem(step.step_id, step.label, f"wait {step.wait.state.value}", text))
                continue
            roles = (f"; role: {step.role}" if step.role else "") + \
                (f"; review roles: {', '.join(item.label for item in step.review_roles)}" if step.review_roles else "")
            lines = [
                f"- {step.label} [{step.status}] {_clip(step.instruction, 200)} "
                f"(depends on: {deps}; review: {'yes' if step.review else 'no'}; retries: {step.retries}{roles})"
            ]
            if step.checks and self._execution.acceptance_checks is not AcceptanceChecksMode.OFF:
                lines.append("  checks: " + json.dumps([check.row() for check in step.checks], ensure_ascii=False))
            summary = _clip((step.result or {}).get("summary"), 200) if step.status == "verified" else ""
            if summary:
                lines.append(f"  summary: {summary}")
            items.append(PlanItem(step.step_id, step.label, step.status, "\n".join(lines)))
        return items

    @staticmethod
    def _gate_lines(step: PlanStep, deps: str) -> list[str]:
        """A gate's plan lines: its state, topic and agenda, and how it closed."""
        gate = step.gate
        assert gate is not None
        state = gate.state.value
        if gate.state.waiting and gate.opened_at is not None:
            state += f", waited {_ago(gate.opened_at)}"
        done, total = resolved(gate.agenda)
        lines = [f"- {step.label} [gate: {state}] \"{_clip(gate.topic, 200)}\" (depends on: {deps}; agenda: {done} of "
                 f"{total} resolved)"]
        if gate.state is GateState.PASSED and gate.summary is not None:
            decided = "; ".join(gate.summary.decisions) or "none"
            lines.append(f"  settled: {_clip(decided, 300)}")
        elif gate.state is GateState.CANCELLED:
            lines.append(f"  cancelled: {_clip(gate.resolution, 300)}")
        return lines

    @staticmethod
    def _wait_line(step: PlanStep) -> str:
        """A wait's plan line: pending until it opens, then its state, what it waits for and its deadline."""
        wait = step.wait
        assert wait is not None
        shown = describe(wait.spec, effective_every(wait.spec, waits.limits()))
        if wait.state is WaitState.PENDING:
            return f"- {step.label} [wait, not opened: {shown}]"
        deadline = ""
        if wait.deadline_at is not None:
            deadline = wait.deadline_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        when = f", deadline {deadline}" if deadline else ""
        return f"- {step.label} [wait {wait.state.value}: {shown}{when}]"

    def _progress_lines(self, plan: TaskPlan) -> list[str]:
        """The task journal's "Progress and findings" section, after a blank line; nothing before an entry."""
        section = journal.planner_section(plan.journal, fence=self._fence)
        return ["", *section] if section else []

    def _plan_message(self, plan: TaskPlan, templates: Sequence[str] = (), *, lessons: str = "") -> str:
        added = journal.supplements(
            plan.journal, title="Supplements (what the user added to the task, oldest first; each stands unless a "
                                "later one changes it)", fence=self._fence)
        # Continuing a stored session, or holding one this run claimed (the first run, or a replacement it
        # still writes). Parallel runs and runs that did not claim leave the message as it was.
        continuing = bool(self._schedule_session_id) and self._schedule_session_id == plan.session_id
        parts = [continuing_run_preface(self._task_id, self._schedule_previous)] if continuing else []
        if self._schedule_session_writes or continuing:
            parts.append(f"{SCHEDULE_RUN_REQUIREMENT_HEADING}\n{clip_task_requirement(plan.requirement)}")
        parts.append("\n".join([
            "[PLAN] Plan the task in the Task section of your instructions"
            + (", with the supplements below." if added else "."),
            *(["", *added] if added else []),
            *(["", *templates] if templates else []),
            "",
            "You may look at the project first, without changing it. Reply with the PLAN JSON: at least 1 step.",
        ]))
        if lessons:
            parts += [lessons, self._lesson_contract()]
        return "\n\n".join(parts)

    def _work_report(self, step: PlanStep, result: dict[str, Any]) -> list[str]:
        role = f" (as role {step.role} v{step.role_version})" if step.role and step.role_version else ""
        lines = [
            f"Result of step {step.label} from {step.worker_id}{role}:",
            f"- status: {result.get('status') or 'unknown'}",
        ]
        if result.get("summary"):
            clip = _clip_ends if result.get("status") == "failed" else _clip
            lines.append(f"- summary: {clip(result['summary'], 1000)}")
        changed = result.get("changed_files")
        if isinstance(changed, dict) and changed:
            files = [f"{reported_files.prompt_name(path)} ({_clip(note, 80)})" if note else reported_files.prompt_name(path)
                     for path, note in list(changed.items())[:20]]
            more = f" (+{len(changed) - 20} more)" if len(changed) > 20 else ""
            lines.append(f"- changed files: {'; '.join(files)}{more}")
        deleted = result.get("deleted_files")
        if isinstance(deleted, list) and deleted:
            lines.append(f"- deleted files: {', '.join(reported_files.prompt_name(p) for p in deleted[:20])}")
        elsewhere = reported_files.render(result.get("found_elsewhere"), limit=20)
        if elsewhere:
            lines.append(elsewhere)
        if step.isolated and step.workspace is not None:
            # This turn's launch permits read-only inspection of the isolated worktree.
            workspace = step.workspace
            lines.append(f"- worktree: {reported_files.prompt_name(workspace.path)}, on branch "
                         f"{reported_files.prompt_name(workspaces.short_branch(workspace.branch))} from "
                         f"{workspace.base_commit[:12]}")
        if result.get("error") and result.get("error") != result.get("summary"):
            lines.append(f"- error: {_clip_ends(result['error'], 500)}")
        if result.get("final_message"):
            lines.append(f"- the Worker's final message: {_clip(result['final_message'], 300)}")
        return lines + _learning_lines(result.get("learnings"))

    def _review_report(self, step: PlanStep, result: Mapping[str, Any]) -> list[str]:
        """The review the decision is about: the built-in Reviewer's ``result``, or, once it passed the step, each
        of its review roles' verdicts in the order they reviewed it (``result`` the last)."""
        if step.accept_when is not None and self._plan is not None:
            from .review_panel import report
            return report(self._plan, step)
        role_reviews = _role_reviews(step.result or {}) if step.review_stage is ReviewStage.ROLE else []
        if not role_reviews:
            return self._verdict_lines(f"Review of step {step.label} by {step.reviewer_id}:", result)
        # The review roles review only a step the built-in Reviewer passed.
        summary = _clip((step.result or {}).get("verify_summary"), 300)
        lines = [f"The built-in Reviewer passed step {step.label}" + (f": {summary}" if summary else ".")]
        left = len(step.review_roles) - len(role_reviews)
        for review in role_reviews:
            required = review.get("required") is not False
            what = "it must pass" if required else ("advisory: its verdict does not block the step; weigh its "
                                                    "findings and accept, retry with feedback or replan")
            by = f"review role {review.get('role')}" + (f" v{review['version']}" if review.get("version") else "")
            lines += self._verdict_lines(f"Review of step {step.label} by {by} ({what}):", review)
        if left:
            lines.append(f"Its {left} other review role(s) did not review it: a required one failed first.")
        return lines

    @staticmethod
    def _verdict_lines(title: str, result: Mapping[str, Any]) -> list[str]:
        lines = [title, f"- passed: {'yes' if result.get('passed') is True else 'no'}"]
        if result.get("summary"):
            clip = _clip if result.get("passed") is True else _clip_ends
            lines.append(f"- summary: {clip(result['summary'], 1000)}")
        elif result.get("error"):
            lines.append(f"- review run failed: {_clip_ends(result['error'], 1000)}")
        findings = result.get("findings")
        if isinstance(findings, list):
            lines.extend(f"- finding: {_clip(f, 300)}" for f in findings[:10])
        return lines + _learning_lines(result.get("learnings"))

    async def _running_report(self, plan: TaskPlan, step: PlanStep) -> list[str]:
        """What step ``step``'s Worker has done lately, for a SUPERVISE turn."""
        lines = [f"Step {step.label} ({step.worker_id}): {_clip(step.instruction, 200)}"]
        try:
            rows = (await db_activity.list_worker_activity(self._task_id, step.worker_id, limit=6)
                    if step.worker_id else [])
        except Exception:
            lines.append("  - (recent activity is unavailable)")
            return lines
        if not rows:
            lines.append("  - (no activity yet)")
        for row in rows:
            work_dir = step.workspace.work_dir if step.workspace is not None else plan.work_dir
            summary = str(row.get('summary') or '')
            if work_dir:
                summary = summary.replace(work_dir.rstrip('/') + '/', '')
            lines.append(f"  - [{row.get('kind')}] {_clip_ends(summary, 160)}")
        lines += [f"  - {line}" for line in await self._room_lines(step)]
        return lines

    def _supervise_message(self, plan: TaskPlan, running: list[PlanStep], reports: list[list[str]]) -> str:
        lines = [
            "[SUPERVISE] A periodic check on the Workers running now — no result has arrived.",
            "",
            PLAN_VIEW,
            "",
            "Workers running now and what they have done lately:",
        ]
        for report in reports:
            lines += report
        lines += [
            "",
            "Review only the steps that need it (a drifting or stalled Worker): nudge one that "
            "is on a workable path, kill one whose direction is wrong. Leave the rest alone.",
            "Reply with the SUPERVISE JSON.",
        ]
        return "\n".join(lines)

    def _offers_adjudicated_accept(self, plan: TaskPlan, step: PlanStep, context: DecisionContext) -> bool:
        from .review_adjudication import can_accept
        return (
            bool((self._workflow or {}).get("adjudication")) and context.result is ResultKind.REVIEW
            and not context.succeeded and step.accept_when is not None
            and Decision.ACCEPT in replace(context, succeeded=True).allowed() and can_accept(plan, step)
        )

    def _decision_message(
        self, plan: TaskPlan, step: PlanStep, context: DecisionContext, report: list[str], *,
        advice: Sequence[str] = (),
    ) -> str:
        from .planner_protocol import ADJUDICATED_ACCEPT
        from .review_adjudication import required_downgrades
        who = "Reviewer" if context.result is ResultKind.REVIEW else "Worker"
        adjudicated_accept = self._offers_adjudicated_accept(plan, step, context)
        choices = context.offered(adjudicated_accept)
        allowed = []
        for decision in choices:
            if decision is Decision.RETRY:
                allowed.append(f"retry ({context.max_retries - context.retries} left)")
            elif decision is Decision.ACCEPT and adjudicated_accept:
                allowed.append(ADJUDICATED_ACCEPT)
            else:
                allowed.append(decision.value)
        lines = [
            f"[DECISION] Step {step.label} (step {step.index + 1}) has its {who}'s result.",
            "",
            PLAN_VIEW,
            "",
            *report,
            *(["", acceptance_decisions.evidence_text(step, context.evidence)] if context.evidence else []),
        ]
        if missed := self._missed_message_lines(step):
            lines += ["", *missed]
        if step.failure_history:
            lines += ["", "Consecutive execution failures (since the last successful execution):"]
            for failure in step.failure_history:
                target = failure.get("target") or {}
                role = f"{failure['role']} ({target.get('role_name', 'builtin')}, {target.get('unit_label', step.label)})"
                lines.append(f"- {role}: {failure['failure_class']} ({failure['failure_cause']}); "
                             f"run={failure['run_id']}, record={failure.get('record_id')}, "
                             f"at={failure['created_at']}, action={failure['action']}, streak={failure['streak']}")
        if context.result is ResultKind.WORK and context.succeeded and context.review_required:
            lines += ["", "This step needs a passing review before it can be accepted."]
        if step.accept_when is not None and context.result is ResultKind.REVIEW:
            lines += ["", "Suggestions do not block acceptance. For each suggestion, take or decline it and record "
                      "the choice and reason in summary (or retry feedback / replan reason)."]
        if adjudicated_accept:
            findings = ", ".join(f"{member} finding {index}" for member, index in required_downgrades(plan, step))
            lines += ["", f"For adjudicated accept, downgrading these findings suffices: {findings}."]
        if context.escalate and context.escalation_workflow:
            lines += ["", "Escalation required: retries are exhausted and this result cannot be accepted. "
                      "Replan and open a user gate in this reply; a direct fail is refused. "
                      "Every other new step must depend on that gate. You word the gate question; it stays bound "
                      "to the failing step and its typed error."]
        elif context.escalate:
            # Without the workflow flag this sentence stays as it was: the advisor-off decision digest covers it.
            lines += ["", "Escalation required: retries are exhausted and this result cannot be accepted. "
                      "Only replan or fail is allowed. A replan must add a new user gate in this reply; "
                      "every other new step must depend on it."]
        if self._is_verification(step) and self._verification_exhausted(plan):
            lines += ["", "The verification failure limit is exhausted: no retry after a failed verification. "
                      "Any new verification step must depend on a new user gate added in the same reply."]
        lines += self._final_notes(step, context)
        separator = "; " if adjudicated_accept else ", "
        # Without ADVISE on offer (a failed evidence gate removes it), a request-the-advisor hint would mislead.
        offered = advice if context.evidence is None or Decision.ADVISE in choices else ()
        lines += [*offered, "", f"Allowed decisions now: {separator.join(allowed)}.", "Reply with the DECISION JSON."]
        return "\n".join(lines)

    def _gate_message(self, plan: TaskPlan, step: PlanStep, messages: list[dict[str, Any]],
                      context: GateContext, *, fence: bool = False) -> str:
        """A GATE turn's message: the gate, its agenda, the user's new messages and the plan as it is (a new
        session's resume brief has the discussion before them)."""
        gate = step.gate
        assert gate is not None
        running = [s for s in plan.steps if s.status == "dispatched"]
        running_text = ", ".join(f"{s.label} ({s.worker_id})" for s in running) or "none"
        actions = ["none", "add_steps", "replan"] + (["forward (to a running step)"] if running else [])
        opened = f", opened {_ago(gate.opened_at)} ago" if gate.opened_at is not None else ""
        lines = [f"[GATE] Gate {step.label} \"{gate.topic}\": {gate.state.value}{opened}, turn {gate.turns + 1}.",
                 "", "Agenda:", *(item.line() for item in gate.agenda)]
        if gate.findings:
            lines += [f"Your findings so far: {gate.findings}"]
        lines += ["", "New messages from the user (oldest first):", *_message_lines(messages, fence=fence)]
        if context.forced:
            lines += ["", 'The user ended the discussion and asked you to go on with the current conclusions: reply '
                          'with "gate": "close", and state an assumption for every agenda item still open.']
        lines += ["", f"Running now: {running_text}", PLAN_VIEW]
        if context.last_open:
            lines += ["", 'This gate is the task\'s last open step: closing it without adding steps completes the '
                          'task, and then the reply must carry "final", the task\'s final summary.']
        lines += ["", f"Allowed actions: {', '.join(actions)}.", "Reply with the GATE JSON."]
        return "\n".join(lines)

    def _change_message(self, plan: TaskPlan, changes: TaskChanges, *, fence: bool = False) -> str:
        """A CHAT turn's message: the task's changes the Planner has not had, and the plan as it is."""
        running = [s for s in plan.steps if s.status == "dispatched"]
        running_text = ", ".join(f"{s.label} ({s.worker_id})" for s in running) or "none"
        actions = ["none", "add_steps", "replan"] + (["forward (to a running step)"] if running else [])
        lines, progress = self._change_lines(plan, changes, fence=fence)
        return "\n".join([
            "[CHAT] The task changed.",
            *lines,
            "",
            PLAN_VIEW_STEPS,
            *(["", *progress] if progress else []),
            "",
            f"Running now: {running_text}",
            "",
            "Decide whether the plan still fits the task as it is now.",
            f"Allowed actions: {', '.join(actions)}.",
            "Reply with the CHAT JSON.",
        ])

    def _restart_message(self, plan: TaskPlan, why: str, changes: TaskChanges, templates: Sequence[str] = (), *,
                         fence: bool = False) -> str:
        """A RESTART turn's message: why the task ended, the task's changes the Planner has not had, the plan as
        it is now and the journal."""
        self._plan_shown = None
        lines, progress = self._change_lines(plan, changes, fence=fence)
        return "\n".join([
            f"[RESTART] {_sentence(f'The task {why}')} The user restarted it, and it goes on from its plan: the "
            "accepted steps stay done and do not run again; the steps that did not finish are back to not started "
            "(the journal below says how their last attempt ended).",
            f"The restart does not reset retries: a step back to not started keeps the retries it used (at most "
            f"{self._execution.step_retries} per step; a replan that keeps its id keeps them too), so one that had "
            "used them all gets this one attempt and no retry; a step under a new id (add_steps or replan) starts "
            "with none used.",
            *lines,
            "",
            PLAN_VIEW_STEPS,
            *(["", *progress] if progress else []),
            *(["", *templates] if templates else []),
            "",
            "Build on what is done: decide whether the steps not started still fit the task as it is now.",
            "Allowed actions: none (run the steps not started as they are), add_steps, replan.",
            "Reply with the CHAT JSON.",
        ])

    @staticmethod
    def _change_lines(plan: TaskPlan, changes: TaskChanges, *, fence: bool = False) -> tuple[list[str], list[str]]:
        """The task's changes the Planner has not had, after a blank line each, and the journal's section without
        them (the supplements given before, and the rest of the journal). With ``fence`` (the untrusted fence is
        on), a supplement the operator did not give in their own turn is a ``supplement`` block."""
        new = {supplement.id for supplement in changes.supplements}
        lines: list[str] = []
        if changes.supplements:
            lines += ["", "The user added to the task (new supplements, oldest first; every message the user sends "
                          "you is one):"]
            outside = [s for s in changes.supplements if fence and s.from_operator is not True]
            if outside:
                lines.append(untrusted.LEAD_LINE)
            lines += ["- " + (untrusted.fence(supplement.text.strip(), source=untrusted.Source.SUPPLEMENT,
                                              provenance={"via": supplement.via}) if supplement in outside
                              else supplement.text.strip()).replace("\n", "\n  ")
                      for supplement in changes.supplements]
        if changes.requirement is not None:
            edit = changes.requirement
            lines += ["", f"The requirement was edited (version {edit.before_version} -> {edit.version}); the Task "
                          "section of your instructions has the new text. What changed:", _requirement_diff(edit)]
        earlier = [entry for entry in plan.journal if entry.id is None or entry.id not in new]
        return lines, journal.planner_section(earlier, fence=fence)

    # --- Endings ---

    async def _late_messages_taken(self, plan: TaskPlan) -> bool:
        """Before a task with gates completes: what the user wrote in a gate as it closed (a ``gate_late``
        supplement) reaches the Planner in a CHAT turn first; whether the task goes on, as the reply added steps."""
        if not any(s.gate is not None for s in plan.steps):
            return False
        if not any(s.via == db_user_gates.LATE_VIA for s in (await self._pending_changes()).supplements):
            return False
        await self._deliver_changes(plan)
        return plan.status in _LIVE and not plan.is_complete

    async def _deliver_body(self, plan: TaskPlan) -> bool:
        """Send a stored body longer than 1,000 characters before the task can complete.

        At or below that length the sender is not used and the completion payload is unchanged.
        ``delivery_failed`` stays not completed. ``delivered_full`` and ``delivered_partial`` may complete.
        """
        from .. import body_delivery
        from ..delivery_state import DeliveryState, failure_reason

        self._body_channel_pending = False
        prepared = await body_delivery.prepare(self, plan)
        if prepared.record is not None:
            self._delivery_record = prepared.record
        if prepared.blocked:
            await self._activity("phase", failure_reason(prepared.record) if prepared.record is not None
                                 else "Task run is unavailable for body delivery",
                                 category=db_activity.ActivityCategory.PROGRESS)
            return False
        # No target: the record is not_applicable and the completion payload stays what it was.
        if prepared.record is not None and prepared.record.state is not DeliveryState.NOT_APPLICABLE:
            self._body_channel_pending = True
        return True

    async def _complete_plan(self, plan: TaskPlan) -> None:
        assert self._bus is not None
        if self._verification_repair_required(plan):
            await self._fail_plan(
                plan,
                reason="A verification failure is unresolved: a reviewed repair and a separate successful "
                       "verification are still required")
            return
        if self._verification_needs_fresh(plan):
            await self._fail_plan(
                plan,
                reason="A verification round has no classification: a fresh verification is required "
                       "before the task can complete")
            return
        if await self._late_messages_taken(plan):
            return  # its steps run, and their decisions complete the task
        if not await self._deliver_body(plan):
            return
        await self._clear_failure_holds()
        await self._activity("phase", "All steps verified — task completed", category=db_activity.ActivityCategory.STEP_FINISHED)
        await self._remove_workspaces()
        if self._execution.lessons_on and not await self._project_lessons_enabled():
            # Before the final status: the TaskRouter ends the Planner when it gets it.
            await self._distill_lessons(plan)
        await self._vault_closeout(plan, "completed")
        # The closeout was the last use of the token: it stops working before the task shows as completed.
        self._retire_token()
        await self._end_after_revoke(plan, "completed", self._send_completed(plan), run_no=self._run_no)

    async def _send_completed(self, plan: TaskPlan) -> None:
        """Settle the task and plan completion in one transaction, then emit the completion event."""
        assert self._bus is not None
        # A Planner is started with its task's run. Missing that number is a broken start, not a stale run,
        # and an assertion would vanish under -O and bring the quiet return back.
        if self._run_no is None:
            raise RuntimeError(f"task {self._task_id} cannot complete without a run number")

        await self._check_research_tree(plan)
        summary = plan.final_summary
        if not summary:
            parts = [f"任务完成: {plan.requirement[:80]}"]
            for step in plan.steps:
                if step.status == "skipped":
                    continue
                changed = step.result.get("changed_files", {}) if step.result else {}
                if changed:
                    parts.append(f"  - {step.instruction[:50]}: 修改了 {len(changed)} 个文件")
                else:
                    parts.append(f"  - {step.instruction[:50]}: 完成")
            summary = "\n".join(parts)

        judgments = [e for e in plan.journal if e.kind is JournalKind.REVIEW_ADJUDICATED]
        if judgments:
            summary += "\n\n## Review adjudications\n" + "\n".join(f"- {e.step}: {e.summary}" for e in judgments)
        summary += await self._advisor_summary()
        evidence = await acceptance_result.for_plan(self, plan)
        if evidence is not None:
            summary += "\n\n" + evidence.section
        process = await self._process_record(plan)
        if process is not None:
            summary += "\n\n" + workflows.process_record_summary(process)
        body_channel = bool(getattr(self, "_body_channel_pending", False))
        record = getattr(self, "_delivery_record", None)
        if body_channel and record is not None:
            from ..delivery_state import user_visible
            summary = user_visible(summary, record)

        # Check the run, write the task result and write the completed plan row in one transaction.
        # An old Planner after a restart no longer owns the row: write nothing and emit no completion event.
        if not await settle_completion(
            self._task_id,
            expected_run_no=self._run_no,
            result_summary=summary,
            plan=plan.row(),
            process_record=process,
        ):
            logger.info("task %s: discarded completion for run %r; the run number did not match",
                        self._task_id, self._run_no)
            return

        plan.status = "completed"
        plan.run_no = self._run_no
        if await self._stored_research():
            # The result is the Planner's final, written by Looper (a research task's agents write no file).
            try:
                await asyncio.to_thread(research.write_result, self._runtime_root, self._task_id, summary)
            except OSError:
                logger.warning("research task %s: cannot write its result file", self._task_id, exc_info=True)
        await self._bus.publish(MessageEnvelope.create(
            source=self.agent_address,
            target=TASK_ROUTER_ADDRESS,
            message_type=MessageType.GOAL_STATUS,
            payload={
                "task_id": self._task_id,
                "run_no": self._run_no,
                "goal_id": plan.goal_id,
                "plan_id": plan.plan_id,
                "status": "completed",
                "progress": plan.progress_summary(),
                "summary": summary,
                **({"acceptance": evidence.payload()} if evidence else {}),
                **({"process_record": process, "delivery_summary": workflows.process_record_summary(process)}
                   if process is not None else {}),
                **({"body_channel": True} if body_channel else {}),
            },
            correlation_id=plan.correlation_id,
            metadata={"origin_channel_id": plan.origin_channel_id},
        ))

    async def _advisor_summary(self) -> str:
        """The task's consults of the advisor, as a line for its summary (``advisor_advice.summary_line``); empty
        without the advisor or a consult. When the task's advisor state is ``off``, returns a typed line stating
        why without mislabeling skipped checkpoints as failed."""
        if not self._execution.advisor_on:
            return ""
        from ...db import advisor_advice
        from ..advisor_profile import AdvisorProfileState, off_summary_line

        lines: list[str] = []
        try:
            task = await db_tasks.get_task(self._task_id)
            if task is not None and task.get("advisor_profile_state") == AdvisorProfileState.OFF.value:
                lines.append(off_summary_line(task.get("advisor_profile_code"), task.get("advisor_profile_reason")))
            line = await advisor_advice.summary_line(self._task_id)
            if line:
                lines.append(line)
        except Exception:
            logger.warning("task %s: cannot read its consults for its summary", self._task_id, exc_info=True)
            return ""
        return f"\n\n{advisor_advice.SUMMARY_HEADING}\n" + "\n".join(lines) if lines else ""

    async def _cap_reached(self) -> float | None:
        """The task's cap once spent, or None when under it or its cost cannot be read."""
        cap = self._execution.task_budget_usd
        if cap is None:
            return None
        try:
            spent = float((await db_llm_records.task_costs([self._task_id]))[self._task_id]["cost_usd"])
        except Exception:
            logger.warning("planner %s cannot read its task's cost", self.agent_id, exc_info=True)
            return None
        return cap if spent >= cap else None

    async def _stored_research(self) -> bool:
        """Whether the stored task is a research task. A row that can be read decides, including after a restart
        that never ran a turn; otherwise the turn's own flag does."""
        try:
            row = await db_tasks.get_task(self._task_id)
        except Exception:
            logger.warning("planner %s cannot read whether its task is a research task", self.agent_id, exc_info=True)
            return self._research
        if row is None:
            return self._research
        return research.is_research(row)

    async def _note_research_start(self, plan: TaskPlan) -> None:
        """Remember the work tree a research task starts from, when nothing else may change it meanwhile."""
        try:
            if not await db_tasks.others_active_in(plan.work_dir, self._task_id):
                self._research_tree = await workspaces.tree_state(plan.work_dir) or {}
        except Exception:
            logger.warning("planner %s cannot read its research task's work tree", self.agent_id, exc_info=True)

    async def _check_research_tree(self, plan: TaskPlan) -> None:
        """A research task that changed its work tree has failed its one promise: say so in its activity (the
        detection; the launches' read-only access is what prevents it)."""
        if self._research_tree is None:
            return
        try:
            if await db_tasks.others_active_in(plan.work_dir, self._task_id):
                return
            now = await workspaces.tree_state(plan.work_dir)
        except Exception:
            logger.warning("planner %s cannot compare its research task's work tree", self.agent_id, exc_info=True)
            return
        if now is not None and (changed := workspaces.changed_between(self._research_tree, now)):
            logger.error("research task %s changed its work tree (%d paths)", self._task_id, len(changed))
            await self._activity("error", f"Warning: the research task changed its work tree: "
                                          f"{', '.join(changed[:10])}"[:500],
                                 category=db_activity.ActivityCategory.PROGRESS)

    async def _vault_closeout(self, plan: TaskPlan, ended: str) -> None:
        """Keep lasting notes once per Planner; failures warn, but a hook block fails the task.

        A task restarted later has a new Planner, whose own ending gets its own closeout.
        """
        if self._vault_closed or await self._stored_research():
            return  # a research task keeps nothing in the vault or in memory
        if await memory_closeout.applies(self, plan):  # memory-write-path RFC D11: [MEMORY] replaces [VAULT]
            return await memory_closeout.run(self, plan, ended)
        try:
            if self._ops is None or self._token is None or not (await self._read_execution()).vault_on:
                return
            config = await vault.active()
            if config is None or not config.generated:
                return
            if not plan.journal:
                await self._activity("phase", "No vault closeout: the task journal is empty", category=db_activity.ActivityCategory.PROGRESS)
                return
            cap = await self._cap_reached()
            if cap is not None:
                await self._activity("error", f"Warning: no vault closeout: the task has spent its "
                                              f"${format_usd(cap)} cap (task_budget_usd)"[:500], category=db_activity.ActivityCategory.PROGRESS)
                return
            rules, problem = await vault.rules_text(config)
            if problem:
                await self._activity("error", f"Warning: {problem}"[:500], category=db_activity.ActivityCategory.PROGRESS)
            try:
                self._vault_closed = True
                self._fence = await untrusted.enabled()
                line = await self._ask(TurnKind.VAULT, self._vault_message(plan, ended, config, rules, problem), parse_vault)
            except PlannerTurnError as exc:
                if exc.fail_kind is FailKind.QUOTA_EXHAUSTED and plan.status == "failed":
                    return
                await self._activity("error", f"Warning: the Planner's vault closeout failed: {exc}"[:500], category=db_activity.ActivityCategory.PROGRESS)
                return
            await self._activity("phase", f"Vault closeout: {line}"[:500], category=db_activity.ActivityCategory.PROGRESS)
        except TurnBlocked:
            raise
        except Exception as exc:
            logger.warning("planner %s cannot close out its task's vault", self.agent_id, exc_info=True)
            try:
                await self._activity("error", f"Warning: the Planner's vault closeout failed: {exc}"[:500], category=db_activity.ActivityCategory.PROGRESS)
            except Exception:
                logger.warning("planner %s cannot record the vault closeout warning", self.agent_id, exc_info=True)

    def _vault_message(self, plan: TaskPlan, ended: str, config: VaultConfig, rules: str | None,
                       rules_problem: str | None = None) -> str:
        return "\n".join([
            f"[VAULT] The task {ended}. Keep what later work should know in the operator's knowledge vault, "
            "following its rules below: search before you add, read a note before you change it (pass its "
            f"sha256; null for a new note), and write only under {config.generated_text()} with looper_vault_write. "
            "Paths are relative to the vault; Looper commits each write. Write nothing when nothing will "
            "still hold. Do not change any other files.",
            "",
            *([f"The vault's rules ({config.rules_file}):", rules] if config.rules_file and rules is not None else [
                f"{rules_problem}. Keep notes short, one topic each, and update a note rather than add a "
                "near-duplicate." if rules_problem else
                "The vault has no rules file: keep notes short, one topic each, and update a note rather than "
                "add a near-duplicate."]),
            "",
            *journal.lessons_journal(plan.journal, fence=self._fence),
            "",
            "End your reply with exactly one ```json block, and nothing after it:",
            "```json",
            '{"vault": "one line: what you wrote, or why nothing"}',
            "```",
        ])

    async def _distill_lessons(self, plan: TaskPlan) -> None:
        """One more Planner turn turns the task journal into a lessons document, saved in the project's
        knowledge or, in ``draft`` mode, as a draft the user confirms or discards (``distill_lessons``). Any
        problem is a warning in the task's activity: the task completed."""
        if not plan.journal:
            await self._activity("phase", "No lessons written: the task journal is empty", category=db_activity.ActivityCategory.PROGRESS)
            return
        cap = await self._cap_reached()
        if cap is not None:
            await self._activity("error", f"Warning: no lessons written: the task has spent its "
                                          f"${format_usd(cap)} cap (task_budget_usd)", category=db_activity.ActivityCategory.PROGRESS)
            return
        try:
            self._fence = await untrusted.enabled()
            lessons = await self._ask(TurnKind.LESSONS, self._lessons_message(plan), parse_lessons)
        except PlannerTurnError as exc:
            await self._activity("error", f"Warning: the Planner could not write the task's lessons: {exc}"[:500], category=db_activity.ActivityCategory.PROGRESS)
            return
        title = f"Lessons: {_clip(plan.requirement, project_knowledge.TITLE_MAX_CHARS - 12)}"
        summary = f"What task {self._task_id} found and learned, written by its Planner when it completed"
        draft = self._execution.distill_lessons is LessonsMode.DRAFT
        try:
            if draft:
                await project_knowledge.add_draft(plan.project_id, task_id=self._task_id, title=title,
                                                  summary=summary, content=lessons)
            else:
                await project_knowledge.add_document(plan.project_id, {
                    "source_kind": "text", "title": title, "summary": summary, "content": lessons,
                }, self._runtime_root)
        except Exception as exc:
            logger.warning("planner %s cannot save the task's lessons", self.agent_id, exc_info=True)
            await self._activity("error", f"Warning: the task's lessons were not saved to project knowledge: "
                                          f"{exc}"[:500], category=db_activity.ActivityCategory.PROGRESS)
            return
        where = "as a draft to review in project knowledge" if draft else "to project knowledge"
        await self._activity("phase", f"Lessons saved {where}: {title}"[:300], category=db_activity.ActivityCategory.PROGRESS)

    def _lessons_message(self, plan: TaskPlan) -> str:
        return "\n".join([
            "[LESSONS] The task is complete. Turn its journal below into a short lessons document for the "
            "project's knowledge, which later tasks of the project read: the findings, pitfalls, commands and "
            "conventions that will still hold. Leave out what mattered to this task only. Do not change any files.",
            "",
            *journal.lessons_journal(plan.journal, fence=self._fence),
            "",
            f"Write the document in Markdown, at most {journal.LESSONS_MAX_CHARS} characters. End your reply with "
            "exactly one ```json block, and nothing after it:",
            "```json",
            '{"lessons": "# Lessons\\n\\n- ..."}',
            "```",
        ])

    async def _fail_plan(self, plan: TaskPlan, *, reason: str = "", fail_kind: FailKind | None = None,
                         model_closeout: bool = True) -> None:
        assert self._bus is not None
        plan.status = "failed"
        await self._clear_failure_holds()
        plan.fail_reason = reason or plan.fail_reason
        await self._save(plan, plan_row=True)

        await self._activity("error", f"Task failed: {plan.fail_reason or 'see step details'}"[:500],
                             category=db_activity.ActivityCategory.STEP_FAILED)
        kept = [s.workspace.branch for s in plan.steps if s.isolated and s.workspace is not None]
        if kept:
            await self._activity("phase", f"Kept {len(kept)} step worktree(s) with work not merged, for a restart, "
                                          f"until the task is started over or deleted: {', '.join(kept)}"[:500], category=db_activity.ActivityCategory.PROGRESS)
        if model_closeout:
            await self._vault_closeout(
                plan, f"failed: {_clip(plan.fail_reason or 'a step failed and the Planner could not go on', 300)}")
        self._retire_token()  # before the task shows as failed, as for a completed one
        outcome = (attempts.TaskFailure.STEPS_FAILED if plan.has_failed else attempts.TaskFailure.PLANNER_FAILED).value
        await self._end_after_revoke(plan, "failed", self._send_failed(plan, fail_kind, outcome),
                                     fail_kind=fail_kind.value if fail_kind else None, outcome_failure_kind=outcome)

    async def _send_failed(self, plan: TaskPlan, fail_kind: FailKind | None, outcome: str) -> None:
        """The task shows as failed and the router gets its final status, with the summary."""
        assert self._bus is not None
        await update_task_phase(self._task_id, "failed")

        process = await self._process_record(plan)
        summary = closing_note(plan.fail_reason or "A step failed and the Planner could not go on.",
                               ((s.label, s.status, s.result) for s in plan.steps),
                               process=workflows.process_record_summary(process) if process is not None else "")
        summary += await self._advisor_summary()
        evidence = await acceptance_result.for_plan(self, plan)
        if evidence is not None:
            summary += "\n\n" + evidence.section

        await self._bus.publish(MessageEnvelope.create(
            source=self.agent_address,
            target=TASK_ROUTER_ADDRESS,
            message_type=MessageType.GOAL_STATUS,
            payload={
                "task_id": self._task_id,
                "goal_id": plan.goal_id,
                "plan_id": plan.plan_id,
                "status": "failed",
                "progress": plan.progress_summary(),
                "summary": summary,
                **({"acceptance": evidence.payload()} if evidence else {}),
                "fail_kind": fail_kind.value if fail_kind else None,
                "outcome_failure_kind": outcome,
                **({"process_record": process, "delivery_summary": workflows.process_record_summary(process)}
                   if process is not None else {}),
            },
            correlation_id=plan.correlation_id,
            metadata={"origin_channel_id": plan.origin_channel_id},
        ))

    async def _end_after_revoke(self, plan: TaskPlan, status: str, sending: Awaitable[None], **fields: Any) -> None:
        """Run ``sending``, the rest of an ending whose token is already revoked. Without its token the Planner can
        do nothing more, so the task must end even when a step of it fails (a phase or summary that cannot be
        written): the router still gets ``status``, with a short summary that says why, and persists it."""
        try:
            await sending
        except Exception as exc:
            assert self._bus is not None
            logger.exception("planner %s: its %s ending broke off; it sends its final status anyway", self.agent_id,
                             status)
            why = f"Looper could not finish writing the task's ending ({type(exc).__name__}); see the server's log."
            # Never publish ``completed`` if completion settlement did not commit.
            fallback_status = "failed" if status == "completed" and plan.status != "completed" else status
            if fallback_status == "failed" and plan.fail_reason:
                why = f"{plan.fail_reason}\n\n{why}"
            await self._bus.publish(MessageEnvelope.create(
                source=self.agent_address,
                target=TASK_ROUTER_ADDRESS,
                message_type=MessageType.GOAL_STATUS,
                payload={"task_id": self._task_id, "goal_id": plan.goal_id, "plan_id": plan.plan_id,
                         "status": fallback_status, "summary": why, **fields},
                correlation_id=plan.correlation_id,
                metadata={"origin_channel_id": plan.origin_channel_id},
            ))

    async def _process_record(self, plan: TaskPlan) -> dict[str, Any] | None:
        if not self._workflow:
            return None
        try:
            runs = await db_llm_records.process_record_runs(self._task_id)
        except Exception:
            logger.exception("failed to read workflow runs for task %s", self._task_id)
            await self._activity("error", "Process record: runtime/model records could not be read", category=db_activity.ActivityCategory.PROGRESS)
            runs = None
        return workflows.process_record(plan, plan.journal, runs, workflow=self._workflow)

    async def _report_progress(self, plan: TaskPlan, *, phase: Phase | None = None,
                               data: Mapping[str, Any] | None = None,
                               gate_opened: Mapping[str, str] | None = None) -> None:
        if phase is not None and not (self._workflow or {}).get("phase_notices"):
            return
        assert self._bus is not None
        if plan.status in ("completed", "failed"):
            return  # its final status is out (a task stopped at its spend cap mid-decision)
        await self._bus.publish(MessageEnvelope.create(
            source=self.agent_address,
            target=TASK_ROUTER_ADDRESS,
            message_type=MessageType.GOAL_STATUS,
            payload={
                "task_id": self._task_id,
                "goal_id": plan.goal_id,
                "plan_id": plan.plan_id,
                # A gate waiting for the user wins. Otherwise an open wait, with nothing in flight, is waiting.
                "status": _reported_status(plan),
                "progress": plan.progress_summary(),
                "summary": f"进度更新: {plan.progress_summary()}",
                **({"gate_opened": gate_opened} if gate_opened is not None else {}),
                **({"phase_text": workflows.phase_text(phase, data or {})} if phase is not None else {}),
            },
            correlation_id=plan.correlation_id,
            metadata={"origin_channel_id": plan.origin_channel_id},
        ))

    # --- Persistence ---

    async def _activity(self, kind: str, summary: str, *, worker: str | None = None,
                        category: db_activity.ActivityCategory, metadata: dict[str, Any] | None = None) -> None:
        """Record planner activity; the writer always says which category the row means."""
        try:
            await db_activity.insert_activity(
                task_id=self._task_id, worker=worker or self.agent_id, kind=kind, category=category,
                summary=summary, **({"metadata": metadata} if metadata is not None else {}),
            )
        except Exception:
            logger.exception("failed to record planner activity for task %s", self._task_id)

    async def _refresh_project(self, plan: TaskPlan) -> None:
        """Read the task's project as it is now (the task may have moved).

        A failed read keeps what the plan last saw: the background is
        guidance, so the task goes on without the newest one.
        """
        self._fence = await untrusted.enabled()  # what the turns and the Workers' instructions this event fence
        try:
            project = await db_projects.get_task_project(self._task_id)
        except Exception:
            logger.warning("planner %s cannot read its task's project; keeping the last one read",
                           self.agent_id, exc_info=True)
            return
        if project is None:
            logger.warning("planner %s: task %s has no project to read; keeping the last one read",
                           self.agent_id, self._task_id)
            return
        plan.project_id = str(project.get("id") or plan.project_id)
        plan.project_name = str(project.get("name") or "")
        plan.project_description = str(project.get("description") or "")
        plan.project_background = str(project.get("background") or "")
        plan.project_work_dir = str(project.get("work_dir") or "")
        self._skill_proposals = project.get("skill_proposals") == "on"
        self._workflow = project.get("task_workflow")
        self._execution = ProjectExecution.from_row(project).overlaid(self._workflow)
        await self._refresh_advisor_state()
        self._template = project.get("task_template")
        self._scheduled = project.get("task_schedule_id") is not None
        self._schedule_id = project.get("task_schedule_id")
        self._schedule_gates = project.get("task_schedule_user_gates") or "off"
        if project.get("task_planner_session_label") and not self._own_session_label:
            # Locates an existing session on resume. A fresh start does not run here; see _directory_label.
            self._planner_session_label = str(project["task_planner_session_label"])
        updated_at = project.get("updated_at")
        plan.project_updated_at = updated_at.isoformat() if hasattr(updated_at, "isoformat") else str(updated_at or "")

    async def _read_execution(self) -> ProjectExecution:
        """The project's execution settings, read now; the last ones read when the project cannot be read."""
        try:
            project = await db_projects.get_task_project(self._task_id)
        except Exception:
            logger.warning("planner %s cannot read its task's project; keeping its last settings", self.agent_id,
                           exc_info=True)
            return self._execution
        if project is not None:
            self._workflow = project.get("task_workflow")
            self._execution = ProjectExecution.from_row(project).overlaid(self._workflow)
        await self._refresh_advisor_state()
        return self._execution

    # --- The task's spend cap ---

    async def _within_budget(self, plan: TaskPlan, run_kind="planner", step=None, *, same_attempt=False) -> bool:
        """Whether the task may start another run: False once it has spent its project's task cap.

        At the cap the task stops for good (``_stop_at_budget``). Without a
        cap nothing is read. A cost that cannot be read lets the task go on.
        Carried-on runs finish under their own caps before task-cap stopping;
        reaching the task cap still blocks every new dispatch.
        """
        if (gate := await planner_budget.within(self, plan, run_kind, step, same_attempt)) is not None:
            return gate
        cap = self._execution.task_budget_usd
        if cap is None:
            return True
        if plan.status not in _LIVE:
            return False  # stopping or ended already
        try:
            budget = await task_budget.gate(self._task_id, execution=self._execution)
            spent, cap = budget.spent, budget.cap
        except Exception as exc:
            logger.warning("planner %s cannot read its task's cost", self.agent_id, exc_info=True)
            await self._activity("error", f"Warning: the task's cost is unavailable ({exc}); its spend cap "
                                          "is not checked this time"[:500], category=db_activity.ActivityCategory.PROGRESS)
            return True
        models = budget.unknown_models
        if models and models != self._unknown_budget_models:
            self._unknown_budget_models = models
            await self._activity("error", f"Warning: the task spend cap cannot be verified: unknown cost for "
                                         f"models {', '.join(models)}; ${format_usd(spent)} is only the known subtotal"[:500], category=db_activity.ActivityCategory.PROGRESS)
        elif not models:
            self._unknown_budget_models = ()
        if budget.allowed:
            return True
        held = self._adopted_runs | self._ending_runs
        if any((step.status == "dispatched" and step.worker_id in held)
               or (step.status == "completed" and step.reviewer_id in held) for step in plan.steps):
            # New dispatches wait; carried-on runs keep their caps, and pending keepers must end first.
            return False
        await self._stop_at_budget(plan, spent, cap)
        return False

    async def _stop_at_budget(self, plan: TaskPlan, spent: float, cap: float) -> None:
        """Stop the runs going on, let the Planner sum up when the project asks for it, then fail the task."""
        reason = f"Task spend cap reached: ${format_usd(spent)} spent of the ${format_usd(cap)} cap (task_budget_usd)"
        plan.status = "stopping"  # no result is taken and nothing starts while it winds down
        await self._save(plan, plan_row=True)
        await self._activity("error", reason, category=db_activity.ActivityCategory.PROGRESS)
        await self._end_consults("the task reached its spend cap")
        await self._cancel_room_consults()
        await self._kill_running_workers()
        if self._execution.on_task_budget is TaskBudgetAction.WRAP_UP:
            try:
                summary = await self._ask(TurnKind.DECISION, self._wrap_up_message(plan, reason), parse_wrap_up)
            except PlannerTurnError as exc:
                if exc.fail_kind is FailKind.QUOTA_EXHAUSTED and plan.status == "failed":
                    return
                summary = f"(the Planner could not sum up: {exc})"
            reason = f"{reason}. Planner's wrap-up: {summary}"
        plan.fail_reason = reason
        await self._save(plan, entries=[JournalEntry(
            "", "", journal.clip(f"stopped at the spend cap: {reason}", journal.SUMMARY_MAX_CHARS),
            kind=JournalKind.DECISION)])
        await self._fail_plan(plan, fail_kind=FailKind.TASK_BUDGET)

    async def _continue_plan(self, envelope: MessageEnvelope) -> None:
        """Continue a task its spend cap stopped, from its saved plan: no new plan, and the Planner's Claude
        resumes its session.

        The steps the cap cut short run again: a Worker's step from the start (its Worker was stopped, or
        its result came after the cap), a step in review with a new Reviewer. The plan, its steps with
        what they reported, and the session are read back from the database.
        """
        await self._clear_network_pause('restarted')
        self._plan = None
        await self._load_plan(("failed",))
        plan = self._plan
        if plan is None:
            payload = envelope.payload
            plan = self._plan = TaskPlan(
                plan_id=f"plan-{uuid.uuid4().hex[:12]}", goal_id=payload.get("goal_id", ""),
                requirement=payload.get("requirement", ""), work_dir=payload.get("work_dir", ""),
                correlation_id=envelope.correlation_id, project_id=payload.get("project_id", "") or "",
            )
            await self._fail_plan(plan, reason="Cannot continue: the task has no saved plan; start it to plan anew")
            return
        await self._refresh_project(plan)
        await self._repair_split_review_attempts(plan)
        again: list[PlanStep] = []
        review: list[PlanStep] = []
        merging: list[PlanStep] = []
        for step in plan.steps:
            if step.status == "deciding" and step.workspace is not None and \
                    step.workspace.state is StepWorkspaceState.MERGING:
                merging.append(step)  # accepted: only its merge was cut off
            elif step.status in ("dispatched", "deciding"):
                if step.accept_when is not None:
                    await self._reset_reviews(plan, step, keep_attempt=True)
                step.status, step.started_at = "pending", None  # started again when dispatched again
                again.append(step)
            elif step.status == "completed":
                review.append(step)
        plan.status = "executing"
        plan.fail_reason = ""
        await self._save(plan, *again, plan_row=True)
        await update_task_phase(self._task_id, "executing")
        cap = self._execution.task_budget_usd
        cut_short = [f"{len(again)} step(s) run again"] if again else []
        cut_short += [f"{len(review)} step(s) go back to review"] if review else []
        await self._activity("phase", f"Task continued from its plan with "
                                      f"{f'a ${format_usd(cap)}' if cap is not None else 'no'} spend cap"
                                      + (f": {', '.join(cut_short)}" if cut_short else ""), category=db_activity.ActivityCategory.PROGRESS)
        for step in review:
            await self._send_to_review(plan, step)
        for step in merging:
            await self._finish_merge(plan, step)
            if plan.status not in _LIVE:
                return
        if plan.is_complete:
            await self._complete_plan(plan)
            return
        await self._report_progress(plan)
        await self._dispatch_ready(plan)

    def _wrap_up_message(self, plan: TaskPlan, reason: str) -> str:
        return "\n".join([
            f"[DECISION] {reason}. No more steps run: the running ones were stopped, and the task now fails.",
            "",
            PLAN_VIEW,
            "",
            'Allowed decisions now: fail. In "reason", tell the user what the task delivered and what remains.',
            "Reply with the DECISION JSON.",
        ])

    async def _load_knowledge(self, plan: TaskPlan) -> AgentKnowledge:
        """The project's knowledge for this turn, read now; the last one read when it cannot be read.

        Notes in the task's activity when the knowledge the turn runs with
        starts, changes or ends.
        """
        project = {"id": plan.project_id, "work_dir": plan.project_work_dir} if plan.project_id else None
        knowledge = await load_knowledge(self._runtime_root, project, plan.work_dir, notes=self._execution.notes_on)
        previous = self._knowledge
        if knowledge.error is not None:
            await self._activity("error", f"Warning: {knowledge.error}"[:500], category=db_activity.ActivityCategory.PROGRESS)
            if previous is not None:
                return previous
        self._knowledge = knowledge
        before = previous.sha256 if previous is not None else None
        if knowledge.sha256 != before:
            if knowledge.sha256 is None:
                await self._activity("phase", "Project knowledge removed", category=db_activity.ActivityCategory.PROGRESS)
            else:
                verb = "changed" if before else "applied"
                await self._activity("phase", f"Project knowledge {verb} ({documents_label(knowledge.documents)})", category=db_activity.ActivityCategory.PROGRESS)
        notes_before = previous.notes.sha256 if previous is not None and previous.notes is not None else None
        notes_now = knowledge.notes.sha256 if knowledge.notes is not None else None
        if knowledge.notes is not None and knowledge.notes.error:
            await self._activity("error", notes_note(knowledge.notes), category=db_activity.ActivityCategory.PROGRESS)
        elif notes_now != notes_before:
            await self._activity("phase", notes_note(knowledge.notes) if knowledge.notes is not None and notes_now
                                 else "The operator's notes for this directory removed", category=db_activity.ActivityCategory.PROGRESS)
        return knowledge

    async def _load_agent_settings(self, plan: TaskPlan) -> AgentSettings:
        """The Planner's agent settings in the task's project, with the agent the task chose for its Planner,
        read now; the last ones read when they cannot be read (the built-in defaults before any)."""
        has_existing_session = bool(plan.session_id)
        prev_pool = getattr(self._agent_settings, "pool_account", None) if self._agent_settings is not None else None
        sticky_account_id = prev_pool.account_id if (has_existing_session and prev_pool is not None) else None
        agent_settings = await load_agent_settings(
            AgentType.PLANNER,
            plan.project_id or None,
            self._task_id,
            **filter_supported_kwargs(
                load_agent_settings,
                {"new_session": not has_existing_session, "sticky_account_id": sticky_account_id},
            ),
        )
        if agent_settings.error is not None:
            await self._activity("error", f"Warning: {agent_settings.error}"[:500], category=db_activity.ActivityCategory.PROGRESS)
            if self._agent_settings is not None:
                return self._agent_settings
            return agent_settings
        self._agent_settings = agent_settings
        return agent_settings

    async def _load_installed(self, plan: TaskPlan) -> AgentLibrary:
        """The catalog items installed for the Planner, globally or in the project, read now; the last ones
        read when they cannot be read.

        Notes in the task's activity when the items the turn runs with start,
        change or end.
        """
        library = await load_installed(self._runtime_root, AgentType.PLANNER.value, plan.project_id or None)
        previous = self._library
        if library.error is not None:
            await self._activity("error", f"Warning: {library.error}"[:500], category=db_activity.ActivityCategory.PROGRESS)
            if previous is not None:
                return previous
        self._library = library
        before = previous.sha256 if previous is not None else None
        if library.sha256 != before:
            if library.sha256 is None:
                await self._activity("phase", "Installed plugins and skills removed", category=db_activity.ActivityCategory.PROGRESS)
            else:
                verb = "changed" if before else "applied"
                await self._activity("phase", f"Installed plugins and skills {verb} ({items_label(library.items)})", category=db_activity.ActivityCategory.PROGRESS)
        return library

    async def _note_background(self, background: str) -> None:
        """Note in the task's activity when the system prompt starts carrying, changes or drops the background."""
        previous, self._prompt_background = self._prompt_background, background
        if background == (previous or ""):
            return
        if not background:
            await self._activity("phase", "Project background removed", category=db_activity.ActivityCategory.PROGRESS)
        elif previous:
            await self._activity("phase", f"Project background changed ({len(background)} chars)", category=db_activity.ActivityCategory.PROGRESS)
        else:
            await self._activity("phase", f"Project background applied ({len(background)} chars)", category=db_activity.ActivityCategory.PROGRESS)

    async def _save(
        self, plan: TaskPlan, *steps: PlanStep, plan_row: bool = False, entries: Sequence[JournalEntry] = (),
        gate_messages: Sequence[Mapping[str, Any]] = (),
        expect: Mapping[str, Sequence[str]] | None = None,
        after_write: Callable[[Any], Any] | None = None,
    ) -> bool:
        """Save ``steps`` (a gate step with its gate, a wait step with its wait), with ``plan_row`` the plan's own
        state, the journal ``entries`` (added to the plan's journal first) and the messages a gate's discussion
        gets, in one transaction.

        ``expect``, when given, maps a wait's step id to the states its saved row may still be in. It applies
        only to this write and does not change the loop's check columns. A failed write is logged and returns
        false. Only the initial save of executable steps requires success.
        """
        if entries and await self._project_lessons_enabled():
            marked = []
            for entry in entries:
                step = plan.step(entry.step_id)
                result = (step.result or {}) if step is not None else {}
                project = set(journal.project_learnings(result.get("learnings")))
                project.update(journal.project_learnings(result.get("verify_learnings")))
                for review in _role_reviews(result):
                    project.update(journal.project_learnings(review.get("learnings")))
                marked.append(replace(entry, learnings=tuple(
                    f"(holds for the whole project) {text}" if text in project else text
                    for text in entry.learnings)))
            entries = marked
        plan.journal.extend(entries)
        unique = list({id(step): step for step in steps}.values())
        gates = [step.gate.row(step.step_id) for step in unique if step.gate is not None]
        wait_rows = []
        for step in unique:
            if step.wait is None:
                continue
            row = step.wait.row(step.step_id)
            if expect is not None and step.step_id in expect:
                row["expect"] = list(expect[step.step_id])
            wait_rows.append(row)
        if plan_row and self._run_no is not None:
            plan.run_no = self._run_no
        saved = True
        try:
            await db_plans.save(self._task_id, plan=plan.row() if plan_row else None,
                                steps=[_step_row(step) for step in unique],
                                journal=[entry.row() for entry in entries],
                                **({"gates": gates} if gates else {}),
                                **({"gate_messages": list(gate_messages)} if gate_messages else {}),
                                **({"waits": wait_rows} if wait_rows else {}),
                                **({"after_write": after_write} if after_write is not None else {}))
        except Exception:
            logger.exception("failed to save the plan of task %s", self._task_id)
            saved = False
        skipped = [step.label for step in unique if step.status == "skipped" and step.kind == "work"]
        if skipped:
            await attempts.close_attempts(self._task_id, decision=attempts.Decision.SKIP, step_keys=skipped)
        return saved

    async def _claim_schedule_session(self, plan: TaskPlan) -> None:
        """Only a new non-parallel schedule plan borrows the stored conversation."""
        self._schedule_session_id, self._schedule_previous = None, None
        self._schedule_bound = None
        self._schedule_session_writes = False
        self._schedule_directory_adopted = False
        if not self._scheduled:
            return
        try:
            await db_tasks.set_continues_schedule_session(self._task_id, False)
            claimed = await db_schedules.claim_planner_session(self._task_id)
            if not claimed:
                return
            if not claimed["claimed"]:
                note = ("Schedule Planner session left as stored: this run overlaps (parallel) and starts fresh"
                        if claimed["reason"] == "parallel" else
                        f"Schedule Planner session not claimed: {claimed['reason']}; this run starts fresh")
                await self._activity("phase", note, category=db_activity.ActivityCategory.PROGRESS)
                return
            self._schedule_session_writes = True
            self._own_session_label = False
            self._own_label_pending = False
            # This process owns the schedule conversation, so the session it writes lives in the schedule
            # directory. Reading a label back after a restart does not.
            self._schedule_directory_adopted = True
            if self._schedule_id:
                self._planner_session_label = db_schedules.planner_storage_label(self._schedule_id)
            plan.session_id = self._schedule_session_id = claimed["session_id"]
            plan.session_totals = Usage.from_dict(claimed["session_totals"])
            plan.session_runtime, plan.session_provider = claimed["runtime_type"], claimed["provider_id"]
            plan.session_profile = claimed["profile_id"]
            self._schedule_previous = claimed["previous"]
            if plan.session_id:
                self._schedule_max_tokens = await scheduler_settings.session_context_max_tokens()
                self._schedule_run_cost = claimed.get("run_cost_usd")
                runtime = ADAPTERS.get(plan.session_runtime or "claude-code")
                self._schedule_bound = session_bound(
                    claimed.get("context_tokens"), self._schedule_run_cost, self._execution.task_budget_usd,
                    self._schedule_max_tokens, reports_context=bool(runtime and runtime.reports_request_context))
        except Exception as exc:
            logger.exception("failed to claim the schedule session of %s", self.agent_id)
            await self._activity("phase", f"Schedule Planner session not claimed: {exc}; this run starts fresh"[:500], category=db_activity.ActivityCategory.PROGRESS)

    async def _record_schedule_bound(self, bound: SessionBound, action: str, after: int | None) -> None:
        await db_schedules.record_planner_session_bound(
            self._task_id, action=action, reason=bound.reason.value,
            before_tokens=bound.before_tokens, after_tokens=after)
        logger.info("schedule %s Planner session %s: reason=%s context=%s -> %s",
                    self._schedule_id, action, bound.reason.value, bound.before_tokens, after)
        await self._activity("phase", f"Schedule Planner session {action}: {bound.reason.value}, "
                                     f"context {bound.before_tokens} -> {after}", category=db_activity.ActivityCategory.PROGRESS)

    async def _rotate_schedule_session(self, plan: TaskPlan) -> None:
        bound = self._schedule_bound
        assert bound is not None
        await self._claude.stop()
        plan.session_id = self._schedule_session_id = None
        plan.session_totals = Usage()
        self._schedule_bound = None
        await self._save_session(plan)
        await self._record_schedule_bound(bound, "rotated", None)

    async def _save_session(self, plan: TaskPlan) -> None:
        """Save the Planner's Claude session and its running totals."""
        try:
            await db_agent_sessions.save_session(self.agent_id, plan.session_id, plan.session_totals.to_dict(),
                                                 runtime_type=plan.session_runtime, provider_id=plan.session_provider,
                                                 profile_id=plan.session_profile)
            if self._scheduled and self._schedule_session_writes:
                await db_schedules.save_planner_session(
                    self._task_id, plan.session_id, plan.session_totals.to_dict(),
                    runtime_type=plan.session_runtime, provider_id=plan.session_provider,
                    profile_id=plan.session_profile)
        except Exception:
            logger.exception("failed to save the session of %s", self.agent_id)

    def _directory_label(self, plan: TaskPlan) -> str:
        """The directory label for the session this turn starts.

        The schedule label is used only while this process is writing the stored schedule session it
        claimed (resuming it, creating it, or replacing it). Dropping a session this run still holds
        adopts that directory, including after a restart, so the replacement is written there; giving
        the session up clears the adoption. Resuming any other saved session uses the persisted label,
        which is where that session's files already are. Every fresh session — a first turn with nothing
        to resume, after giving the schedule session up, after a reset, after an error, after a restart
        that found an empty session — uses this task's own label, whatever was persisted.
        """
        if self._schedule_directory_adopted and self._schedule_session_writes and self._schedule_id:
            return db_schedules.planner_storage_label(self._schedule_id)
        if plan.session_id:
            return self._planner_session_label or self.agent_id
        return self.agent_id

    async def _use_own_session_label(self, *, stop_turn: bool = False) -> None:
        """This run's session directory is its own (``planner-<task>``), not the schedule's.

        Giving the conversation up, or starting fresh when the task row still names the schedule
        directory, stores that own label before a new session starts. A failed write leaves it pending.
        With ``stop_turn`` the turn stops and is retried the usual way; it does not continue in the shared
        directory. The next turn tries the write again. The directory a fresh session runs in is chosen by
        ``_directory_label``, not by the label this write has or has not stored yet.
        """
        self._schedule_directory_adopted = False
        self._own_label_pending = True
        try:
            await db_tasks.set_planner_session_label(self._task_id, self.agent_id)
        except Exception as exc:
            logger.exception("planner %s cannot persist its own session label", self.agent_id)
            if not stop_turn:
                return
            detail = f"{type(exc).__name__}: {exc}"
            message = (f"Planner could not store its own session label ({detail}); this turn stops and will be "
                       "retried. The schedule's shared session directory is left alone.")[:500]
            await self._activity("error", message, category=db_activity.ActivityCategory.PROGRESS)
            raise PlannerTurnError(message) from None
        self._planner_session_label = self.agent_id
        self._own_session_label = True
        self._own_label_pending = False

    async def _refuse_stored_session(self, plan: TaskPlan, detail: str) -> None:
        """Do not resume the stored session: this run starts fresh in its own directory.

        A failed holder or occupancy check is the same as finding the session held elsewhere. Writing the
        schedule's session stays off, so the failure cannot clear it. The fresh session waits until this run's
        own label is stored.
        """
        self._schedule_session_writes = False
        if plan.session_id:
            await self._drop_session(plan, session_switch.session_lost(
                detail, runtime=plan.session_runtime, profile=plan.session_profile))
        else:
            await self._activity("phase", f"Schedule Planner session not resumed: {detail}"[:500], category=db_activity.ActivityCategory.PROGRESS)
        await self._use_own_session_label()

    @staticmethod
    def _stored_gate(step: Mapping[str, Any], gates: Mapping[str, Mapping[str, Any]]) -> Gate | None:
        """A stored gate step's gate (one whose row is missing is a gate that has not opened); None for a work
        step."""
        if step.get("kind") != "gate":
            return None
        row = gates.get(step["id"])
        return Gate.from_row(row) if row else Gate(str(step.get("instruction") or ""), ())

    def _stored_wait(
        self, step: Mapping[str, Any], rows: Mapping[str, Mapping[str, Any]],
    ) -> tuple[Wait | None, str | None]:
        """A stored wait step's wait, and a status to force when its row is missing. ``(None, None)`` otherwise."""
        if step.get("kind") != "wait":
            return None, None
        row = rows.get(step["id"])
        if row:
            return Wait.from_row(row), None
        logger.warning("planner %s: wait step %s has no saved row; keeping it pending",
                       self.agent_id, step.get("step_key") or step.get("id"))
        return Wait(WaitSpec(str(step.get("instruction") or ""), waits.limits().max_wait_seconds)), "pending"

    async def _load_plan(self, statuses: tuple[str, ...] = ("planning", *db_plans.LIVE_STATUSES)) -> None:
        """Read back the task's plan in one of ``statuses`` (a live one by default) and the Planner's session."""
        try:
            stored = await db_plans.load(self._task_id)
            if stored is None or stored["plan"]["status"] not in statuses:
                return
            session = await db_agent_sessions.get_session(self.agent_id) or {}
            checks = {}
            if any("checks" in step for step in stored["steps"]):
                # Existing definitions survive an operator disabling or restricting execution; the runner
                # checks the current permission before starting anything.
                checks = {step["id"]: parse_checks(step["checks"], len(step.get("acceptance_criteria") or []),
                                                  AcceptanceChecksMode.NETWORK)
                          for step in stored["steps"] if "checks" in step}
        except Exception:
            logger.exception("planner %s cannot read its saved plan", self.agent_id)
            return
        row = stored["plan"]
        if "run_no" in row and row["run_no"] is None:
            logger.warning(
                "planner %s: saved plan %s has no run number; ignoring it during recovery",
                self.agent_id, row.get("plan_id"),
            )
            return
        plan = TaskPlan(
            plan_id=row["plan_id"],
            goal_id=row.get("goal_id") or "",
            requirement=row.get("requirement") or "",
            work_dir=row.get("work_dir") or "",
            status=row["status"],
            correlation_id=row.get("correlation_id") or "",
            origin_channel_id=row.get("origin_channel_id") or "",
            project_id=row.get("project_id") or "",
            session_id=session.get("session_id"),
            session_totals=Usage.from_dict(session.get("session_totals")),
            session_runtime=session.get("runtime_type"),
            session_profile=session.get("profile_id"),
            session_provider=session.get("provider_id"),
            final_summary=row.get("final_summary") or "",
            fail_reason=row.get("fail_reason") or "",
            start_branch=row.get("start_branch") or "",
            start_commit=row.get("start_commit") or "",
            run_no=row.get("run_no"),
        )
        for sd in stored["steps"]:
            wait, forced_status = self._stored_wait(sd, stored.get("waits") or {})
            plan.steps.append(PlanStep(
                step_id=sd["id"],
                index=int(sd.get("step_index") or 0),
                instruction=sd.get("instruction") or "",
                key=sd.get("step_key") or "",
                target_files=list(sd.get("target_files") or []),
                validation_commands=list(sd.get("validation_commands") or []),
                acceptance_criteria=list(sd.get("acceptance_criteria") or []),
                depends_on=list(sd.get("depends_on") or []),
                ready_when=sd.get("ready_when"),
                accept_when=sd.get("accept_when"), reviews=sd.get("reviews"),
                review=bool(sd.get("review")),
                # A step that waited for the advisor when the server stopped (its consult failed at the start):
                # a checkpoint's starts as planned, a decision's is taken again.
                status=forced_status or ({"consulting": "deciding" if sd.get("result") else "pending"}.get(
                    sd.get("status") or "pending", sd.get("status") or "pending")),
                result=sd.get("result"),
                worker_id=sd.get("worker_id"),
                reviewer_id=sd.get("reviewer_id"),
                retries=int(sd.get("retries") or 0),
                feedback=list(sd.get("feedback") or []),
                missed_messages=list(sd.get("missed_messages") or []),
                role=sd.get("role_key"),
                role_version=sd.get("role_version"),
                review_roles=[StepReviewRole.from_row(item) for item in sd.get("review_roles") or []],
                review_stage=ReviewStage(sd["review_stage"]) if sd.get("review_stage") else None,
                review_position=sd.get("review_position"),
                gate=self._stored_gate(sd, stored.get("gates") or {}),
                wait=wait,
                started_at=sd.get("started_at"),
                difficulty=sd.get("difficulty"),
                checks=checks.get(sd["id"], ()),
            ))
        plan.journal = [JournalEntry.from_row(row) for row in stored.get("journal") or []]
        try:
            rows = await db_step_workspaces.list_for_task(self._task_id)
        except Exception:
            logger.exception("planner %s cannot read its step workspaces", self.agent_id)
            rows = []
        latest = {row["step_id"]: row for row in rows}  # oldest first: a step's newest wins
        for step in plan.steps:
            if step.step_id in latest:
                step.workspace = StepWorkspace.from_row(latest[step.step_id])
        self._plan = plan
        raw_ctx = session.get("context_tokens")
        self._last_context_tokens = raw_ctx if type(raw_ctx) is int and raw_ctx > 0 else None
        self._unmeasured_turns = 0
        await self._refresh_project(plan)
        self._schedule_session_writes = False
        if self._schedule_id:
            try:
                schedule = await db_schedules.get_schedule(self._schedule_id)
            except Exception as exc:
                logger.exception("planner %s cannot read its schedule's session holder", self.agent_id)
                await self._refuse_stored_session(
                    plan, f"the schedule's session holder could not be read ({type(exc).__name__}: {exc}); "
                          "this run starts fresh")
                return
            if schedule:
                holder = schedule["planner_session_task_id"]
                self._schedule_session_writes = holder == self._task_id
                if (plan.session_id and schedule["planner_session_id"] == plan.session_id
                        and holder is not None and holder != self._task_id):
                    await self._drop_session(plan, session_switch.session_lost(
                        "the stored session now belongs to another task", runtime=plan.session_runtime,
                        profile=plan.session_profile))
                    await self._use_own_session_label()
            if plan.session_id:
                # Independent of the holder: reset clears it, and another live run may still have this session.
                # Either check failing closed means this run does not resume the stored session.
                try:
                    in_use = await db_agent_sessions.other_live_task_has_session(plan.session_id, self._task_id)
                except Exception as exc:
                    logger.exception("planner %s cannot tell whether its session is in use", self.agent_id)
                    await self._refuse_stored_session(
                        plan, f"whether the stored session is in use could not be read ({type(exc).__name__}: "
                              f"{exc}); this run starts fresh")
                else:
                    if in_use:
                        await self._drop_session(plan, session_switch.session_lost(
                            "the stored session is in use by another run", runtime=plan.session_runtime,
                            profile=plan.session_profile))
                        await self._use_own_session_label()
