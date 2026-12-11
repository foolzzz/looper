"""The reply contract between a task's Planner and its Claude.

Every Planner turn names the reply it needs ([PLAN], [DECISION] or [CHAT]),
and Claude ends its reply with exactly one fenced JSON object in that shape.
This module owns the shapes as typed values, validates a reply strictly
against the plan it applies to, and holds the contract text that code
appends to the editable system prompt.

A DECISION or SUPERVISE reply may carry a progress note (``ProgressNote``),
which code keeps in the task journal for the task page; the decision that
completes a task must carry its final summary (``FinalSummary``), which
becomes the task's result.

In a project that lets its Planners define roles (``planner_roles`` ``on``), a
step may name the work role its Worker runs as (``role``) and the review roles
that review it after the built-in Reviewer, one after another (``review_roles``,
each a ``ReviewRoleSpec``: one blocks the step unless its ``required`` is false,
which makes it advisory); ``PlanView.roles`` holds the task's roles, and the
contract says so (``reply_contract(roles=True)``). Elsewhere both keys are
refused, and the contract is as before.

Where a task may open user gates (``user_gates.GatePolicy``), a step may be a
gate instead (``GateSpec``: a topic and an agenda, ``kind: "gate"``): its
[GATE] turns discuss it with the user (``parse_gate``), and a DECISION or CHAT
reply may update or cancel it (``gates``, ``GateChange``). An open gate counts
as started, so a replan keeps it. The contract shows gates only where the task
may open them or still has one that is not closed (``reply_contract(gates=True)``);
elsewhere it is as before, and a gate step is refused with the reason.

A wait step (``waits.WaitSpec``) waits for time or a typed external check,
without a Worker or a model turn. Its policy limits the duration and check
interval, and permits command checks only where the project enables them.
DECISION and CHAT replies may cancel waits; a [WAIT] reply extends, proceeds
or fails a wait that timed out or that the user cancelled (``parse_wait``).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any

from ..acceptance_checks import Check, PROTOCOL_SECTION, parse_checks
from ..acceptance_gate import Gate
from ..project_execution import AcceptanceChecksMode
from ..project_execution import DEFAULT_STEP_RETRIES
from ..task_roles import RoleKind
from ..project_skills import CONTENT_MAX_BYTES, DESCRIPTION_MAX_CHARS, NAME_MAX_CHARS
from ..skill_proposals import (
    Action as SkillProposalAction, EVIDENCE_ID_MAX_CHARS, EVIDENCE_MAX, ProposalResult, Refusal, WHY_MAX_CHARS,
)
from ..user_gates import (
    ANSWER_MAX_CHARS,
    FINDINGS_MAX_CHARS,
    NOTE_MAX_CHARS,
    OPTION_MAX_CHARS,
    OPTIONS_MAX,
    QUESTION_MAX_CHARS,
    RESOLUTION_MAX_CHARS,
    SUMMARY_FIELDS,
    SUMMARY_ITEM_MAX_CHARS,
    TOPIC_MAX_CHARS,
    AgendaItem,
    AgendaStatus,
    GateAction,
    GatePolicy,
    GatePurpose,
    GateState,
    GateSummary,
    GateVerdict,
    GateView,
    numbered,
)
from ..waits import (
    COMMAND_MAX_CHARS, REASON_MAX_CHARS, REPO_PATTERN,
    TOPIC_MAX_CHARS as WAIT_TOPIC_MAX_CHARS,
    RESOLUTION_MAX_CHARS as WAIT_RESOLUTION_MAX_CHARS,
    CommandCheck, GithubPrCheck, ReadyWhen, WaitAction, WaitChangeAction,
    WaitLimits, WaitPolicy, WaitSpec, WaitState, WaitView,
)
from .conditions import Condition, KOf, Leaf, On, State, StepOutcome, evaluate, leaves, parse as parse_condition
from .journal import HANDOFF_MAX_CHARS, LESSONS_MAX_CHARS, kept_text

# A progress note's fields and a final summary's, in the order they are shown, and what each keeps of a field.
PROGRESS_FIELDS = ("done", "now", "next", "risks", "estimate")
PROGRESS_FIELD_MAX_CHARS = 500
FINAL_FIELDS = ("delivered", "how_to_use", "verification", "open_issues")
FINAL_FIELD_MAX_CHARS = 4_000
# How a final summary shows each field: one heading each, in the task's result.
FINAL_HEADINGS = {"delivered": "Delivered", "how_to_use": "How to use", "verification": "Verification",
                  "open_issues": "Open issues"}

_STEP_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}")
# A ```json fence opening a line. JSON strings cannot hold a raw newline, so a
# fence inside a string value (an instruction quoting code) never matches.
_OPENING = re.compile(r"^```json[ \t]*\n", re.MULTILINE)
_CLOSING = re.compile(r"\s*```")
_STEP_KEYS = frozenset({"id", "instruction", "acceptance_criteria", "depends_on", "review"})
# A step's optional keys: the task roles it runs as and is reviewed by; and the keys a review role item may have.
_ROLE_KEYS = frozenset({"role", "review_roles"})
_REVIEW_ROLE_KEYS = frozenset({"role", "required"})
# The keys of a step before it had a list of review roles (one review role), which a reply may no longer give.
_SINGLE_REVIEW_ROLE_KEYS = ("review_role", "review_role_required")
# A gate step's keys (``findings`` is optional), an agenda item's in a step and in a reply, and a gate change's.
_GATE_STEP_KEYS = frozenset({"id", "kind", "topic", "agenda", "depends_on", "findings"})
_NEW_ITEM_KEYS = frozenset({"id", "question", "options"})
_ITEM_KEYS = frozenset({"id", "question", "options", "status", "answer"})
_GATE_CHANGE_KEYS = frozenset({"id", "action", "topic", "agenda", "findings", "note", "resolution"})
_WAIT_STEP_KEYS = frozenset({"id", "kind", "topic", "depends_on", "max_wait_seconds", "not_before_seconds",
                             "not_before", "check", "every_seconds"})
WAIT_KIND = "wait"
GATE_KIND = "gate"
WORK_KIND = "work"  # the default: a step without ``kind``


class TurnKind(str, Enum):
    PLAN = "PLAN"
    DECISION = "DECISION"
    CHAT = "CHAT"
    SUPERVISE = "SUPERVISE"
    # A task that ended is restarted from its plan: how it goes on, answered in the CHAT shape.
    RESTART = "RESTART"
    # The user wrote in a gate's discussion (or ended it): answered in the CHAT shape plus the gate's own keys.
    GATE = "GATE"
    # A wait timed out or the user cancelled it: answered in the CHAT shape plus the wait's own keys.
    WAIT = "WAIT"
    # Messages for the Planner in the task's agent room, or Looper's escalations: answered in the CHAT shape.
    ROOM = "ROOM"
    # The extra turn of a completed task whose project distills lessons; its message gives its own shape.
    LESSONS = "LESSONS"
    # The extra turn of a task that ended in a project with the knowledge vault on; its message gives its own shape.
    VAULT = "VAULT"
    # The extra turn of an ended task whose project proposes memories; its message gives its own shape.
    MEMORY = "MEMORY"
    # The last turn of a session the next agent cannot resume: what it hands over; its message gives its shape.
    HANDOFF = "HANDOFF"
    # The advisor asked back about a request: what the Planner adds, or that it withdraws (only with the advisor on).
    ADVICE = "ADVICE"


class SuperviseAction(str, Enum):
    LEAVE = "leave"
    NUDGE = "nudge"
    KILL = "kill"


class Decision(str, Enum):
    ACCEPT = "accept"
    REVIEW = "review"
    RETRY = "retry"
    RECHECK = "recheck"
    REPLAN = "replan"
    FAIL = "fail"
    # With the advisor on (the advisor RFC, section 11): ask it, and, after a checkpoint's answer, start the step.
    ADVISE = "advise"
    PROCEED = "proceed"


# The decisions only a project with the advisor on has.
ADVISOR_DECISIONS = (Decision.ADVISE, Decision.PROCEED)
DIFFICULTIES = ("routine", "hard", "critical")
ADOPTIONS = ("adopted", "partial", "rejected")


class ChatAction(str, Enum):
    NONE = "none"
    FORWARD = "forward"
    ADD_STEPS = "add_steps"
    REPLAN = "replan"


class ResultKind(str, Enum):
    """Whose result a decision is about."""

    WORK = "work"
    REVIEW = "review"


class ProtocolError(ValueError):
    """A reply that breaks the contract; the message says how, for the repair turn."""


@dataclass(frozen=True)
class ReviewRoleSpec:
    """A review role a step names: it reviews the step after the built-in Reviewer and the review roles before it,
    and its verdict blocks the step (``required``) or only advises the Planner."""

    role: str
    required: bool = True


@dataclass(frozen=True)
class StepSpec:
    """One step as the Planner's Claude writes it; ``id`` is its label within the task."""

    id: str
    instruction: str
    acceptance_criteria: tuple[str, ...]
    depends_on: tuple[str, ...]
    review: bool
    role: str | None = None  # the work role its Worker runs as; None: the built-in Worker
    # The review roles that review it after the built-in Reviewer, in order; none: the built-in Reviewer alone.
    review_roles: tuple[ReviewRoleSpec, ...] = ()
    # A gate step: its topic, agenda and findings (its instruction is its topic, and it has no criteria or review).
    gate: GateSpec | None = None
    # A wait step: its instruction is its topic, and it has no criteria or review.
    wait: WaitSpec | None = None
    ready_when: Condition | None = None
    difficulty: str | None = None  # a work step's, with the advisor on: routine, hard or critical
    checks: tuple[Check, ...] = ()


@dataclass(frozen=True)
class GateSpec:
    """A gate as a step spec gives it: every agenda item open, numbered ``q1``, ``q2``, …"""

    topic: str
    agenda: tuple[AgendaItem, ...]
    findings: str = ""
    purpose: GatePurpose = GatePurpose.DISCUSSION  # assigned by validation, never supplied by the Planner


@dataclass(frozen=True)
class GateChange:
    """A DECISION or CHAT reply's change to one gate that is not closed."""

    id: str
    action: GateAction
    topic: str | None = None  # update: None leaves it
    agenda: tuple[AgendaItem, ...] | None = None  # update: the whole agenda, numbered; None leaves it
    findings: str | None = None  # update: None leaves it
    note: str = ""  # update of an open gate: what changed, for the user
    resolution: str = ""  # cancel: why


@dataclass(frozen=True)
class WaitChange:
    """A DECISION or CHAT reply's cancellation of one wait that is not closed."""

    id: str
    action: WaitChangeAction
    resolution: str


@dataclass(frozen=True)
class PlanReply:
    steps: tuple[StepSpec, ...]
    # With the advisor on: the request of a PLAN reply that asks the advisor before it plans (no steps then), and
    # what the plan that follows its answer takes of it.
    advice_request: Mapping[str, Any] | None = None
    advice_bindings: Any = None
    adoption: Mapping[str, Any] | None = None
    lessons_used: tuple[str, ...] = ()
    lessons_wrong: tuple[str, ...] = ()
    lessons_invalid: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProgressNote:
    """Where the task stands, as a DECISION or SUPERVISE reply says it: each field a short text."""

    done: str  # what the task has delivered so far
    now: str  # what runs now
    next: str  # what comes after
    risks: str  # what may delay or break it
    estimate: str  # how much longer, roughly

    def to_json(self) -> str:
        """The note as its journal entry keeps it."""
        return json.dumps(asdict(self), ensure_ascii=False)

    @classmethod
    def from_json(cls, text: str) -> ProgressNote | None:
        """The note a journal entry keeps; None for an entry that does not hold one."""
        try:
            value = json.loads(text)
        except ValueError:
            return None
        if not isinstance(value, dict) or not all(isinstance(value.get(name), str) for name in PROGRESS_FIELDS):
            return None
        return cls(**{name: value[name] for name in PROGRESS_FIELDS})


@dataclass(frozen=True)
class FinalSummary:
    """A completed task's summary for the user, as the decision that completes it says it."""

    delivered: str  # what the task delivered
    how_to_use: str  # how to use it
    verification: str  # the evidence that it works
    open_issues: str  # what is left open; "none" when nothing

    def markdown(self) -> str:
        """The summary as the task's result: one heading per field (``FINAL_HEADINGS``)."""
        return "\n\n".join(f"## {FINAL_HEADINGS[name]}\n{getattr(self, name)}" for name in FINAL_FIELDS)


@dataclass(frozen=True)
class SkillEvidence:
    """A proposal's task and optional step; ownership is checked by ``propose``."""

    task: str
    step: str | None = None


@dataclass(frozen=True)
class SkillProposal:
    """A closing turn's draft, with structural checks only."""

    action: SkillProposalAction
    name: str
    description: str
    content: str
    why: str
    skill: str | None = None
    evidence: tuple[SkillEvidence, ...] | None = None

    def to_dict(self) -> dict[str, Any]:
        value = {key: val for key, val in asdict(self).items() if val is not None}
        value["action"] = self.action.value
        if self.evidence is not None:
            value["evidence"] = [{key: val for key, val in asdict(entry).items() if val is not None}
                                 for entry in self.evidence]
        return value


@dataclass(frozen=True)
class DecisionReply:
    decision: Decision
    reason: str
    feedback: str  # retry only
    steps: tuple[StepSpec, ...]  # replan only
    summary: str
    progress: ProgressNote | None = None
    final: FinalSummary | None = None  # only on the decision that completes the task
    gates: tuple[GateChange, ...] = ()  # applied before the decision
    waits: tuple[WaitChange, ...] = ()
    adjudications: tuple[dict, ...] = ()
    advice_request: Mapping[str, Any] | None = None  # advise only: the request, checked when it is sent
    advice_bindings: Any = None  # advise only: what the request's aliases stand for, kept local
    adoption: Mapping[str, Any] | None = None  # the decision after the advisor's answer: what it takes of it
    skill_proposals: tuple[SkillProposal | ProposalResult, ...] = ()
    lessons_used: tuple[str, ...] = ()
    lessons_wrong: tuple[str, ...] = ()
    lessons_invalid: tuple[str, ...] = ()


