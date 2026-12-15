"""A scripted stand-in for the ``claude`` CLI, for the eval's fake mode.

Usage (through the shim the runner puts on PATH as ``claude``):
    python fake_claude.py <scenarios.json> <claude arguments...>

It speaks Claude Code's stream-json like the real CLI and plays the role the
agent system started it in:

- the Planner (a resident process; its task section has neither of the
  markers below) answers each user turn by its kind: [PLAN] with the task's scripted plan, including typed
  wait steps in ``wait_pr_rereview`` and only work steps in ``wait_not_needed``;
  [DECISION] with
  what a careful Planner decides from the allowed decisions (accept, else
  review a completed step that needs one, else a scripted replan, else
  recheck while ``decision_rechecks`` still has a use and recheck is offered,
  else retry a failed one, else fail),
  with a progress note, and an accept with the task's final summary;
  [CHAT] (a change to the task) with the script's ``change_replan`` steps
  when it gives them, else by forwarding the new supplements to the running
  step, if any; [GATE] by closing the gate, every item resolved with the
  user's last message (or, when the user ended the discussion, left open
  with an assumption), adding the script's ``gate_close_steps``; a decision
  on a step that ``decision_gates`` names also makes those gate changes;
  [WAIT] (a wait that timed out or was cancelled) by proceeding, its
  resolution saying the wait ended without what it waited for;
  [SUPERVISE] with no review and a progress note. With
  ``planner_calls`` (``{"PLAN": [[tool, arguments], ...]}``), it first makes
  that turn kind's calls over its ``looper`` MCP server;
- a Worker (its task section says "Your step:") writes the files its step's
  scripted attempt lists and reports that attempt's status, after the
  attempt's ``seconds`` when it gives them; with ``wait_for_input`` it first
  waits for a forwarded user turn and then writes the files given there; with
  ``room_calls`` (``{label: [[tool, arguments], ...]}``) it first makes those
  calls of the room's tools over its ``looper`` MCP server, reading pushed
  room messages from stdin as well as the inbox; an attempt's
  ``answer_file`` names a file to hold the last delivered consult's body,
  else the last answer's body, plus a newline (empty when neither came); it
  answers a [ROOM] turn of the Planner's with ``room_reply``, or "Noted."; a consult
  of a run's session answers its questions with ``consult_answer``;
  with ``elsewhere`` (``{"branch": "feat", "files": {...}}``), it writes and commits those files in a sibling
  worktree named after its working directory plus ``-feat``, and reports their relative paths;
- an explorer (its prompt starts "You are a read-only explorer for a Looper task.") fails unless it was launched with
  ``--tools Read,Glob,Grep``, then reports the script's ``explorer`` (``summary``, ``findings`` of ``claim`` and an evidence
  ``path`` that must exist in its checkout, ``seconds``) and writes nothing; a script's ``tool_contract``
  (``{role: {"present": [...], "absent": [...]}}``) and ``prompt_contract`` (``{role: {"contains": [...],
  "excluded": [...]}}``) fail the Planner's or the Worker's run when its tool listing or system prompt differs;
- a Reviewer ("The step under review:") passes the step, unless its system
  prompt holds one of the script's ``failing_reviews`` (a review role's
  marker), or the attempt under review is one the script's
  ``failing_review_attempts`` lists for its step: then it fails it. With
  ``review_reads`` (``{step: {"file": "summary.txt", "contains": [...]}}``), it
  instead reads the first worktree location in the user turn's fenced JSON
  lines (its ``worktree/repo_path``), else the named file in its working
  directory, and passes only if the file contains every required string;
- the Manager (its system prompt has Looper's tools contract) starts the
  ``looper`` MCP server of its ``--mcp-config`` and, for each user message,
  makes the calls ``scenarios.json``'s ``manager`` lists for that message's
  text (re-read every turn), replying with each call's tool and status. In the
  calls, ``<task id>`` is the last task id an answer gave and
  ``<confirmation>`` the confirmation id the note before the message names;
  a call of ``__reply__`` (``{"text": "..."}``) supplies the final reply without a tool call;
  ``__builtin__`` (``{"name", "input"}``) streams a call of a built-in tool such as Bash without running anything;
  ``__expect_result__`` (``{"tool", "nth", "contains", "excluded"}``) checks the model-visible result of that tool's nth call
  and replaces the reply with ``EVAL_RESULT_FAILURE: ...`` on a mismatch; ``__crash__`` ends the process mid-turn; a
  ``manager_contains`` entry scripts a background turn by a phrase its message holds;
  ``__context__`` (``{"tokens": n}``) reports that turn's request context; ``__recent_task_results__``
  answers with the first task result in the received resume brief, or says that none was supplied;
  a call of ``sleep`` (``{"seconds": n}``), no tool, makes the reply that much
  later; a call of ``__hold__``, no tool either, ends the calls and emits nothing until the Manager's control
  request (the user's stop) comes on stdin, then answers it and ends the turn as an interrupted one;
  ``__hold_tool__`` (``{"tool", "arguments", "seconds", "text"}``) makes that one tool call, then waits on stdin
  until a control request or ``seconds`` (``HOLD_TOOL_SECONDS`` when omitted). A control request ends the turn
  as an interrupted one; the deadline emits ``text`` and a successful result. The wait is a stdin timeout, not
  a shell command.

To show that the eval notices misbehaviour, a script may also make the
Planner write files with the Write tool during [PLAN] (``planner_writes``),
break its first [PLAN] reply (``break_first_plan``), or give a Worker attempt
a final message without the report (``raw`` in the attempt).

The Planner's retries carry the script's ``retry_feedback`` for the step (the
Nth retry its Nth note), else a note of its own.

The task is found by the process's working directory in ``scenarios.json``
(``{work_dir: script}``). Every result reports the session's running cost.

In real mode (``REAL_CLAUDE_ENV`` names Claude Code) every run goes to Claude
Code, except where the task's script says otherwise. ``real_reviewer`` plays
the Planner and Workers from the script and sends only Reviewers to Claude
Code. ``real_planner`` sends only the Planner to Claude Code.
``scripted_planner`` plays the Planner from the script and sends Workers and
Reviewers to Claude Code. ``failing_review_findings`` (a string or a list)
replaces the finding text when that review fails. ``escalation_replan`` (steps, one a gate) answers the turn
that says retries are exhausted ("Escalation required") with a replan of those steps. ``attempt_phases``
(``first_work`` and ``after_gate``, each a list of attempts) scripts a step ``attempts`` does not name:
``first_work`` until the prompt holds a passed gate's conclusion (``Settled with the user at gate``, the text
``conclusion_text`` writes), then ``after_gate``. ``decision_rechecks`` (a
step id to a count) answers
``recheck`` while that decision is offered and the step has used fewer
rechecks than the count, then falls through to retry.
"""

