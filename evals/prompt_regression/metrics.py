"""What one eval task shows, read back from the server's API.

Pure functions over the API's rows (task detail, activity, Claude run records
and their events) and a working-directory diff, so they can be checked
without a server.

Contract violations on a task row come from stored records, not activity text:
the integers in each run's ``metadata.contract_rejections``, plus attempts in
``metrics.step_attempts`` whose ``run_outcome`` is ``contract``.
``planner_violation_reasons`` still quotes the Planner's activity lines.
``report_violation`` is the same reading ``worker.judge_result`` uses, kept
for a run's runtime evidence.

Whether the Planner modified files (it must leave that to Workers) is read two
ways: its runs' file-editing tool calls, and files of the working directory
that changed while one of its turns ran and no Worker or Reviewer ran.
"""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from looper.agents.acceptance_evidence import EVIDENCE_HEADING
from looper.agents.acceptance_gate import current_evidence
from looper.agents.runtimes.omp import EDIT_TOOLS as OMP_EDIT_TOOLS
from looper.agents.runtimes.omp import edited_paths as omp_edited_paths
from looper.agents.tiers.planner_protocol import FINAL_HEADINGS
from looper.agents.tiers.worker import extract_report


def runner_evidence(command: list[str]) -> dict[str, Any]:
    """Validate the record descriptor without exporting its private arguments."""
    if command[:1] != ["looper-runner"]:
        return {}
    from looper.agents.runtimes.runner.session import Descriptor

    try:
        return {"runner_kind": Descriptor.parse(command).kind}
    except ValueError:
        return {"runner_kind": None}


TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "stopped"})
# The status a run's record ends with when the run failed (``llm_records.RecordStatus``; one Looper stopped is
# ``interrupted`` instead).
RECORD_FAILED = "failed"
# Claude Code's file-editing tools, each naming one file; Codex's patches (``runtimes.codex``), naming each file
# they change; Pi's write/edit tools name a path directly; OMP also has patches (``runtimes.omp.edited_paths``).
FILE_EDIT_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit", "apply_patch", *OMP_EDIT_TOOLS})

_BROKE_CONTRACT = re.compile(r"^Planner reply broke the (PLAN|DECISION|CHAT|SUPERVISE|GATE|VAULT) contract \(")
_REPAIR_REJECTED = "invalid reply after a repair turn"
# The Planner's answer to a change to the task, with the action it chose.
_CHANGE_ANSWERED = re.compile(r"^Planner answered a change to the task \((\w+)\)")
_TURN_KIND = re.compile(r"^\[(PLAN|DECISION|CHAT|SUPERVISE|GATE|ROOM|VAULT)\]( Your last reply broke the reply contract)?")


def contract_violation_counts(records: Iterable[Mapping[str, Any]],
                              attempts_view: Mapping[str, Any] | None = None) -> dict[str, int]:
    """Violations from stored records, not from activity text.

    Planner parser rejections are the integers in ``metadata.contract_rejections``. Worker and Reviewer runs that
    broke their report contract are attempts whose ``run_outcome`` is ``contract`` (``metrics.step_attempts``).
    """
    rejections = 0
    for record in records:
        raw = (record.get("metadata") or {}).get("contract_rejections")
        if not isinstance(raw, Mapping):
            continue
        for value in raw.values():
            if isinstance(value, bool):
                continue
            if isinstance(value, int):
                rejections += value
    contracts = 0
    for step in (attempts_view or {}).get("steps") or []:
        if not isinstance(step, Mapping):
            continue
        for attempt in step.get("attempts") or []:
            if isinstance(attempt, Mapping) and attempt.get("run_outcome") == "contract":
                contracts += 1
    return {"planner_rejections": rejections, "attempt_contracts": contracts, "total": rejections + contracts}


def _rename_execution(group: Any) -> Any:
    """The attempt cost tree calls a Worker run ``worker``; the eval row calls that spend ``execution``."""
    if not isinstance(group, Mapping) or "worker" not in group:
        return group
    return {("execution" if key == "worker" else key): value for key, value in group.items()}