@dataclass(frozen=True)
class ChatReply:
    reply: str
    action: ChatAction
    step: str  # forward only: the running step whose Worker gets ``text``
    text: str  # forward only
    steps: tuple[StepSpec, ...]  # add_steps, and replan (the steps that replace every step not started)
    stop: tuple[str, ...] = ()  # replan only: running steps to stop and drop
    gates: tuple[GateChange, ...] = ()  # applied before the action
    final: FinalSummary | None = None  # only when its cancels leave no step open and it adds none
    waits: tuple[WaitChange, ...] = ()
    skill_proposals: tuple[SkillProposal | ProposalResult, ...] = ()


@dataclass(frozen=True)
class GateContext:
    """The gate a [GATE] turn is about."""

    gate: str  # its label
    agenda: tuple[AgendaItem, ...]  # as it is before the turn
    forced: bool = False  # the user ended the discussion: the reply must close the gate
    last_open: bool = False  # no other step is open: closing it without adding steps completes the task


@dataclass(frozen=True)
class GateReply:
    """A [GATE] reply: the gate's agenda as it is now, whether it closes (with its summary), and a CHAT action."""

    verdict: GateVerdict
    agenda: tuple[AgendaItem, ...]
    chat: ChatReply
    summary: GateSummary | None = None  # close only
    final: FinalSummary | None = None  # only when closing the gate completes the task
    skill_proposals: tuple[SkillProposal | ProposalResult, ...] = ()


@dataclass(frozen=True)
class WaitContext:
    """The wait a [WAIT] turn is about."""

    wait: str
    state: WaitState  # timed_out or cancel_requested
    last_open: bool = False


@dataclass(frozen=True)
class WaitReply:
    """A [WAIT] reply: what happens to the wait, and a CHAT action."""

    action: WaitAction
    chat: ChatReply
    max_wait_seconds: int | None = None
    resolution: str = ""
    reason: str = ""
    final: FinalSummary | None = None
    skill_proposals: tuple[SkillProposal | ProposalResult, ...] = ()


@dataclass(frozen=True)
class SuperviseReview:
    """What to do with one running step, as the Planner's Claude decides."""

    step: str
    action: SuperviseAction
    text: str  # nudge only: passed to the running Worker as its next turn
    reason: str  # kill only: why the Worker is being stopped


@dataclass(frozen=True)
class SuperviseReply:
    reviews: tuple[SuperviseReview, ...]
    progress: ProgressNote | None = None


@dataclass(frozen=True)
class PlanView:
    """What validation needs to know about the current plan, by step label.

    ``started`` maps each live step that has run (or runs) to its
    dependencies and ``pending`` each step not started yet. ``retired``
    holds the labels of dropped steps, which cannot be reused or depended
    on. ``running`` holds the steps a Worker runs now.
    """

    started: Mapping[str, tuple[str, ...]]
    pending: Mapping[str, tuple[str, ...]]
    retired: frozenset[str] = frozenset()
    running: frozenset[str] = frozenset()
    done: frozenset[str] = frozenset()  # the started steps that are verified
    # The task's roles by key, as defined when the reply is checked; None: its project lets its Planner define none.
    roles: Mapping[str, RoleKind] | None = None
    # The plan's gates by label (a skipped one is retired), and whether the task may open new ones.
    gates: Mapping[str, GateView] = field(default_factory=dict)
    gate_policy: GatePolicy = GatePolicy.OFF
    waits: Mapping[str, WaitView] = field(default_factory=dict)
    wait_policy: WaitPolicy = WaitPolicy()
    conditions: bool = False
    isolate_steps: bool = False
    review_panel: bool = False
    verification_role: str | None = None
    work_role: str | None = None
    verification_exhausted: bool = False
    verification_repair_required: bool = False
    advisor: bool = False  # the project consults the advisor: steps may say their difficulty, decisions advise
    acceptance_checks: AcceptanceChecksMode = AcceptanceChecksMode.OFF
    skill_proposals: bool = False  # only the completing reply may carry drafts

    def dropping(self, step: str) -> PlanView:
        """This plan once ``step``, a started step, is dropped."""
        started = {k: v for k, v in self.started.items() if k != step}
        return replace(self, started=started, retired=self.retired | {step}, running=self.running - {step})


@dataclass(frozen=True)
class DecisionContext:
    """The step result a decision is about."""

    step: str
    result: ResultKind
    succeeded: bool  # the Worker reported completed / the Reviewer passed
    review_required: bool  # the step needs a passing review before it is accepted
    retries: int
    max_retries: int = DEFAULT_STEP_RETRIES  # its project's max_step_retries
    # No other step is open: accepting this one, or a replan with no new steps, completes the task.
    last_open: bool = False
    # When every other open step is a gate: those gates (cancelling all of them in the reply leaves this one the
    # last open step); None otherwise.
    open_gates: frozenset[str] | None = None
    escalate: bool = False
    verification_repair_required: bool = False
    # The task's workflow enables escalate_on_exhaustion (distinct from ``escalate``, which says this turn is the
    # exhausted one): a failure while retries remain cannot end the task.
    escalation_workflow: bool = False
    # A review-panel step whose current attempt has no review round yet: it must go to the panel before a retry.
    panel_review_pending: bool = False
    # A complete sufficient set of downgrades for a replacement reply, from the saved review round.
    adjudication_findings: tuple[tuple[str, int], ...] = ()
    # The advisor (on in the project): advise is allowed now; the decision is a critical step's checkpoint, before
    # its Worker starts; the advisor's answer came, so the decision says what it takes of it.
    advise: bool = False
    checkpoint: bool = False
    answered: bool = False
    evidence: Gate | None = None
    # The typed error an exhaustion gate question must keep. Empty on every other turn, and omitted from snapshots.
    exhaustion_error: str = ""

    @property
    def acceptable(self) -> bool:
        if self.evidence is not None and not self.evidence.passed:
            return False
        if self.result is ResultKind.REVIEW:
            return self.succeeded
        return self.succeeded and not self.review_required

    def _fail_refused(self) -> bool:
        """With escalate_on_exhaustion a direct fail is refused on every failure branch while retries remain,
        and at exhaustion, when the turn must replan and open the gate."""
        if not self.escalation_workflow:
            return False
        failed = not self.succeeded or (self.evidence is not None and not self.evidence.passed)
        return failed and (self.retries < self.max_retries or self.escalate)

    def allowed(self) -> tuple[Decision, ...]:
        if self.evidence is not None and not self.evidence.passed:
            # A budget error means the step's attempt checking budget is spent: retrying or rechecking the same
            # check suite would only exhaust the budget again; replan or fail instead.
            can_retry = (
                self.retries < self.max_retries
                and not self.evidence.budget_spent
                and not self.escalate
                and not self.verification_repair_required
            )
            allowed = [Decision.RETRY] if can_retry else []
            if (self.evidence.errored and self.evidence.rechecks_used < 2
                    and not self.evidence.budget_spent and not self.escalate):
                allowed.append(Decision.RECHECK)
            if self._fail_refused():
                return (*allowed, Decision.REPLAN)
            return (*allowed, Decision.REPLAN, Decision.FAIL)
        if self.checkpoint:
            return (Decision.PROCEED, Decision.REPLAN, Decision.FAIL) if self.answered else (Decision.ADVISE,)
        if self.escalate or self.verification_repair_required:
            base = ((Decision.ADVISE,) if self.advise and not self.answered else ()) + (Decision.REPLAN,)
            return base if self._fail_refused() else base + (Decision.FAIL,)
        allowed = []
        if self.acceptable:
            allowed.append(Decision.ACCEPT)
        if self.result is ResultKind.WORK and self.succeeded:
            allowed.append(Decision.REVIEW)
        if self.retries < self.max_retries and not self.panel_review_pending:
            allowed.append(Decision.RETRY)
        if self.advise and not self.answered:
            allowed.append(Decision.ADVISE)
        allowed.append(Decision.REPLAN)
        # With escalate_on_exhaustion a failure while retries remain, and the exhaustion turn itself, cannot fail.
        if not self._fail_refused():
            allowed.append(Decision.FAIL)
        return tuple(allowed)

    def offered(self, adjudicated_accept: bool = False) -> tuple[Decision, ...]:
        """The decisions a [DECISION] turn is offered: ``allowed()``, or, when the turn may downgrade blocking
        findings and accept (an adjudicated accept), the ones a passing review would allow."""
        return replace(self, succeeded=True).allowed() if adjudicated_accept else self.allowed()


def extract_reply(text: str) -> dict[str, Any]:
    """The JSON object in the one ```json block that ends ``text``.

    The block's end is found by decoding the JSON, so string values may quote
    code fences of their own.
    """
    if not text.strip():
        raise ProtocolError("the reply was empty")
    openings = list(_OPENING.finditer(text))
    if not openings:
        raise ProtocolError("the reply has no ```json fenced block")
    if len(openings) > 1:
        raise ProtocolError(f"the reply has {len(openings)} ```json blocks; it must have exactly one")
    start = len(text) - len(text[openings[0].end():].lstrip())  # the JSON's first character
    try:
        value, end = json.JSONDecoder().raw_decode(text, start)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"the ```json block is not valid JSON: {exc}") from None
    closing = _CLOSING.match(text, end)
    if closing is None:
        raise ProtocolError("the ```json block must hold one JSON value and close with ```")
    if text[closing.end():].strip():
        raise ProtocolError("the ```json block must end the reply; there is text after it")
    if not isinstance(value, dict):
        raise ProtocolError("the ```json block must hold one JSON object")
    return value


def _lesson_fields(data: Mapping[str, Any], enabled: bool) -> dict[str, tuple[str, ...]]:
    """Optional reference errors do not invalidate an otherwise usable task reply."""
    if not enabled:
        return {}
    values: dict[str, tuple[str, ...]] = {}
    invalid = []
    for key in ("lessons_used", "lessons_wrong"):
        raw = data.get(key)
        if raw is None:
            values[key] = ()
        elif isinstance(raw, list) and all(isinstance(item, str) for item in raw):
            values[key] = tuple(dict.fromkeys(raw))
        else:
            values[key] = ()
            invalid.append(key)
    return {**values, "lessons_invalid": tuple(invalid)}


def parse_plan(text: str, roles: Mapping[str, RoleKind] | None = None, *,
               gate_policy: GatePolicy = GatePolicy.OFF, wait_policy: WaitPolicy = WaitPolicy(),
               conditions: bool = False, isolate_steps: bool = False, review_panel: bool = False,
               verification_role: str | None = None, work_role: str | None = None, advisor: bool = False,
               advise: bool = False, answered: bool = False,
               acceptance_checks: AcceptanceChecksMode = AcceptanceChecksMode.OFF,
               lessons_enabled: bool = False) -> PlanReply:
    """A PLAN reply. With the advisor on, ``advise`` lets it ask the advisor instead
    (``{"advise": {"advice_request": ..., "advice_bindings": ...}}``), and after its answer (``answered``) the plan
    must carry ``advice_adoption``."""
    data = extract_reply(text)
    lesson_fields = _lesson_fields(data, lessons_enabled)
    lesson_keys = {"lessons_used", "lessons_wrong"} if lessons_enabled else set()
    if advise and not answered and "advise" in data:
        _only_keys(data, {"advise", *lesson_keys}, "the PLAN reply that asks the advisor")
        ask = data["advise"]
        if not isinstance(ask, dict) or not isinstance(ask.get("advice_request"), dict):
            raise ProtocolError('advise needs {"advice_request": {...}}: the request, an object in the AdviceRequest '
                                'v1 shape, with "advice_bindings" optional')
        _only_keys(ask, {"advice_request", "advice_bindings"}, "advise")
        return PlanReply((), advice_request=ask["advice_request"], advice_bindings=ask.get("advice_bindings"),
                         **lesson_fields)
    _only_keys(data, ({"steps", "advice_adoption"} if answered else {"steps"}) | lesson_keys, "the PLAN reply")
    adoption = None
    if answered:
        if "advice_adoption" not in data:
            raise ProtocolError('this plan follows the advisor\'s answer, so it must carry "advice_adoption": which '
                                "points you take, how far, for which steps and why")
        adoption = parse_adoption(data["advice_adoption"])
    steps = _step_list(data.get("steps"), "steps", conditions=conditions, review_panel=review_panel, advisor=advisor,
                       acceptance_checks=acceptance_checks)
    if not steps:
        raise ProtocolError("steps must list at least one step")
    steps = _check_new_steps(steps, PlanView(started={}, pending={}, roles=roles, gate_policy=gate_policy,
                                               wait_policy=wait_policy, conditions=conditions,
                                               isolate_steps=isolate_steps, review_panel=review_panel,
                                               verification_role=verification_role,
                                               work_role=work_role, advisor=advisor,
                                               acceptance_checks=acceptance_checks), replace_pending=True)
    return PlanReply(steps, adoption=adoption, **lesson_fields)