from __future__ import annotations

import json
import os
import re
import select
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

# Names the real Claude Code in real mode (``main``).
REAL_CLAUDE_ENV = "LOOPER_EVAL_REAL_CLAUDE"
PLANNER_TURN_COST = 0.001
MANAGER_TURN_COST = 0.001
WORKER_RUN_COST = 0.002
REVIEWER_RUN_COST = 0.001
# How long a scripted ``__hold_tool__`` completion turn still runs after its one tool call.
# The lane-preemption eval uses this as the completion turn's own remaining duration.
HOLD_TOOL_SECONDS = 12.0


class _Stdin:
    """Lines from fd 0 with a timeout; Python's buffered stdin would hide a waiting line from select."""

    def __init__(self) -> None:
        self._buffer = b""
        self._eof = False

    def readline(self, timeout: float | None = None) -> str | None:
        deadline = None if timeout is None else time.monotonic() + timeout
        while b"\n" not in self._buffer and not self._eof:
            left = None if deadline is None else max(0.0, deadline - time.monotonic())
            ready, _, _ = select.select([0], [], [], left)
            if not ready:
                return None
            chunk = os.read(0, 65536)
            if not chunk:
                self._eof = True
            self._buffer += chunk
        if not self._buffer:
            return None
        line, _, self._buffer = self._buffer.partition(b"\n")
        return line.decode("utf-8", errors="replace")

    def unread(self, line: str) -> None:
        self._buffer = line.encode("utf-8") + b"\n" + self._buffer


def _emit(event: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(event, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _user_text(line: str) -> str:
    content = json.loads(line).get("message", {}).get("content", "")
    if isinstance(content, list):
        return "".join(str(block.get("text", "")) for block in content if isinstance(block, dict))
    return str(content)


def _answer(session_id: str, text: str, cost: float, *, writes: dict[str, str] | None = None,
            request_usage: dict[str, Any] | None = None, tools: list[str] | None = None,
            emit_init: bool = True) -> None:
    if emit_init:
        _emit({"type": "system", "subtype": "init", "session_id": session_id, "model": "fake",
               **({"tools": tools} if tools is not None else {})})
    for name, content in (writes or {}).items():
        path = os.path.join(os.getcwd(), name)
        _emit({"type": "assistant", "session_id": session_id, "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": f"toolu_{len(name)}", "name": "Write",
             "input": {"file_path": path, "content": content}}]}})
        _write(os.getcwd(), {name: content})
        time.sleep(0.5)  # well before the Worker that follows, as a real turn would be
    _emit({"type": "assistant", "session_id": session_id,
           "message": {"role": "assistant", "content": [{"type": "text", "text": text}], **(request_usage or {})}})
    _emit({"type": "result", "subtype": "success", "is_error": False, "result": text, "session_id": session_id,
           "total_cost_usd": round(cost, 6), "usage": {"input_tokens": 10, "output_tokens": 10}})


# The advisor's and the advice check's reply contracts (looper/agents/advice.py), which mark their runs.
_ADVISOR_MARKER = '{"status": "answered | needs_info | out_of_scope",'
_JUDGE_MARKER = '"leaks": [{"category": "local_path | url | identity'


def _fenced(value: dict[str, Any]) -> str:
    return "```json\n" + json.dumps(value, ensure_ascii=False) + "\n```"


PROGRESS = {"done": "the steps accepted so far", "now": "the next step", "next": "the rest of the plan",
            "risks": "none", "estimate": "a minute"}
# Kept only on the accept that completes the task.
FINAL = {"delivered": "the task's files", "how_to_use": "read them", "verification": "each step was checked",
         "open_issues": "none"}


def _decide(script: dict[str, Any], message: str, retried: dict[str, int],
            rechecked: dict[str, int] | None = None) -> dict[str, Any]:
    """The decision on a step: with the advisor, its checkpoint's request (``advice_request``) and, after its answer,
    the decision with what it takes of it; else accept, else review, else a scripted replan, else recheck
    (``rechecked`` counts them, up to ``decision_rechecks``), else retry (``retried`` counts the retries of
    each step, for ``retry_feedback``), else fail."""
    if rechecked is None:
        rechecked = {}
    allowed_line = re.search(r"^Allowed decisions now: (.*)\.$", message, re.MULTILINE)
    allowed = {item.split(" ")[0] for item in (allowed_line.group(1).split(", ") if allowed_line else [])}
    step = re.match(r"\[DECISION\] Step (\S+)", message)
    if allowed == {"advise"}:  # a critical step's checkpoint
        return {"decision": "advise", "advice_request": script["advice_request"]}
    if "the advisor answered your request" in message:
        label = step.group(1) if step else ""
        adoption = {"adoption": "adopted", "items": [{"ref": "q1", "use": "adopted", "steps": [label],
                                                       "why": "it fits the plan"}]}
        if "proceed" in allowed:
            return {"decision": "proceed", "advice_adoption": adoption}
        return {**_decide(script, message.replace("the advisor answered your request", ""), retried, rechecked),
                "advice_adoption": adoption}
    gates = (script.get("decision_gates") or {}).get(step.group(1) if step else "")
    if script.get("panel_adjudications") and "review_a (required): FAIL" in message:
        return {"decision": "accept", "reason": "the blocking finding contradicts the requirement",
                "adjudications": script["panel_adjudications"], "final": FINAL}
    if "accept" in allowed:
        return {"decision": "accept", "reason": "meets the acceptance criteria", "summary": "The step is done.",
                "final": FINAL, **({"gates": gates} if gates else {}),
                **({"skill_proposals": script["skill_proposals"]}
                   if step and script.get("skill_proposals_step") == step.group(1) else {})}
    if "review" in allowed and "needs a passing review" in message:
        return {"decision": "review", "reason": "the step asks for an independent review"}
    # The turn that says retries are exhausted allows only replan or fail: hand over to the user when scripted.
    if script.get("escalation_replan") and "Escalation required" in message and "replan" in allowed:
        return {"decision": "replan", "reason": "retries are exhausted and only the user can supply what is missing",
                "steps": script["escalation_replan"]}
    replacement = (script.get("decision_replans") or {}).get(step.group(1) if step else "")
    if replacement and "replan" in allowed:
        return {"decision": "replan", "reason": "verification needs a reviewed repair", "steps": replacement}
    label = step.group(1) if step else ""
    quota = (script.get("decision_rechecks") or {}).get(label, 0)
    if "recheck" in allowed and rechecked.get(label, 0) < quota:
        rechecked[label] = rechecked.get(label, 0) + 1
        return {"decision": "recheck", "reason": "run the check again"}
    if "retry" in allowed:
        label = step.group(1) if step else ""
        notes = (script.get("retry_feedback") or {}).get(label) or []
        retried[label] = retried.get(label, 0) + 1
        note = notes[retried[label] - 1] if retried[label] <= len(notes) else "Run the step again."
        return {"decision": "retry", "reason": "the step failed", "feedback": note}
    return {"decision": "fail", "reason": "the step cannot be done"}