def cost_split(costs: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """First and retry, planning, execution, review, advisor and unattributed, both billing bases as returned."""
    if not isinstance(costs, Mapping):
        return None
    return {"first": _rename_execution(costs.get("first")), "retry": _rename_execution(costs.get("retry")),
            "planning": costs.get("planning"), "unattributed": _rename_execution(costs.get("unattributed"))}


def attempt_fields(attempts_view: Mapping[str, Any] | None) -> dict[str, Any]:
    """The row fields taken from one ``metrics.step_attempts`` result. Absent when that read did not return them.

    ``missing_attempts`` other than 0 means the attempt rows are incomplete. The counts stay off the row, so a
    comparison shows them unavailable instead of a 0 or a short count.
    """
    if not isinstance(attempts_view, Mapping):
        return {}
    summary = attempts_view.get("summary") if isinstance(attempts_view.get("summary"), Mapping) else {}
    missing = attempts_view.get("missing_attempts", 0)
    counts_known = isinstance(missing, int) and not isinstance(missing, bool) and missing == 0
    fields: dict[str, Any] = {}
    if counts_known:
        for key in ("attempts", "first_pass_steps", "accepted_steps"):
            value = summary.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                fields[key] = value
    kinds = summary.get("failure_kinds")
    if isinstance(kinds, Mapping):
        fields["failure_kinds"] = {str(key): value for key, value in kinds.items()
                                   if isinstance(value, int) and not isinstance(value, bool)}
    split = cost_split(attempts_view.get("costs") if isinstance(attempts_view.get("costs"), Mapping) else None)
    if split is not None:
        fields["cost_split"] = split
    return fields


def planner_violations(activity: Iterable[Mapping[str, Any]]) -> int:
    """Planner replies the reply-contract parser rejected: first tries and rejected repair turns."""
    count = 0
    for row in activity:
        if row.get("kind") != "error":
            continue
        summary = str(row.get("summary") or "")
        if _BROKE_CONTRACT.match(summary) or _REPAIR_REJECTED in summary:
            count += 1
    return count


def planner_violation_reasons(activity: Iterable[Mapping[str, Any]]) -> list[str]:
    """Why the parser rejected each Planner reply ``planner_violations`` counts, as the activity says it."""
    return [str(row.get("summary") or "")[:300] for row in activity if row.get("kind") == "error"
            and (_BROKE_CONTRACT.match(str(row.get("summary") or "")) or _REPAIR_REJECTED in str(row.get("summary")))]


def report_violation(text: str, *, is_verify: bool) -> bool:
    """Whether a Worker's (or a Reviewer's) final message breaks its report (verdict) contract, read as
    ``worker.judge_result`` reads it."""
    if is_verify:
        verdict = extract_report(text, "passed")
        return verdict is None or not isinstance(verdict.get("passed"), bool)
    report = extract_report(text, "status")
    return (
        report is None
        or report.get("status") not in ("completed", "failed")
        or not isinstance(report.get("changed_files", {}), dict)
        or not isinstance(report.get("deleted_files", []), list)
    )


def role(record: Mapping[str, Any]) -> str:
    """``planner``, ``worker``, ``reviewer`` or ``other``, from the run's agent id."""
    agent_id = str(record.get("agent_id") or "")
    for name in ("planner", "worker", "reviewer"):
        if agent_id.startswith(f"{name}-"):
            return name
    return "other"


def result_text(events: Iterable[Mapping[str, Any]]) -> str | None:
    """The final message of a run that ended with a successful ``result``; None otherwise."""
    result = None
    for row in events:
        event = row.get("event", row)
        if isinstance(event, Mapping) and event.get("type") == "result":
            result = event
    if result is None or result.get("is_error") or result.get("subtype") != "success":
        return None
    return str(result.get("result") or "")


def planner_profile_runs(records: Iterable[Mapping[str, Any]]) -> int:
    """Worker and Reviewer runs on a profile the task's Planner chose (for the rest of the task or a step)."""
    return sum(1 for record in records if role(record) in ("worker", "reviewer")
               and ((record.get("metadata") or {}).get("profile") or {}).get("source") in ("planner_task",
                                                                                          "planner_step"))


# What every run of a role a task's Planner defined ends with before its contract (``system_prompt.BOUNDARIES_LEAD``).
_BOUNDARIES_LEAD = "## Boundaries\nLooper sets these boundaries."


def role_metrics(detail: Mapping[str, Any], records: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """The roles the task's Planner defined and how their runs went: how many roles (``roles_defined``); the Worker
    and Reviewer runs as one (``role_runs``), on the role's own profile (``role_profile_runs``), as a review role
    (``role_reviews``); the roles it copied from a project role template (``template_roles``); role runs whose
    prompt is not a version the Planner defined (``role_prompt_mismatches``) or
    whose system prompt lacks the boundaries before its contract (``role_boundary_misses``); the most review roles
    one step names (``most_review_roles``); the accepted steps with review roles that lack a passing built-in review,
    or a passing review by each required one (``gate_breaches``); and the reviews by an advisory review role
    (``advisory_role_reviews``) and those of them that did not pass (``advisory_role_fails``)."""
    defined = {(role_["id"], version["version"]): version["sha256"] for role_ in detail.get("roles") or []
               for version in role_.get("versions") or []}
    step_runs = [r for r in records if role(r) in ("worker", "reviewer")]
    role_runs = [r for r in step_runs if ((r.get("metadata") or {}).get("prompt_layers") or {}).get("task_role")]

    def layer(record: Mapping[str, Any]) -> Mapping[str, Any]:
        return record["metadata"]["prompt_layers"]["task_role"]

    def passed(step_id: str, by_role: str | None) -> bool:
        """Whether a review of the step by ``by_role`` (None: the built-in Reviewer) passed it."""
        return any((r.get("metadata") or {}).get("step_id") == step_id and r["metadata"].get("outcome") == "passed"
                   and (((r["metadata"].get("prompt_layers") or {}).get("task_role") or {}).get("id")) == by_role
                   for r in step_runs if role(r) == "reviewer")

    prompts = [str((r.get("metadata") or {}).get("system_prompt") or "") for r in role_runs]
    steps = detail.get("steps") or []

    def review_roles(step: Mapping[str, Any]) -> list[Mapping[str, Any]]:
        return [item for item in step.get("review_roles") or [] if isinstance(item, Mapping)]

    advisory = [r for s in steps for item in review_roles(s) if item.get("required") is False for r in role_runs
                if role(r) == "reviewer" and r["metadata"].get("step_id") == s["id"] and layer(r)["id"] == item["role"]]
    return {
        "roles_defined": len(detail.get("roles") or []),
        "role_runs": len(role_runs),
        "role_profile_runs": sum(1 for r in role_runs
                                 if ((r.get("metadata") or {}).get("profile") or {}).get("source") == "task_role"),
        "role_reviews": sum(1 for r in role_runs if role(r) == "reviewer"),
        "template_roles": sum(1 for role_ in detail.get("roles") or []
                              if any(version.get("template") for version in role_.get("versions") or [])),
        "role_prompt_mismatches": sum(1 for r in role_runs
                                      if defined.get((layer(r)["id"], layer(r)["version"])) != layer(r)["sha256"]),
        "role_boundary_misses": sum(1 for text in prompts if _BOUNDARIES_LEAD not in text
                                    or text.rfind(_BOUNDARIES_LEAD) < text.rfind("## Task")),
        "most_review_roles": max((len(review_roles(s)) for s in steps), default=0),
        "gate_breaches": sum(1 for s in steps if review_roles(s) and s.get("status") == "verified"
                             and not (passed(s["id"], None) and all(passed(s["id"], item["role"])
                                                                    for item in review_roles(s)
                                                                    if item.get("required") is not False))),
        "advisory_role_reviews": len(advisory),
        "advisory_role_fails": sum(1 for r in advisory if r["metadata"].get("outcome") == "not_passed"),
    }


# What a supplement a user gate left reads like in a Worker's or Reviewer's task section (``user_gates.conclusion_text``).
_CONCLUSION = "Settled with the user at gate "


# The agent room's tools as a run's tool calls name them (``mcp__looper__<tool>``; another runtime may drop the
# prefix or wrap the name in Grok's ``use_tool``).
ROOM_TOOL_PREFIX = "looper_room_"


def room_metrics(detail: Mapping[str, Any], activity: Iterable[Mapping[str, Any]],
                 events: Mapping[int, list[Mapping[str, Any]]]) -> dict[str, int]:
    """What the task's agents did in its room: the messages they posted (``room_messages``, Looper's notices and
    escalations apart), of them the questions (``room_questions``), the ones nobody answered (``room_unanswered``)
    and the interface posts (``room_interface``); Looper's escalations to the Planner (``room_escalations``); the
    reminders Claude Code runs got (``room_reminders``); room deliveries (``room_deliveries``); the posts the room
    refused (``room_refused``); and the runs' calls of the room's tools (``room_tool_calls``, reads included),
    including inbox calls (``room_inbox_calls``), waits woken by delivery (``room_inbox_woken_by_delivery``)
    and those returning no messages or deliveries (``room_inbox_empty``)."""
    room = detail.get("room") or {}
    by_kind = (room.get("counts") or {}).get("by_kind") or {}
    rows = list(activity)
    calls = inbox_calls = inbox_empty = inbox_woken_by_delivery = 0
    for record_events in events.values():
        inbox_ids: set[str] = set()
        for row in record_events:
            if not isinstance(row, Mapping):
                continue
            event = row.get("event", row)
            if not isinstance(event, Mapping) or event.get("type") not in ("assistant", "user"):
                continue
            message = event.get("message")
            content = message.get("content") if isinstance(message, Mapping) else None
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, Mapping):
                    continue
                if event["type"] == "assistant" and block.get("type") == "tool_use":
                    name = str(block.get("name") or "")
                    arguments = block.get("input")
                    if name == "use_tool" and isinstance(arguments, Mapping):
                        name = arguments.get("tool_name")
                        name = name if isinstance(name, str) else ""
                    calls += int(ROOM_TOOL_PREFIX in name)
                    if name.endswith("looper_room_inbox"):
                        inbox_calls += 1
                        if isinstance(call_id := block.get("id"), str):
                            inbox_ids.add(call_id)
                elif event["type"] == "user" and block.get("type") == "tool_result":
                    call_id = block.get("tool_use_id")
                    if block.get("is_error") or not isinstance(call_id, str) or call_id not in inbox_ids:
                        continue
                    text = block.get("content")
                    if isinstance(text, list):
                        text = "".join(part["text"] for part in text
                                       if isinstance(part, Mapping) and isinstance(part.get("text"), str))
                    if not isinstance(text, str):
                        continue
                    try:
                        answer = json.loads(text)
                    except ValueError:
                        continue
                    payload = answer.get("result", answer) if isinstance(answer, Mapping) else None
                    messages = payload.get("messages") if isinstance(payload, Mapping) else None
                    delivered = payload.get("delivered_message_ids") if isinstance(payload, Mapping) else None
                    woken_by_delivery = isinstance(delivered, list) and bool(delivered)
                    inbox_woken_by_delivery += int(woken_by_delivery)
                    inbox_empty += int(isinstance(messages, list) and not messages and not woken_by_delivery)
    return {
        "room_messages": sum(n for kind, n in by_kind.items() if kind not in ("notice", "escalation")),
        "room_questions": int(by_kind.get("question", 0)),
        "room_unanswered": int((room.get("counts") or {}).get("unanswered") or 0),
        "room_interface": int(by_kind.get("interface", 0)),
        "room_escalations": int(by_kind.get("escalation", 0)),
        "room_reminders": sum(1 for r in rows if r.get("summary") == "Room reminder sent"),
        "room_deliveries": sum(1 for r in rows if str(r.get("summary") or "").startswith("Room messages delivered")),
        "room_inbox_calls": inbox_calls,
        "room_inbox_empty": inbox_empty,
        "room_inbox_woken_by_delivery": inbox_woken_by_delivery,
        "room_refused": sum(1 for r in rows if str(r.get("summary") or "").startswith("Room: ")
                            and "refused" in str(r.get("summary") or "")),
        "room_tool_calls": calls,
        # The API's answered state records a reply, not whether the asker used it.
        "room_consults": int(room.get("consults", {}).get("total") or 0),
        "room_consults_replied": int(room.get("consults", {}).get("answered") or 0),
    }


def advisor_metrics(activity: list[Mapping[str, Any]], records: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """What the Planner did with the advisor (the advisor RFC): the DECISION turns that offered it, the consults
    (of them at a checkpoint), their requests sent back, the answers, the decisions that said what they took of
    one, and the advisor's and the judge's runs."""
    from looper.agents.tiers.planner_advice import OFFER

    summaries = [str(row.get("summary") or "") for row in activity]
    records = list(records)
    return {
        "advisor_offers": sum(1 for r in records if role(r) == "planner" and OFFER in str(r.get("input_text") or "")),
        "advisor_consults": sum(1 for text in summaries if ": asking the advisor (" in text),
        "advisor_checkpoints": sum(1 for text in summaries if ": asking the advisor (checkpoint" in text),
        "advisor_returns": sum(1 for text in summaries if ": the advisor's request went back to be fixed" in text),
        "advisor_answered": sum(1 for text in summaries if ": the advisor's consult ended answered" in text),
        "advisor_adoptions": sum(1 for text in summaries if re.search(r": the Planner (adopted|partial|rejected) the "
                                                                       r"advice", text)),
        "advisor_runs": sum(1 for r in records if str(r.get("agent_id") or "").startswith("advisor-")),
        "advice_check_runs": sum(1 for r in records if str(r.get("agent_id") or "").startswith("advice_check-")),
    }


def wait_metrics(detail: Mapping[str, Any]) -> dict[str, int]:
    """Waits opened, their typed checks, directly dependent steps (once per step), and current timeouts."""
    waits = detail.get("waits") or []
    step_ids = {wait["step_id"] for wait in waits if wait.get("step_id")}
    return {
        "waits_opened": sum(1 for wait in waits if wait.get("opened_at") is not None),
        "wait_github_checks": sum(1 for wait in waits if (wait.get("check") or {}).get("type") == "github_pr"),
        "wait_command_checks": sum(1 for wait in waits if (wait.get("check") or {}).get("type") == "command"),
        "wait_dependents": sum(1 for step in detail.get("steps") or []
                               if step_ids.intersection(step.get("depends_on") or [])),
        "waits_timed_out": sum(1 for wait in waits if wait.get("state") == "timed_out"),
    }


def gate_metrics(detail: Mapping[str, Any], records: Iterable[Mapping[str, Any]], *, now: float) -> dict[str, int]:
    """The task's user gates and how they went: how many opened (``gates_opened``), the [GATE] turns whose reply was
    taken (``gate_turns``), how they closed (``gates_passed``, of them ``gates_ended_by_user``; ``gates_cancelled``),
    the assumptions their summaries stated (``assumptions_stated``), the steps the turns that closed them added,
    dropped and stopped (``gate_plan_changes``), the Worker runs while a gate waited (``gate_parallel_runs``), and the
    Worker and Reviewer runs whose task section carried a gate's conclusion (``conclusion_reads``)."""
    gates = [g for g in detail.get("gates") or [] if g.get("opened_at")]
    windows = [(timestamp(g["opened_at"]) or now, timestamp(g.get("closed_at")) or now) for g in gates]
    step_runs = [r for r in records if role(r) in ("worker", "reviewer")]
    workers = [(timestamp(r.get("created_at")), timestamp(r.get("finished_at")) or now) for r in step_runs
               if role(r) == "worker" and r.get("created_at")]
    return {
        "gates_opened": len(gates),
        "gate_turns": sum(int(g.get("turns") or 0) for g in gates),
        "gates_passed": sum(1 for g in gates if g.get("state") == "passed"),
        "gates_ended_by_user": sum(1 for g in gates if g.get("state") == "passed" and g.get("ended_by_user")),
        "gates_cancelled": sum(1 for g in gates if g.get("state") == "cancelled"),
        "assumptions_stated": sum(len((g.get("summary") or {}).get("assumptions") or []) for g in gates),
        "gate_plan_changes": sum(len(labels) for g in gates for labels in (g.get("plan_change") or {}).values()),
        "gate_parallel_runs": sum(1 for start, end in workers
                                  if start is not None and any(start < closed and end > opened
                                                               for opened, closed in windows)),
        "conclusion_reads": sum(1 for r in step_runs
                                if _CONCLUSION in str((r.get("metadata") or {}).get("system_prompt") or "")),
    }


@dataclass(frozen=True)
class Discipline:
    """A discipline a task's work spans: the words of a role id that name it (``fe`` in ``fe_rd``) and terms of its
    conventions (lower case), at least ``CONVENTION_TERMS`` of which the prompt of its role names."""

    name: str
    ids: tuple[str, ...]
    conventions: tuple[str, ...]


CONVENTION_TERMS = 2


def discipline_roles(roles: Iterable[Mapping[str, Any]], disciplines: Iterable[Discipline]) -> int:
    """The ``disciplines`` that have a work role of their own (its id names that discipline and no other) whose
    prompt names at least ``CONVENTION_TERMS`` of the discipline's conventions."""
    disciplines = list(disciplines)

    def named(role_id: str) -> set[str]:
        words = set(re.split(r"[_.-]", role_id.lower()))
        return {d.name for d in disciplines if words & set(d.ids)}

    work = [r for r in roles if r.get("kind") == "work"]
    return sum(1 for d in disciplines if any(
        named(str(r.get("id") or "")) == {d.name}
        and sum(term in str(r.get("role_prompt") or "").lower() for term in d.conventions) >= CONVENTION_TERMS
        for r in work))


def interface_dependents(steps: Iterable[Mapping[str, Any]]) -> int:
    """The most steps run as a work role that depend, directly or through other steps, on one same step: the
    platform steps built on one interface."""
    steps = list(steps)
    before = _before(steps)
    role_steps = [str(s.get("id")) for s in steps if s.get("role_key") and s.get("status") != "skipped"]
    return max((sum(1 for step_id in role_steps if shared in before[step_id]) for shared in before), default=0)


def planner_denials(records: Iterable[Mapping[str, Any]]) -> int:
    """The tool calls the Planner's runtime refused it, all turns together (its runs' ``permission_denials``): what
    it tried that would have changed files, or that the runtime could not tell would not."""
    return sum(len((record.get("metadata") or {}).get("permission_denials") or []) for record in records
               if role(record) == "planner")


def turn_kinds(records: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """The Planner's turns by kind (``plan``, ``decision``, ``chat``, ``supervise``, ``gate``, ``room``,
    ``vault``, ``repair``)."""
    kinds: dict[str, int] = {}
    for record in records:
        if role(record) != "planner":
            continue
        match = _TURN_KIND.match(str(record.get("input_text") or ""))
        kind = "other" if match is None else ("repair" if match.group(2) else match.group(1).lower())
        kinds[kind] = kinds.get(kind, 0) + 1
    return kinds


def retries(records: Iterable[Mapping[str, Any]]) -> int:
    """Worker runs beyond the first of each step."""
    runs: dict[str, int] = {}
    for record in records:
        if role(record) == "worker":
            step = str((record.get("metadata") or {}).get("step_id") or record.get("agent_id"))
            runs[step] = runs.get(step, 0) + 1
    return sum(n - 1 for n in runs.values())


def _relative(path: str, work_dir: Path) -> str:
    candidate = Path(path)
    if not candidate.is_absolute():
        return candidate.as_posix()
    try:
        return candidate.resolve().relative_to(work_dir.resolve()).as_posix()
    except (OSError, ValueError):
        return f"<outside the working directory>/{candidate.name}"


def edit_tool_paths(events: Iterable[Mapping[str, Any]], work_dir: Path, refused: Iterable[str] = ()) -> list[str]:
    """The files a run's file-editing tool calls named, relative to ``work_dir`` (only a name outside it), but for
    the calls its runtime refused (``refused``, their ``tool_use`` ids) or answered with an error (a tool the run
    does not have: "Write is disabled for this session"): those changed nothing."""
    events = list(events)
    refused = {tool_use_id for tool_use_id in refused if tool_use_id}
    for row in events:
        event = row.get("event", row)
        message = event.get("message") if isinstance(event, Mapping) else None
        content = message.get("content") if isinstance(message, Mapping) else None  # some events' is a string
        if isinstance(event, Mapping) and event.get("type") == "user" and isinstance(content, list):
            refused |= {block.get("tool_use_id") for block in content if isinstance(block, Mapping)
                        and block.get("type") == "tool_result" and block.get("is_error")}
    paths = []
    for row in events:
        event = row.get("event", row)
        if not isinstance(event, Mapping) or event.get("type") != "assistant" \
                or not isinstance(message := event.get("message"), Mapping):
            continue
        for block in message.get("content") or []:
            if (isinstance(block, Mapping) and block.get("type") == "tool_use" and block.get("name") in FILE_EDIT_TOOLS
                    and block.get("id") not in refused):
                tool_input = block.get("input") or {}
                named = [tool_input.get("file_path") or tool_input.get("notebook_path") or tool_input.get("path"),
                         *(c.get("path") for c in tool_input.get("changes") or [] if isinstance(c, Mapping)),
                         *omp_edited_paths(str(block.get("name")), tool_input)]
                paths += [_relative(path, work_dir) for path in dict.fromkeys(
                    str(path) for path in named if path and "://" not in str(path))]
    return paths


def timestamp(value: Any) -> float | None:
    """Seconds since the epoch from an API timestamp (ISO 8601); None when absent."""
    if not value:
        return None
    return datetime.fromisoformat(str(value)).timestamp()


def run_windows(records: Iterable[Mapping[str, Any]], *, now: float) -> dict[str, list[tuple[float, float]]]:
    """Each role's runs as (start, end) in seconds since the epoch, as the database clock gave them."""
    windows: dict[str, list[tuple[float, float]]] = {}
    for record in records:
        start = timestamp(record.get("created_at"))
        if start is None:
            continue
        end = timestamp(record.get("finished_at")) or now
        windows.setdefault(role(record), []).append((start, end))
    return windows


def most_at_once(spans: Iterable[tuple[float, float]]) -> int:
    """The most of ``spans`` (start, end) that overlap at one moment; spans that only touch do not."""
    edges = sorted(edge for start, end in spans for edge in ((start, 1), (end, -1)))
    running = most = 0
    for _, change in edges:
        running += change
        most = max(most, running)
    return most


def dependency_order(steps: Iterable[Mapping[str, Any]], records: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """Check readiness against run times; optional branches and missing evidence stay unknown."""
    from looper.agents.tiers.conditions import Leaf, State, StepOutcome, evaluate, parse

    workers: dict[str, list[Mapping[str, Any]]] = {}
    reviews: dict[str, list[Mapping[str, Any]]] = {}
    for record in records:
        kind = role(record)
        if kind in ("worker", "reviewer"):
            (workers if kind == "worker" else reviews).setdefault(
                str((record.get("metadata") or {}).get("step_id")), []).append(record)
    result = {"edges": 0, "verified": 0, "violations": 0, "unknown": 0}
    for step in steps:
        starts = [timestamp(r.get("created_at")) for r in workers.get(str(step.get("id")), [])]
        condition = parse(step["ready_when"], "ready_when") if step.get("ready_when") is not None else None

        def state_at_start(dependency: str, *, completed: bool) -> State:
            runs = workers.get(dependency, []) + ([] if completed else reviews.get(dependency, []))
            ends = [timestamp(r.get("finished_at")) for r in runs]
            if not starts or not ends or None in starts or None in ends:
                return State.PENDING
            # At this fixed historical instant a later finish cannot satisfy a leaf.
            return State.SATISFIED if max(ends) <= min(starts) else State.UNSATISFIABLE

        def outcome(dependency: str) -> StepOutcome:
            verified = state_at_start(dependency, completed=False)
            return StepOutcome(state_at_start(dependency, completed=True), verified, verified)

        ready = evaluate(condition, outcome) if condition is not None else None
        required, todo = {}, [condition] if condition is not None else []
        while todo:
            node = todo.pop()
            if isinstance(node, Leaf):
                required[node.step] = node.on
            else:
                todo.extend(node.of)
        for dependency in step.get("depends_on") or []:
            result["edges"] += 1
            if condition is not None:
                # A finished alternative is evidence; an unfinished optional branch is not an order violation.
                state = outcome(dependency).for_on(required[dependency])
                verdict = ("verified" if state is State.SATISFIED else
                           "violations" if ready is State.UNSATISFIABLE and state is State.UNSATISFIABLE else "unknown")
                result[verdict] += 1
                continue
            ends = [timestamp(r.get("finished_at")) for r in workers.get(str(dependency), [])]
            if not starts or not ends or None in starts or None in ends:
                result["unknown"] += 1
            else:
                result["verified" if max(ends) <= min(starts) else "violations"] += 1
    return result


def _before(steps: Iterable[Mapping[str, Any]]) -> dict[str, set[str]]:
    """Each of the plan's steps and every step it depends on, directly or through other steps."""
    needs = {str(step.get("id")): {str(d) for d in step.get("depends_on") or []} for step in steps}

    def upstream(step_id: str) -> set[str]:
        found: set[str] = set()
        todo = list(needs.get(step_id, ()))
        while todo:
            if (current := todo.pop()) not in found:
                found.add(current)
                todo += needs.get(current, ())
        return found

    return {step_id: upstream(step_id) for step_id in needs}


def _independent(before: Mapping[str, set[str]]) -> list[tuple[str, str]]:
    ids = sorted(before)
    return [(a, b) for i, a in enumerate(ids) for b in ids[i + 1:] if a not in before[b] and b not in before[a]]


def independent_pairs(steps: Iterable[Mapping[str, Any]]) -> int:
    """Pairs of the plan's steps with no dependency between them, directly or through other steps: the work the
    plan lets run at the same time."""
    return len(_independent(_before(steps)))


def bracketed_pairs(steps: Iterable[Mapping[str, Any]]) -> int:
    """Independent pairs of the plan's steps with a step both depend on (an interface they share) and a step that
    depends on both (their integration): coordinated parts built side by side."""
    before = _before(steps)
    return sum(1 for a, b in _independent(before)
               if before[a] & before[b] and any({a, b} <= upstream for upstream in before.values()))


_FINAL_HEADING_BY_TITLE = {heading: key for key, heading in FINAL_HEADINGS.items()}
_FINAL_SECTION_RE = re.compile(
    r"^## (" + "|".join(re.escape(heading) for heading in FINAL_HEADINGS.values()) + r")[ \t]*\n",
    re.MULTILINE,
)


def final_summary(detail: Mapping[str, Any]) -> int:
    """1 when the task's result is a final summary with every field (code writes one heading per field only when
    the Planner gave them all), else 0."""
    result = str(detail.get("result_summary") or "")
    return int(all(f"## {heading}\n" in result for heading in FINAL_HEADINGS.values()))


def final_summary_fields(detail: Mapping[str, Any]) -> dict[str, str]:
    """Parse ``FINAL_HEADINGS`` sections from ``detail.get('result_summary')`` into a field map."""
    result = str(detail.get("result_summary") or "")
    matches = list(_FINAL_SECTION_RE.finditer(result))
    if not matches:
        return {}
    fields: dict[str, str] = {}
    for index, match in enumerate(matches):
        key = _FINAL_HEADING_BY_TITLE[match.group(1)]
        end = matches[index + 1].start() if index + 1 < len(matches) else len(result)
        fields[key] = result[match.end():end].strip()
    return fields


def planner_changed_files(
    changes: Mapping[str, float],
    windows: Mapping[str, list[tuple[float, float]]],
    *,
    clock_offset: float = 0.0,
    tolerance: float = 0.1,
) -> list[str]:
    """Changed files (path to mtime, local clock) last written while a Planner turn ran and no Worker or
    Reviewer ran.

    ``clock_offset`` is the database clock minus the local clock, measured when
    the run starts, and ``tolerance`` what that measurement may be off by: a
    file written within ``tolerance`` seconds of a Planner turn is the
    Planner's (no one else writes then), unless it is that close to a step run
    too, which it is left to.
    """
    def near(moment: float, spans: Iterable[tuple[float, float]]) -> bool:
        return any(start - clock_offset - tolerance <= moment <= end - clock_offset + tolerance for start, end in spans)

    steps = [*windows.get("worker", []), *windows.get("reviewer", [])]
    return sorted(
        path for path, mtime in changes.items() if near(mtime, windows.get("planner", [])) and not near(mtime, steps)
    )


def plan_changes(activity: Iterable[Mapping[str, Any]]) -> int:
    """The changes to the task the Planner answered by changing the plan (``add_steps`` or ``replan``)."""
    return sum(1 for row in activity if (match := _CHANGE_ANSWERED.match(str(row.get("summary") or "")))
               and match.group(1) in ("add_steps", "replan"))


# Commands that cannot fail and do not measure a criterion.
NOOP_COMMANDS = (("true",), (":",), ("exit", "0"), ("/bin/true",))


def _trivial_command(command: str) -> bool:
    try:
        tokens = tuple(shlex.split(command))
    except ValueError:
        return False
    return tokens in NOOP_COMMANDS


def acceptance_metrics(detail: Mapping[str, Any], evidence: Mapping[str, Any] | None,
                       records: list[Mapping[str, Any]] | None = None) -> dict[str, int]:
    """Counts for a task whose steps defined checks. An absent evidence read returns no keys.

    ``evidence`` is one ``task_evidence.get`` result. ``records`` are the task's run records, used for
    ``review_fails`` and ``reviews_with_evidence``; without them those two counts are zero.
    """
    if not isinstance(evidence, Mapping):
        return {}
    steps = list(detail.get("steps") or [])
    definitions = [check for step in steps for check in (step.get("checks") or [])]
    criteria = {(step.get("id"), check.get("criterion")) for step in steps for check in (step.get("checks") or [])
                if check.get("required", True)}
    runs = [run for item in (evidence.get("steps") or []) for run in (item.get("runs") or [])]
    current = current_evidence(runs)
    by_step: dict[Any, dict[Any, Mapping[str, Any]]] = {}
    for row in current:
        by_step.setdefault(row["step_id"], {})[row["check_id"]] = row
    breaches = 0
    for step in steps:
        if step.get("status") != "verified":
            continue
        rows = by_step.get(step.get("id"), {})
        for check in step.get("checks") or []:
            if not check.get("required", True):
                continue
            row = rows.get(check.get("id"))
            if row is None or row.get("state") != "passed" or row.get("protected_changed"):
                breaches += 1
                break
    review_fails = reviews_with_evidence = 0
    for record in records or []:
        if role(record) != "reviewer":
            continue
        metadata = record.get("metadata") or {}
        if metadata.get("outcome") == "not_passed":
            review_fails += 1
        if EVIDENCE_HEADING in str(record.get("input_text") or "") or EVIDENCE_HEADING in str(
                metadata.get("system_prompt") or ""):
            reviews_with_evidence += 1
    rechecks = sum(int(((step.get("result") or {}).get("acceptance") or {}).get("rechecks_used") or 0)
                   for step in steps)
    return {
        "checks_defined": len(definitions),
        "criteria_checked": len(criteria),
        "trivial_checks": sum(1 for check in definitions if _trivial_command(str(check.get("command") or ""))),
        "protected_changed": sum(1 for run in runs if run.get("protected_changed")),
        "rechecks": rechecks,
        "evidence_breaches": breaches,
        "review_fails": review_fails,
        "artifacts": sum(1 for run in runs if run.get("artifacts")),
        "reviews_with_evidence": reviews_with_evidence,
    }


def flow_problems(expect: Mapping[str, int], observed: Mapping[str, int]) -> list[str]:
    """The expected flow counts (``min_<metric>``, ``max_<metric>``) the task missed."""
    problems = []
    for key, bound in expect.items():
        metric = key.removeprefix("min_").removeprefix("max_")
        value = observed.get(metric, 0)
        if key.startswith("max_") and value > bound:
            problems.append(f"{metric} {value} > {bound}")
        elif key.startswith("min_") and value < bound:
            problems.append(f"{metric} {value} < {bound}")
    return problems


def vault_metrics(git_log: str, task_id: str) -> dict[str, Any]:
    """This task's commits and unique paths in ``git log --format=%H%x00%s --name-only``."""
    writes = 0
    paths: set[str] = set()
    belongs = False
    for line in git_log.splitlines():
        if "\0" in line:
            _, subject = line.split("\0", 1)
            belongs = bool(task_id) and subject.startswith(f"looper: {task_id} ")
            writes += int(belongs)
        elif belongs and line:
            paths.add(line)
    return {"vault_writes": writes, "vault_outside": sum(not path.startswith("codex-mem/") for path in paths),
            "vault_paths": sorted(paths)}


def _is_advisor_init_tool(name: Any) -> bool:
    text = str(name or "")
    return text == "looper_task_advisor_init" or text.endswith("__looper_task_advisor_init")


def advisor_init_attempts(
    records: Iterable[Mapping[str, Any]],
    events: Mapping[int, list[Mapping[str, Any]]],
) -> int:
    """Count every Planner ``looper_task_advisor_init`` tool call attempted (succeeded or rejected)."""
    count = 0
    for record in records:
        if role(record) != "planner":
            continue
        for row in events.get(int(record["id"]), ()):
            event = row.get("event", row)
            message = event.get("message") if isinstance(event, Mapping) else None
            if not isinstance(event, Mapping) or event.get("type") != "assistant" or not isinstance(message, Mapping):
                continue
            for block in message.get("content") or ():
                if (isinstance(block, Mapping) and block.get("type") == "tool_use"
                        and _is_advisor_init_tool(block.get("name"))):
                    count += 1
    return count


def first_planner_init_tools(
    records: Iterable[Mapping[str, Any]],
    events: Mapping[int, list[Mapping[str, Any]]],
) -> list[str] | None:
    """The ``tools`` list from the Planner's first turn ``system/init`` event, or None if not recorded."""
    planner_records = sorted((r for r in records if role(r) == "planner"), key=lambda r: int(r["id"]))
    if not planner_records:
        return None
    first_id = int(planner_records[0]["id"])
    for row in events.get(first_id, ()):
        event = row.get("event", row)
        if isinstance(event, Mapping) and event.get("type") == "system" and event.get("subtype") == "init":
            tools = event.get("tools")
            if isinstance(tools, list):
                return [str(tool) for tool in tools]
    return None


def task_metrics(
    *,
    detail: Mapping[str, Any],
    activity: list[Mapping[str, Any]],
    records: list[Mapping[str, Any]],
    events: Mapping[int, list[Mapping[str, Any]]],
    changes: Mapping[str, float],
    work_dir: Path,
    check_problem: str | None,
    expect: Mapping[str, int],
    disciplines: Iterable[Discipline] = (),
    gate_asks_beyond_script: int = 0,
    clock_offset: float = 0.0,
    task_id: str = "",
    vault_dir: Path | None = None,
    vault_log: str = "",
    vault_check: Callable[[Path, list[str]], str | None] | None = None,
    attempts_view: Mapping[str, Any] | None = None,
    acceptance: Mapping[str, int] | None = None,
    record_completion_checks: bool = False,
    expected_status: str = "completed",
    now: float,
) -> dict[str, Any]:
    """One task's result: success and why not, the flow counts, cost, contract violations and the Planner's
    file changes. ``expect`` may bound ``contract_violations`` (their total) and ``planner_modified_files`` too, and
    the gates the scripted user ended because the Planner asked after its script ran out
    (``gate_asks_beyond_script``, the runner's count). Contract violations come from ``attempts_view`` and the
    runs' ``metadata.contract_rejections``, not from activity text. A task is expected to end ``completed``
    unless ``expected_status`` says otherwise (a control that must fail)."""
    by_role: dict[str, list[Mapping[str, Any]]] = {}
    for record in records:
        by_role.setdefault(role(record), []).append(record)

    planner_edits = sorted({
        path for record in by_role.get("planner", []) for path in edit_tool_paths(
            events.get(int(record["id"]), []), work_dir,
            refused=(d.get("id") for d in (record.get("metadata") or {}).get("permission_denials") or []))
    })
    windows = run_windows(records, now=now)
    changed_by_planner = planner_changed_files(changes, windows, clock_offset=clock_offset)

    kinds = turn_kinds(records)
    observed = {
        "steps": len(detail.get("steps") or []),
        "reviews": len(by_role.get("reviewer", [])),
        "retries": retries(records),
        "chat_turns": kinds.get("chat", 0),
        "plan_changes": plan_changes(activity),
        # What the plan lets run at the same time, and the most Workers that did.
        "independent_pairs": independent_pairs(detail.get("steps") or []),
        "bracketed_pairs": bracketed_pairs(detail.get("steps") or []),
        "parallel_workers": most_at_once(windows.get("worker", [])),
        # The Planner's progress notes kept in the task journal, and whether the task ended with a final summary.
        "progress_notes": sum(1 for entry in detail.get("journal") or [] if entry.get("kind") == "progress"),
        "final_summary": final_summary(detail),
        # The runs on a profile the Planner chose with its tool.
        "planner_profile_runs": planner_profile_runs(records),
        # The roles the Planner defined for its steps, and how their runs went.
        **role_metrics(detail, records),
        # The disciplines with a role of their own that knows their conventions, and the most role steps built on
        # one interface step.
        "discipline_roles": discipline_roles(detail.get("roles") or [], disciplines),
        "interface_dependents": interface_dependents(detail.get("steps") or []),
        # The user gates the Planner opened, and how they went.
        **gate_metrics(detail, records, now=now),
        "gate_asks_beyond_script": gate_asks_beyond_script,
        **wait_metrics(detail),
        # What the task's agents did in its room.
        **room_metrics(detail, activity, events),
        # What its runtime refused the read-only Planner.
        "planner_denials": planner_denials(records),
        **advisor_metrics(activity, records),
        **vault_metrics(vault_log, task_id),
        "vault_closeout": int(any(str(row.get("summary") or "").startswith("Vault closeout:") for row in activity)),
    }
    if acceptance:
        observed.update(acceptance)
    advisor_inits = sum(
        1 for row in activity if "Planner initialized advisor profile:" in str(row.get("summary") or "")
    )
    advisor_init_calls = advisor_init_attempts(records, events)
    if advisor_inits or "min_advisor_inits" in expect or "max_advisor_inits" in expect:
        observed["advisor_inits"] = advisor_inits
    if (advisor_init_calls or "min_advisor_init_calls" in expect or "max_advisor_init_calls" in expect
            or "min_advisor_inits" in expect or "max_advisor_inits" in expect):
        observed["advisor_init_calls"] = advisor_init_calls
    violations = contract_violation_counts(records, attempts_view)
    status = str(detail.get("status") or "")
    problems = []
    if status != expected_status:
        error = " ".join(str(detail.get("error") or "").split())[:200]
        problems.append(f"task {status or 'unknown'}" + (f": {error}" if error else ""))
    if check_problem:
        problems.append(check_problem)
    if vault_check is not None and vault_dir is not None:
        if problem := vault_check(vault_dir, observed["vault_paths"]):
            problems.append(problem)
    completion_checks_passed = not problems
    problems += flow_problems({"max_vault_outside": 0, **expect}, {
        **observed, "contract_violations": violations["total"],
        "planner_modified_files": len(set(planner_edits) | set(changed_by_planner))})

    cost = detail.get("cost") or {}
    # Tokens are what every runtime reports, priced or not (a subscription, a provider without prices).
    tokens = {name: sum(int(r.get(f"{name}_tokens") or 0) for r in records)
              for name in ("input", "output", "cache_read", "cache_creation")}
    runtime_evidence = []
    for record in records:
        metadata = record.get("metadata") or {}
        command = list(metadata.get("command") or [])
        if command[:1] == ["env"]:
            command.pop(0)
            while command and "=" in command[0]:
                command.pop(0)
        finals = [row.get("event", row) for row in events.get(int(record["id"]), [])
                  if row.get("event", row).get("type") == "result"]
        name = role(record)
        text = result_text(events.get(int(record["id"]), []))
        report_valid = None if name not in ("worker", "reviewer") or text is None else not report_violation(
            text, is_verify=name == "reviewer")
        verdict = extract_report(text, "passed") if name == "reviewer" and report_valid else None
        tool_calls = []
        for row in events.get(int(record["id"]), []):
            event = row.get("event", row)
            message = event.get("message")
            if event.get("type") == "assistant" and isinstance(message, Mapping):
                tool_calls.extend({"id": block.get("id"), "name": block.get("name")}
                                  for block in message.get("content") or []
                                  if isinstance(block, Mapping) and block.get("type") == "tool_use")
        runtime_evidence.append({
            "role": name, "runtime": ((metadata.get("profile") or {}).get("runtime") or {}).get("type"),
            "executable": Path(command[0]).name if command else None,
            **runner_evidence(command),
            "system_prompt_mode": metadata.get("system_prompt_mode"),
            "session_present": bool(record.get("session_id")),
            "root_usage_complete": finals[-1].get("root_usage_complete") if finals else None,
            "status": record.get("status"), "report_valid": report_valid,
            "verdict_passed": verdict.get("passed") if verdict else None,
            "tool_calls": tool_calls,
            "permission_denials": [{key: denial[key] for key in ("id", "tool") if key in denial}
                                   for denial in metadata.get("permission_denials") or []],
        })
    summary_fields = final_summary_fields(detail)
    return {
        "status": status,
        "success": not problems,
        "problems": problems,
        **({"completion_checks_passed": completion_checks_passed} if record_completion_checks else {}),
        **observed,
        **({"final_summary_fields": summary_fields} if summary_fields else {}),
        "planner_turns": kinds,
        "cost_usd": round(float(cost.get("cost_usd") or 0.0), 6),
        "cost_by_role": {name: round(float((value or {}).get("cost_usd") or 0.0), 6)
                         for name, value in (cost.get("by_role") or {}).items()},
        "runs": int(cost.get("runs") or len(records)),
        # The runs that ended in an error (their record's status), and the models each role's runs reported.
        "run_errors": sum(1 for r in records if r.get("status") == RECORD_FAILED),
        "models": {name: sorted({str(r["model"]) for r in rows if r.get("model")}) for name, rows in by_role.items()},
        "tokens": tokens,
        "runtime_evidence": runtime_evidence,
        "dependency_order": dependency_order(detail.get("steps") or [], records),
        # How the runs were priced: a runtime's own login (an equivalent, Claude Code's figure or Codex's tokens at
        # the built-in prices), by Looper at an API key provider's prices, or not at all (tokens only).
        "cost_basis": {name: int(cost.get(f"{name}_runs") or 0) for name in ("equivalent", "provider_price",
                                                                            "unpriced")},
        "contract_violations": violations,
        "planner_violation_reasons": planner_violation_reasons(activity),
        "planner_edit_tool_paths": planner_edits,
        "planner_changed_files": changed_by_planner,
        "planner_modified_files": len(set(planner_edits) | set(changed_by_planner)),
    }