def parse_decision(text: str, context: DecisionContext, plan: PlanView, *, adjudications: bool = False,
                   skill_proposals: bool = False, lessons_enabled: bool = False) -> DecisionReply:
    data = extract_reply(text)
    lesson_fields = _lesson_fields(data, lessons_enabled)
    lesson_keys = {"lessons_used", "lessons_wrong"} if lessons_enabled else set()
    proposal_keys = {"skill_proposals"} if skill_proposals or plan.skill_proposals else set()
    judgments = data.pop("adjudications", ()) if adjudications else ()
    advisor_keys = {"advice_request", "advice_bindings", "advice_adoption"} if plan.advisor else set()
    _only_keys(data, {"decision", "reason", "feedback", "steps", "summary", "progress", "final", "gates", "waits", *proposal_keys,
                      *advisor_keys, *lesson_keys}, "the DECISION reply")
    raw = data.get("decision")
    known = [d for d in Decision if plan.advisor or d not in ADVISOR_DECISIONS]
    decision = next((d for d in known if d.value == raw), None)
    if decision is None:
        choices = ", ".join(d.value for d in known if d is not Decision.RECHECK or d in context.allowed())
        raise ProtocolError(f"decision must be one of {choices}; got {raw!r}")
    reason = _optional_text(data, "reason")
    summary = _optional_text(data, "summary")
    if "feedback" in data and decision not in (Decision.RETRY, Decision.PROCEED):
        raise ProtocolError("feedback is only for a retry" + (" or proceed" if plan.advisor else ""))
    if "steps" in data and decision is not Decision.REPLAN:
        raise ProtocolError("steps is only for a replan")
    if ("advice_request" in data or "advice_bindings" in data) and decision is not Decision.ADVISE:
        raise ProtocolError("advice_request and advice_bindings are only for advise")

    if decision not in context.allowed():
        raise ProtocolError(_refusal(decision, context))
    adoption = None
    if context.answered:
        if "advice_adoption" not in data:
            raise ProtocolError('this decision follows the advisor\'s answer, so it must carry "advice_adoption": '
                                "which points you take, how far, for which steps and why")
        adoption = parse_adoption(data["advice_adoption"])
    elif "advice_adoption" in data:
        raise ProtocolError("advice_adoption only follows the advisor's answer")
    if decision is Decision.ADVISE:
        _skill_proposals(data, False)
        if not isinstance(data.get("advice_request"), dict):
            raise ProtocolError('advise needs "advice_request": the request, an object in the AdviceRequest v1 shape')
        progress = _progress(data)
        return DecisionReply(decision, reason, "", (), summary, progress, None, (), (), (),
                             advice_request=data["advice_request"], advice_bindings=data.get("advice_bindings"),
                             **lesson_fields)
    gates = _gate_changes(data, plan)
    waits = _wait_changes(data, plan)
    plan = _after_waits(_after_gates(plan, gates), waits)
    feedback = ""
    steps: tuple[StepSpec, ...] = ()
    if decision is Decision.RETRY:
        feedback = _required_text(data, "feedback")
    elif decision is Decision.PROCEED:
        feedback = _optional_text(data, "feedback")
    elif decision is Decision.FAIL:
        reason = _required_text(data, "reason")
    elif decision is Decision.REPLAN:
        steps = _step_list(data.get("steps"), "steps", conditions=plan.conditions, review_panel=plan.review_panel,
                           advisor=plan.advisor, acceptance_checks=plan.acceptance_checks)
        if not steps and not context.acceptable:
            raise ProtocolError(
                f"step {context.step} cannot be accepted, so a replan must list the steps that replace it"
            )
        # A checkpoint's step has not started: a replan may replace it in place, by its id.
        steps = _check_new_steps(steps, plan if context.acceptable or context.checkpoint else plan.dropping(context.step),
                                 replace_pending=True, escalate=context.escalate)
        if context.escalate:
            steps = bind_exhaustion_steps(steps, context.step, context.exhaustion_error)
    progress = _progress(data)
    final = FinalSummary(**_fields(data["final"], FINAL_FIELDS, "final", FINAL_FIELD_MAX_CHARS)) \
        if "final" in data else None
    cancelled = {change.id for change in gates if change.action is GateAction.CANCEL}
    gates_closed = (context.open_gates is not None and context.open_gates <= cancelled
                    and not any(not wait.state.closed for wait in plan.waits.values()))
    if decision is Decision.ACCEPT:
        after = replace(plan, done=plan.done | {context.step})
        last = context.last_open or gates_closed or (
            bool(waits) and not (set(after.started) - after.done) and not after.pending
        )
        completes = last
    elif decision is Decision.REPLAN:
        base = replace(plan, done=plan.done | {context.step}) if context.acceptable else plan.dropping(context.step)
        after = _after_replan(base, steps)
        completes = not steps and (
            context.last_open or gates_closed or (not (set(after.started) - after.done) and not after.pending)
        )
    else:
        completes = False
    if completes and final is None:
        raise ProtocolError('this decision completes the task, so it must carry "final": '
                            + ", ".join(FINAL_FIELDS))
    # Only the decision that completes the task keeps a final summary.
    return DecisionReply(decision, reason, feedback, steps, summary, progress, final if completes else None, gates, waits,
                         tuple(judgments), adoption=adoption, skill_proposals=_skill_proposals(data, completes), **lesson_fields)


def parse_adoption(raw: Any) -> dict[str, Any]:
    """A decision's ``advice_adoption``: how far it takes the advice (``adoption``), and per point (``items``,
    1 to 10) its ``ref`` (an answer's question id, an option or a next step), how far (``use``), for which steps and
    why."""
    if not isinstance(raw, dict):
        raise ProtocolError('advice_adoption must be {"adoption": "adopted | partial | rejected", "items": [...]}')
    _only_keys(raw, {"adoption", "items"}, "advice_adoption")
    if raw.get("adoption") not in ADOPTIONS:
        raise ProtocolError(f"advice_adoption.adoption must be one of {', '.join(ADOPTIONS)}")
    items = raw.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= 10:
        raise ProtocolError("advice_adoption.items must list 1 to 10 points of the advice")
    parsed = []
    for index, item in enumerate(items):
        where = f"advice_adoption.items[{index}]"
        if not isinstance(item, dict):
            raise ProtocolError(f"{where} must be an object")
        _only_keys(item, {"ref", "use", "steps", "why"}, where)
        if not isinstance(item.get("ref"), str) or not item["ref"].strip() or len(item["ref"]) > 20:
            raise ProtocolError(f"{where}.ref must name a point of the advice (q1, o1, s1)")
        if item.get("use") not in ADOPTIONS:
            raise ProtocolError(f"{where}.use must be one of {', '.join(ADOPTIONS)}")
        steps = item.get("steps", [])
        if not isinstance(steps, list) or not all(isinstance(step, str) for step in steps):
            raise ProtocolError(f"{where}.steps must be a list of step ids")
        parsed.append({"ref": item["ref"].strip(), "use": item["use"], "steps": steps[:10],
                       "why": _limited_text(item, "why", 500, where, required=True)})
    return {"adoption": raw["adoption"], "items": parsed}


class AdviceAction(str, Enum):
    SUPPLEMENT = "supplement"
    WITHDRAW = "withdraw"


@dataclass(frozen=True)
class AdviceTurnReply:
    """An [ADVICE] reply: the answers to the advisor's questions, or why the Planner withdraws the request."""

    action: AdviceAction
    answers: tuple[dict[str, str], ...] = ()
    reason: str = ""


def parse_advice(text: str, asked: Iterable[str]) -> AdviceTurnReply:
    """An [ADVICE] reply to the advisor's questions ``asked`` (their ids)."""
    data = extract_reply(text)
    _only_keys(data, {"advice", "answers", "reason"}, "the ADVICE reply")
    try:
        action = AdviceAction(data.get("advice"))
    except ValueError:
        raise ProtocolError('advice must be "supplement" or "withdraw"') from None
    if action is AdviceAction.WITHDRAW:
        return AdviceTurnReply(action, reason=_required_text(data, "reason"))
    ids = set(asked)
    answers = data.get("answers")
    if not isinstance(answers, list) or not answers:
        raise ProtocolError('a supplement answers the advisor\'s questions: "answers": [{"needs_info_id": "n1", '
                            '"answer": "..."}]')
    parsed = []
    for index, item in enumerate(answers):
        where = f"answers[{index}]"
        if not isinstance(item, dict) or item.get("needs_info_id") not in ids:
            raise ProtocolError(f"{where}.needs_info_id must be one of the advisor's questions: {', '.join(sorted(ids))}")
        _only_keys(item, {"needs_info_id", "answer"}, where)
        parsed.append({"needs_info_id": item["needs_info_id"],
                       "answer": _limited_text(item, "answer", 2_000, where, required=True)})
    return AdviceTurnReply(action, tuple(parsed))


def parse_wrap_up(text: str) -> str:
    """The reason of a DECISION reply that may only fail the task (it reached its spend cap)."""
    data = extract_reply(text)
    _only_keys(data, {"decision", "reason", "progress"}, "the DECISION reply")
    if data.get("decision") != Decision.FAIL.value:
        raise ProtocolError(f"the only decision allowed now is fail; got {data.get('decision')!r}")
    return _required_text(data, "reason")


def parse_lessons(text: str) -> str:
    """The Markdown document of a LESSONS reply, clipped to ``LESSONS_MAX_CHARS``."""
    data = extract_reply(text)
    _only_keys(data, {"lessons"}, "the LESSONS reply")
    lessons = _required_text(data, "lessons")
    return lessons if len(lessons) <= LESSONS_MAX_CHARS else lessons[: LESSONS_MAX_CHARS - 1].rstrip() + "…"


def parse_vault(text: str) -> str:
    """The one-line summary of a VAULT reply, clipped to 300 characters."""
    data = extract_reply(text)
    _only_keys(data, {"vault"}, "the VAULT reply")
    return " ".join(_required_text(data, "vault").split())[:300]


def parse_handoff(text: str) -> str:
    """The working context a HANDOFF reply hands the next session, its lines kept, clipped to
    ``HANDOFF_MAX_CHARS``."""
    data = extract_reply(text)
    _only_keys(data, {"handoff"}, "the HANDOFF reply")
    return kept_text(_required_text(data, "handoff"), HANDOFF_MAX_CHARS)


def parse_chat(text: str, plan: PlanView, *, skill_proposals: bool = False) -> ChatReply:
    """A CHAT (or RESTART) reply: its gate and wait changes, then its action on the plan they leave. One whose cancels leave
    no step open and that adds none completes the task, so it must carry ``final``."""
    data = extract_reply(text)
    proposal_keys = {"skill_proposals"} if skill_proposals or plan.skill_proposals else set()
    _only_keys(data, {"reply", "action", "step", "text", "steps", "stop", "gates", "waits", "final", *proposal_keys}, "the CHAT reply")
    gates = _gate_changes(data, plan)
    waits = _wait_changes(data, plan)
    after = _after_waits(_after_gates(plan, gates), waits)
    cancels = bool(waits) or any(change.action is GateAction.CANCEL for change in gates)
    chat = _chat_action(data, after, allow_empty=cancels)
    if chat.action is ChatAction.REPLAN:
        post = _after_replan(after, chat.steps, stop=chat.stop)
    elif chat.action is ChatAction.ADD_STEPS:
        post = replace(after, pending={**after.pending, **{spec.id: spec.depends_on for spec in chat.steps}})
    else:
        post = after
    final = FinalSummary(**_fields(data["final"], FINAL_FIELDS, "final", FINAL_FIELD_MAX_CHARS)) \
        if "final" in data else None
    completes = cancels and not (set(post.started) - post.done) and not post.pending
    if completes and final is None:
        raise ProtocolError("these cancels leave no step open, so the reply completes the task: add the steps the "
                            'answer decides, or carry "final": ' + ", ".join(FINAL_FIELDS))
    # Only the reply that completes the task keeps a final summary.
    return replace(chat, gates=gates, waits=waits, final=final if completes else None,
                   skill_proposals=_skill_proposals(data, completes))


def parse_gate(text: str, context: GateContext, plan: PlanView, *, skill_proposals: bool = False) -> GateReply:
    """A [GATE] reply about ``context``'s gate: its whole agenda, whether it closes, and a CHAT action."""
    data = extract_reply(text)
    proposal_keys = {"skill_proposals"} if skill_proposals or plan.skill_proposals else set()
    _only_keys(data, {"reply", "gate", "agenda", "summary", "action", "step", "text", "steps", "stop", "final", *proposal_keys},
               "the GATE reply")
    raw = data.get("gate")
    try:
        verdict = GateVerdict(raw)
    except ValueError:
        raise ProtocolError(f'gate must be "continue" or "close"; got {raw!r}') from None
    if context.forced and verdict is not GateVerdict.CLOSE:
        raise ProtocolError('the user ended the discussion, so gate must be "close"')
    if "agenda" not in data:
        raise ProtocolError("agenda is required: every item of the gate's agenda, with its status")
    agenda = _agenda(data["agenda"], context.agenda, "agenda")
    summary = None
    if verdict is GateVerdict.CLOSE:
        if "summary" not in data:
            raise ProtocolError('closing the gate needs "summary": {"decisions": [...], "assumptions": [...], '
                                '"open": [...]}')
        summary = _summary(data["summary"])
        still_open = [item.id for item in agenda if item.status is AgendaStatus.OPEN]
        if still_open and not context.forced:
            raise ProtocolError(f"agenda items {', '.join(still_open)} are still open: resolve or drop each before "
                                'closing, or ask with "gate": "continue"')
        if len(summary.assumptions) < len(still_open):
            raise ProtocolError(f"agenda items {', '.join(still_open)} are still open: state your assumption for "
                                f"each in summary.assumptions ({len(still_open)} needed, "
                                f"{len(summary.assumptions)} given)")
    elif "summary" in data:
        raise ProtocolError('summary is only for "gate": "close"')
    chat = _chat_action(data, plan)
    final = FinalSummary(**_fields(data["final"], FINAL_FIELDS, "final", FINAL_FIELD_MAX_CHARS)) \
        if "final" in data else None
    adds = chat.action is ChatAction.ADD_STEPS or (chat.action is ChatAction.REPLAN and bool(chat.steps))
    if verdict is GateVerdict.CLOSE and chat.action is ChatAction.REPLAN:
        after = _after_replan(replace(plan, done=plan.done | {context.gate}), chat.steps, stop=chat.stop)
        completes = not adds and (context.last_open or (not (set(after.started) - after.done) and not after.pending))
    else:
        completes = verdict is GateVerdict.CLOSE and context.last_open and not adds
    if completes and final is None:
        raise ProtocolError('closing this gate without adding steps completes the task, so the reply must carry '
                            '"final": ' + ", ".join(FINAL_FIELDS))
    return GateReply(verdict, agenda, chat, summary, final if completes else None, _skill_proposals(data, completes))