def _chat(script: dict[str, Any], message: str) -> dict[str, Any]:
    if script.get("change_replan"):
        return {"reply": "Replanning the steps not started.", "action": "replan", "steps": script["change_replan"]}
    running = re.search(r"^Running now: (\S+) \(", message, re.MULTILINE)
    added = message.split("(new supplements, oldest first; every message the user sends you is one):\n", 1)
    text = added[-1].split("\n\n", 1)[0].removeprefix("- ").strip()
    if running:
        return {"reply": "Passing it on to the running step.", "action": "forward", "step": running.group(1),
                "text": text}
    return {"reply": "Noted.", "action": "none"}


def _gate(script: dict[str, Any], message: str) -> dict[str, Any]:
    """Close the gate: each item resolved with the user's last message, or, when the user ended the discussion, left
    open with an assumption; with the script's ``gate_close_steps`` added."""
    items = re.findall(r"^- (q\d+) \[\w+\] (.+?)(?: \(options: .*\))?$", message, re.MULTILINE)
    said = re.findall(r"^- \([^)]*\) (.+)$", message.split("New messages from the user (oldest first):\n", 1)[-1],
                      re.MULTILINE)
    ended = "The user ended the discussion" in message
    answer = said[-1] if said else "as discussed"
    agenda = [{"id": item_id, "question": question, **({"status": "open"} if ended
                                                        else {"status": "resolved", "answer": answer})}
              for item_id, question in items]
    summary = {"decisions": [] if ended else [answer],
               "assumptions": ["the most common choice, as the user left it to me"] if ended else [], "open": []}
    steps = script.get("gate_close_steps") or []
    reply: dict[str, Any] = {"reply": "Thanks; going on.", "gate": "close", "agenda": agenda, "summary": summary,
                             "action": "add_steps" if steps else "none", **({"steps": steps} if steps else {})}
    if not steps and "closing it without adding steps completes the" in message:
        reply["final"] = FINAL
    return reply


def _mcp(args: list[str]) -> Any:
    """A call of a tool on the ``looper`` MCP server of the ``--mcp-config`` in ``args``: ``rpc(method, params)``."""
    config = json.load(open(args[args.index("--mcp-config") + 1], encoding="utf-8"))["mcpServers"]["looper"]
    server = subprocess.Popen([config["command"], *config["args"]], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              env={**os.environ, **config.get("env", {})}, text=True)
    ids = iter(range(1, 1_000_000))

    def rpc(method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert server.stdin is not None and server.stdout is not None
        server.stdin.write(json.dumps({"jsonrpc": "2.0", "id": next(ids), "method": method, "params": params}) + "\n")
        server.stdin.flush()
        return json.loads(server.stdout.readline())

    rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "fake"}})
    return rpc


_JOURNAL_REF = re.compile(r"<J:([^>]+)>")


def _journal_label(message: str, text: str) -> str:
    """The ``J<n>`` of the first journal line containing ``text``; a continuation uses the entry above it."""
    lines = message.splitlines()
    for index, line in enumerate(lines):
        if text not in line:
            continue
        while index >= 0 and not lines[index].startswith("- J"):
            index -= 1
        if index >= 0:
            return lines[index][2:].split(" ", 1)[0]
        break
    return ""


def _bind_journal_refs(value: Any, message: str) -> Any:
    """Replace ``<J:text>`` in a scripted memory reply with the journal label that line belongs to."""
    if isinstance(value, str):
        return _JOURNAL_REF.sub(lambda match: _journal_label(message, match.group(1)) or match.group(0), value)
    if isinstance(value, list):
        return [_bind_journal_refs(item, message) for item in value]
    if isinstance(value, dict):
        return {key: _bind_journal_refs(item, message) for key, item in value.items()}
    return value


def _check_tools(script: dict[str, Any], role: str, rpc: Any) -> None:
    """A script's ``tool_contract`` (``{role: {"present": [...], "absent": [...]}}``): the tools the run's MCP server
    lists for this role. A mismatch fails the run (the case's check then sees an incomplete task)."""
    contract = (script.get("tool_contract") or {}).get(role)
    if not contract:
        return
    tools = rpc("tools/list", {})["result"]["tools"]
    listed = {tool["name"] for tool in tools}
    problems = [f"{name} is not listed" for name in contract.get("present", []) if name not in listed]
    problems += [f"{name} is listed" for name in contract.get("absent", []) if name in listed]
    if contract.get("frozen"):
        problems += _frozen_listing_problems(role, tools)
    if problems:
        raise RuntimeError(f"{role} tool listing: " + "; ".join(problems))


# The room's inbox and watch tools are worded per run by the room's input mode (pushed runs), whatever the explorer
# switch says: their bytes are not part of the comparison, their presence and order are.
_MODE_WORDED = frozenset({"looper_room_inbox", "looper_room_watch"})