def parse_wait(text: str, context: WaitContext, plan: PlanView, *, skill_proposals: bool = False) -> WaitReply:
    """A [WAIT] reply about ``context``'s wait: extend, proceed or fail, and a CHAT action."""
    data = extract_reply(text)
    proposal_keys = {"skill_proposals"} if skill_proposals or plan.skill_proposals else set()
    _only_keys(data, {"reply", "wait", "action", "step", "text", "steps", "stop", "final", *proposal_keys}, "the WAIT reply")
    raw = data.get("wait")
    if not isinstance(raw, dict):
        raise ProtocolError("wait must be an object")
    try:
        action = WaitAction(raw.get("action"))
    except ValueError:
        raise ProtocolError('wait.action must be "extend", "proceed" or "fail"') from None
    seconds = None
    resolution = reason = ""
    if action is WaitAction.EXTEND:
        _only_keys(raw, {"action", "max_wait_seconds"}, "wait")
        if context.state is WaitState.CANCEL_REQUESTED:
            raise ProtocolError("the user cancelled this wait: proceed, fail, or change the plan")
        seconds = _whole_seconds(raw.get("max_wait_seconds"), "wait.max_wait_seconds", 1,
                                 plan.wait_policy.limits.max_wait_seconds)
    elif action is WaitAction.PROCEED:
        _only_keys(raw, {"action", "resolution"}, "wait")
        resolution = _limited_text(raw, "resolution", WAIT_RESOLUTION_MAX_CHARS, "wait", required=True)
    else:
        _only_keys(raw, {"action", "reason"}, "wait")
        reason = _limited_text(raw, "reason", REASON_MAX_CHARS, "wait", required=True)
    if action is WaitAction.EXTEND and plan.wait_policy.run_deadline is not None:
        now = datetime.now(timezone.utc)
        remaining = max(0, int((plan.wait_policy.run_deadline - now).total_seconds()))
        if seconds is not None and seconds > remaining:
            raise ProtocolError(plan.wait_policy.run_refusal(now))
    chat = _chat_action(data, plan)
    final = FinalSummary(**_fields(data["final"], FINAL_FIELDS, "final", FINAL_FIELD_MAX_CHARS)) \
        if "final" in data else None
    completes = _wait_completes(plan, context, action, chat)
    if completes and final is None:
        raise ProtocolError('proceeding without adding steps completes the task, so the reply must carry '
                            '"final": ' + ", ".join(FINAL_FIELDS))
    if final is not None and not completes:
        raise ProtocolError('final is only for proceeding when this wait is the last open step and no steps are added')
    return WaitReply(action, chat, seconds, resolution, reason, final, _skill_proposals(data, completes))


def _wait_completes(plan: PlanView, context: WaitContext, action: WaitAction, chat: ChatReply) -> bool:
    """True when proceeding, then the reply's chat action (stops included), leaves no open step."""
    if action is not WaitAction.PROCEED:
        return False
    started = dict(plan.started)
    pending = dict(plan.pending)
    done = set(plan.done)
    if context.wait in pending:
        started[context.wait] = pending.pop(context.wait)
    done.add(context.wait)
    if chat.action is ChatAction.REPLAN:
        for label in chat.stop:
            started.pop(label, None)
            done.discard(label)
        keep = {spec.id for spec in chat.steps}
        pending = {label: deps for label, deps in pending.items() if label in keep}
        for spec in chat.steps:
            if spec.id not in started and spec.id not in pending:
                pending[spec.id] = spec.depends_on
    elif chat.action is ChatAction.ADD_STEPS:
        for spec in chat.steps:
            pending[spec.id] = spec.depends_on
    return not (set(started) - done) and not pending


def _after_replan(plan: PlanView, steps: tuple[StepSpec, ...], *, stop: tuple[str, ...] = ()) -> PlanView:
    """``plan`` once a replan stops ``stop`` and replaces its pending steps with ``steps``."""
    after = plan
    for label in stop:
        after = after.dropping(label)
    return replace(after, pending={spec.id: spec.depends_on for spec in steps})


def _chat_action(data: Mapping[str, Any], plan: PlanView, *, allow_empty: bool = False) -> ChatReply:
    """The reply and the action of a CHAT-shaped reply ``data``, checked against ``plan``."""
    reply = _required_text(data, "reply")
    raw = data.get("action")
    try:
        action = ChatAction(raw)
    except ValueError:
        choices = ", ".join(a.value for a in ChatAction)
        raise ProtocolError(f"action must be one of {choices}; got {raw!r}") from None
    if action is not ChatAction.FORWARD and ("step" in data or "text" in data):
        raise ProtocolError("step and text are only for action forward")
    if action not in (ChatAction.ADD_STEPS, ChatAction.REPLAN) and "steps" in data:
        raise ProtocolError("steps is only for actions add_steps and replan")
    if action is not ChatAction.REPLAN and "stop" in data:
        raise ProtocolError("stop is only for action replan")

    step = text_out = ""
    steps: tuple[StepSpec, ...] = ()
    stop: tuple[str, ...] = ()
    if action is ChatAction.FORWARD:
        step = _required_text(data, "step")
        if step not in plan.running:
            running = ", ".join(sorted(plan.running)) or "none"
            raise ProtocolError(f"step {step!r} has no running Worker (running: {running})")
        text_out = _required_text(data, "text")
    elif action is ChatAction.ADD_STEPS:
        steps = _step_list(data.get("steps"), "steps", conditions=plan.conditions, review_panel=plan.review_panel,
                           advisor=plan.advisor, acceptance_checks=plan.acceptance_checks)
        if not steps:
            raise ProtocolError("add_steps must list at least one step")
        steps = _check_new_steps(steps, plan, replace_pending=False)
    elif action is ChatAction.REPLAN:
        steps = _step_list(data.get("steps", []), "steps", conditions=plan.conditions, review_panel=plan.review_panel,
                           advisor=plan.advisor, acceptance_checks=plan.acceptance_checks)
        stop = _stop_list(data.get("stop", []), plan)
        after = plan
        for label in stop:
            after = after.dropping(label)
        steps = _check_new_steps(steps, after, replace_pending=True)
        if not allow_empty and not steps and not set(after.started) - after.done:
            raise ProtocolError("after this replan no step would be left to run; list the steps that replace the "
                                "ones not started (or stop fewer running steps)")
    return ChatReply(reply, action, step, text_out, steps, stop)


def _stop_list(value: Any, plan: PlanView) -> tuple[str, ...]:
    """A replan's ``stop``: running steps, each once."""
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ProtocolError("stop must be a list of running step ids")
    if len(set(value)) != len(value):
        raise ProtocolError("stop lists a step twice")
    for label in value:
        if label not in plan.running:
            running = ", ".join(sorted(plan.running)) or "none"
            raise ProtocolError(f"stop: step {label!r} has no running Worker (running: {running})")
    return tuple(value)


def parse_supervise(text: str, running: frozenset[str]) -> SuperviseReply:
    """A SUPERVISE reply: a review for each running step the Planner names.

    ``running`` is the set of step labels a Worker runs now; a review may name
    any subset of them, each at most once. An empty list is allowed (leave
    everything running).
    """
    data = extract_reply(text)
    _only_keys(data, {"reviews", "progress"}, "the SUPERVISE reply")
    raw = data.get("reviews")
    if not isinstance(raw, list):
        raise ProtocolError("reviews must be a list")
    reviews: list[SuperviseReview] = []
    seen: set[str] = set()
    for i, item in enumerate(raw):
        where = f"reviews[{i}]"
        if not isinstance(item, dict):
            raise ProtocolError(f"{where} must be an object")
        _only_keys(item, {"step", "action", "text", "reason"}, where)
        step = item.get("step")
        if not isinstance(step, str) or not step:
            raise ProtocolError(f"{where}.step must be a step label")
        if step not in running:
            allowed = ", ".join(sorted(running)) or "none"
            raise ProtocolError(f"{where}.step {step!r} has no running Worker (running: {allowed})")
        if step in seen:
            raise ProtocolError(f"{where}.step {step!r} is reviewed twice")
        seen.add(step)
        try:
            action = SuperviseAction(item.get("action"))
        except ValueError:
            choices = ", ".join(a.value for a in SuperviseAction)
            raise ProtocolError(f"{where}.action must be one of {choices}; got {item.get('action')!r}") from None
        if action is not SuperviseAction.NUDGE and "text" in item:
            raise ProtocolError(f"{where}.text is only for action nudge")
        if action is not SuperviseAction.KILL and "reason" in item:
            raise ProtocolError(f"{where}.reason is only for action kill")
        text_out = reason = ""
        if action is SuperviseAction.NUDGE:
            text_out = _required_text(item, "text")
        elif action is SuperviseAction.KILL:
            reason = _required_text(item, "reason")
        reviews.append(SuperviseReview(step, action, text_out, reason))
    return SuperviseReply(tuple(reviews), _progress(data))


def _fields(value: Any, names: tuple[str, ...], where: str, limit: int) -> dict[str, str]:
    """``value``, an object with exactly ``names``, each a non-empty string, kept up to ``limit`` characters."""
    if not isinstance(value, dict):
        raise ProtocolError(f"{where} must be an object with {', '.join(names)}")
    _only_keys(value, names, where)
    missing = [name for name in names if not (isinstance(value.get(name), str) and value[name].strip())]
    if missing:
        raise ProtocolError(f"{where} needs {', '.join(missing)}: each a non-empty string (\"none\" when there is "
                            "nothing to say)")
    return {name: kept_text(value[name], limit) for name in names}


def _progress(data: Mapping[str, Any]) -> ProgressNote | None:
    """A reply's progress note; None without one."""
    if "progress" not in data:
        return None
    return ProgressNote(**_fields(data["progress"], PROGRESS_FIELDS, "progress", PROGRESS_FIELD_MAX_CHARS))


def _refusal(decision: Decision, context: DecisionContext) -> str:
    allowed = ", ".join(d.value for d in context.allowed())
    if context.adjudication_findings:
        allowed = "; ".join([ADJUDICATED_ACCEPT, *(d.value for d in context.allowed())])
    if context.evidence is not None and not context.evidence.passed:
        why = "required acceptance evidence has not passed on the current version"
    elif decision is Decision.RECHECK:
        why = "recheck needs a required check error and fewer than two rechecks"
    elif context.verification_repair_required:
        why = ("an unresolved verification failure requires a replan with a reviewed non-verification repair and "
               "a separate verification step that depends on it")
    elif context.checkpoint:
        why = (f"step {context.step} has the advisor's review of its plan: proceed, replan or fail" if context.answered
               else f"step {context.step} is critical: ask the advisor to review its plan before its Worker starts")
    elif decision is Decision.ADVISE:
        why = ("the advisor has answered for this decision" if context.answered
               else "the advisor is not offered now: this step has a consult going, or nothing new is known since "
                    "its last one, or a limit is reached")
    elif decision is Decision.PROCEED:
        why = "proceed only follows the advisor's review of a critical step's plan"
    elif decision is Decision.RETRY:
        if context.panel_review_pending:
            why = (f"step {context.step} is under a review panel: its current attempt must be reviewed by the "
                   "panel before a retry; send it to review first")
        else:
            why = f"step {context.step} has used its {context.max_retries} retries"
    elif decision is Decision.FAIL and context._fail_refused():
        if context.escalate or context.retries >= context.max_retries:
            why = (f"step {context.step} has used its retries: replan and open the exhaustion gate; "
                   "a direct fail is refused")
        else:
            why = (f"step {context.step} still has {context.max_retries - context.retries} retries: this workflow "
                   "requires exhausting them and escalating with a user gate before the task can be failed; "
                   "retry or replan now")
    elif decision is Decision.ACCEPT and context.result is ResultKind.WORK and context.succeeded:
        why = f"step {context.step} needs a passing review before it can be accepted"
    elif decision is Decision.ACCEPT and context.adjudication_findings:
        findings = ", ".join(f"{member} finding {index}" for member, index in context.adjudication_findings)
        why = (f"step {context.step} still has blocking findings: {findings}; "
               "downgrading this set suffices; include downgrades to suggestion with a reason each in adjudications "
               "so acceptance passes; the repaired reply is judged on its own, so include again any of these "
               "downgrades from the refused reply")
    elif decision is Decision.ACCEPT:
        why = f"step {context.step} did not succeed, so it cannot be accepted"
    elif context.result is ResultKind.REVIEW:
        why = f"step {context.step} has just been reviewed"
    else:
        why = f"step {context.step} did not succeed, so there is nothing to review"
    return f"{decision.value} is not allowed: {why}; allowed now: {allowed}"


def _check_new_steps(steps: tuple[StepSpec, ...], plan: PlanView, *, replace_pending: bool,
                     escalate: bool = False) -> tuple[StepSpec, ...]:
    """Check steps that join ``plan``: replacing its pending steps, or added to them."""
    kept = dict(plan.started) if replace_pending else {**plan.started, **plan.pending}
    seen: set[str] = set()
    for step in steps:
        if plan.review_panel and step.review_roles:
            raise ProtocolError("the workflow fixes the review panel")
        if step.id in seen:
            raise ProtocolError(f"step id {step.id!r} is used twice")
        if step.id in plan.started and step.id in plan.gates and plan.gates[step.id].state.waiting:
            raise ProtocolError(f"gate {step.id} is open: a replan keeps it; change it or cancel it with \"gates\"")
        if step.id in plan.started and step.id in plan.waits and plan.waits[step.id].state.open:
            raise ProtocolError(f'wait {step.id} is open: a replan keeps it; end it with "waits"')
        if step.id in plan.started:
            raise ProtocolError(f"step {step.id} has started; started steps cannot change")
        if step.gate is not None and plan.gate_policy is not GatePolicy.ALLOWED:
            raise ProtocolError(f"step {step.id}: {plan.gate_policy.refusal}")
        if step.wait is not None:
            _check_wait_policy(step.id, step.wait, plan.wait_policy)
        if plan.isolate_steps and step.ready_when is not None:
            _check_isolated_condition(step.ready_when, step.id)
        if step.id in plan.pending:
            kind = GATE_KIND if step.id in plan.gates else WAIT_KIND if step.id in plan.waits else WORK_KIND
            new_kind = GATE_KIND if step.gate is not None else WAIT_KIND if step.wait is not None else WORK_KIND
            if kind != new_kind:
                noun = "a work step" if kind == WORK_KIND else f"a {kind}"
                raise ProtocolError(f"step {step.id} is {noun}; use a new id for a step of the other kind")
        if step.id in plan.retired:
            raise ProtocolError(f"step id {step.id!r} belongs to a dropped step; use a new id")
        if step.id in kept:
            raise ProtocolError(f"step id {step.id!r} is already used in this task")
        seen.add(step.id)
        _check_roles(step, plan.roles)
    graph = {**kept, **{s.id: s.depends_on for s in steps}}
    work = (set(kept) - set(plan.gates) - set(plan.waits)) | {
        s.id for s in steps if s.gate is None and s.wait is None}
    verification = [s for s in steps if plan.verification_role is not None
                    and (s.role or plan.work_role) == plan.verification_role
                    and s.gate is None and s.wait is None]
    for step in verification:
        if not work.intersection(step.depends_on) or not _requires_steps(step, work):
            raise ProtocolError(f"verification step {step.id} must depend on at least one work step")
    if plan.verification_repair_required:
        repairs = {s.id for s in steps if s.id not in plan.pending and s.gate is None and s.wait is None and s.review
                   and (s.role or plan.work_role) != plan.verification_role}
        if not repairs:
            raise ProtocolError("the unresolved verification failure needs a non-verification repair step with review: true")
        for step in verification:
            if not repairs.intersection(step.depends_on) or not _requires_steps(step, repairs):
                raise ProtocolError(f"verification step {step.id} must depend on the reviewed repair")
    if escalate:
        steps = _require_new_gate(steps, plan, steps)
    elif plan.verification_exhausted and verification:
        steps = _require_new_gate(steps, plan, verification, purpose=GatePurpose.VERIFICATION_EXHAUSTION)
    for step in steps:
        for dependency in step.depends_on:
            if dependency == step.id:
                raise ProtocolError(f"step {step.id} depends on itself")
            if dependency in plan.retired:
                raise ProtocolError(f"step {step.id} depends on {dependency}, which is dropped")
            if dependency not in graph:
                raise ProtocolError(f"step {step.id} depends on unknown step {dependency!r}")
    cycle = _find_cycle(graph)
    if cycle:
        raise ProtocolError("depends_on has a cycle: " + " -> ".join(cycle))
    # A replan cannot downgrade a pending escalation into an ordinary discussion.
    protected = {label for label, gate in plan.gates.items() if gate.purpose is not GatePurpose.DISCUSSION}
    if replace_pending and any(label in plan.pending and label not in seen for label in protected):
        raise ProtocolError("a replan must keep the exhaustion gate until the operator decides")
    steps = tuple(replace(s, gate=replace(s.gate, purpose=plan.gates[s.id].purpose))
                  if s.id in protected and s.gate is not None else s for s in steps)
    # Exhaustion authorization applies across replies, even if the Planner replaces the downstream step's id.
    for label, gate in plan.gates.items():
        if gate.purpose is GatePurpose.EXHAUSTION and not gate.state.closed:
            for step in steps:
                if step.id != label and (label not in step.depends_on or not _requires_steps(step, {label})):
                    raise ProtocolError(f"step {step.id} must depend on exhaustion gate {label} until the operator decides")
    protected |= {s.id for s in steps if s.gate is not None and s.gate.purpose is not GatePurpose.DISCUSSION}
    return tuple(_require_passed_gates(s, protected) for s in steps)


def exhaustion_binding(step: str, error: str) -> str:
    """The suffix an exhaustion gate question keeps: the failing step and its typed error, not model prose."""
    text = (error or "").strip() or "failed"
    binding = f"Failing step: {step}. Error: {text}"
    if len(binding) <= QUESTION_MAX_CHARS:
        return binding
    return binding[: QUESTION_MAX_CHARS - 1].rstrip() + "…"


def _with_binding(wording: str, binding: str) -> str:
    """Keep the model's wording as a prefix and the binding after it, clipped to the question limit."""
    if binding in wording:
        return wording[:QUESTION_MAX_CHARS]
    prefix = wording.strip()
    if not prefix:
        return binding
    room = QUESTION_MAX_CHARS - len(binding) - 1
    if room <= 0:
        return binding
    if len(prefix) > room:
        prefix = prefix[:room].rstrip()
    if not prefix:
        return binding
    return f"{prefix} {binding}"


def bind_exhaustion_steps(steps: tuple[StepSpec, ...], step_label: str, error: str) -> tuple[StepSpec, ...]:
    """Rewrite each exhaustion gate's first question so it keeps the failing step and the typed error."""
    binding = exhaustion_binding(step_label, error)
    bound = []
    for spec in steps:
        if spec.gate is None or spec.gate.purpose is not GatePurpose.EXHAUSTION or not spec.gate.agenda:
            bound.append(spec)
            continue
        first, *rest = spec.gate.agenda
        agenda = (replace(first, question=_with_binding(first.question, binding)), *rest)
        bound.append(replace(spec, gate=replace(spec.gate, agenda=agenda)))
    return tuple(bound)


def _require_new_gate(steps: tuple[StepSpec, ...], plan: PlanView,
                      targets: Iterable[StepSpec], *,
                      purpose: GatePurpose = GatePurpose.EXHAUSTION) -> tuple[StepSpec, ...]:
    gates = [s for s in steps if s.gate is not None and s.id not in plan.pending and s.id not in plan.started]
    targets = tuple(targets)
    for gate in gates:
        if all(s.id == gate.id or (gate.id in s.depends_on and _requires_steps(s, {gate.id})) for s in targets):
            return tuple(replace(s, gate=replace(s.gate, purpose=purpose))
                         if s.id == gate.id else s for s in steps)
    raise ProtocolError("exhausted workflow requires a new gate in this reply, with the new steps depending on it")


def _require_passed_gates(step: StepSpec, protected: set[str]) -> StepSpec:
    required = protected.intersection(step.depends_on)
    if not required:
        return step
    if not all(_requires_steps(step, {label}) for label in required):
        raise ProtocolError(f"step {step.id} must require its exhaustion gate to pass")

    def passed(condition: Condition) -> Condition:
        if isinstance(condition, Leaf):
            return replace(condition, on=On.PASSED, shorthand=False) if condition.step in required else condition
        return replace(condition, of=tuple(passed(child) for child in condition.of))

    condition = step.ready_when or KOf(len(step.depends_on), tuple(Leaf(label) for label in step.depends_on), "all_of")
    return replace(step, ready_when=passed(condition))


def _requires_steps(step: StepSpec, required: set[str]) -> bool:
    """Even if every other dependency passes, the condition must still wait for a prerequisite."""
    return step.ready_when is None or evaluate(step.ready_when, lambda key: StepOutcome() if key in required
        else StepOutcome(*(State.SATISFIED,) * 3)) is not State.SATISFIED


def _check_isolated_condition(condition: Condition, step: str) -> None:
    if isinstance(condition, Leaf):
        if condition.on is On.COMPLETED:
            raise ProtocolError(f"step {step}: in worktree isolation, wait for verified so the upstream work "
                                "is merged first (ready_when cannot use on: completed)")
    else:
        for child in condition.of:
            _check_isolated_condition(child, step)


def _check_roles(step: StepSpec, roles: Mapping[str, RoleKind] | None) -> None:
    """A step's ``role`` names a work role of the task and each of its ``review_roles`` a review role, on a
    reviewed step; neither is allowed where the project lets its Planner define no role."""
    if step.role is None and not step.review_roles:
        return
    if roles is None:
        raise ProtocolError(f"step {step.id}: this project does not let you define roles (planner_roles is off): "
                            "leave role and review_roles out")
    defined = ", ".join(f"{key} ({kind.value})" for key, kind in roles.items()) or "none"
    named = [("role", step.role, RoleKind.WORK)] if step.role is not None else []
    named += [("review_roles", item.role, RoleKind.REVIEW) for item in step.review_roles]
    for key_name, key, kind in named:
        if key not in roles:
            raise ProtocolError(f"step {step.id}: {key_name} {key!r} is not a role of this task (defined: {defined}); "
                                "define it with looper_task_role_set first, or leave it out")
        if roles[key] is not kind:
            raise ProtocolError(f"step {step.id}: {key_name} must name a {kind.noun}; {key} is a {roles[key].noun}")
    if step.review_roles and not step.review:
        raise ProtocolError(f"step {step.id}: review_roles needs \"review\": true; the built-in Reviewer reviews the "
                            "step first, and its review roles after it")


def _find_cycle(graph: Mapping[str, Iterable[str]]) -> list[str] | None:
    state: dict[str, int] = {}  # 1 = on the current path, 2 = done
    path: list[str] = []

    def visit(node: str) -> list[str] | None:
        state[node] = 1
        path.append(node)
        for nxt in graph.get(node, ()):
            if state.get(nxt) == 1:
                return path[path.index(nxt):] + [nxt]
            if nxt not in state and (found := visit(nxt)):
                return found
        path.pop()
        state[node] = 2
        return None

    for node in graph:
        if node not in state and (found := visit(node)):
            return found
    return None


def _step_list(value: Any, field: str, *, conditions: bool = False, review_panel: bool = False,
               advisor: bool = False, acceptance_checks: AcceptanceChecksMode = AcceptanceChecksMode.OFF) -> tuple[StepSpec, ...]:
    if not isinstance(value, list):
        raise ProtocolError(f"{field} must be a list of steps")
    if review_panel and any(isinstance(item, dict) and "review_roles" in item for item in value):
        raise ProtocolError("the workflow fixes the review panel")
    return tuple(_step(item, i, conditions=conditions, advisor=advisor, acceptance_checks=acceptance_checks)
                 for i, item in enumerate(value))


def _step(value: Any, index: int, *, conditions: bool = False, advisor: bool = False,
          acceptance_checks: AcceptanceChecksMode = AcceptanceChecksMode.OFF) -> StepSpec:
    where = f"steps[{index}]"
    if not isinstance(value, dict):
        raise ProtocolError(f"{where} must be an object")
    if "checks" in value:
        if acceptance_checks is AcceptanceChecksMode.OFF:
            raise ProtocolError(f"{where}.checks: acceptance_checks is off; enable it in the project's "
                                "Settings → Execution, or omit checks")
        if value.get("kind", WORK_KIND) != WORK_KIND:
            raise ProtocolError(f"{where}.checks is only allowed on work steps")
    if "ready_when" in value and not conditions:
        raise ProtocolError(f"{where}.ready_when: dependency_conditions is off for this project; "
                            "omit ready_when or enable dependency conditions")
    optional = {"ready_when"} if conditions else set()
    if acceptance_checks is not AcceptanceChecksMode.OFF:
        optional.add("checks")
    kind = value.get("kind", WORK_KIND)
    if kind == GATE_KIND:
        return _gate_step(value, where, optional)
    if kind == WAIT_KIND:
        return _wait_step(value, where, optional)
    if kind != WORK_KIND:
        raise ProtocolError(f'{where}.kind must be "gate", "wait" or "work" (or left out for a work step); got {kind!r}')
    missing = sorted(_STEP_KEYS - value.keys())
    if missing:
        raise ProtocolError(f"{where} is missing {', '.join(missing)}")
    if old := [key for key in _SINGLE_REVIEW_ROLE_KEYS if key in value]:
        raise ProtocolError(f'{where} gives {" and ".join(old)}: a step lists its review roles in "review_roles" now, '
                            'each a role\'s id or {"role": "<id>", "required": false}')
    _only_keys(value, _STEP_KEYS | _ROLE_KEYS | {"kind"} | optional | ({"difficulty"} if advisor else set()), where)
    difficulty = value.get("difficulty")
    if difficulty is not None and difficulty not in DIFFICULTIES:
        raise ProtocolError(f"{where}.difficulty must be one of {', '.join(DIFFICULTIES)}, or left out")
    step_id = value["id"]
    if not isinstance(step_id, str) or not _STEP_ID.fullmatch(step_id):
        raise ProtocolError(f"{where}.id must be a short label of letters, digits, '-', '_' or '.'; got {step_id!r}")
    instruction = value["instruction"]
    if not isinstance(instruction, str) or not instruction.strip():
        raise ProtocolError(f"{where}.instruction must be a non-empty string")
    criteria = value["acceptance_criteria"]
    if not isinstance(criteria, list) or not all(isinstance(c, str) and c.strip() for c in criteria):
        raise ProtocolError(f"{where}.acceptance_criteria must be a list of non-empty strings")
    depends_on = value["depends_on"]
    if not isinstance(depends_on, list) or not all(isinstance(d, str) for d in depends_on):
        raise ProtocolError(f"{where}.depends_on must be a list of step ids")
    if len(set(depends_on)) != len(depends_on):
        raise ProtocolError(f"{where}.depends_on lists a step twice")
    ready_when = _ready_when(value, depends_on, where)
    review = value["review"]
    if not isinstance(review, bool):
        raise ProtocolError(f"{where}.review must be true or false")
    role = value.get("role")
    if role is not None and (not isinstance(role, str) or not role):
        raise ProtocolError(f"{where}.role must be a role's id")
    try:
        checks = parse_checks(value["checks"], len(criteria), acceptance_checks) if "checks" in value else ()
    except ValueError as exc:
        raise ProtocolError(f"{where}.{exc}") from None
    return StepSpec(step_id, instruction.strip(), tuple(c.strip() for c in criteria), tuple(depends_on), review,
                    role=role, ready_when=ready_when,
                    review_roles=_review_roles(value.get("review_roles"), f"{where}.review_roles"),
                    difficulty=difficulty, checks=checks)


def _ready_when(value: Mapping[str, Any], depends_on: list[str], where: str) -> Condition | None:
    if "ready_when" not in value:
        return None
    condition = parse_condition(value["ready_when"], f"{where}.ready_when")
    if leaves(condition) != frozenset(depends_on):
        raise ProtocolError(f"{where}.depends_on must list exactly the steps in ready_when")
    return condition


def _review_roles(value: Any, where: str) -> tuple[ReviewRoleSpec, ...]:
    """A step's ``review_roles``: each item a role's id (its review is required) or ``{"role", "required"}``, no
    role twice; none (null or empty) for the built-in Reviewer alone."""
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ProtocolError(f'{where} must be a list of review roles: ids, or {{"role": "<id>", "required": false}}')
    items: list[ReviewRoleSpec] = []
    for index, item in enumerate(value):
        at = f"{where}[{index}]"
        if isinstance(item, str) and item:
            items.append(ReviewRoleSpec(item))
            continue
        if not isinstance(item, dict):
            raise ProtocolError(f'{at} must be a review role\'s id or {{"role": "<id>", "required": false}}')
        _only_keys(item, _REVIEW_ROLE_KEYS, at)
        role, required = item.get("role"), item.get("required", True)
        if not isinstance(role, str) or not role:
            raise ProtocolError(f"{at}.role must be a review role's id")
        if not isinstance(required, bool):
            raise ProtocolError(f"{at}.required must be true or false")
        items.append(ReviewRoleSpec(role, required))
    if len({item.role for item in items}) != len(items):
        raise ProtocolError(f"{where} names a role twice")
    return tuple(items)