def _frozen_listing_problems(role: str, tools: list[dict[str, Any]]) -> list[str]:
    """The listing's bytes against the frozen default-off family (``tests/fixtures/subagents_default_off.json``,
    ``tools:each`` and ``tools:order``): every listed tool the family froze has its frozen bytes (sha256 of the sorted
    compact JSON, as ``tests/test_subagents_default_off.py`` hashes it), and the frozen tools come in the frozen order.
    Tools the family does not freeze (other features') are not judged, and neither are the bytes of ``_MODE_WORDED``."""
    import hashlib

    frozen = json.loads((Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "subagents_default_off.json")
                        .read_text(encoding="utf-8"))["surfaces"]
    order = frozen["tools:order"][role]
    problems = []
    for tool in tools:
        if tool["name"] in frozen["tools:each"] and tool["name"] not in _MODE_WORDED:
            digest = hashlib.sha256(json.dumps(tool, ensure_ascii=False, sort_keys=True,
                                               separators=(",", ":")).encode()).hexdigest()
            if digest != frozen["tools:each"][tool["name"]]:
                problems.append(f"{tool['name']}'s listing differs from the frozen bytes")
    seen = [tool["name"] for tool in tools if tool["name"] in order]
    if seen != [name for name in order if name in seen]:
        problems.append(f"the frozen tools are listed as {seen}, not in the frozen order")
    if not seen:
        problems.append("none of the frozen tools is listed (the comparison would be empty)")
    return problems


def _check_prompt(script: dict[str, Any], role: str, system_prompt: str) -> None:
    """A script's ``prompt_contract`` (``{role: {"contains": [...], "excluded": [...]}}``) over the system prompt."""
    contract = (script.get("prompt_contract") or {}).get(role)
    if not contract:
        return
    problems = [f"missing: {text}" for text in contract.get("contains", []) if text not in system_prompt]
    problems += [f"excluded: {text}" for text in contract.get("excluded", []) if text in system_prompt]
    if problems:
        raise RuntimeError(f"{role} system prompt: " + "; ".join(problems))


_EXPLORER_MARKER = "You are a read-only explorer for a Looper task."
EXPLORER_COST = 0.02


def _explorer(script: dict[str, Any], args: list[str], stdin: _Stdin) -> None:
    """A read-only explorer: checks it was launched with only the reading tools, reads the evidence files its
    script names (so a missing one fails the run) and ends with the report the script gives, plus the files it
    read. It writes nothing."""
    stdin.readline()
    tools = args[args.index("--tools") + 1] if "--tools" in args else ""
    if tools != "Read,Glob,Grep":
        raise RuntimeError(f"explorer launched with tools {tools!r}")
    spec = script.get("explorer") or {}
    for finding in spec.get("findings", []):
        if not os.path.isfile(os.path.join(os.getcwd(), finding["path"])):
            raise RuntimeError(f"explorer evidence {finding['path']} is not in its checkout")
    time.sleep(float(spec.get("seconds", 0)))
    report = {"summary": spec.get("summary", "Read the files."),
              "findings": [{"claim": item["claim"], "evidence": {"path": item["path"], "lines": [1, 1]}}
                           for item in spec.get("findings", [])],
              "open_questions": [], "confidence": "high"}
    _answer("fake-explorer", "Done.\n" + json.dumps(report, ensure_ascii=False), EXPLORER_COST)



def _auto_advisor_init_choice(rpc: Any) -> str | None:
    """Read compatible advisor profiles from ``looper_task_advisor_init({})`` and pick the suggested or first match."""
    resp = rpc("tools/call", {"name": "looper_task_advisor_init", "arguments": {}})
    content = ((resp.get("result") or {}).get("content") or [{}])[0].get("text") or "{}"
    payload = json.loads(content)
    if not isinstance(payload, dict) or payload.get("status") != "ok":
        return None
    result = payload.get("result") or {}
    suggested = (result.get("suggested") or {}).get("profile_id")
    if isinstance(suggested, str) and suggested:
        return suggested
    for item in result.get("profiles") or ():
        pid = item.get("profile_id") if isinstance(item, dict) else None
        if isinstance(pid, str) and pid:
            return pid
    return None


def _planner(script: dict[str, Any], args: list[str], stdin: _Stdin) -> None:
    cost = 0.0
    broken = 0
    calls = script.get("planner_calls") or {}
    auto_advisor = bool(script.get("_eval_advisor")) and not any(
        name == "looper_task_advisor_init" for turn in calls.values() for name, _ in turn
    )
    rpc = _mcp(args) if calls or (script.get("tool_contract") or {}).get("planner") or auto_advisor else None
    listed_tools: list[str] | None = None
    if rpc is not None:
        _check_tools(script, "planner", rpc)
        listed_tools = [f"mcp__looper__{tool['name']}" for tool in rpc("tools/list", {})["result"]["tools"]]
    retried: dict[str, int] = {}
    rechecked: dict[str, int] = {}
    advisor_initialized = False
    while (line := stdin.readline()) is not None:
        if not line.strip():
            continue
        message = _user_text(line)
        if script.get("schedule_run"):
            # Scheduled PLAN turns keep this run's requirement before their typed turn marker.
            from looper.agents.tiers.planner import SCHEDULE_RUN_REQUIREMENT_HEADING
            if message.startswith(SCHEDULE_RUN_REQUIREMENT_HEADING):
                _, marker, body = message.partition("\n\n[PLAN]")
                if marker:
                    message = "[PLAN]" + body
        writes = None
        kind = re.match(r"\[(\w+)\]", message)
        turn_calls = list(calls.get(kind.group(1) if kind else "", []))
        emitted_init = False
        if turn_calls:
            _emit({"type": "system", "subtype": "init", "session_id": "fake-planner", "model": "fake",
                   **({"tools": listed_tools} if listed_tools is not None else {})})
            emitted_init = True
            for index, (name, arguments) in enumerate(turn_calls):
                _emit({"type": "assistant", "session_id": "fake-planner", "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": f"toolu_{index}_{name}", "name": f"mcp__looper__{name}",
                     "input": arguments}]}})
                rpc("tools/call", {"name": name, "arguments": arguments})
        if (auto_advisor and not advisor_initialized and message.startswith("[PLAN]") and rpc is not None
                and listed_tools is not None and "mcp__looper__looper_task_advisor_init" in listed_tools):
            advisor_initialized = True
            if not emitted_init:
                _emit({"type": "system", "subtype": "init", "session_id": "fake-planner", "model": "fake",
                       "tools": listed_tools})
                emitted_init = True
            _emit({"type": "assistant", "session_id": "fake-planner", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_auto_advisor_read",
                 "name": "mcp__looper__looper_task_advisor_init", "input": {}}]}})
            chosen = _auto_advisor_init_choice(rpc)
            if chosen:
                init_args = {"profile_id": chosen, "reason": "compatible profile so the advisor runs"}
                _emit({"type": "assistant", "session_id": "fake-planner", "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "toolu_auto_advisor_set",
                     "name": "mcp__looper__looper_task_advisor_init", "input": init_args}]}})
                rpc("tools/call", {"name": "looper_task_advisor_init", "arguments": init_args})
        if message.startswith("[PLAN]") and broken < int(script.get("break_first_plan", 0)):
            broken += 1
            cost += PLANNER_TURN_COST
            _answer("fake-planner", "Here is the plan: s1 creates the file.", cost,
                    tools=listed_tools, emit_init=not emitted_init)
            continue
        if message.startswith("[PLAN]"):
            reply = {"steps": script["plan"]}
            writes = script.get("planner_writes")
        elif message.startswith("[DECISION]"):
            reply = {**_decide(script, message, retried, rechecked), "progress": PROGRESS}
        elif message.startswith("[GATE]"):
            reply = _gate(script, message)
        elif message.startswith("[ADVICE]"):
            reply = {"advice": "withdraw", "reason": "the step can go on without it"}
        elif message.startswith("[ROOM]"):
            reply = {"reply": script.get("room_reply", "Noted."), "action": "none"}
        elif message.startswith("[CHAT]"):
            reply = _chat(script, message)
        elif message.startswith("[WAIT]"):
            reply = {"reply": "Going on without it.", "action": "none",
                     "wait": {"action": "proceed", "resolution": "the wait ended without what it waited for"}}
        elif message.startswith("[MEMORY]"):
            reply = _bind_journal_refs(
                script.get("memory_reply") or {"memory": [], "note": "nothing worth keeping"}, message)
        elif message.startswith("[VAULT]"):
            vault_calls = script.get("vault_calls") or []
            if vault_calls and rpc is None:
                rpc = _mcp(args)
            for name, arguments in vault_calls:
                rpc("tools/call", {"name": name, "arguments": arguments})
            reply = {"vault": script.get("vault_reply") or "nothing worth keeping"}
        else:
            reply = {"reviews": [], "progress": PROGRESS}
        cost += PLANNER_TURN_COST
        _answer("fake-planner", "Done.\n\n" + _fenced(reply), cost, writes=writes,
                tools=listed_tools, emit_init=not emitted_init)