def _step_id(value: Any, where: str) -> str:
    if not isinstance(value, str) or not _STEP_ID.fullmatch(value):
        raise ProtocolError(f"{where}.id must be a short label of letters, digits, '-', '_' or '.'; got {value!r}")
    return value


def _gate_step(value: Mapping[str, Any], where: str, optional: set[str]) -> StepSpec:
    """A gate step: ``id``, ``kind``, ``topic``, ``agenda`` (each item a question and its options) and
    ``depends_on``, and optionally ``findings``."""
    missing = sorted(_GATE_STEP_KEYS - {"findings"} - value.keys())
    if missing:
        raise ProtocolError(f"{where} is a gate and is missing {', '.join(missing)}")
    unknown = sorted(set(value) - _GATE_STEP_KEYS - optional)
    if unknown:
        raise ProtocolError(f"{where} is a gate, which has only id, kind, topic, agenda, depends_on and findings; "
                            f"not {', '.join(unknown)}")
    step_id = _step_id(value["id"], where)
    topic = _limited_text(value, "topic", TOPIC_MAX_CHARS, where, required=True)
    raw = value["agenda"]
    if not isinstance(raw, list) or not raw:
        raise ProtocolError(f"{where}.agenda must list at least one question")
    items = []
    for i, item in enumerate(raw):
        at = f"{where}.agenda[{i}]"
        if not isinstance(item, dict):
            raise ProtocolError(f"{at} must be an object with question and, optionally, options")
        _only_keys(item, _NEW_ITEM_KEYS, at)
        expected_id = f"q{i + 1}"
        if "id" in item and item["id"] != expected_id:
            raise ProtocolError(f'{at}.id must be "{expected_id}" or left out: '
                                "Looper numbers new items q1, q2, …")
        items.append(AgendaItem("", _limited_text(item, "question", QUESTION_MAX_CHARS, at, required=True),
                                _options(item.get("options", []), at)))
    depends_on = value["depends_on"]
    if not isinstance(depends_on, list) or not all(isinstance(d, str) for d in depends_on):
        raise ProtocolError(f"{where}.depends_on must be a list of step ids")
    if len(set(depends_on)) != len(depends_on):
        raise ProtocolError(f"{where}.depends_on lists a step twice")
    ready_when = _ready_when(value, depends_on, where)
    findings = _limited_text(value, "findings", FINDINGS_MAX_CHARS, where)
    return StepSpec(step_id, topic, (), tuple(depends_on), False, gate=GateSpec(topic, numbered(items), findings),
                    ready_when=ready_when)


def _whole_seconds(raw: Any, where: str, low: int, high: int | None = None) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < low or (high is not None and raw > high):
        span = f"from {low} to {high}" if high is not None else f"from {low}"
        raise ProtocolError(f"{where} must be a whole number {span}")
    return raw


def _wait_step(value: Mapping[str, Any], where: str, optional: set[str]) -> StepSpec:
    """A wait step: a topic, a maximum duration, and a time or typed check to wait for."""
    if unknown := sorted(set(value) - _WAIT_STEP_KEYS - optional):
        raise ProtocolError(f"{where} is a wait, which has only id, kind, topic, depends_on, max_wait_seconds, "
                            "not_before_seconds, not_before, check and every_seconds; not " + ", ".join(unknown))
    missing = sorted({"id", "kind", "topic", "depends_on", "max_wait_seconds"} - value.keys())
    if missing:
        raise ProtocolError(f"{where} is missing {', '.join(missing)}")
    step_id = _step_id(value["id"], where)
    topic = _limited_text(value, "topic", WAIT_TOPIC_MAX_CHARS, where, required=True)
    depends_on = value["depends_on"]
    if not isinstance(depends_on, list) or not all(isinstance(d, str) for d in depends_on):
        raise ProtocolError(f"{where}.depends_on must be a list of step ids")
    if len(set(depends_on)) != len(depends_on):
        raise ProtocolError(f"{where}.depends_on lists a step twice")
    condition = _ready_when(value, depends_on, where)
    maximum = _whole_seconds(value["max_wait_seconds"], f"{where}.max_wait_seconds", 1)
    if "not_before_seconds" in value and "not_before" in value:
        raise ProtocolError(f"{where}: give only one of not_before_seconds and not_before")
    seconds = _whole_seconds(value["not_before_seconds"], f"{where}.not_before_seconds", 0, maximum) \
        if "not_before_seconds" in value else None
    absolute = None
    if "not_before" in value:
        raw = value["not_before"]
        try:
            if not isinstance(raw, str):
                raise ValueError
            absolute = datetime.fromisoformat(raw)
        except ValueError:
            raise ProtocolError(f"{where}.not_before must be an ISO time string with a timezone") from None
        if absolute.tzinfo is None or absolute.utcoffset() is None:
            raise ProtocolError(f"{where}.not_before must include a timezone")
    check = None
    if "check" in value:
        raw = value["check"]
        at = f"{where}.check"
        if not isinstance(raw, dict):
            raise ProtocolError(f"{at} must be an object")
        kind = raw.get("type")
        if kind == "github_pr":
            _only_keys(raw, {"type", "repo", "number", "ready_when"}, at)
            repo = raw.get("repo")
            if not isinstance(repo, str) or not REPO_PATTERN.fullmatch(repo):
                raise ProtocolError(f"{at}.repo must be owner/name (letters, digits, _, . or -)")
            number = _whole_seconds(raw.get("number"), f"{at}.number", 1)
            try:
                ready_when = ReadyWhen(raw.get("ready_when"))
            except ValueError:
                raise ProtocolError(f"{at}.ready_when must be head_changed, checks_finished or new_comments") from None
            check = GithubPrCheck(repo, number, ready_when)
        elif kind == "command":
            _only_keys(raw, {"type", "command"}, at)
            check = CommandCheck(_limited_text(raw, "command", COMMAND_MAX_CHARS, at, required=True))
        else:
            raise ProtocolError(f'{at}.type must be "github_pr" or "command"')
    every = None
    if "every_seconds" in value:
        if check is None:
            raise ProtocolError(f"{where}.every_seconds is only for a wait with a check")
        every = _whole_seconds(value["every_seconds"], f"{where}.every_seconds", 1)
    if check is None and not seconds and absolute is None:
        raise ProtocolError(f"{where}: a wait without a check needs not_before_seconds (more than 0) or "
                            "not_before: it would end as soon as it opens")
    spec = WaitSpec(topic, maximum, seconds, absolute, check, every)
    return StepSpec(step_id, topic, (), tuple(depends_on), False, wait=spec, ready_when=condition)


def _check_wait_policy(label: str, spec: WaitSpec, policy: WaitPolicy) -> None:
    """Check a new wait against the system limits, a scheduled run's stop time, and command permission."""
    maximum = policy.limits.max_wait_seconds
    minimum = policy.limits.min_check_seconds
    if spec.max_wait_seconds > maximum:
        raise ProtocolError(f"step {label}.max_wait_seconds must be at most {maximum}")
    if spec.every_seconds is not None and not minimum <= spec.every_seconds <= maximum:
        raise ProtocolError(f"step {label}.every_seconds must be from {minimum} to {maximum}")
    if spec.not_before is not None and spec.not_before > datetime.now(timezone.utc) + timedelta(seconds=maximum):
        raise ProtocolError(f"step {label}.not_before must be at most {maximum} seconds from now")
    if isinstance(spec.check, CommandCheck) and not policy.commands:
        raise ProtocolError(f"step {label}: {WaitPolicy.command_refusal}")
    deadline = policy.run_deadline
    if deadline is None:
        return
    now = datetime.now(timezone.utc)
    remaining = max(0, int((deadline - now).total_seconds()))
    over = (spec.max_wait_seconds > remaining or (spec.not_before_seconds or 0) > remaining
            or (spec.not_before is not None and spec.not_before > deadline))
    if over:
        raise ProtocolError(f"step {label}: {policy.run_refusal(now)}")


def _wait_changes(data: Mapping[str, Any], plan: PlanView) -> tuple[WaitChange, ...]:
    """A DECISION or CHAT reply's ``waits``: cancel waits that are not closed, each wait once."""
    if "waits" not in data:
        return ()
    raw = data["waits"]
    if not isinstance(raw, list):
        raise ProtocolError("waits must be a list of changes to waits")
    live = {label for label, wait in plan.waits.items() if not wait.state.closed}
    changes: list[WaitChange] = []
    for i, item in enumerate(raw):
        where = f"waits[{i}]"
        if not isinstance(item, dict):
            raise ProtocolError(f"{where} must be an object")
        _only_keys(item, {"id", "action", "resolution"}, where)
        label = item.get("id")
        if not isinstance(label, str) or label not in live:
            choices = ", ".join(sorted(live)) or "none"
            raise ProtocolError(f"{where}.id {label!r} is not a wait in pending, waiting, ready, timed_out or "
                                f"cancel_requested (those: {choices})")
        if any(change.id == label for change in changes):
            raise ProtocolError(f"{where}: wait {label} is changed twice")
        try:
            action = WaitChangeAction(item.get("action"))
        except ValueError:
            raise ProtocolError(f'{where}.action must be "cancel"') from None
        changes.append(WaitChange(label, action, _limited_text(
            item, "resolution", WAIT_RESOLUTION_MAX_CHARS, where, required=True)))
    return tuple(changes)


def _after_waits(plan: PlanView, changes: tuple[WaitChange, ...]) -> PlanView:
    """``plan`` once ``changes`` are applied: a cancelled wait is done (an open one started)."""
    cancelled = {change.id for change in changes}
    if not cancelled:
        return plan
    started = {**plan.started, **{label: plan.pending[label] for label in cancelled if label in plan.pending}}
    pending = {label: deps for label, deps in plan.pending.items() if label not in cancelled}
    waits = {label: replace(wait, state=WaitState.DONE) if label in cancelled else wait
             for label, wait in plan.waits.items()}
    return replace(plan, started=started, pending=pending, done=plan.done | cancelled, waits=waits)


def _options(value: Any, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(o, str) and o.strip() for o in value):
        raise ProtocolError(f"{where}.options must be a list of non-empty strings")
    if len(value) > OPTIONS_MAX:
        raise ProtocolError(f"{where}.options has {len(value)} options; at most {OPTIONS_MAX}")
    long = [o for o in value if len(o.strip()) > OPTION_MAX_CHARS]
    if long:
        raise ProtocolError(f"{where}.options: each at most {OPTION_MAX_CHARS} characters")
    return tuple(o.strip() for o in value)


def _limited_text(data: Mapping[str, Any], key: str, limit: int, where: str, *, required: bool = False) -> str:
    """``data[key]``, a string of at most ``limit`` characters once stripped (required: not empty)."""
    value = data.get(key, "")
    if not isinstance(value, str) or (required and not value.strip()):
        raise ProtocolError(f"{where}.{key} must be a {'non-empty ' if required else ''}string")
    value = value.strip()
    if len(value) > limit:
        raise ProtocolError(f"{where}.{key} has {len(value)} characters; at most {limit}")
    return value


def _agenda(value: Any, current: tuple[AgendaItem, ...], where: str) -> tuple[AgendaItem, ...]:
    """A whole agenda as a reply gives it: every item of ``current`` by its id, with its status (an item without
    an id is new); numbered."""
    if not isinstance(value, list) or not value:
        raise ProtocolError(f"{where} must list every item of the gate's agenda")
    known = {item.id for item in current}
    seen: set[str] = set()
    items = []
    for i, item in enumerate(value):
        at = f"{where}[{i}]"
        if not isinstance(item, dict):
            raise ProtocolError(f"{at} must be an object")
        _only_keys(item, _ITEM_KEYS, at)
        item_id = item.get("id", "")
        if item_id:
            if item_id not in known:
                raise ProtocolError(f"{at}.id {item_id!r} is not an item of this agenda ({', '.join(sorted(known))}); "
                                    "leave id out for a new item")
            if item_id in seen:
                raise ProtocolError(f"{at}: item {item_id} is listed twice")
            seen.add(item_id)
        try:
            status = AgendaStatus(item.get("status"))
        except ValueError:
            raise ProtocolError(f"{at}.status must be open, resolved or dropped; got {item.get('status')!r}") from None
        answer = _limited_text(item, "answer", ANSWER_MAX_CHARS, at, required=status is AgendaStatus.RESOLVED)
        items.append(AgendaItem(item_id, _limited_text(item, "question", QUESTION_MAX_CHARS, at, required=True),
                                _options(item.get("options", []), at), status, answer))
    missing = [item.id for item in current if item.id not in seen]
    if missing:
        raise ProtocolError(f"{where} must list {', '.join(missing)}; mark an item dropped to remove it")
    return numbered(items, current)


def _summary(value: Any) -> GateSummary:
    if not isinstance(value, dict):
        raise ProtocolError('summary must be an object with "decisions", "assumptions" and "open"')
    _only_keys(value, SUMMARY_FIELDS, "summary")
    fields = []
    for name in SUMMARY_FIELDS:
        items = value.get(name, [])
        if not isinstance(items, list) or not all(isinstance(i, str) and i.strip() for i in items):
            raise ProtocolError(f"summary.{name} must be a list of non-empty strings (empty when there is none)")
        fields.append(tuple(kept_text(i, SUMMARY_ITEM_MAX_CHARS) for i in items))
    return GateSummary(*fields)


def _gate_changes(data: Mapping[str, Any], plan: PlanView) -> tuple[GateChange, ...]:
    """A DECISION or CHAT reply's ``gates``: changes to gates of ``plan`` that are not closed, each gate once."""
    if "gates" not in data:
        return ()
    raw = data["gates"]
    if not isinstance(raw, list):
        raise ProtocolError("gates must be a list of changes to gates")
    live = {label for label, gate in plan.gates.items() if not gate.state.closed}
    changes: list[GateChange] = []
    for i, item in enumerate(raw):
        where = f"gates[{i}]"
        if not isinstance(item, dict):
            raise ProtocolError(f"{where} must be an object")
        _only_keys(item, _GATE_CHANGE_KEYS, where)
        label = item.get("id")
        if label not in live:
            choices = ", ".join(sorted(live)) or "none"
            raise ProtocolError(f"{where}.id {label!r} is not a gate that is still open or not opened yet "
                                f"(those: {choices})")
        if any(change.id == label for change in changes):
            raise ProtocolError(f"{where}: gate {label} is changed twice")
        try:
            action = GateAction(item.get("action"))
        except ValueError:
            raise ProtocolError(f'{where}.action must be "update" or "cancel"; got {item.get("action")!r}') from None
        gate = plan.gates[label]
        if action is GateAction.CANCEL:
            if gate.purpose is not GatePurpose.DISCUSSION:
                raise ProtocolError(f"{where}: cannot cancel exhaustion gate {label}; the operator must decide")
            if set(item) - {"id", "action", "resolution"}:
                raise ProtocolError(f"{where}: cancel takes only resolution")
            changes.append(GateChange(label, action, resolution=_limited_text(
                item, "resolution", RESOLUTION_MAX_CHARS, where, required=True)))
            continue
        if "resolution" in item:
            raise ProtocolError(f"{where}.resolution is only for cancel")
        if not {"topic", "agenda", "findings"} & set(item):
            raise ProtocolError(f"{where}: update needs at least one of topic, agenda and findings")
        note = _limited_text(item, "note", NOTE_MAX_CHARS, where, required=gate.state.waiting)
        agenda = _agenda(item["agenda"], gate.agenda, f"{where}.agenda") if "agenda" in item else None
        if gate.purpose is GatePurpose.EXHAUSTION and agenda is not None:
            pieces = [entry.question[entry.question.find("Failing step:"):]
                      for entry in gate.agenda if "Failing step:" in entry.question]
            if pieces and not any(piece and any(piece in updated.question for updated in agenda) for piece in pieces):
                raise ProtocolError(f"{where}: the exhaustion gate question stays bound to the failing step and its error")
        changes.append(GateChange(
            label, action,
            topic=_limited_text(item, "topic", TOPIC_MAX_CHARS, where, required=True) if "topic" in item else None,
            agenda=agenda,
            findings=_limited_text(item, "findings", FINDINGS_MAX_CHARS, where) if "findings" in item else None,
            note=note))
    return tuple(changes)


def _after_gates(plan: PlanView, changes: tuple[GateChange, ...]) -> PlanView:
    """``plan`` once ``changes`` are applied: a cancelled gate is done (an open one started)."""
    cancelled = {change.id for change in changes if change.action is GateAction.CANCEL}
    if not cancelled:
        return plan
    started = {**plan.started, **{label: plan.pending[label] for label in cancelled if label in plan.pending}}
    pending = {label: deps for label, deps in plan.pending.items() if label not in cancelled}
    gates = {label: replace(gate, state=GateState.CANCELLED) if label in cancelled else gate
             for label, gate in plan.gates.items()}
    return replace(plan, started=started, pending=pending, done=plan.done | cancelled, gates=gates)


def _skill_proposals(data: Mapping[str, Any], completes: bool) -> tuple[SkillProposal | ProposalResult, ...]:
    if "skill_proposals" not in data:
        return ()
    if not completes:
        raise ProtocolError("skill_proposals is only for a reply that completes the task")
    try:
        return _checked_skill_proposals(data["skill_proposals"])
    except ProtocolError:
        # Draft shape errors must not discard an otherwise valid final summary or quote model input.
        return (ProposalResult(None, Refusal.SHAPE, Refusal.SHAPE.explanation),)


def _checked_skill_proposals(raw: Any) -> tuple[SkillProposal, ...]:
    if not isinstance(raw, list) or len(raw) > 2:
        raise ProtocolError("skill_proposals must be a list of at most 2 proposals")
    proposals = []
    for index, item in enumerate(raw):
        where = f"skill_proposals[{index}]"
        if not isinstance(item, dict):
            raise ProtocolError(f"{where} must be an object")
        _only_keys(item, {"action", "name", "description", "content", "why", "skill", "evidence"}, where)
        try:
            action = SkillProposalAction(item.get("action"))
        except (ValueError, TypeError):
            raise ProtocolError(f"{where}.action must be create or update") from None
        values = {key: _limited_text(item, key, limit, where, required=True) for key, limit in (
            ("name", NAME_MAX_CHARS), ("description", DESCRIPTION_MAX_CHARS), ("why", WHY_MAX_CHARS))}
        content = _required_text(item, "content")
        if len(content.encode("utf-8")) > CONTENT_MAX_BYTES:
            raise ProtocolError(f"{where}.content has at most {CONTENT_MAX_BYTES} bytes")
        skill = None
        if action is SkillProposalAction.UPDATE:
            skill = _limited_text(item, "skill", NAME_MAX_CHARS, where, required=True)
        elif "skill" in item:
            raise ProtocolError(f"{where}.skill is only for an update")
        evidence = None
        if "evidence" in item:
            entries = item["evidence"]
            if not isinstance(entries, list) or not 1 <= len(entries) <= EVIDENCE_MAX:
                raise ProtocolError(f"{where}.evidence must be a list of 1 to {EVIDENCE_MAX} entries")
            evidence_items = []
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ProtocolError(f"{where}.evidence entries must be objects")
                _only_keys(entry, {"task", "step"}, f"{where}.evidence")
                task = _limited_text(entry, "task", EVIDENCE_ID_MAX_CHARS, where, required=True)
                step = _limited_text(entry, "step", EVIDENCE_ID_MAX_CHARS, where, required=True) if "step" in entry else None
                evidence_items.append(SkillEvidence(task, step))
            evidence = tuple(evidence_items)
        proposals.append(SkillProposal(action, content=content, skill=skill, evidence=evidence, **values))
    return tuple(proposals)


def _only_keys(data: Mapping[str, Any], allowed: Iterable[str], where: str) -> None:
    unknown = sorted(set(data) - set(allowed))
    if unknown:
        raise ProtocolError(f"{where} has unknown keys: {', '.join(unknown)}")


def _optional_text(data: Mapping[str, Any], key: str) -> str:
    value = data.get(key, "")
    if not isinstance(value, str):
        raise ProtocolError(f"{key} must be a string")
    return value.strip()


def _required_text(data: Mapping[str, Any], key: str) -> str:
    value = _optional_text(data, key)
    if not value:
        raise ProtocolError(f"{key} is required and must be a non-empty string")
    return value


# Appended to the (editable) system prompt on every Planner turn: the replies
# are parsed by code, so their shape is owned by code too. ``reply_contract`` fills in the retries a step has.
_REPLY_CONTRACT = """\
## Reply contract (required; code parses it)
Each message you get starts with {kinds}
every reply with exactly one ```json fenced block in that message's shape, and
nothing after it. Use only the keys shown. Text before the block is kept in the
run's history only. The first message of a new session for a task under way
starts with a [RESUME] brief on what your earlier session left; the request
follows it, and you answer the request.

[PLAN]: split the task into steps. Each step runs in its own Worker, a fresh
Claude Code session with full tools in the working directory that sees the
task's requirement, its own step's instruction and acceptance criteria, what
the steps it depends on reported, and the project background you see when
the project has one.
```json
{{"steps": [{{"id": "s1", "instruction": "...", "acceptance_criteria": ["..."], "depends_on": [], "review": false}}]}}
```
- At least 1 step. id: a short unique label (letters, digits, - _ .).
- depends_on: ids of the steps whose results this one needs before it starts,
  and only those; no cycles. Steps without a dependency between them run at
  the same time in the same directory, so a step that touches another step's
  files must depend on it.
- review: true when an independent Reviewer must pass the step before it counts
  as done.
{roles}{gate_rules}{wait_rules}
[DECISION]: decide what happens to a step after its Worker's or Reviewer's
result. The message lists the decisions allowed now.
```json
{{"decision": "accept", "reason": "...", "summary": "...", "progress": {{"done": "...", "now": "...", "next": "...", "risks": "...", "estimate": "..."}}}}
```
- accept: the step is done. summary: what it delivered.
- review: an independent Reviewer checks the step's work; the step then needs
  a passing review before it can be accepted, also after a retry.
- retry: the step runs again in a new Worker; add "feedback" (required): what
  to fix. At most {max_retries} retries per step.
- replan: "steps" (the PLAN step shape) replaces every step that has not
  started; started steps cannot change, and the new steps may depend on them.
  The current step counts as done when its result can be accepted, and is
  dropped otherwise. "steps" may be empty only when the current step can be
  accepted.
- fail: the task cannot be done; "reason" (required) says why.
"reason" is optional for the other decisions.
- progress (in every DECISION and SUPERVISE reply): where the task stands, for
  the user's task page, each field a short text ("none" when there is
  nothing): done (delivered so far), now (running now), next (what comes
  after), risks (what may delay or break it), estimate (how much longer,
  roughly).
- final (required when the message says the step is the task's last open
  one and your decision completes the task: an accept, or a replan with no
  new steps): the task's final summary for the user, each field a non-empty
  text: {{"delivered": "...", "how_to_use": "...", "verification": "...",
  "open_issues": "..."}}: what the task delivered, how to use it, the evidence
  that it works (commands run and what they showed), and what is left open
  ("none" when nothing).
  Write final in the user's language; headings may stay as the protocol defines them.
{gate_changes}
[CHAT]: the task changed: the user added a supplement to it (every message
the user sends you is one) or edited its requirement. Answer, and decide
whether the plan still fits the task as it is now.
```json
{{"reply": "...", "action": "none"}}
```
- reply: your answer to the user, in their language.
- action "none": the plan fits as it is.
- action "forward": also pass "text" to the Worker running step "step" (a step
  the message lists as running); it reads the text at its next turn.
- action "add_steps": add "steps" (the PLAN step shape, with new ids) to the
  plan.
- action "replan": "steps" (the PLAN step shape) replaces every step that has
  not started; started steps cannot change, and the new steps may depend on
  them. "stop" (optional): running steps the change makes wrong; their
  Workers are stopped and the steps dropped. At least one step must be left
  to run.
{chat_gates}
[RESTART]: the task ended before it was done (it failed, or the user stopped
or cancelled it) and the user restarted it. It goes on from its plan:
accepted steps stay done and never run again; the steps that did not finish
are back to not started, and the journal says how their last attempt ended.
Reply in the [CHAT] shape. "reply" tells the user how the task goes on;
action "none" runs the steps not started as they are; "add_steps" and
"replan" change them first. No step runs yet, so there is no "forward" and
no "stop".

{gate_section}{room_section}[SUPERVISE]: a periodic check on the Workers running now (no result arrived).
The message lists each running step and its recent activity. Review only the
ones that need it; leaving a step out is the same as "leave".
```json
{{"reviews": [{{"step": "s1", "action": "leave"}}], "progress": {{"done": "...", "now": "...", "next": "...", "risks": "...", "estimate": "..."}}}}
```
- leave: let the step keep running (the default; omit the step instead).
- nudge: pass "text" (required) to the step's Worker as its next turn, to
  steer it without interrupting its progress. Use it for a step that drifts or
  stalls but is still on a workable path.
- kill: stop the step's Worker now; "reason" (required) says why. Use it when
  the direction is wrong. You then get a DECISION turn for the stopped step
  (retry it with feedback, replan, or fail the task).
"""


# The PLAN step's role keys, in a project that lets its Planner define roles.
_ROLE_RULES = """\
- Roles: a step may also have "role", a work role you defined with
  looper_task_role_set that its Worker runs as, and, when "review" is true,
  "review_roles", the review roles you defined that review the step after the
  built-in Reviewer, in that order: each item is a role's id (its review must
  pass too) or {"role": "<id>", "required": false} (its verdict is advice to
  you). The built-in Reviewer still must pass. Leave them out for the built-in
  Worker and Reviewer. The five keys above are in every step.
"""

_WORKFLOW_ROLE_RULES = """\
- Roles: a step may also have "role", a fixed workflow work role that its
  Worker runs as, and, when "review" is true, "review_roles", fixed workflow
  review roles that review the step after the built-in Reviewer, in that
  order: each item is a role's id (its review must pass too) or
  {"role": "<id>", "required": false} (its verdict is advice to you).
  The built-in Reviewer still must pass. Use only the roles listed in the
  Task section; their definitions cannot change. Leave out "role" to use the
  workflow's default work role, or the built-in Worker when it has none;
  leave out "review_roles" for the built-in Reviewer alone.
  The five keys above are in every work step.
"""


# What the contract says of gates, where a task may open them or still has one that is not closed.
_GATE_RULES = """\
- Gates: when the user must decide something before some steps can be
  planned or run, a step may be a gate, where you discuss it with them:
  {"id": "g1", "kind": "gate", "topic": "...", "agenda": [{"question": "...", "options": ["...", "..."]}], "depends_on": [], "findings": "..."}
  ("options" and "findings" are optional). Open one only when all three hold:
  the decision changes a large part of the work (what to build, a choice
  between approaches, a constraint only the user knows); neither the
  requirement, the supplements, the project nor a look at the code answers
  it; and a wrong guess would waste the work after it. Otherwise decide
  yourself and write the assumption into the step's instruction. Ask all you
  need in one gate. It opens when the steps it depends on are done, and only
  the steps that depend on it wait: plan now, beside it, every step that does
  not need the answer (a clear part of the task, exploring), so they run while
  the gate waits; leave out only the steps the answer decides, and add them
  when the gate closes.
"""
# Waits are available to every task; only command checks need the project's permission.
_WAIT_RULES = """\
- Waits: when something outside the task must happen before some steps can
  run (a pull request's author pushes fixes, CI finishes, another system's
  job ends), a step may be a wait instead of a Worker that polls:
  {"id": "w1", "kind": "wait", "topic": "...", "depends_on": ["s1"], "max_wait_seconds": 259200, "check": {"type": "github_pr", "repo": "owner/name", "number": 12, "ready_when": "head_changed"}, "every_seconds": 600}
  It opens when the steps it depends on are done. Looper runs the check every
  every_seconds (at least 300, default 600) with no turn of yours, and the
  steps that depend on it start once it is ready; they read why. check:
  github_pr ("ready_when": "head_changed", "checks_finished" or
  "new_comments"). Without a check, give "not_before_seconds" (or
  "not_before", an ISO time) and it ends then. Always set max_wait_seconds
  (at most 604800): when it passes, the user is told and you get a [WAIT]
  turn. Prefer a typed check. Never wait for what a step of this task does:
  depend on that step. In [DECISION] and [CHAT], "waits": [{"id": "w1",
  "action": "cancel", "resolution": "..."}] ends a wait now; it counts as done.
"""