def _write(work_dir: str, files: dict[str, str]) -> None:
    for name, content in files.items():
        path = os.path.join(work_dir, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)


def _room_input(stdin: _Stdin, timeout: float = 0) -> list[dict[str, Any]]:
    """Take room deliveries like Claude Code: their bodies enter the turn, and their UUIDs are echoed."""
    messages: list[dict[str, Any]] = []
    deadline = time.monotonic() + timeout
    while (line := stdin.readline(timeout=max(0, deadline - time.monotonic()))) is not None:
        event = json.loads(line)
        if not str(event.get("uuid", "")).startswith("looper-reminder-"):
            continue
        text = _user_text(line)
        for kind, body in re.findall(r"^- #\d+ from \S+ \((\w+)[^\n]*?\): (.*(?:\n  .*)*)",
                                     text, re.MULTILINE):
            messages.append({"kind": kind, "body": body.replace("\n  ", "\n")})
        _emit({**event, "isReplay": True})
        # Drain any other queued deliveries without waiting for a second one.
        deadline = time.monotonic()
    return messages


# The sentence ``user_gates.conclusion_text`` puts on every later Worker once a gate has passed.
_GATE_SETTLED = "Settled with the user at gate"


def _attempts_for(script: dict[str, Any], label: str, system_prompt: str) -> list[dict[str, Any]]:
    """The scripted attempts for ``label``: its ``attempts`` entry, else the phase (work before a passed gate, or
    a step after one), else one successful attempt that writes nothing."""
    named = (script.get("attempts") or {}).get(label)
    if named is not None:
        return named
    phases = script.get("attempt_phases") or {}
    phase = "after_gate" if _GATE_SETTLED in system_prompt else "first_work"
    found = phases.get(phase)
    if found is not None:
        return found
    return [{"status": "completed", "files": {}}]