_GATE_CHANGES = """\
- gates (optional, also in [CHAT]): change gates not closed yet, when what you
  found answers or changes their questions: {"id": "g1", "action": "update",
  "findings": "...", "note": "..."} (any of "topic", "agenda" in the [GATE]
  shape and "findings"; "note", for the user, when the gate is open), or
  {"id": "g1", "action": "cancel", "resolution": "..."}; a cancelled gate
  counts as done. Never ask in a gate what you can find out.
"""
_CHAT_GATES = """\
- gates (optional): as in [DECISION]. What the user writes in a gate's
  discussion comes as [GATE], not as a supplement. A reply whose cancels
  leave no step open completes the task: add the steps the answer decides, or
  carry "final" as in [DECISION].
"""
_GATE_SECTION = """\
[GATE]: the user wrote in a gate's discussion, or ended it. Answer them, and
close the gate once every agenda item is resolved or dropped.
```json
{"reply": "...", "gate": "continue", "agenda": [{"id": "q1", "question": "...", "status": "resolved", "answer": "..."}], "action": "none"}
```
- reply: your answer to the user, in their language. You may read the project
  and run harmless commands to answer; do not modify files yourself: every
  change to the project goes to a Worker as a step.
- agenda: every item of the gate's agenda by its id, each "open", "resolved"
  (with "answer") or "dropped"; a new item has no id.
- gate "continue": wait for the user's next message.
- gate "close": add "summary": {"decisions": [...], "assumptions": [...],
  "open": [...]}: what was settled, what you assume without the user's word,
  and what is still open; it is kept as a supplement every later Worker and
  Reviewer reads. Every item must be resolved or dropped, unless the message
  says the user ended the discussion: then close, with an assumption for each
  item still open.
- action: as in [CHAT]; when you close, add the steps the answers decide (the
  PLAN step shape, every key) in the same reply. "final" as in [DECISION], when
  the message says that closing without new steps completes the task.

"""


# The [ROOM] turn, where the task's agent room is on.
_ROOM_SECTION = """\
[ROOM]: messages for you in the task's agent room: from the steps' seats, or
Looper's escalations (two seats trading messages without settling it, a
question for a seat no run is in, an interface changed after a step that used
it ended, the room full). Reply in the [CHAT] shape: "reply" is posted to the
room for those who wrote, as the answer to their questions ("" posts
nothing); the action changes the plan when the room shows it must change.

"""
# The opening's list of message kinds, by whether gates and the room come.
_KINDS = {
    (False, False): "[PLAN], [DECISION], [CHAT] or [RESTART]. End",
    (True, False): "[PLAN], [DECISION], [CHAT], [RESTART] or\n[GATE]. End",
    (False, True): "[PLAN], [DECISION], [CHAT], [RESTART] or\n[ROOM]. End",
    (True, True): "[PLAN], [DECISION], [CHAT], [RESTART],\n[GATE] or [ROOM]. End",
}


_CONDITION_RULES = """- ready_when (optional on work, gate and wait steps): a dependency condition.
  Omit it for the usual rule that all depends_on steps must be verified.
  A condition is a step id (meaning verified), {"step": "s1", "on":
  "completed" | "verified" | "passed"}, {"all_of": [condition, ...]},
  {"any_of": [condition, ...]}, or {"k_of": 2, "of": [condition, ...]}.
  Groups may nest at most 4 levels and contain at most 32 leaves in total;
  groups must be nonempty, with no repeated step in one group. k_of's k is
  an integer from 1 to the number of its children. depends_on must list
  exactly the distinct step ids in ready_when; the usual reference and cycle
  rules still apply. Conditions cannot refer to review steps.
  completed means a Worker has reported completed (even during review), or
  a gate/wait has closed. verified means accepted work or a closed gate/wait.
  passed means accepted work, a passed gate, or a wait closed ready/resumed;
  cancellation and timeout proceed do not pass. Failed/skipped dependencies
  cannot satisfy a condition. all_of needs every child, any_of one, k_of k.
  After any_of becomes satisfied, the other branches continue running:
  they are not cancelled, and the task waits for every step to finish.
  Use alternatives only when either result really suffices. Started steps'
  conditions cannot change in a replan. If a condition cannot ever be met,
  Looper asks you in a CHAT turn to add_steps, replan or choose none to skip
  the blocked step, then checks its dependents again.
"""


# The advisor's parts of the contract (the advisor RFC, section 11), in a project with the advisor on.
_ADVISOR_DIFFICULTY = """\
- difficulty (optional on work steps): "routine", "hard" or "critical".
  critical is a step that changes an interface or a data structure, runs a
  migration, deletes data or changes production configuration. Before a
  critical step's Worker starts, you ask the advisor to review your plan for
  it; such a step cannot skip that review.
"""
_ADVISOR_DECISIONS = """\
- advise (only when the message lists it): ask the advisor, an outside
  expert who sees only the request you write, nothing of the task. Give
  "advice_request" (required, the shape below) and "advice_bindings"
  (optional, kept here and never sent: [{"alias": "service A",
  "refers_to": "what it stands for here"}]). Only this step waits for the
  answer; the other steps go on. The answer comes in a later [DECISION]
  message; so does a consult that gave none, with why. Ask again about the
  same thing only once something new is known.
- proceed (only after the advisor reviewed a critical step's plan): start
  the step's Worker as planned; "feedback" (optional) is passed to it.
- advice_adoption (required in the decision that follows the advisor's
  answer): {"adoption": "adopted | partial | rejected", "items": [{"ref":
  "q1", "use": "adopted | partial | rejected", "steps": ["s2"], "why":
  "..."}]}: which points of the answer (a question's id, an option's, a next
  step's) you take, how far, for which steps and why. The advice is input:
  whether you take it, and whether you check it first, is yours to decide.
  The Worker never sees the advisor's words: write what you take into
  "feedback" in your own words, with the real names for the aliases.
"""
_ADVISOR_SECTION = """\
Asking the advisor (advise): the request is all it sees. Write it so a
stranger can answer it.
```json
{"v": "advice_request/1", "kind": "diagnose | design_choice | plan_review | unblock",
 "problem": "self-contained, general terms, at most 1200 characters", "goal": "at most 400",
 "acceptance": ["1 to 5"], "constraints": ["at most 8"], "stack": ["e.g. Python 3.12, PostgreSQL 16"],
 "attempts": [{"approach": "...", "signal": "the failure it gave", "learned": "..."}],
 "artifacts": [{"kind": "snippet | pseudocode | interface | log_excerpt", "lang": "python", "content": "at most 2000"}],
 "questions": [{"id": "q1", "text": "1 to 3 concrete questions"}],
 "options": [{"id": "o1", "summary": "...", "pros": "...", "cons": "..."}]}
```
- What each kind needs: diagnose: what was tried with each failure signal,
  a minimal reproduction (snippet, pseudocode or log excerpt), the stack;
  design_choice: constraints and scale, 2 or 3 options with trade-offs;
  plan_review: the abstracted steps, interface or data changes (as an
  interface or pseudocode artifact), how it migrates and rolls back, and
  its risks (constraints); unblock: where it is stuck and what was ruled
  out (attempts).
- Rename, do not drop facts: internal services, tables and people become
  roles ("service A", "the events table"), with what they stand for in
  advice_bindings. Keep structure, versions, error types, sizes and
  timings. No paths, URLs, addresses, ids, names, keys or secrets.
- Logs: only the relevant lines, without timestamps or ids (at most 20);
  a stack trace as its exception type and innermost frames. Code: at most
  3 pieces, without paths or internal names.
- Self-contained: no "see above" or "the log", no file it does not show.
  Restate the local material; do not copy it.
- Code checks the request, and a judge reads it, before it is sent; a
  request that fails comes back with what to fix, at most twice.
- In [PLAN] you may ask before you plan, when the message says so: reply
  {"advise": {"advice_request": {...}, "advice_bindings": [...]}} instead of
  the steps; the answer comes in a later [PLAN] message, whose plan carries
  "advice_adoption".
- Never in [CHAT] or [GATE]: those turns answer the user.
[ADVICE]: the advisor asks for more before it answers your request. Answer
in the same terms (it goes through the same checks), or withdraw it.
```json
{"advice": "supplement", "answers": [{"needs_info_id": "n1", "answer": "..."}]}
```
- withdraw: {"advice": "withdraw", "reason": "..."}; the decision then goes
  on without the advisor.
"""
# The opening's list of message kinds with the advisor's [ADVICE] in it.
_ADVISOR_KINDS = {
    "[PLAN], [DECISION], [CHAT] or [RESTART]. End": "[PLAN], [DECISION], [CHAT], [RESTART] or\n[ADVICE]. End",
    "[PLAN], [DECISION], [CHAT], [RESTART] or\n[GATE]. End": "[PLAN], [DECISION], [CHAT], [RESTART],\n[GATE] or [ADVICE]. End",
    "[PLAN], [DECISION], [CHAT], [RESTART] or\n[ROOM]. End": "[PLAN], [DECISION], [CHAT], [RESTART],\n[ROOM] or [ADVICE]. End",
    "[PLAN], [DECISION], [CHAT], [RESTART],\n[GATE] or [ROOM]. End":
        "[PLAN], [DECISION], [CHAT], [RESTART],\n[GATE], [ROOM] or [ADVICE]. End",
}

ADJUDICATED_ACCEPT = "accept (downgrade named blocking findings to suggestions with a reason each, then accept)"
ADJUDICATION_RULES = (
    'On a REVIEW decision only, you may downgrade named blocking findings to suggestions with a reason each, then accept: '
    '{"decision": "accept", "adjudications": '
    '[{"member": "review_a", "finding": 0, "level": "suggestion", "reason": "..."}]}. '
    'member names a review seat; finding is a zero-based index of an existing blocking finding in this round; '
    'level must be "suggestion"; reason must be nonempty and at most 500 characters. '
    'Accept only if the resulting acceptance condition passes. A failed review cannot be accepted without '
    'the necessary adjudications in the same reply. Include "final" when this decision completes the task.'
)


def reply_contract(max_retries: int = DEFAULT_STEP_RETRIES, *, roles: bool = False, gates: bool = False,
                   room: bool = False, wait_commands: bool = False, wait_limits: WaitLimits = WaitLimits(),
                   conditions: bool = False, workflow_roles: bool = False, review_panel: bool = False, adjudication: bool = False,
                   advisor: bool = False, acceptance_checks: AcceptanceChecksMode = AcceptanceChecksMode.OFF,
                   skill_proposals: bool = False) -> str:
    """The reply contract for a project whose steps may be retried ``max_retries`` times; with ``roles``, whose
    Planners may define the roles their steps run as; with ``gates``, for a task that may open user gates or has
    one that is not closed; with ``room``, whose agents share a room. Waits use ``wait_limits``;
    ``wait_commands`` also permits shell checks."""
    command = (', or {"type": "command", "command": "..."}: a shell command run in the working directory, '
               'exit 0 is ready') if wait_commands else ""
    wait_rules = _WAIT_RULES.replace("at least 300, default 600",
                                    f"at least {wait_limits.min_check_seconds}, default {max(wait_limits.min_check_seconds, 600)}")
    wait_rules = wait_rules.replace("at most 604800", f"at most {wait_limits.max_wait_seconds}")
    wait_rules = wait_rules.replace('"new_comments").', '"new_comments")' + command + '.')
    contract = _REPLY_CONTRACT.format(
        wait_rules=wait_rules, max_retries=max_retries,
        roles=('- Roles: "role" names a fixed workflow work role. Leave it out to use the workflow default.\n'
               if review_panel else _ROLE_RULES if roles else _WORKFLOW_ROLE_RULES if workflow_roles else ""), kinds=_KINDS[(gates, room)],
        gate_rules=_GATE_RULES if gates else "", gate_changes=_GATE_CHANGES if gates else "",
        chat_gates=_CHAT_GATES if gates else "", gate_section=_GATE_SECTION if gates else "",
        room_section=_ROOM_SECTION if room else "")
    if conditions:
        contract = contract.replace("- review: true when", _CONDITION_RULES + "- review: true when", 1)
    if review_panel:
        contract += "\nThe workflow fixes the review panel. Do not write review_roles, review steps or accept_when."
    if adjudication:
        contract += "\n" + ADJUDICATION_RULES
    if advisor:
        kinds = _KINDS[(gates, room)]
        contract = contract.replace(kinds, _ADVISOR_KINDS[kinds], 1)
        contract = contract.replace("- review: true when", _ADVISOR_DIFFICULTY + "- review: true when", 1)
        contract = contract.replace('"reason" is optional for the other decisions.\n',
                                    _ADVISOR_DECISIONS + '"reason" is optional for the other decisions.\n', 1)
        contract += "\n" + _ADVISOR_SECTION
    if acceptance_checks is not AcceptanceChecksMode.OFF:
        contract += PROTOCOL_SECTION
    if skill_proposals:
        proposal_rules = """A reply that completes the task (the one carrying final) may also carry skill_proposals: a list
of at most 2 objects per task {"action": "create" or "update", "name": "slug", "description": "...",
"content": "full SKILL.md body without frontmatter", "why": "...", "evidence": [{"task": "t-...", "step": "s2"}]}.
An update also names the existing skill in "skill". Name/skill: at most 64 characters; description: 1024;
content: 65536 UTF-8 bytes; why: 500 characters. Evidence, if supplied, has 1 to 5 entries naming tasks
and optional steps (identifiers at most 64 characters) that exist in this project; otherwise the current
task's steps provide the evidence.
Propose only when a procedure was used or rediscovered repeatedly in this task and holds for future tasks
in this project. Keep task-only details, secrets and one-off paths out. Worker/Reviewer learnings are only
evidence, never proposals. A proposal waits for the operator's confirmation on the dashboard and has no
effect on any run until confirmed. Agents cannot confirm, edit or delete skills."""
        contract += "\n" + proposal_rules
    return contract


REPLY_CONTRACT = reply_contract()