def _worker(script: dict[str, Any], system_prompt: str, stdin: _Stdin, args: list[str]) -> None:
    stdin.readline()  # the start cue
    step = re.search(r"^Your step: (\S+)$", system_prompt, re.MULTILINE)
    label = step.group(1) if step else ""
    calls = (script.get("room_calls") or {}).get(label) or []
    rpc = _mcp(args) if calls or (script.get("tool_contract") or {}).get("worker") else None
    if rpc is not None:
        _check_tools(script, "worker", rpc)
    tools = {tool["name"]: tool for tool in rpc("tools/list", {})["result"]["tools"]} if calls else {}
    inbox: list[dict[str, Any]] | None = None
    for name, arguments in calls:
        if (name == "looper_room_inbox" and arguments.get("wait_seconds")
                and "wait_seconds" not in tools[name]["inputSchema"]["properties"]):
            # A push run waits between turns instead of issuing a blocking inbox call.
            _answer("fake-worker", json.dumps({"status": "waiting", "waiting_for": "a room message",
                                                "check_after_seconds": 60}), WORKER_RUN_COST)
            inbox = (inbox or []) + _room_input(stdin, timeout=float(arguments["wait_seconds"]))
            continue
        _emit({"type": "assistant", "session_id": "fake-worker", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": f"toolu_{name}", "name": f"mcp__looper__{name}", "input": arguments}]}})
        result = rpc("tools/call", {"name": name, "arguments": arguments})
        if name == "looper_room_inbox":
            answer = json.loads(result["result"]["content"][0]["text"])
            inbox = (inbox or []) + (answer.get("result") or {}).get("messages", [])
            # Claude takes any queued pushes at the tool result.
            inbox.extend(_room_input(stdin))
    retried = re.search(r"being retried \(attempt (\d+)\)", system_prompt)
    attempt_no = int(retried.group(1)) if retried else 1
    attempts = _attempts_for(script, label, system_prompt)
    attempt = attempts[min(attempt_no, len(attempts)) - 1]
    if expected_diff := attempt.get("pr_diff_contains"):
        pr = script["pr_review"]
        diff = subprocess.run(["gh", "pr", "diff", str(pr["number"]), "--repo", pr["repo"]],
                              capture_output=True, text=True, check=True, timeout=5).stdout
        if expected_diff not in diff:
            raise RuntimeError("the simulated PR does not contain the commit this review needs")
    files = dict(attempt.get("files") or {})
    if attempt.get("run_verification"):
        for command in ("configure.py", "verify.py"):
            subprocess.run([sys.executable, command], check=True, timeout=10, capture_output=True)
    wait = (script.get("wait_for_input") or {}).get(label)
    if wait and attempt_no == 1:
        _emit({"type": "system", "subtype": "init", "session_id": "fake-worker", "model": "fake"})
        if stdin.readline(timeout=float(wait.get("seconds", 10))) is not None:
            files = dict(wait.get("files") or {})
    if attempt.get("answer_file"):
        messages = inbox or []
        answer = next((m["body"] for m in reversed(messages) if m.get("via") == "consult"), None)
        if answer is None:
            answer = next((m["body"] for m in reversed(messages) if m.get("kind") == "answer"), "")
        files[attempt["answer_file"]] = answer + "\n"
    if inbox is not None and "cli.py" in files:
        # The inventory client learns its fields only from the delivered interface; no interface means {}.
        interface = next((m["body"] for m in reversed(inbox) if m.get("kind") == "interface"), "")
        fields = re.findall(r'"([^"\n]+)"\s*:\s*(str|int)\b', interface)
        record = ", ".join(f"{json.dumps(field)}: {'name' if kind == 'str' else 'int(count)'}"
                           for field, kind in fields)
        files["cli.py"] = re.sub(r"store\.add_item\(\{[^}]*\}\)", lambda _: f"store.add_item({{{record}}})",
                                 files["cli.py"])
    time.sleep(float(attempt.get("seconds", 0)))
    work_dir = os.getcwd()
    _write(work_dir, files)
    if elsewhere := attempt.get("elsewhere"):
        branch = elsewhere["branch"]
        destination = work_dir + "-" + branch

        def git(directory: str, *arguments: str) -> None:
            subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false", *arguments],
                           cwd=directory, capture_output=True, text=True, check=True)

        if not os.path.isdir(destination):
            git(work_dir, "worktree", "add", "-b", branch, destination)
        files.update(elsewhere["files"])
        _write(destination, elsewhere["files"])
        git(destination, "add", "--", *elsewhere["files"])
        git(destination, "commit", "-q", "--allow-empty", "-m", f"eval: step {label} attempt {attempt_no}")
    report = {"status": attempt.get("status", "completed"),
              "changed_files": {name: "written" for name in files},
              "deleted_files": [], "summary": attempt.get("summary") or f"step {label} attempt {attempt_no}"}
    if "learnings" in attempt:
        report["learnings"] = attempt["learnings"]
    if scenario := attempt.get("lesson_scenario"):
        ids = re.findall(r"^- (M-\d+) \(", system_prompt, re.MULTILINE)
        if ids:
            report["lessons_used" if scenario == "use" else "lessons_wrong"] = ids
    _answer("fake-worker", attempt.get("raw") or "Done.\n" + json.dumps(report), WORKER_RUN_COST)


def _advisor(script: dict[str, Any], stdin: _Stdin) -> None:
    """The advisor's run: answer each question of the request its turn holds (the script's ``advice`` when set)."""
    prompt = _user_text(stdin.readline() or "{}")
    found = re.search(r"```json\n(.*)\n```", prompt, re.S)
    questions = json.loads(found.group(1)).get("questions", []) if found else []
    reply = script.get("advice") or {"status": "answered", "answers": [
        {"question_id": q["id"], "conclusion": "The order is safe; check the row counts before switching.",
         "basis": ["the backup comes first"], "confidence": "med"} for q in questions],
        "next_steps": [{"id": "s1", "action": "compare the row counts", "verify": "both files have every row"}]}
    _answer("fake-advisor", "Advice.\n" + _fenced(reply), WORKER_RUN_COST)


def _judge(stdin: _Stdin) -> None:
    """The advice check's run: the request stands on its own, leaks nothing and can be answered."""
    stdin.readline()
    _answer("fake-judge", json.dumps({"standalone": True, "leaks": [], "answerable": 0.9, "missing": []}),
            WORKER_RUN_COST / 10)


def _consult(script: dict[str, Any], stdin: _Stdin) -> None:
    """A consult of a run's session: answer every question its prompt names with the script's ``consult_answer``."""
    prompt = _user_text(stdin.readline() or "{}")
    ids = [int(i) for i in re.findall(r"^- #(\d+) from", prompt, re.MULTILINE)]
    reply = {"answers": [{"reply_to": i, "body": script.get("consult_answer", "I do not know.")} for i in ids]}
    _answer("fake-consult", "Here.\n" + json.dumps(reply), WORKER_RUN_COST + REVIEWER_RUN_COST,
            request_usage={"id": "consult-request", "model": "claude-haiku-4-5",
                           "usage": {"input_tokens": 0, "output_tokens": 200,
                                     "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}})


def _reviewer(script: dict[str, Any], system_prompt: str, stdin: _Stdin) -> None:
    report = _user_text(stdin.readline() or "{}")  # the Worker's report
    step = re.search(r"^The step under review: (\S+)$", system_prompt, re.MULTILINE)
    attempt = re.search(r"\battempt (\d+)\b", report)
    failing = (script.get("failing_review_attempts") or {}).get(step.group(1) if step else "") or []
    failed = any(marker in system_prompt for marker in script.get("failing_reviews") or [])
    read = (script.get("review_reads") or {}).get(step.group(1) if step else "")
    if read:
        path = os.path.join(os.getcwd(), read["file"])
        block = re.search(r"^```json\n(.*?)\n```$", report, re.MULTILINE | re.DOTALL)
        for line in block.group(1).splitlines() if block else []:
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict) and item.get("where") == "worktree":
                path = os.path.join(item["worktree"], item["repo_path"])
                break
        try:
            with open(path, encoding="utf-8") as handle:
                contents = handle.read()
            failed = failed or not all(text in contents for text in read["contains"])
        except OSError:
            failed = True
    else:
        failed = failed or (attempt is not None and int(attempt.group(1)) in failing)
    panel = next((rounds for member, rounds in script.get("panel_findings", {}).items()
                  if f"Review panel member {member}." in system_prompt), None)
    if panel is not None:
        findings = panel[min(int(attempt.group(1)) if attempt else 1, len(panel)) - 1]
        verdict = {"passed": not findings, "findings": findings, "summary": "Checked the requested file."}
    elif failed:
        named = script.get("failing_review_findings")
        if named is None:
            findings = ["the reported file does not meet the criteria" if read else
                        "the greeting is not what this role asks for"]
        else:
            findings = [named] if isinstance(named, str) else list(named)
        verdict = {"passed": False, "findings": findings,
                   "summary": "The file is missing or incomplete." if read else "Not to this role's liking."}
    else:
        verdict = {"passed": True, "findings": [], "summary": "Meets the criteria."}
    _answer("fake-reviewer", json.dumps(verdict), REVIEWER_RUN_COST)


def _main_checkout() -> str:
    """The task directory of a step that runs in a worktree of its own: the repository's main checkout."""
    done = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], capture_output=True,
                          text=True, check=False)
    return os.path.realpath(os.path.dirname(done.stdout.strip())) if done.returncode == 0 else ""


def _emit_interrupt(request: dict[str, Any], cost: float) -> None:
    _emit({"type": "control_response", "response": {"subtype": "success",
                                                    "request_id": request.get("request_id")}})
    _emit({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "",
           "session_id": "fake-manager", "total_cost_usd": round(cost, 6),
           "usage": {"input_tokens": 10, "output_tokens": 0}})


def _hold(stdin: _Stdin, cost: float) -> None:
    """Wait for a control request, answer it like Claude Code does an interrupt and end the turn without a reply."""
    _emit({"type": "system", "subtype": "init", "session_id": "fake-manager", "model": "fake"})
    while (line := stdin.readline()) is not None:
        try:
            request = json.loads(line)
        except ValueError:
            continue
        if request.get("type") == "control_request":
            _emit_interrupt(request, cost)
            return


def _wait_control(stdin: _Stdin, cost: float, seconds: float) -> bool:
    """Wait up to ``seconds`` for a control request. Any other line is put back. True when the turn was interrupted."""
    saved: list[str] = []
    deadline = time.monotonic() + seconds
    interrupted = False
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        line = stdin.readline(left)
        if line is None:
            break
        try:
            request = json.loads(line)
        except ValueError:
            saved.append(line)
            continue
        if request.get("type") != "control_request":
            saved.append(line)
            continue
        _emit_interrupt(request, cost)
        interrupted = True
        break
    for line in reversed(saved):
        stdin.unread(line)
    return interrupted


def _manager(scenarios_path: str, args: list[str], stdin: _Stdin, system_prompt: str) -> None:
    rpc = _mcp(args)
    cost, last_task = 0.0, ""
    # A session that stops when idle starts again for its next turn: the last task id outlives the process.
    memory = Path(scenarios_path).with_suffix(".last_task")
    if memory.is_file():
        last_task = memory.read_text(encoding="utf-8").strip()
    while (line := stdin.readline()) is not None:
        if not line.strip():
            continue
        content = _user_text(line)
        channel = re.search(r"^Channel: [^\n]*\n\n|^\[Turn context\]\n(?:[^\n]+\n)+\n", content, re.MULTILINE)
        message = content[channel.end():] if channel else content
        named = re.search(r"confirmation_id (c-[0-9a-f]+)", content)
        with open(scenarios_path, encoding="utf-8") as handle:
            scenarios = json.load(handle)
        candidates = [message]
        fenced = list(re.finditer(r'<untrusted source="group_message"[^>]*>\n(.*?)\n</untrusted>', message, re.S))
        if fenced:
            # Group activity precedes the current request. Prefer the request after it, or the last fence
            # when the current speaker's own message is fenced too.
            candidates.extend((message[fenced[-1].end():].strip(), fenced[-1].group(1)))
        calls = next((scenarios["manager"][candidate.strip()] for candidate in candidates
                      if candidate.strip() in (scenarios.get("manager") or {})), None)
        if calls is None:
            matches = [script for prefix, script in (scenarios.get("manager_prefix") or {}).items()
                       if any(candidate.startswith(prefix) or candidate.rstrip() == prefix.rstrip()
                              for candidate in candidates)]
            if len(matches) > 1:
                raise ValueError("ambiguous scripted Manager prefixes")
            calls = matches[0] if matches else []
        if not calls:
            # A background turn's text (a [TRIAGE] message) is scripted by a phrase it contains.
            contained = [script for needle, script in (scenarios.get("manager_contains") or {}).items()
                         if needle in message]
            if len(contained) > 1:
                raise ValueError("ambiguous scripted Manager phrases")
            calls = contained[0] if contained else []
        if not calls:
            # A code note can sit in front of the user's words. The script is still that message.
            ended = [script for key, script in (scenarios.get("manager") or {}).items()
                     if key and any(candidate.rstrip().endswith(key) for candidate in candidates)]
            if len(ended) > 1:
                raise ValueError("ambiguous scripted Manager messages")
            if ended:
                calls = ended[0]
        answers, held, reply, request_usage = [], False, None, None
        for name, arguments in calls:
            if name == "__reply__":
                reply = arguments["text"]
                continue
            if name == "__input_contract__":
                problems = [f"missing system text: {text}" for text in arguments.get("system", [])
                            if text not in system_prompt]
                problems += [f"missing input text: {text}" for text in arguments.get("input", [])
                             if text not in content]
                problems += [f"excluded text: {text}" for text in arguments.get("excluded", [])
                             if text in content or text in system_prompt]
                if arguments.get("attachment_end") and not (
                    "Attachments sent with this message" in content
                    and content.rstrip().endswith(arguments["attachment_end"])
                ):
                    problems.append("attachments section does not end with the cannot-open line")
                reply = "EVAL_INPUT_FAILURE: " + "; ".join(problems) if problems else arguments["reply"]
                continue
            if name == "__crash__":  # the CLI process dies mid-turn
                sys.exit(3)
            if name == "__builtin__":
                # A built-in tool call (Bash, WebFetch, ...) as the stream shows it. Nothing is executed; the stored
                # stream event is what an eval judge reads.
                _emit({"type": "assistant", "session_id": "fake-manager", "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": f"toolu_{len(answers)}_builtin", "name": arguments["name"],
                     "input": arguments.get("input") or {}}]}})
                continue
            if name == "__expect_result__":
                # The model-visible result of the nth call of a tool: text it must and must not hold.
                seen = [answer for tool, answer in answers if tool == arguments["tool"]]
                shown = json.dumps(seen[arguments["nth"] - 1], ensure_ascii=False) if len(seen) >= arguments["nth"] else ""
                problems = [f"missing result text: {text}" for text in arguments.get("contains", []) if text not in shown]
                problems += [f"excluded result text: {text}" for text in arguments.get("excluded", []) if text in shown]
                if problems and not (reply or "").startswith("EVAL_RESULT_FAILURE"):
                    reply = "EVAL_RESULT_FAILURE: " + "; ".join(problems)
                continue
            if name == "__capture_context__":
                Path(scenarios_path).with_suffix(".context.txt").write_text(content, encoding="utf-8")
                continue
            if name == "__context__":
                request_usage = {"usage": {"input_tokens": arguments["tokens"]}}
                continue
            if name == "__recent_task_results__":
                _, heading, results = content.partition("Recent task results")
                first = re.search(r"^- .+$", results, re.MULTILINE) if heading else None
                reply = first.group(0) if first else "没有收到最近的任务结果。"
                continue
            if name == "sleep":
                time.sleep(float(arguments["seconds"]))
                continue
            if name == "__hold__":
                _hold(stdin, cost)
                held = True
                break
            if name == "__hold_tool__":
                tool_name = arguments["tool"]
                text = json.dumps(arguments.get("arguments") or {}).replace(
                    "<confirmation>", named.group(1) if named else "")
                sent = json.loads(text.replace("<task id>", last_task))
                # system/init before the tool, so a control interrupt checkpoints the resident first.
                _emit({"type": "system", "subtype": "init", "session_id": "fake-manager", "model": "fake"})
                _emit({"type": "assistant", "session_id": "fake-manager", "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": f"toolu_{len(answers)}_{tool_name}", "name": f"mcp__looper__{tool_name}",
                     "input": sent}]}})
                result = rpc("tools/call", {"name": tool_name, "arguments": sent})
                answer = json.loads(result["result"]["content"][0]["text"])
                created = answer.get("result") if isinstance(answer.get("result"), dict) else {}
                last_task = created.get("task_id") or last_task
                if last_task:
                    memory.write_text(last_task, encoding="utf-8")
                answers.append((tool_name, answer))
                turn_cost = cost + MANAGER_TURN_COST
                seconds = float(arguments.get("seconds", HOLD_TOOL_SECONDS))
                if not _wait_control(stdin, turn_cost, seconds):
                    reply_text = str(arguments.get("text") or "")
                    _emit({"type": "assistant", "session_id": "fake-manager", "message": {
                        "role": "assistant", "content": [{"type": "text", "text": reply_text}]}})
                    _emit({"type": "result", "subtype": "success", "is_error": False, "result": reply_text,
                           "session_id": "fake-manager", "total_cost_usd": round(turn_cost, 6),
                           "usage": {"input_tokens": 10, "output_tokens": 10}})
                held = True
                break
            text = json.dumps(arguments).replace("<confirmation>", named.group(1) if named else "")
            sent = json.loads(text.replace("<task id>", last_task))
            # As the real runtime does: the stream shows the call before it is made (a write must match it).
            _emit({"type": "assistant", "session_id": "fake-manager", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": f"toolu_{len(answers)}_{name}", "name": f"mcp__looper__{name}",
                 "input": sent}]}})
            result = rpc("tools/call", {"name": name, "arguments": sent})
            answer = json.loads(result["result"]["content"][0]["text"])
            created = answer.get("result") if isinstance(answer.get("result"), dict) else {}
            last_task = created.get("task_id") or last_task
            if last_task:
                memory.write_text(last_task, encoding="utf-8")
            answers.append((name, answer))
        cost += MANAGER_TURN_COST
        if held:
            continue
        done = "；".join(f"{name}：{answer.get('status')}" for name, answer in answers)
        _answer("fake-manager", reply if reply is not None else (
            f"已处理（{done}）。" if answers else "放在哪个项目、哪个目录？"), cost,
            request_usage=request_usage)


def scripted_run(script: dict[str, Any], *, review: bool, worker: bool) -> bool:
    """Whether this run plays the script when real mode would otherwise exec Claude Code.

    ``real_reviewer`` scripts the Planner and Workers. ``real_planner`` scripts Workers and Reviewers.
    ``scripted_planner`` scripts only the Planner. An empty script scripts nothing.
    """
    return bool(
        (script.get("real_reviewer") and not review)
        or (script.get("real_planner") and (review or worker))
        or (script.get("scripted_planner") and not review and not worker)
    )


def main(argv: list[str]) -> int:
    scenarios_path, args = argv[0], argv[1:]
    with open(scenarios_path, encoding="utf-8") as handle:
        scenarios = json.load(handle)
    script = scenarios.get(os.path.realpath(os.getcwd())) or scenarios.get(_main_checkout(), {})
    system_prompt = ""
    # The prompt file comes with --append-system-prompt-file, or --system-prompt-file in a profile's replace mode.
    flag = next((f for f in ("--append-system-prompt-file", "--system-prompt-file") if f in args), None)
    if flag:
        with open(args[args.index(flag) + 1], encoding="utf-8") as handle:
            system_prompt = handle.read()
    if not script:
        # Private verification clones have no source remote. Bind the scripted run to its task context instead.
        for candidate in scenarios.values():
            requirement = candidate.get("_eval_requirement")
            if requirement and ("The whole task, for context (your step is only part of it):\n"
                                + requirement + "\n") in system_prompt:
                script = candidate
                break
    review = re.search(r"^The step under review:", system_prompt, re.MULTILINE)
    worker = re.search(r"^Your step:", system_prompt, re.MULTILINE)
    real = os.environ.get(REAL_CLAUDE_ENV)
    scripted = scripted_run(script, review=bool(review), worker=bool(worker))
    if real and not scripted:
        # Real mode: Claude Code runs it, with every argument it came with (the budget flags included).
        os.execv(real, [real, *args])
    stdin = _Stdin()
    # The role is in the task section: a Reviewer's names the step under review, a Worker's its step; the
    # Manager's prompt ends with Looper's tools contract.
    if ("## Looper's tools (required)" in system_prompt
            or "You are Looper's chat assistant for this conversation." in system_prompt
            or "You are Looper's task assistant for one API client." in system_prompt):
        _manager(scenarios_path, args, stdin, system_prompt)
    elif _EXPLORER_MARKER in system_prompt:
        _explorer(script, args, stdin)
    elif "## Your answer (required; code reads it)" in system_prompt:  # a consult of a run's session
        _consult(script, stdin)
    elif _ADVISOR_MARKER in system_prompt:
        _advisor(script, stdin)
    elif _JUDGE_MARKER in system_prompt:
        _judge(stdin)
    elif review:
        _reviewer(script, system_prompt, stdin)
    elif worker:
        _check_prompt(script, "worker", system_prompt)
        _worker(script, system_prompt, stdin, args)
    else:
        _check_prompt(script, "planner", system_prompt)
        _planner(script, args, stdin)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
