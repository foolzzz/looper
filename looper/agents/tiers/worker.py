"""Worker tier: isolated task execution.

Each Worker runs through its runtime, in its own process or a hosted session. The WorkerPool manages lifecycle, concurrency, and result
collection, reporting back to the Planner via the Bus. A run starts once
fewer Workers (or Reviewers) run in its task than the task's limit
(``agent_settings.load_task_limit``, read each time it checks); until then it
waits, and it checks again whenever a run ends or a limit changes
(``recheck``). Runs of different tasks never wait for each other.

A Worker's or Reviewer's system prompt is the harness (its project's Worker
harness, else the default in Settings), its role prompt (the ``worker`` or
``reviewer`` row), the task's project background and knowledge index, the
task section (the step, with the task it belongs to) and the code-owned
report contract, last (``system_prompt``). The first user turn on stdin
carries only what other agents produced: the reports of the steps this one
depends on, or the Worker's report under review. Each run reads its row, the
Settings defaults (model, effort, environment), the Agent Profile its task or
its task's Planner chose for it (for its step, or the rest of the task), its project's knowledge (the
documents' directories are mounted with ``--add-dir``), the catalog items
installed for its role, globally or in its project (each plugin and generated
skill plugin a ``--plugin-dir``) and its project's execution settings
(``project_execution``: the model and ``--max-budget-usd``) as it starts.

A run whose dispatch names a role its task's Planner defined (``task_role``,
``task_roles.TaskRole``) runs as that version of the role: its working style
and role prompt in place of the harness's working style and the row's role
prompt, the boundaries after the task section (``system_prompt.build_role_prompt``),
and the role's profile under the task's own choice
(``agent_settings.Layer.TASK_ROLE``); its kind's row, installs and contract
otherwise. Every run records how its report or verdict read
(``RunOutcome``, ``metadata.outcome``).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum, StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..acp_guards import AcpFallbackError
from ..awake_clock import SleepAwareDeadline, awake_monotonic
from ..supervisor import RECANCEL_SEC, cancel_tasks
from .. import file_io
from .. import fallback_policy
from ..agent_settings import AgentSettings, AgentType, Launch, Layer, fallback_settings, load_agent_settings, load_task_limit
from ..bus import MessageBus
from ..claude_cli import ClaudeRunRecorder, RecordNotResumable, TurnBlocked, budget_error, ended_by, prompt_block
from .. import account_pool
from .. import admission, attempts, cost_guard, cost_dispatch, failures, host_admission, no_progress, outbound_hook, proc_tree, reported_files, vault
from .. import git_jail, git_safe, ref_links
from ...db import tasks as db_tasks
from ...db import memory_lesson_injection as db_lesson_injection
from .. import memory_lesson_injection as lesson_injection
from ..memory_model import format_id
from .. import keeper, kept_dirs, output_gate
from .. import research, worker_interruption
from .. import worker_confinement
from ..keeper.client import KeeperGone
from ..keeper.protocol import ErrorCode, KeeperError
from ..kept_run import (AdoptFailure, AdoptOutcome, AdoptResult, AttachError, DetachKind, DetachOutcome,
                        KeptRun, KeptRunState, KeeperLost, KeeperSettings, RunHold)
from ..ops.vault import run_section
from ..ops import subagents as subagent_ops
from ..run_usage import run_usage
from ..knowledge import documents_label, load_knowledge
from ..operator_notes import notes_note
from ..project_execution import ProjectExecution
from ..verification_writes import VerificationWrites
from ..library import items_label, load_installed
from ..log_redaction import redact
from ..runtimes import ADAPTERS, RoomPush, RunChannel, RuntimeAdapter, RuntimeUnsupported, room_push, waits_without_turns
from ..runtimes.channel import DeliveryResult, RunHandle, RunStartError
from ..runtimes.codex import CodexRuntime
from ..runtimes.cursor_agent import CONTINUATION_PROMPT, CursorChannel, cursor_failure, retry_event, retry_stderr
from ..runtimes.omp import safe_error
from ..runtimes.per_turn import STDERR_DRAIN_SEC, stderr_tail
from ..runtimes.api.tools import RoomTurnTools
from ..task_roles import TaskRole, run_role
from ..room import MemberKind, RoomDelivery, RoomDeliveryState, RoomInput, Seat, room_section, run_seat, run_session_dir
from ..message import (
    AgentAddress,
    MessageEnvelope,
    MessageType,
    planner_address,
    worker_address,
)
from . import journal
from ..drain import DrainState
from ..system_prompt import (
    work_contract,
    build_role_prompt,
    build_system_prompt,
    is_recommended,
    review_task_section,
    review_contract,
    work_task_section,
)

if TYPE_CHECKING:
    from ..process_confinement import ConfinementError
    from ..room import Seat
    from ..system_prompt import SystemPrompt
    from ..runtimes.runner.turn import TurnLimits

from ...db import activity as db_activity
from ...db import llm_records as db_llm_records
from ...db import role_configs as db_role_configs
from ...db import projects as db_projects
from ...db import step_attempts as db_step_attempts

logger = logging.getLogger(__name__)

DEFAULT_RUN_TIMEOUT_SEC = 86400
# Readiness and runtime acceptance share this budget. The Planner leaves an extra
# half second for the pool's WORKER_INPUT_RESULT acknowledgement on the local bus.
WORKER_INPUT_DELIVERY_TIMEOUT = 4.5
KEPT_DETACH_BUDGET_SEC = 8.0  # leave time for other shutdown work within the server's deadline
PROCESS_STORM_MAX_DESCENDANTS = proc_tree.DEFAULT_MAX_DESCENDANTS
PROCESS_STORM_CHECK_INTERVAL_SEC = 5.0

_REAL_TIME_MODULE = time
_REAL_TIME_MONOTONIC = time.monotonic


def _awake_monotonic() -> float:
    """Awake-only monotonic clock, preserving tests that monkeypatch ``worker.time`` or ``worker.time.monotonic``."""
    if time is not _REAL_TIME_MODULE or time.monotonic is not _REAL_TIME_MONOTONIC:
        return time.monotonic()
    return awake_monotonic()


class _ProcessStormError(RuntimeError):
    """Raised when a Worker subprocess tree exceeds the process storm circuit breaker."""

    def __init__(self, pid: int, count: int, limit: int) -> None:
        self.pid = pid
        self.count = count
        self.limit = limit
        super().__init__(
            f"process_storm: worker process pid={pid} spawned {count} descendants (limit {limit})"
        )


class _NoProgressLoopError(RuntimeError):
    """Raised when a Worker enters a deterministic no-progress tool loop."""

    def __init__(self, tripped: no_progress.NoProgressTripped) -> None:
        self.tripped = tripped
        super().__init__(f"no_progress_loop: {tripped.summary}")


_SESSION_RESUME_ERROR_RE = re.compile(
    r"(?:"
    r"session\s+not\s+found|"
    r"no\s+conversation\s+found|"
    r"conversation\s+not\s+found|"
    r"session\s+does\s+not\s+exist|"
    r"no\s+such\s+session|"
    r"thread\s+not\s+found|"
    r"cannot\s+resume|"
    r"failed\s+to\s+resume|"
    r"unable\s+to\s+resume|"
    r"resume\s+failed|"
    r"invalid\s+session|"
    r"unknown\s+session|"
    r"corrupt(?:ed)?\s+session|"
    r"session[\s_-]+corrupt(?:ed)?|"
    r"account[\s_-]+rotated"
    r")",
    re.IGNORECASE,
)

_UNRESUMABLE_FAILURE_CAUSES = frozenset({
    "login",
    "rate_limit",
    "account_rotated",
    "session_corrupt",
    "profile",
})


def _is_session_resume_error(text: str | None) -> bool:
    return bool(text) and bool(_SESSION_RESUME_ERROR_RE.search(text))


def _normalize_workspace(path: str | Path | None) -> str | None:
    if path is None:
        return None
    text = str(path).strip()
    if not text:
        return None
    return os.path.normpath(text)


def resolve_rework_resume_session(
    previous_attempts: Sequence[Mapping[str, Any]],
    *,
    runtime_type: str,
    profile_id: str | None,
    workspace_dir: str | Path,
    resume_args_fn: Callable[[str], Sequence[str]] | None,
) -> str | None:
    """Return the immediately preceding attempt's ``session_id`` when it is safe to warm-resume on rework.

    Returns ``None`` unless the immediately preceding attempt ran in the same ``workspace_dir``
    with the same ``runtime_type`` and ``profile_id``, recorded a non-empty ``session_id``, did
    not end due to account rotation or session corruption, and ``resume_args_fn`` accepts it.
    """
    if not previous_attempts or not runtime_type or not profile_id or resume_args_fn is None:
        return None
    target_workspace = _normalize_workspace(workspace_dir)
    if target_workspace is None:
        return None

    # Pick the immediately preceding attempt: highest numeric attempt if present, else last entry.
    if all(isinstance(entry.get("attempt"), int) and not isinstance(entry.get("attempt"), bool)
           for entry in previous_attempts):
        prev = max(previous_attempts, key=lambda entry: int(entry["attempt"]))
    else:
        prev = previous_attempts[-1]

    metadata = prev.get("metadata") if isinstance(prev.get("metadata"), Mapping) else {}
    profile_meta = metadata.get("profile") or metadata.get("agent")
    if not isinstance(profile_meta, Mapping):
        profile_meta = {}
    runtime_meta = profile_meta.get("runtime")
    if not isinstance(runtime_meta, Mapping):
        runtime_meta = {}

    raw_session = prev.get("session_id") or metadata.get("session_id")
    if not isinstance(raw_session, str) or not raw_session.strip():
        return None
    session_id = raw_session.strip()

    prev_workspace = _normalize_workspace(
        prev.get("workspace_dir") or prev.get("cwd") or metadata.get("workspace_dir") or metadata.get("cwd")
    )
    if prev_workspace != target_workspace:
        return None

    prev_runtime = prev.get("runtime_type") or metadata.get("runtime_type") or runtime_meta.get("type")
    if prev_runtime != runtime_type:
        return None

    prev_profile = prev.get("profile_id") or metadata.get("profile_id") or profile_meta.get("id")
    if prev_profile != profile_id:
        return None

    # Refuse resume if the previous attempt rotated accounts or suffered session corruption.
    if (
        prev.get("account_rotated") is True
        or metadata.get("account_rotated") is True
        or prev.get("pool_account_rotated") is True
        or metadata.get("pool_account_rotated") is True
        or bool(metadata.get("provider_pool_failover"))
        or prev.get("session_corrupt") is True
        or metadata.get("session_corrupt") is True
    ):
        return None

    failure_meta = metadata.get("failure") if isinstance(metadata.get("failure"), Mapping) else {}
    failure_cause = prev.get("failure_cause") or failure_meta.get("cause")
    failure_kind = prev.get("failure_kind") or metadata.get("failure_kind")
    if failure_cause in _UNRESUMABLE_FAILURE_CAUSES or failure_kind in _UNRESUMABLE_FAILURE_CAUSES:
        return None
    if _is_session_resume_error(str(prev.get("error") or "")):
        return None

    try:
        args = resume_args_fn(session_id)
    except Exception:
        return None
    if not args:
        return None
    return session_id


def _is_dsh_acp_command(command: Sequence[str]) -> bool:
    """True when ``command`` launches ``dsh --profile acp`` (which rejects CLI ``--resume`` flags)."""
    items = list(command)
    for idx in range(len(items) - 1):
        if items[idx] == "--profile" and items[idx + 1] == "acp":
            return True
    return False


def _apply_resume_args(command: list[str], resume_args: Sequence[str], *, runtime_type: str) -> list[str]:
    """Attach ``resume_args`` to a one-off runtime command cleanly for ``runtime_type``."""
    args = list(resume_args)
    if not args:
        return list(command)
    if runtime_type == "dsh" and _is_dsh_acp_command(command):
        # DSH ACP uses JSON-RPC ``session/resume`` inside ``DshAcpChannel``; its CLI rejects ``--resume``.
        return list(command)
    if runtime_type == "codex" and command and command[-1] == "-":
        base = [part for part in command[:-1] if part != "--ephemeral"]
        return [*base, *args, "-"]
    return [*command, *args]


def _build_rework_resume_prompt(payload: Mapping[str, Any], base_prompt: str) -> str:
    """Prepend a concise rework-delta preface when continuing the previous attempt's session."""
    attempt = int(payload.get("attempt") or 2)
    feedback = [str(item).strip() for item in (payload.get("feedback") or []) if str(item).strip()]
    lines = [
        f"[Looper rework resume — attempt {attempt}]",
        "You are continuing your previous session for this step in the same workspace.",
        "Focus on addressing the rework feedback below without redoing already-valid work, "
        "then end with the required JSON status report.",
    ]
    if feedback:
        lines.append("")
        lines.append("Rework feedback:")
        for item in feedback:
            lines.append(f"- {item}")
    lines.append("")
    lines.append(base_prompt)
    return "\n".join(lines)


def room_input(launch: Launch, *, is_verify: bool) -> RoomInput:
    """Match the room guidance to this run's deliveries and waiting contract."""
    if room_push(launch) is RoomPush.NONE:
        return RoomInput.PULL
    if not is_verify and waits_without_turns(launch.runtime):
        return RoomInput.PUSHED_WAITS
    return RoomInput.PUSHED


# The Worker's role prompt when the ``worker`` config row has none; serve
# seeds it as the row's recommended prompt. It describes the role only: the
# working principles are the harness before it, and the report format is the
# code-owned contract after it.
DEFAULT_SYSTEM_PROMPT = """\
You are a Worker in Looper, a system of Claude Code agents that carries out a
user's task. A Planner splits the task into steps and decides what happens
after each result. Each step runs in a fresh Claude Code session like this
one, and this one carries out one step.

- You own the step's result: make the changes it asks for, in its working
  directory, until it meets its acceptance criteria.
- Build on what the steps before it produced, and leave the parts of the
  task that belong to other steps to them.
- When the step cannot be done as written, do what can be done and report
  what is missing, rather than working around the step.
"""

# The Reviewer's role prompt when the ``reviewer`` config row has none; serve
# seeds it as the row's recommended prompt. The verdict format is the
# code-owned contract after it.
REVIEWER_SYSTEM_PROMPT = """\
You are a Reviewer in Looper, a system of Claude Code agents that carries out a
user's task. A Planner splits the task into steps; a Worker has carried out
one of them, and this fresh Claude Code session checks it independently
before the Planner accepts it.

- Judge the result, not the report: the Worker's report says what it believes
  it did; check the files and the behaviour in the working directory yourself.
- Hold the work to every acceptance criterion and to what the step asked;
  report what is missing or wrong, not matters of taste.
- Make each finding specific enough to fix on a retry: what is wrong, where,
  and what the criterion expects.
"""

# Each run's role prompt when its config row has none.
_DEFAULT_ROLE_PROMPTS = {AgentType.WORKER: DEFAULT_SYSTEM_PROMPT, AgentType.REVIEWER: REVIEWER_SYSTEM_PROMPT}


@dataclass(frozen=True)
class WorkerSettings:
    """A ``worker`` or ``reviewer`` agent config, read for every run (its agent settings are read with its
    project, ``load_agent_settings``)."""

    timeout_seconds: int  # 0 for no limit
    max_turns: int  # 0 for no limit
    system_prompt: str  # the role prompt
    recommended: bool = True  # whether it is the recommended one (default_prompt)


async def _load_settings(agent: AgentType = AgentType.WORKER) -> WorkerSettings:
    """Read ``agent``'s config row for one run, so a dashboard edit applies to the next step.

    Without a readable row a run may take 86400 s, has no turn limit and uses
    the default role prompt; an empty role prompt also falls back to it.
    """
    try:
        config = await db_role_configs.get_config(agent.value)
    except Exception:
        logger.warning("cannot read the %s agent config; using defaults", agent.value, exc_info=True)
        config = None
    default_prompt = _DEFAULT_ROLE_PROMPTS[agent].strip()
    if config is None:
        return WorkerSettings(DEFAULT_RUN_TIMEOUT_SEC, 0, default_prompt)
    system_prompt = str(config.get("system_prompt") or "").strip() or default_prompt
    return WorkerSettings(
        timeout_seconds=int(config.get("timeout_seconds") or 0),
        max_turns=int(config.get("max_turns") or 0),
        system_prompt=system_prompt,
        recommended=is_recommended(system_prompt, str(config.get("default_prompt") or "") or default_prompt),
    )


def _display_command(command: list[str]) -> str:
    """The command for the activity timeline, with the isolation settings shown by their size."""
    shown = list(command)
    if "--settings" in shown:
        at = shown.index("--settings") + 1
        shown[at] = f"<{len(shown[at])} chars>"
    return " ".join(shown)


@dataclass
class _ReportDiagnostics:
    repaired: bool = False
    error: json.JSONDecodeError | None = None


def extract_report(text: str, key: str, *, diagnostics: _ReportDiagnostics | None = None) -> dict[str, Any] | None:
    """Return the last top-level JSON object in ``text`` that has ``key``.

    Handles nested objects and markdown fences, which a flat regex cannot.
    Only invalid backslash escapes are repaired; valid escape pairs are consumed
    together so their second backslash is never mistaken for a stray one.
    """
    decoder = json.JSONDecoder()
    found: dict[str, Any] | None = None
    i = text.find("{")
    while i != -1:
        repaired = False
        try:
            obj, end = decoder.raw_decode(text, i)
        except json.JSONDecodeError as error:
            fence = text.find("```", i)
            candidate = text[i:fence if fence != -1 else len(text)]
            if diagnostics is not None and re.search(rf'(?:\{{|,)\s*"{re.escape(key)}"', candidate):
                diagnostics.error = error
            if error.msg not in ("Invalid \\escape", "Invalid \\uXXXX escape"):
                i = text.find("{", i + 1)
                continue
            insertions: list[int] = []

            def escape(match: re.Match[str]) -> str:
                if len(match[0]) != 1:
                    return match[0]
                insertions.append(match.start() + len(insertions))
                return "\\\\"

            escaped = re.sub(r'\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})?', escape, text[i:])
            try:
                obj, end = decoder.raw_decode(escaped)
            except json.JSONDecodeError:
                i = text.find("{", i + 1)
                continue
            # Resume in the original text, skipping nested objects in this report.
            end = i + end - sum(at < end for at in insertions)
            repaired = True
        if isinstance(obj, dict) and key in obj:
            found = obj
            if diagnostics is not None:
                diagnostics.repaired = repaired
        i = text.find("{", end)
    return found


class RunOutcome(str, Enum):
    """How a Worker's or Reviewer's run ended, as ``run_outcome`` reads it; kept in its record."""

    COMPLETED = "completed"  # the report says completed and matches the files
    REPORTED_FAILED = "reported_failed"  # the report says failed
    FILES_MISMATCH = "files_mismatch"  # a completed report the files do not bear out
    PASSED = "passed"  # the verdict passes the step
    NOT_PASSED = "not_passed"  # the verdict does not
    CONTRACT = "contract"  # no report or verdict, or one that does not read: a contract violation
    RUN_FAILED = "run_failed"  # the run itself did not succeed (no result, an error, a cap)


def run_outcome(result_event: dict[str, Any] | None, judged: dict[str, Any], *, is_verify: bool,
                diagnostics: _ReportDiagnostics | None = None) -> RunOutcome:
    """How a run whose ``result_event`` ``judge_result`` judged ``judged`` ended, read the same way."""
    if result_event is None or result_event.get("is_error") or result_event.get("subtype") != "success":
        return RunOutcome.RUN_FAILED
    text = str(result_event.get("result") or "")
    if is_verify:
        verdict = extract_report(text, "passed", diagnostics=diagnostics)
        if verdict is None or not isinstance(verdict.get("passed"), bool):
            return RunOutcome.CONTRACT
        return RunOutcome.PASSED if judged.get("passed") else RunOutcome.NOT_PASSED
    report = extract_report(text, "status", diagnostics=diagnostics)
    if report is None or report.get("status") not in ("completed", "failed") \
            or not isinstance(report.get("changed_files", {}), dict) or not isinstance(report.get("deleted_files", []),
                                                                                  list):
        return RunOutcome.CONTRACT
    if report["status"] == "failed":
        return RunOutcome.REPORTED_FAILED
    return RunOutcome.COMPLETED if judged.get("status") == "completed" else RunOutcome.FILES_MISMATCH


# A step's run that did not start: its task took in outside content, the outbound review is on, and its runtime has no
# tool hook (the outbound-review RFC, D13).
REVIEW_UNSUPPORTED_RUNTIME = "review_unsupported_runtime"


def _work_failed(error: str, **extra: Any) -> dict[str, Any]:
    return {"status": "failed", "error": error, "summary": extra.pop("summary", error), **extra}


def _verify_failed(finding: str) -> dict[str, Any]:
    return {"passed": False, "findings": [finding], "summary": finding}


def _with_refusal_code(result: dict[str, Any], code: str) -> dict[str, Any]:
    """``result`` of a run that ended on its own failure because a fallback was refused: the typed code joins the
    failure text (error, summary, first finding), so the run-end record says why no fallback started."""
    note = f" [{code}]"
    changed = dict(result)
    for key in ("error", "summary"):
        if isinstance(changed.get(key), str) and note not in changed[key]:
            changed[key] += note
    findings = changed.get("findings")
    if isinstance(findings, list) and findings and isinstance(findings[0], str) and note not in findings[0]:
        changed["findings"] = [findings[0] + note, *findings[1:]]
    return changed


def _severity_verdict(verdict: dict[str, Any]) -> dict[str, Any]:
    if "passed" not in verdict:
        verdict = {**verdict, **_verify_failed(str(verdict.get("error") or "Reviewer run failed"))}
    findings = verdict.get("findings") or []
    if not isinstance(findings, list):
        findings = [findings]
    verdict["findings"] = [
        {"severity": item.get("severity") if item.get("severity") in ("blocking", "suggestion") else "blocking",
         "where": str(item.get("where") or "unknown"), "text": str(item.get("text") or "")}
        if isinstance(item, dict) else {"severity": "blocking", "where": "unknown", "text": str(item)}
        for item in findings
    ]
    if verdict.get("passed") and any(item["severity"] == "blocking" for item in verdict["findings"]):
        verdict["passed"], verdict["inconsistent"] = False, True
    return verdict


def _git_head(work_dir: str | Path) -> str | None:
    try:
        result = git_safe.run(work_dir, "rev-parse", "HEAD", capture_output=True, text=True, timeout=10)
        return result.stdout.strip() if result.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):  # including a repository git_safe refuses
        return None


_REF_PROBLEMS = {
    "ref_symlink": ("holds a symbolic link at", "Replace it with a real file or directory"),
    "ref_hardlink": ("holds a hard-linked file at", "Replace it with a copy of its own"),
    "ref_symref_target": ("holds a symbolic ref Looper does not accept at", "Point it at a branch or remove it"),
    "repository_extension": ("is configured with a repository format extension or value Looper does not accept:",
                             "Remove it from the repository's configuration or give it an accepted value"),
}


_WARNINGS_SHOWN = 2


def _git_dir_warning(warnings: Sequence[ref_links.Finding]) -> str:
    """The one warning for a step that runs although its git directory holds what ``ref_links`` warns about."""
    said = []
    for item in warnings[:_WARNINGS_SHOWN]:
        found, fix = _REF_PROBLEMS[item.kind.value]
        if item.kind is ref_links.Kind.SYMREF_TARGET:
            found = "holds a symbolic ref that points outside the branches at"
        said.append(f"its git directory {found} {item.path}. {fix}.")
    if len(warnings) > _WARNINGS_SHOWN:
        said.append(f"More such places: {len(warnings) - _WARNINGS_SHOWN}.")
    return "Warning: Looper ran git anyway in the work directory: " + " ".join(said)


def _has_git_marker(work_dir: str | Path) -> bool:
    here = Path(work_dir).resolve()
    return any(os.path.lexists(place / ".git") for place in (here, *here.parents))


async def _git_dir_refusal(work_dir: str | Path, warnings: list[ref_links.Finding] | None = None) -> str | None:
    """The full walk at the start and end of a step: why ``work_dir``'s git directory is refused (``REF_REASONS``),
    else None; what the walk only warns about is added to ``warnings``. Any other outcome of the check is left to the
    git commands themselves. A directory with no ``.git`` at or above it starts no process."""
    try:
        if not await asyncio.to_thread(_has_git_marker, work_dir):
            return None
        inspection = await git_safe.check_repository_async(work_dir)
        if warnings is not None and inspection is not None:
            warnings.extend(inspection.warnings)
    except git_safe.RepositoryRefused as exc:
        if exc.reason in git_safe.REF_REASONS:
            if exc.cause is None:
                found, fix = _REF_PROBLEMS[exc.reason]
                problem = f"{found} {exc.path}. {fix}"
            else:
                why, fix = git_safe.UNCHECKED_DETAILS[exc.cause]
                problem = f"could not be accepted at {exc.path}: {why}. To fix it, {fix}"
            return f"Looper does not run git in the work directory: its git directory {problem}, then retry."
    except Exception:
        logger.warning("could not check the work directory's git directory", exc_info=True)
    return None


WAITING_CHECK_SECONDS = (30, 1800)
WAITING_FOR_MAX_CHARS = 300


@dataclass(frozen=True)
class WaitingReport:
    waiting_for: str
    check_after_seconds: int


def waiting_report(result_event: Mapping[str, Any]) -> WaitingReport | str | None:
    """Read a successful waiting report, its validation error, or None for another result."""
    if result_event.get("is_error") or result_event.get("subtype") != "success":
        return None
    report = extract_report(str(result_event.get("result") or ""), "status")
    if report is None or report.get("status") != "waiting":
        return None
    seconds = report.get("check_after_seconds")
    if not isinstance(seconds, int) or isinstance(seconds, bool) \
            or not WAITING_CHECK_SECONDS[0] <= seconds <= WAITING_CHECK_SECONDS[1]:
        return "check_after_seconds must be an integer from 30 to 1800"
    subject = report.get("waiting_for")
    if not isinstance(subject, str) or not subject.strip() or len(subject) > WAITING_FOR_MAX_CHARS:
        return "waiting_for must be a short text (at most 300 characters)"
    return WaitingReport(subject, seconds)


async def _waiting_sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


def judge_result(
    result_event: dict[str, Any] | None,
    *,
    work_dir: Path,
    is_verify: bool,
    started_at: datetime | None = None,
    runtime_label: str = "Claude Code",
    runtime_type: str | None = None,
    failure_detail: str | None = None,
    severity: bool = False,
    lesson_ids: Collection[int] = (),
) -> dict[str, Any]:
    """Judge the ordinary report, retaining only references this run received.

    A malformed optional reference never turns an otherwise useful report into
    a task failure. The delivered injection remains the authority for accounting.
    """
    outcome = _judge_result(result_event, work_dir=work_dir, is_verify=is_verify,
                            started_at=started_at, runtime_label=runtime_label, runtime_type=runtime_type,
                            failure_detail=failure_detail, severity=severity)
    if lesson_ids:
        report = (extract_report(str((result_event or {}).get("result") or ""),
                                 "passed" if is_verify else "status") or {}) if (
            result_event and result_event.get("subtype") == "success" and not result_event.get("is_error")) else {}
        refs = lesson_injection.parse_references(report, lesson_ids)
        outcome.update(lessons_used=[format_id(i) for i in refs.used],
                       lessons_wrong=[format_id(i) for i in refs.wrong])
        if refs.invalid or refs.conflicts:
            outcome["lesson_reference_diagnostics"] = {
                "invalid": list(refs.invalid), "conflicts": [format_id(i) for i in refs.conflicts]}
    return outcome


def _judge_result(
    result_event: dict[str, Any] | None,
    *,
    work_dir: Path,
    is_verify: bool,
    started_at: datetime | None = None,
    runtime_label: str = "Claude Code",
    runtime_type: str | None = None,
    failure_detail: str | None = None,
    severity: bool = False,
) -> dict[str, Any]:
    """Decide a step's outcome from Claude's stream-json ``result`` event.

    Fails closed: the run must succeed, the final message must carry the JSON
    report, and a "completed" work report must match the files: on disk, in
    another worktree of the work directory's repository, or in a commit made
    since ``started_at``, the run's start (``reported_files``). It may run git,
    so the pool calls it off the event loop.
    """
    failed = (lambda text: _severity_verdict(_verify_failed(text))) if is_verify and severity else (
        _verify_failed if is_verify else _work_failed)
    if result_event is None:
        return failed(f"{runtime_label} run did not succeed: {failure_detail}"[:500] if failure_detail else
                      f"{runtime_label} ended without a result event")
    if result_event.get("is_error") or result_event.get("subtype") != "success":
        subtype = result_event.get("subtype") or "error"
        subject = "turn" if runtime_type == "claude-code" else "run"
        return failed(budget_error(result_event) or (f"{runtime_label} {subject} did not succeed: {failure_detail}"[:500]
                      if failure_detail else f"{runtime_label} run did not succeed ({subtype})"))
    text = str(result_event.get("result") or "")
    diagnostics = _ReportDiagnostics()
    report = extract_report(text, "passed" if is_verify else "status", diagnostics=diagnostics)
    if report is None:
        subject = "Reviewer" if is_verify else "Worker"
        kind = "verdict" if is_verify else "status report"
        if diagnostics.error is not None:
            error = diagnostics.error
            message = (f"{subject} ended with a JSON {kind} that does not parse: {error.msg} "
                       f"(line {error.lineno} column {error.colno})")
        else:
            message = f"{subject} did not end with the JSON {kind}"
        # Keep the tail of what the Worker said so the failure can be diagnosed.
        return failed(message) if is_verify else _work_failed(message, final_message=text[-500:])
    if is_verify:
        verdict = report
        if not isinstance(verdict.get("passed"), bool):
            return failed("Reviewer did not end with the JSON verdict")
        findings = verdict.get("findings", [])
        outcome = {
            "passed": verdict["passed"],
            "findings": findings if isinstance(findings, list) or severity else [str(findings)],
            "summary": str(verdict.get("summary") or ""),
            "learnings": journal.reported_learnings(verdict.get("learnings")),
        }
        return _severity_verdict(outcome) if severity else outcome

    status = report.get("status")
    changed = report.get("changed_files", {})
    deleted = report.get("deleted_files", [])
    summary = str(report.get("summary") or "")
    if status == "waiting":
        return _work_failed(f"the Worker ended while waiting for: {str(report.get('waiting_for') or '')[:200]}")
    if status not in ("completed", "failed"):
        return _work_failed(f"Worker reported an unknown status {status!r}")
    if not isinstance(changed, dict) or not isinstance(deleted, list):
        return _work_failed("Worker report has malformed changed_files or deleted_files")
    learnings = journal.reported_learnings(report.get("learnings"))
    if status == "failed":
        return _work_failed(summary or "Worker reported failure", summary=summary, changed_files=changed,
                            learnings=learnings)

    files = reported_files.check(list(changed), deleted, work_dir=work_dir, since=started_at)
    missing, still_present = files.missing(deleted=False), files.missing(deleted=True)
    if missing or still_present:
        problems = []
        if missing:
            problems.append(f"changed files not found: {', '.join(reported_files.prompt_name(p) for p in missing)}")
        if still_present:
            problems.append(f"deleted files still present: {', '.join(reported_files.prompt_name(p) for p in still_present)}")
        looked = f" ({files.looked})" if files.looked else ""
        return _work_failed("Worker report does not match the files: " + "; ".join(problems) + looked)
    return {
        "status": "completed",
        "changed_files": changed,
        "deleted_files": deleted,
        "summary": summary,
        "learnings": learnings,
        **({"found_elsewhere": elsewhere} if (elsewhere := files.elsewhere()) else {}),
    }


@dataclass
class WorkerConfig:
    claude_bin: str = "claude"
    sandbox: str = "workspace-write"
    max_descendants: int | None = PROCESS_STORM_MAX_DESCENDANTS
    storm_check_interval: float = PROCESS_STORM_CHECK_INTERVAL_SEC
    no_progress_max_identical_calls: int | None = no_progress.DEFAULT_MAX_IDENTICAL_CALLS
    no_progress_max_identical_errors: int | None = no_progress.DEFAULT_MAX_IDENTICAL_ERRORS


# Seconds between deliveries: urgent (addressed or interface) uses 50ms micro-batching;
# background non-urgent reminders use 5s throttling.
REMINDER_INTERVAL_SEC = 5.0
BACKGROUND_REMINDER_INTERVAL_SEC = REMINDER_INTERVAL_SEC
ADDRESSED_INTERVAL_SEC = 0.05
DIRECT_PUSH_COALESCE_SEC = ADDRESSED_INTERVAL_SEC
REMINDER_PREFIX = "looper-reminder-"
ADOPT_WINDOW_SECONDS = 300


ROOM_ITEM_TIMEOUT_SEC = 30.0


@dataclass
class _SteeredDelivery:
    delivery: RoomDelivery
    observed: bool = False
    acceptance: DeliveryResult = DeliveryResult.UNKNOWN
    armed: bool = False
    fallback: asyncio.Task | None = None


@dataclass
class _Reminders:
    """A running agent's room deliveries (``WorkerPool.remind``)."""

    pending: bool = False
    notified: int = 0
    next_delivery: Callable[[int], Awaitable[RoomDelivery | None]] | None = None
    confirm: Callable[[int], Awaitable[None]] | None = None
    receipt: RoomPush = RoomPush.USER_TURN
    receipt_fallback: bool = True
    steered: dict[int, _SteeredDelivery] = field(default_factory=dict)
    receipts_closed: bool = False
    through: int = 0
    confirmed: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    retry: asyncio.Task | None = None
    uuids: dict[str, int] = field(default_factory=dict)  # delivery uuid → cumulative cursor
    last_at: float = float("-inf")
    tools_running: int = 0  # its tool calls that have no result yet
    waiting: bool = False
    sent: int = 0


def delivery_uuid(through: int) -> str:
    return f"{REMINDER_PREFIX}{uuid.uuid4().hex[:12]}-{through}"


def uuid_through(value: object) -> int | None:
    found = re.fullmatch(r"looper-reminder-[0-9a-f]{12}-(\d+)", value) if isinstance(value, str) else None
    return int(found[1]) if found else None


def answers_only_reminders(result_event: dict[str, Any], reminders: Collection[str]) -> bool:
    """Whether the user messages a turn answers (``user_message_uuids``) are all room reminders."""
    answered = result_event.get("user_message_uuids") or []
    return bool(answered) and bool(reminders) and all(u in reminders for u in answered)


def _file_stderr_tail(path: Path) -> str:
    with path.open("rb") as stream:
        stream.seek(max(0, os.fstat(stream.fileno()).st_size - 4_000))
        return stream.read(4_000).decode("utf-8", errors="replace")


class ProcessRun:
    """One runtime process, with its channel and process-tree cleanup owned together."""

    def __init__(self, runtime: RuntimeAdapter, command: list[str], *, launch: Launch,
                 cwd: str | Path, session_dir: Path | None, label: str, prompt_file: Path | None = None,
                 max_turns: int = 0, runtime_root: Path | None = None, task_budget_usd: float | None = None,
                 project_id: str | None = None, confinement_host: worker_confinement.Host | None = None,
                 resume_session_id: str | None = None) -> None:
        self._runtime_root, self._task_budget_usd = runtime_root, task_budget_usd
        self._project_id = project_id
        self._confinement_host = confinement_host
        self._runtime, self._command, self._launch = runtime, command, launch
        self._cwd, self._session_dir, self._label = cwd, session_dir, label
        self._agy_dir = Path(command[command.index("--gemini-dir") + 1]) if runtime.type == "agy" else None
        self._prompt_file, self._max_turns = prompt_file, max_turns
        self._resume_session_id = resume_session_id
        self.process: asyncio.subprocess.Process | None = None
        self._channel: RunChannel | None = None
        self._ended = False
        self._acp_policy = None
        self.launch_record: dict[str, Any] = {}

    @property
    def command(self) -> list[str]:
        if self._runtime.type == "acp":
            from ..runtimes.acp import record_command

            return record_command(self._command)
        return self._command

    @property
    def pid(self) -> int | None:
        return self.process.pid if self.process is not None else None

    @property
    def channel(self) -> RunChannel:
        assert self._channel is not None
        return self._channel

    async def _prepare_confinement(self, command: list[str], environment: dict[str, str]) -> worker_confinement.LaunchPlan:
        confined = await worker_confinement.prepare(
            command, host=self._confinement_host, runtime_root=self._runtime_root, project_id=self._project_id,
            cwd=self._cwd, launch=self._launch, env=environment,
            prompt_file=self._prompt_file, session_dir=self._session_dir)
        if confined.record:
            self.launch_record["process_confinement"] = confined.record
        return confined

    async def launch(self) -> None:
        command = self._command
        if self._runtime.type == "acp":
            from ..acp_reviewer_settings import read, check_pairing
            from ..process_confinement import ConfinementError, ConfinementReason
            from ..runtimes.acp_policy import prepare_policy, PolicyError, PolicyReason

            if self._launch.max_budget_usd is not None or self._task_budget_usd is not None:
                detail = "acp_reviewer cannot enforce run or task budget caps; remove the cap or choose another runtime"
                self.launch_record = {"acp_write_policy": {"reason": "budget_cap_unsupported", "detail": detail}}
                raise RunStartError(detail)
            try:
                config = await read()
                check_pairing(config, self._launch.profile.provider, self._launch.model, self._launch.effort,
                              profile_effort=self._launch.profile.effort)
                if config != self._launch.acp_reviewer:
                    raise ValueError("acp_reviewer settings changed before launch; retry the review")
                self._launch._check_binding()
                vault_config, vault_problem = await vault.load_any()
                if vault_problem:
                    raise ValueError(f"acp_reviewer cannot protect the knowledge vault: {vault_problem}")
                command = list(config.command)
                confined = await self._prepare_confinement(command, self._launch.environment())
                rules = worker_confinement.acp_rules(confined)
                self._acp_policy = await prepare_policy(config.command, cwd=self._cwd,
                    inspect_roots=(*self._launch.read_dirs, *config.inspect_roots), config_dir=config.config_dir,
                    runtime_root=self._runtime_root, vault=vault_config.path if vault_config else None,
                    **({"process_rules": rules} if rules else {}))
                # Under obs-srv there is no vault directory to protect: say so in the record, not an empty set.
                self.launch_record["acp_write_policy"] = {**self._acp_policy.record,
                                                          **vault.local_protection_note(vault_config)}
                command = self._acp_policy.wrap()
                environment = self._acp_policy.environment(confined.environment)
            except ConfinementError:
                raise
            except PolicyError as exc:
                self.launch_record["acp_write_policy"] = {**exc.record, **vault.local_protection_note(vault_config)}
                if (exc.reason is PolicyReason.WRITE_POLICY_UNAVAILABLE
                        and self.launch_record.get("process_confinement", {}).get("mode") == "enforced"):
                    raise ConfinementError(ConfinementReason.PREFLIGHT_FAILED, str(exc)) from exc
                raise
            except (ValueError, RuntimeUnsupported) as exc:
                self.launch_record["acp_write_policy"] = {"reason": "settings_refused", "detail": str(exc)}
                raise RunStartError(str(exc)) from exc
            except Exception as exc:
                detail = f"acp_reviewer settings unavailable: {type(exc).__name__}"
                self.launch_record["acp_write_policy"] = {"reason": "settings_unavailable", "detail": detail}
                raise RunStartError(detail) from exc
        try:
            if self._runtime.type != "acp":
                confined = await self._prepare_confinement(command, self._launch.environment())
                command = confined.argv
                environment = confined.environment
            # Give Agy a file descriptor, so even stderr written before ACP starts is kept without filling a pipe.
            with contextlib.ExitStack() as stack:
                stderr = (stack.enter_context(await file_io.run((self._agy_dir / "stderr.log").open, "xb"))
                          if self._agy_dir is not None else asyncio.subprocess.PIPE)
                self.process = await proc_tree.spawn(
                    *command, cwd=self._cwd, env=environment,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=stderr)
        except OSError as exc:
            if self.launch_record.get("process_confinement", {}).get("mode") == "enforced":
                from ..process_confinement import ConfinementError, ConfinementReason

                raise ConfinementError(ConfinementReason.SANDBOX_UNAVAILABLE, str(exc)) from exc
            raise RunStartError(str(exc)) from exc
        try:
            channel_kwargs: dict[str, Any] = {
                "launch": self._launch,
                "cwd": self._cwd,
                "session_dir": self._agy_dir or self._session_dir,
                "prompt_file": self._prompt_file,
                "max_turns": self._max_turns,
            }
            if self._resume_session_id is not None and _is_dsh_acp_command(self._command):
                channel_kwargs["resume_session_id"] = self._resume_session_id
            self._channel = self._runtime.run_channel(self.process, **channel_kwargs)
        except BaseException:
            await self.end()
            raise

    async def end(self) -> None:
        if not self._ended:
            self._ended = True
            try:
                if self._runtime.type == "codex" and self._channel is not None and callable(getattr(self._channel, "interrupt", None)):
                    try:
                        await self._channel.interrupt()
                    except Exception:
                        logger.warning("%s graceful Codex turn/interrupt failed", self._label, exc_info=True)
                if self._runtime.type == "acp" and self._channel is not None:
                    try:
                        self._channel.end_input()
                    except Exception:
                        logger.warning("%s could not close ACP input", self._label, exc_info=True)
                if self.process is not None:
                    await proc_tree.end(self.process, label=self._label)
            finally:
                if self._acp_policy is not None:
                    self._acp_policy.cleanup()

    async def wait(self) -> int:
        assert self.process is not None
        await self.process.wait()
        return self.process.returncode or 0

    async def error_output(self) -> str:
        assert self.process is not None
        if self._agy_dir is not None:
            return await file_io.run(_file_stderr_tail, self._agy_dir / "stderr.log")
        return await stderr_tail(self.process.stderr, STDERR_DRAIN_SEC)

    def dropped_input(self) -> list[str]:
        dropped = getattr(self._channel, "dropped_input", None)
        return dropped() if dropped is not None else []


@dataclass
class WorkerProcess:
    """Tracks a single Worker or Reviewer run."""

    worker_id: str
    task_id: str
    plan_id: str
    process: asyncio.subprocess.Process | None = None
    handle: RunHandle | None = None
    status: str = "pending"  # "pending" (waiting for room in its task) | "running" | "completed" | "failed"
    result: dict[str, Any] | None = None
    role: AgentType = AgentType.WORKER  # or REVIEWER
    parent_task_id: str = ""  # the task whose step this is (task_id is the step's)
    step: str = ""  # the Planner's label for the step
    instruction: str = ""
    project_id: str | None = None  # its task's project, once read (the overview shows it there)
    since: datetime = field(default_factory=lambda: datetime.now(timezone.utc))  # when it began to wait, then to run
    keepable: bool = False  # a keeper holds this run across a control-plane restart
    task_role: dict[str, Any] | None = None  # the role its dispatch names (``task_roles.run_role``); None: built-in
    runtime_id: str | None = None
    runtime_type: str | None = None


class ConsumeStart(StrEnum):
    NEW = "new"
    ADOPTED = "adopted"


class _QuotaWaitExpired(RuntimeError):
    pass


class _HostWaitExpired(RuntimeError):
    """A background run's bounded host-admission wait ended; carries the typed host reason."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"the host stayed overloaded ({reason})")
        self.reason = reason


@dataclass
class RunContext:
    worker_id: str
    parent_task_id: str
    step_id: str | None
    work_dir: str
    prompt: str
    is_verify: bool
    launch: Launch
    runtime: RuntimeAdapter
    seat: Seat | None
    run_timeout: float
    started_at: datetime
    hosted: bool
    command: list[str]
    # Preparation already constructs the handle and prompt; keep their ownership unchanged.
    handle: RunHandle | None = None
    system_prompt: SystemPrompt | None = None
    model_events: int = 0
    fallback_reason: str | None = None
    severity: bool = False
    head: str | None = None
    verification: dict[str, Any] | None = None
    verification_source: str | None = None
    verification_writes: VerificationWrites | None = None
    # The consult of the advisor its Planner took advice from for this attempt (``agent_spawns.id``): its record
    # names it, never the advice, which reaches it only in the Planner's feedback.
    advisor_consult: int | None = None
    attempt_id: int | None = None
    run_failure: attempts.RunFailure | None = None
    outcome: RunOutcome = RunOutcome.RUN_FAILED
    lesson_block: lesson_injection.LessonBlock = lesson_injection.EMPTY_BLOCK
    lesson_injection_id: int | None = None
    lesson_delivered: bool = False
    # The places of the git directory this step has already warned about.
    git_warnings: tuple[ref_links.Finding, ...] = ()
    hosted_confinement: dict[str, str] | None = None
    last_failure: failures.Failure | None = None
    last_record_id: int | None = None
    rework_resume_session_id: str | None = None
    rework_resume_mode: str | None = None
    rework_resume_failed: bool = False


@git_safe.cached_operation
def _verification_paths(work_dir: str) -> tuple[Path, list[str]]:
    root = git_safe.run(work_dir, "rev-parse", "--show-toplevel",
                        capture_output=True, check=True, timeout=5).stdout.decode().strip()
    paths = git_safe.run(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z",
                         capture_output=True, check=True, timeout=5).stdout
    return Path(root), sorted(set(os.fsdecode(p) for p in paths.split(b"\0") if p))


def _verification_gitlinks(root: Path) -> dict[str, bytes]:
    entries = git_safe.run(root, "ls-files", "--stage", "-z", capture_output=True, check=True, timeout=5).stdout
    return {os.fsdecode(name): metadata.split()[1] for entry in entries.split(b"\0") if entry
            for metadata, name in [entry.split(b"\t", 1)] if metadata.startswith(b"160000 ")}


@git_safe.cached_operation
def _verification_write_paths(work_dir: str) -> tuple[Path, list[str]]:
    root, paths = _verification_paths(work_dir)
    gitlinks = _verification_gitlinks(root)
    watched = []
    for name in paths:
        path = root / name
        if name in gitlinks and not path.is_symlink():
            if (path / ".git").exists():
                _, nested = _verification_write_paths(str(path))
                watched.extend(str(Path(name) / child) for child in nested)
        else:
            watched.append(name)
    return root, watched


@git_safe.cached_operation
def _verification_snapshot(work_dir: str) -> dict[str, Any]:
    def git(*args: str) -> subprocess.CompletedProcess:
        return git_safe.run(work_dir, *args, capture_output=True, timeout=5)

    try:
        if git("rev-parse", "--is-inside-work-tree").stdout.strip() != b"true":
            return {"git": False, "head": None, "status_sha256": None, "limitation": "report_only"}
        head, status = git("rev-parse", "--verify", "HEAD"), git("status", "--porcelain")
        if status.returncode:
            return {"git": True, "head": None, "status_sha256": None, "error": "git_status_unavailable"}
        root, paths = _verification_paths(work_dir)
        gitlinks = _verification_gitlinks(root)
        content = hashlib.sha256()
        for name in paths:
            path = root / name
            if any((root / parent).is_symlink() for parent in Path(name).parents):
                raise OSError("verification path crosses a symlink")
            content.update(os.fsencode(name) + b"\0")
            if name in gitlinks and not path.is_symlink():
                content.update(b"gitlink\0" + gitlinks[name])
                if (path / ".git").exists():
                    submodule = _verification_snapshot(str(path))
                    if submodule.get("error"):
                        raise OSError("cannot snapshot verification submodule")
                    content.update(json.dumps(submodule, sort_keys=True).encode())
            elif path.is_symlink():
                content.update(b"link\0" + hashlib.sha256(os.fsencode(os.readlink(path))).digest())
            elif path.is_file():
                content.update(str(path.stat().st_mode).encode() + b"\0")
                with path.open("rb") as source:
                    content.update(hashlib.file_digest(source, "sha256").digest())
            elif path.exists():
                raise OSError("unsupported verification path")
            else:
                content.update(b"missing")
        index = git("diff", "--cached", "--binary", "--no-ext-diff")
        if index.returncode:
            raise OSError("cannot read verification index")
        return {"git": True, "head": head.stdout.decode().strip() if head.returncode == 0 else None,
                "status_sha256": hashlib.sha256(status.stdout).hexdigest(),
                "content_sha256": content.hexdigest(), "index_sha256": hashlib.sha256(index.stdout).hexdigest()}
    except (OSError, subprocess.SubprocessError):
        return {"git": False, "head": None, "status_sha256": None, "error": "git_snapshot_unavailable"}


@git_safe.cached_operation
def _verification_baseline(work_dir: str, backup: Path) -> dict[str, Any]:
    """Keep the run's baseline on disk, including uncommitted work and the index."""
    manifest = backup / "baseline.json"
    current = _verification_snapshot(work_dir)
    if manifest.exists():
        before = json.loads(manifest.read_text())["snapshot"]
        return before if current == before else {**before, "error": "verification_baseline_changed"}
    if not current["git"] or current.get("error"):
        return current
    root, paths = _verification_paths(work_dir)
    backup.mkdir(parents=True, exist_ok=True)
    saved = []
    submodules = []
    gitlinks = _verification_gitlinks(root)
    for name in paths:
        source = root / name
        if name in gitlinks and not source.is_symlink() and (source / ".git").exists():
            nested = _verification_baseline(str(source), backup / "submodules" / name)
            if nested.get("error"):
                return {**current, "error": "git_snapshot_unavailable"}
            submodules.append(name)
        elif source.is_symlink() or source.is_file():
            target = backup / "files" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target, follow_symlinks=False)
            saved.append(name)
    index = Path(git_safe.run(root, "rev-parse", "--path-format=absolute", "--git-path", "index",
                              check=True, capture_output=True, timeout=5).stdout.decode().strip())
    if index.exists():
        shutil.copy2(index, backup / "index")
    ref = git_safe.run(root, "symbolic-ref", "-q", "HEAD", capture_output=True, timeout=5).stdout.decode().strip()
    if _verification_snapshot(work_dir) != current:
        return {**current, "error": "verification_baseline_changed"}
    manifest.write_text(json.dumps({"snapshot": current, "paths": saved, "ref": ref,
                                    "submodules": submodules,
                                    "subdir": str(Path(work_dir).resolve().relative_to(root.resolve()))}))
    return current


@git_safe.cached_operation
def _restore_verification(work_dir: str, backup: Path, *, detached: bool = False) -> bool:
    """Undo only the verifier's changes; preserve the developer's dirty files and staging."""
    try:
        before = json.loads((backup / "baseline.json").read_text())
        root, paths = _verification_paths(work_dir)
        expected = Path(work_dir).resolve()
        if not detached:
            for _ in Path(before.get("subdir", ".")).parts:
                expected = expected.parent
        if root.resolve() != expected:
            return False  # A deleted .git must not redirect rollback into an enclosing repository.
        saved = set(before["paths"])
        for name in sorted(set(paths) | saved, reverse=True):
            path = root / name
            for parent in reversed(Path(name).parents):
                ancestor = root / parent
                if ancestor.is_symlink():
                    ancestor.unlink()
            if path.is_symlink() or path.is_file():
                path.unlink()
        for name in before["paths"]:
            target = root / name
            if target.is_dir():
                target.rmdir()
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(backup / "files" / name, target, follow_symlinks=False)
        def git(*args: str) -> bytes:
            return git_safe.run(root, *args, check=True, capture_output=True, timeout=5).stdout
        ref, head = "" if detached else before["ref"], before["snapshot"]["head"]
        if ref:
            git("symbolic-ref", "HEAD", ref)
        if head is not None:
            git("update-ref", *([ref, head] if ref else ["--no-deref", "HEAD", head]))
        elif ref:
            git("update-ref", "-d", ref)
        index = Path(git("rev-parse", "--path-format=absolute", "--git-path", "index").decode().strip())
        if (backup / "index").exists():
            shutil.copy2(backup / "index", index)
        else:
            index.unlink(missing_ok=True)
        for name in before.get("submodules", []):
            if not _restore_verification(str(root / name), backup / "submodules" / name, detached=detached):
                return False
        return _verification_snapshot(work_dir) == before["snapshot"]
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        logger.exception("cannot restore verification baseline")
        return False


@git_safe.cached_operation
def _verification_checkout(work_dir: str, backup: Path, runtime_paths: Collection[str] = ()) -> str:
    """Seed a private Git checkout with the source's staged, unstaged and untracked files.

    Objects and refs are private, with no remote pointing back to the developer's repository.
    """
    root, _ = _verification_paths(work_dir)
    tree = backup / "checkout"
    ready = backup / "checkout-ready"
    if not ready.exists():
        shutil.rmtree(backup, ignore_errors=True)
        seed = backup / "seed"
        snapshot = _verification_baseline(work_dir, seed)
        if snapshot.get("error") or not snapshot["git"]:
            raise OSError(snapshot.get("error") or "git_snapshot_unavailable")

        def clone(source: Path, target: Path, saved: Path) -> None:
            # Copy even uncommitted index objects, without hardlinks or inherited alternates.
            git_safe.check_repository(source)  # the clone reads the source: refuse a layout that could run its code
            target.parent.mkdir(parents=True, exist_ok=True)  # the clone may write only the target itself
            git_safe.run(None, "clone", "--no-hardlinks", "--dissociate", "--no-checkout", "--",
                         str(source), str(target), check=True, capture_output=True, timeout=30)
            git_safe.run(target, "remote", "remove", "origin", check=True, capture_output=True, timeout=5)
            manifest = json.loads((saved / "baseline.json").read_text())
            for name in manifest.get("submodules", []):
                clone(source / name, target / name, saved / "submodules" / name)

        clone(root, tree, seed)
        if not _restore_verification(str(tree), seed, detached=True):
            raise OSError("cannot seed verification checkout")

        def relocate_links(source: Path, target: Path, saved: Path) -> None:
            manifest = json.loads((saved / "baseline.json").read_text())
            for name in manifest["paths"]:
                path = target / name
                if path.is_symlink():
                    try:
                        destination = (source / name).resolve().relative_to(root.resolve())
                    except (ValueError, RuntimeError) as exc:
                        raise OSError("verification symlink leaves the source repository") from exc
                    # Resolve chains in the source, then point only into the private tree.
                    path.unlink()
                    path.symlink_to(os.path.relpath(tree / destination, path.parent))
                    # The seed is readable too: its backup links must not point at the developer tree.
                    seed_link = saved / "files" / name
                    seed_link.unlink()
                    seed_link.symlink_to(os.path.relpath(tree / destination, seed_link.parent))
            for name in manifest.get("submodules", []):
                relocate_links(source / name, target / name, saved / "submodules" / name)

        relocate_links(root, tree, seed)
        copied = _copy_verification_runtime(Path(work_dir), tree / Path(work_dir).resolve().relative_to(root.resolve()),
                                            runtime_paths, repository_roots=(root, tree))
        (backup / "runtime-paths.json").write_text(json.dumps(copied))
        ready.touch()
    return str(tree / Path(work_dir).resolve().relative_to(root.resolve()))


def _verification_repository_relocations(repository_roots: tuple[Path, Path]) -> dict[str, str]:
    """Map the developer's worktrees to the private checkout."""
    root, checkout = (path.resolve() for path in repository_roots)
    replacements = {str(root): str(checkout)}
    # A task worktree often links the main worktree's environment. Its editable
    # install names that main worktree, rather than the task directory.
    worktrees = git_safe.run(root, "worktree", "list", "--porcelain", "-z",
                             check=True, capture_output=True, text=True, timeout=5)
    for field in worktrees.stdout.split("\0"):
        if field.startswith("worktree "):
            path = field.removeprefix("worktree ")
            replacements[path] = replacements[str(Path(path).resolve())] = str(checkout)
    return replacements


def _relocate_verification_venv(source: Path, target: Path, repository_roots: tuple[Path, Path]) -> None:
    """Relocate entry points and editable imports before executing a copied environment."""
    replacements = _verification_repository_relocations(repository_roots)
    replacements.update({str(source.absolute()): str(target.absolute()), str(source.resolve()): str(target.absolute())})
    pattern = re.compile("(?:" + "|".join(re.escape(path) for path in sorted(replacements, key=len, reverse=True))
                         + r""")(?=/|[\s'"\\]|$)""")
    for path in target.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        raw = path.read_bytes()
        if b"\0" in raw:
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        relocated = pattern.sub(lambda match: replacements[match.group()], text)
        if relocated.startswith("#!" + str(target / "bin" / "python")):
            # The private path can exceed the kernel's shebang limit. Use the
            # same shell/Python wrapper as installers do for long entry points.
            shebang, _, body = relocated.partition("\n")
            relocated = ("#!/bin/sh\n'''exec' " + shlex.join(shlex.split(shebang[2:]))
                         + " \"$0\" \"$@\"\n' '''\n" + body)
        if relocated != text:
            mode = path.stat().st_mode
            path.chmod(mode | 0o200)
            try:
                path.write_bytes(relocated.encode("utf-8"))
            finally:
                path.chmod(mode)


def _copy_verification_runtime(source: Path, target: Path, paths: Collection[str], *,
                               repository_roots: tuple[Path, Path] | None = None) -> list[str]:
    """Copy declared local state, never exposing a writable link to the source.

    Explicit workspace links are copied; nested links stay relative to private
    copies of declared paths or checkout files. External file links become
    private read-only files; external directory links are reported and skipped.
    Repository metadata and special files are never runtime inputs.
    """
    copied = []
    source, target = source.resolve(), target.resolve()
    relocations = _verification_repository_relocations(repository_roots) if repository_roots and paths else {}
    declared = []
    for name in sorted(set(paths), key=lambda value: (len(Path(value).parts), value)):
        relative = Path(name)
        if relative.is_absolute() or not relative.parts or any(p in ("..", ".git") for p in relative.parts):
            raise OSError("invalid verification runtime path")
        # Covered children must not become relocation roots: an external venv
        # interpreter would otherwise be mapped back onto itself.
        if any(relative.is_relative_to(parent) for parent, _, _ in declared):
            continue
        declared.append((name, (source / relative).resolve(strict=True), target / relative))

    def copy(path: Path, destination: Path, boundary: Path, private: Path, ancestors: frozenset[Path]) -> None:
        resolved = path.resolve(strict=True)
        if ".git" in resolved.parts:
            raise OSError("verification runtime path crosses its declared tree")
        if path.suffix == ".pyc" and resolved.is_file():
            # Editable link trees outside the venv can cache same-size, same-mtime code from another worktree.
            return
        if path.is_symlink() and destination != private:
            # Prefer this copied tree, then other declarations, then checkout files.
            for origin, relocated_root in [(boundary, private), *[(origin, dest) for _, origin, dest in declared]]:
                if resolved.is_relative_to(origin):
                    relocated = relocated_root / resolved.relative_to(origin)
                    destination.symlink_to(os.path.relpath(relocated.resolve(), destination.parent.resolve()))
                    return
            for origin in sorted(relocations, key=len, reverse=True):
                if resolved.is_relative_to(origin):
                    relocated = Path(relocations[origin]) / resolved.relative_to(origin)
                    if relocated.exists():
                        destination.symlink_to(os.path.relpath(relocated.resolve(), destination.parent.resolve()))
                        return
            if not resolved.is_file():
                logger.warning("skipping verification runtime symlink outside declared paths: %s",
                               destination.relative_to(target))
                return
            # Venv interpreters commonly link outside the environment. Copy
            # their bytes below, preserving execution without exposing the source.
        if resolved in ancestors:
            raise OSError("verification runtime path crosses its declared tree")
        if resolved.is_dir():
            destination.mkdir()
            for child in sorted(resolved.iterdir()):
                if child.name == ".git":
                    raise OSError("verification runtime paths must not contain repository metadata")
                if child.name == "__pycache__" and child.is_dir():
                    # Relocated source links can match the old target's mtime and size.
                    # Recompile from private sources instead of accepting stale bytecode.
                    continue
                copy(child, destination / child.name, boundary, private, ancestors | {resolved})
            if (resolved / "pyvenv.cfg").is_file():
                _relocate_verification_venv(path, destination, repository_roots or (source, target))
        elif resolved.is_file():
            shutil.copy2(resolved, destination)
            destination.chmod(destination.stat().st_mode & ~0o222)
        else:
            raise OSError("verification runtime path is not a regular file or directory")

    for name, resolved, destination in declared:
        relative = Path(name)
        origin = source / relative
        if not origin.exists():
            raise OSError("declared verification runtime path is missing")
        if not destination.parent.resolve().is_relative_to(target.resolve()):
            raise OSError("verification runtime destination leaves the checkout")
        if os.path.lexists(destination):
            raise OSError("verification runtime path would replace repository files")
        destination.parent.mkdir(parents=True, exist_ok=True)
        copy(origin, destination, resolved if resolved.is_dir() else resolved.parent, destination, frozenset())
        copied.append(name)
    return copied


@dataclass(frozen=True)
class RunReply:
    target: AgentAddress
    correlation_id: str
    metadata: dict[str, Any]


def _task_step_log(task_id: str, step_id: str | None) -> str:
    return f" task={task_id} step={step_id}" if task_id else ""


class WorkerPool:
    """Manages a pool of Worker runs.

    Each Worker receives a WORK_ITEM or VERIFY_REQUEST, runs a Claude Code
    subprocess to do the work, and publishes the result back to the Planner.
    """

    def __init__(self, *, config: WorkerConfig, runtime_root: Path, drain: DrainState | None = None,
                 keeper: KeeperSettings | None = None, on_stale: Callable[[str], None] | None = None,
                 confinement_host: worker_confinement.Host | None = None) -> None:
        self._keeper, self._on_stale = keeper, on_stale
        self._candidates: dict[str, kept_dirs.Candidate] = {}
        self._candidate_locks: dict[str, asyncio.Lock] = {}
        self._candidates_at_start = self._adopted_at_start = 0
        self._finished_before_start = 0
        self._replayed_receipts_at_start = 0
        self._persisted_receipt_runs: list[str] = []
        self._ending_candidates: set[str] = set()
        self._ended_at_start: Counter[kept_dirs.Reason] = Counter()
        self._failed_after_start: Counter[AdoptFailure] = Counter()
        self._expiry_task: asyncio.Task | None = None
        self._drain = drain
        if drain is not None:
            drain.add_waker(self._wake_slot_waiters)
            drain.add_source(self.drain_waiting)
        self._config = config
        self._runtime_root = runtime_root
        self._confinement_host = confinement_host
        self._bus: MessageBus | None = None
        self._active: dict[str, WorkerProcess] = {}
        # worker id -> typed code of a cross-runtime fallback the operator's switch refused (see _fallback_profile)
        self._fallback_refused: dict[str, str] = {}
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        # The runs counted against their task's limit: worker id -> (role, task id).
        self._slots: dict[str, tuple[AgentType, str]] = {}
        # A task slot can precede account admission; no runtime needs draining yet.
        self._admission_waiting: set[str] = set()
        # Held to check a limit and take a place, so two runs cannot both take a task's last one.
        self._slot_lock = asyncio.Lock()
        # The runs waiting for a place, by (role, task id): woken to check again when a run of theirs ends, and all of
        # them when a limit changes.
        self._slot_waiters: dict[tuple[AgentType, str], set[asyncio.Future[None]]] = {}
        self._listener_task: asyncio.Task[Any] | None = None
        self._running = False
        self._workers_dir = runtime_root / ".local" / "workers"
        self._workers_dir.mkdir(parents=True, exist_ok=True)
        # The channel of each running worker, open until its result: more user turns go here.
        self._inputs: dict[str, RunChannel] = {}
        self._recorders: dict[str, ClaudeRunRecorder] = {}
        self._engine_runs: dict[str, dict[str, Any]] = {}
        # The Planner exposes a dispatched step before its run has an input channel.
        # Corrections in that window must wait for startup rather than look like a finished run.
        self._input_ready: dict[str, asyncio.Event] = {}
        # Once launch begins, shutdown must let its initial input finish before detaching.
        self._launching_kept: dict[str, tuple[KeptRun, asyncio.Event]] = {}
        self._detaching_kept = False
        self._input_deliveries: set[asyncio.Task[None]] = set()
        # The agent room's tools for the runs (``ops.room.RoomOps``); without them a run has no room.
        self.room_ops: Any = None
        # Each running Claude's room reminders: the one waiting for a tool call to run, the uuids written, when.
        self._reminders: dict[str, _Reminders] = {}

    @property
    def agent_id(self) -> str:
        return "worker-pool"

    @property
    def agent_address(self) -> AgentAddress:
        return AgentAddress(agent_type="worker", agent_id="worker-pool")

    async def start(self, bus: MessageBus) -> None:
        self._bus = bus
        self._running = True
        self._listener_task = asyncio.create_task(self._listen_loop())
        logger.info("worker pool started")

    async def stop(self) -> None:
        if self._expiry_task is not None:
            await cancel_tasks([self._expiry_task])
        for run_id in self._candidate_locks:
            await self.kill(run_id)
        self._running = False
        if self._listener_task:
            await cancel_tasks([self._listener_task], raise_errors=True)

        await cancel_tasks(list(self._input_deliveries))
        # A task cancelled inside KeptRun.end drops its active entry before this returns, and
        # that end may not have observed the exit. Retry only those runs. Another handle ends
        # once, inside the cancelled task; ending it again is a second stop.
        handles = [wp.handle for wp in self._active.values() if isinstance(wp.handle, KeptRun)]
        await cancel_tasks(list(self._tasks.values()), again_after=RECANCEL_SEC)
        self._tasks.clear()

        await asyncio.gather(*(handle.end() for handle in handles))
        self._active.clear()

    def is_healthy(self) -> bool:
        # A missing unrelated runtime must not restart the pool and cancel active runs.
        return self._running and self._listener_task is not None and not self._listener_task.done()

    def set_candidates(self, candidates: Collection[kept_dirs.Candidate]) -> None:
        self._candidates = {candidate.run_id: candidate for candidate in candidates}
        self._ending_candidates.clear()
        self._candidates_at_start = len(self._candidates)
        self._candidate_locks = {run_id: asyncio.Lock() for run_id in self._candidates}

    def record_replayed_receipt(self, count: int = 1) -> None:
        if count > 0:
            self._replayed_receipts_at_start += int(count)

    def keeper_status(self) -> dict | None:
        if self._keeper is None:
            return None
        return {"mode": "on", "attached": sum(isinstance(wp.handle, KeptRun)
                    and wp.handle.state is KeptRunState.ATTACHED for wp in self._active.values()),
                "candidates_at_start": self._candidates_at_start, "adopted_at_start": self._adopted_at_start,
                "pending": len(self._candidates),
                "ended_at_start": {reason.value: n for reason, n in self._ended_at_start.items()},
                "failed_after_start": {reason.value: n for reason, n in self._failed_after_start.items()},
                **({"finished_before_start": self._finished_before_start} if self._finished_before_start else {}),
                **({"replayed_receipts_at_start": self._replayed_receipts_at_start}
                   if self._replayed_receipts_at_start else {})}

    def holds_keeper(self, run_id: str) -> bool:
        wp = self._active.get(run_id)
        return wp is not None and getattr(wp.handle, "state", None) == KeptRunState.ATTACHED

    async def adopt(self, run_id: str, expect: RunHold) -> AdoptResult:
        lock = self._candidate_locks.get(run_id)
        if lock is None:
            return AdoptResult(AdoptOutcome.NOT_CANDIDATE)
        async with lock:
            return await self._adopt_candidate(run_id, expect)

    async def _adopt_candidate(self, run_id: str, expect: RunHold) -> AdoptResult:
        candidate = self._candidates.get(run_id)
        if candidate is None:
            return AdoptResult(AdoptOutcome.NOT_CANDIDATE)
        if run_id in self._ending_candidates:
            return AdoptResult(AdoptOutcome.END_PENDING)
        seat = None
        if candidate.grant is not None:
            data = candidate.grant["seat"]
            seat = Seat(**{**data, "kind": MemberKind(data["kind"])})
        result = await self.adopt_dir(candidate.run_dir, expect=expect, seat=seat)
        if result.outcome is AdoptOutcome.END_PENDING:
            self._ending_candidates.add(run_id)
            return result
        self._candidates.pop(run_id)
        if result.outcome is AdoptOutcome.ADOPTED:
            self._adopted_at_start += 1
            if self.room_ops is not None:
                self.room_ops.activate_run(run_id)
        else:
            if result.outcome is AdoptOutcome.FAILED and result.failure is not None:
                self._failed_after_start[result.failure] += 1
            if self.room_ops is not None:
                self.room_ops.revoke_run(run_id)
        return result

    def schedule_candidate_expiry(self) -> None:
        self._expiry_task = asyncio.create_task(self.expire_candidates())

    async def expire_candidates(self, *, window: float = ADOPT_WINDOW_SECONDS) -> None:
        await asyncio.sleep(window)
        while self._candidates:
            for run_id in list(self._candidates):
                async with self._candidate_locks[run_id]:
                    candidate = self._candidates.get(run_id)
                    if candidate is not None:
                        # Expired runs cannot become adoptable again after a partial cleanup.
                        self._ending_candidates.add(run_id)
                        try:
                            await self._end_candidate(candidate, kept_dirs.Reason.NOT_ADOPTED.value, resume=True)
                        except Exception:
                            logger.exception("could not end expired candidate run=%s; retrying in 5 s", run_id)
                            continue
                        self._candidates.pop(run_id)
                        self._ending_candidates.discard(run_id)
                        self._ended_at_start[kept_dirs.Reason.NOT_ADOPTED] += 1
            if self._candidates:
                await asyncio.sleep(5)

    async def _end_candidate(self, candidate: kept_dirs.Candidate, reason: str, *, resume: bool = False) -> None:
        if proc_tree.spawns_fenced():
            raise RuntimeError("the control plane is fenced; candidate left for its next owner")
        record = await asyncio.to_thread(kept_dirs.KeeperRecord.read, candidate.run_dir / keeper.STATE)
        if record is None:
            raise OSError("cannot identify the candidate keeper")
        if (self._keeper is not None and record.controller_epoch is not None
                and record.controller_epoch > self._keeper.epoch):
            raise RuntimeError("a newer control plane holds the candidate")
        await kept_dirs.end_keeper(record, candidate.run_dir)
        await db_llm_records.end_record_interrupted(candidate.record_id, reason)
        await self._end_room_run(candidate.run_id)
        if resume:
            assert self._bus is not None
            # Keep the identity files until publication succeeds so cleanup can be retried.
            await self._bus.publish(MessageEnvelope.create(
                source=self.agent_address, target=planner_address(candidate.hold.task_id),
                message_type=MessageType.TASK_RESUME, payload={"ended_run_id": candidate.run_id}))
        try:
            await asyncio.to_thread(shutil.rmtree, candidate.run_dir)
        except OSError:
            # Keeper, record and grant are closed; leftover files must not hold the step forever.
            logger.warning("ended candidate run=%s left files for the next startup sweep", candidate.run_id,
                           exc_info=True)
        logger.info("ended candidate run=%s reason=%s", candidate.run_id, reason)

    def fence_kept(self) -> None:
        if self._expiry_task is not None:
            self._expiry_task.cancel()
        for wp in self._active.values():
            if isinstance(wp.handle, KeptRun):
                wp.handle.fence()

    async def detach_kept(self, *, epoch: int, timeout: float = 3.0,
                          guarded: bool = False) -> dict[DetachKind, list[str]]:
        """Hand every clean kept run to the next controller (``KeptRun.detach``); the others are left to the caller.
        ``guarded``: the control plane is giving up its lock without a planned stop (a lock it can no longer confirm,
        or a restart out of a long degraded state): records are written only under ``KeptRun.detach``'s guard, and
        launches still starting are not waited for (the exit's own deadline bounds the whole step)."""
        def consume_exception(task: asyncio.Task[Any]) -> None:
            if not task.cancelled():
                task.exception()

        self._detaching_kept = True
        starting: list[tuple[str, asyncio.Task[bool]]] = []
        for wid, wp in list(self._active.items()):
            if not isinstance(wp.handle, KeptRun) or wid not in self._tasks:
                continue
            launching = self._launching_kept.get(wid)
            if launching is not None and launching[0] is wp.handle:
                ready = launching[1]
                if not ready.is_set():
                    starting.append((wid, asyncio.create_task(ready.wait())))
            elif wp.handle.state is KeptRunState.STARTING:
                # No launch has begun: cancellation leaves the persisted step for re-dispatch.
                self._tasks[wid].cancel()
        if guarded:
            for _, waiting in starting:
                waiting.cancel()  # only the wait: the launch goes on, and the next start ends the run it made
                waiting.add_done_callback(consume_exception)
        elif starting:
            # Bound the wait so a stuck launch never blocks hot-upgrade or shutdown indefinitely;
            # cancel only the wait task (not the launch itself), leaving any unfinished launch to the caller.
            _, pending = await asyncio.wait([waiting for _, waiting in starting], timeout=KEPT_DETACH_BUDGET_SEC)
            if pending:
                stuck = [wid for wid, waiting in starting if waiting in pending]
                logger.warning("detach launch wait timed out after %.1fs; skipping unfinished launch(es): %s",
                               KEPT_DETACH_BUDGET_SEC, ", ".join(stuck))
                for waiting in pending:
                    waiting.cancel()
                    waiting.add_done_callback(consume_exception)
        deadline = asyncio.get_running_loop().time() + KEPT_DETACH_BUDGET_SEC

        def remaining():
            return max(0, deadline - asyncio.get_running_loop().time())

        # A completed run can still be announcing its offline seat after its recorder has closed.
        runs = [(wid, wp.handle, self._tasks[wid], self._recorders.get(wid)) for wid, wp in self._active.items()
                if isinstance(wp.handle, KeptRun) and wp.handle.state is KeptRunState.ATTACHED
                and wid in self._tasks]

        detaching = [asyncio.create_task(handle.detach(epoch=epoch, timeout=timeout, guarded=guarded))
                     if recorder is not None else None for _, handle, _, recorder in runs]
        active = [task for task in detaching if task is not None]
        if active:
            _, pending = await asyncio.wait(active, timeout=remaining())
            for task in pending:
                task.cancel()
                task.add_done_callback(consume_exception)
        grouped: dict[DetachKind, list[str]] = {}
        detach_errors: list[str] = []
        cleanup = []
        for (wid, handle, task, recorder), detaching_task in zip(runs, detaching):
            if detaching_task is None:
                outcome = DetachOutcome(DetachKind.FINISHING)
            elif not detaching_task.done():
                logger.warning("detach budget expired run=%s state=%s", wid, handle.state)
                # The durable marker precedes transport cleanup; preserve a successful detach.
                outcome = DetachOutcome(DetachKind.DETACHED if handle.state is KeptRunState.DETACHED
                                        else DetachKind.BUSY)
            else:
                try:
                    outcome = detaching_task.result()
                except BaseException as exc:
                    logger.warning("could not detach run=%s: %s", wid, exc)
                    detach_errors.append(wid)
                    continue
            grouped.setdefault(outcome.kind, []).append(wid)
            if outcome.kind is DetachKind.DETACHED:
                recorder.detach()
                self._inputs.pop(wid, None)
                self._drop_reminders(wid)
                if ready := self._input_ready.pop(wid, None):
                    ready.set()
                task.cancel()
                task.add_done_callback(consume_exception)
                cleanup.append(task)
                logger.info("detach run=%s offset=%s", wid, outcome.consumed)
            elif outcome.kind is DetachKind.FINISHING:
                cleanup.append(task)
        cleanup = [task for task in cleanup if not task.done()]
        if cleanup:
            _, pending = await asyncio.wait(cleanup, timeout=min(timeout, remaining()))
            if pending:
                logger.warning("detach cleanup still pending runs=%d", len(pending))
        if not guarded and self._runtime_root is not None:
            other = {
                kind.value: run_ids
                for kind, run_ids in grouped.items()
                if kind not in (DetachKind.DETACHED, DetachKind.FINISHING)
            }
            if detach_errors:
                other["error"] = detach_errors
            kept_dirs.write_handoff(
                self._runtime_root,
                epoch=epoch,
                detached=grouped.get(DetachKind.DETACHED, ()),
                finishing=grouped.get(DetachKind.FINISHING, ()),
                other=other,
                persisted_receipts=list(self._persisted_receipt_runs),
            )
        logger.info("detach outcomes=%s", {kind.value: runs for kind, runs in grouped.items()})
        return grouped

    async def adopt_dir(self, run_dir: Path, *, expect: RunHold, seat: Seat | None = None) -> AdoptResult:
        """Resume a held run's consumer; callers must establish the step's hold first."""
        run_dir = Path(run_dir)
        manifest = await keeper.read_json_off_loop(run_dir / keeper.MANIFEST) or {}
        record_id, handle = manifest.get("record_id"), None
        run_id = run_dir.name
        try:
            if not manifest or manifest.get("run_id") != run_id:
                raise AttachError(AdoptFailure.FILES, "invalid run manifest")
            if (manifest.get("task_id"), manifest.get("step_id"), manifest.get("role")) != (
                    expect.task_id, expect.step_id, expect.role.value):
                raise AttachError(AdoptFailure.HOLD_MISMATCH, "the run does not match the held step")
            if manifest.get("verification") is not None:
                raise AttachError(AdoptFailure.PROTOCOL,
                                  "verification write monitoring cannot resume across a control-plane restart")
            if run_id in self._tasks or run_id in self._active:
                return AdoptResult(AdoptOutcome.FAILED, AdoptFailure.HOLD_MISMATCH, "the run is already attached")
            task_id, step_id, agent = expect.task_id, expect.step_id, expect.role
            started_at = datetime.fromisoformat(manifest["started_at"])
            if started_at.tzinfo is None or type(record_id) is not int or record_id <= 0:
                raise ValueError("invalid run start or record id")
            run_timeout = manifest["timeout_s"]
            if type(run_timeout) is not int or run_timeout < 0:
                raise ValueError("invalid run timeout")
            consume = manifest["consume"]
            command, work_dir = manifest["command"], manifest["work_dir"]
            reply_data = manifest["reply"]
            reply = RunReply(AgentAddress.from_dict(reply_data["target"]), reply_data["correlation_id"],
                             reply_data["metadata"])
            task_role = TaskRole.from_payload(manifest.get("task_role"))
            if manifest.get("task_role") is not None and (task_role is None or task_role.kind.agent is not agent):
                raise ValueError("invalid run task role")
            record = await db_llm_records.get_record(record_id, include_attempt_id=True)
            if record is None:
                raise RecordNotResumable(f"record {record_id} does not exist")
            try:
                # The kept child may have started on a fallback, rather than the current selection.
                profile_id = record["metadata"]["profile"]["id"]
                if not isinstance(profile_id, str) or not profile_id:
                    raise ValueError("the run has no recorded Agent Profile")
                project = await self._task_project(task_id, run_id)
                project_id = str((project or {}).get("id") or "") or None
                settings = await load_agent_settings(
                    agent, project_id, task_id, step_id=step_id,
                    profile_id=profile_id,
                    task_role=(task_role.key, task_role.version) if task_role is not None else None)
                launch = Launch(settings, role=agent, use_id=agent.value,
                                access=await research.access_for(task_id, agent))
                if settings.profile_error or (launch.runtime.type, launch.profile.provider.id, launch.model,
                                              launch.profile.runtime.launcher.value) != (
                        manifest["runtime_type"], consume["provider_id"], consume["model"], consume["launcher"]):
                    raise ValueError(settings.profile_error or "the run's consuming launch changed")
            except Exception as exc:
                raise AttachError(AdoptFailure.LAUNCH_CHANGED, str(exc)) from exc
            recorder = await ClaudeRunRecorder.resume(
                record_id, agent_id=run_id, task_id=task_id, command=command, cwd=work_dir,
                step_id=step_id, launch=launch, max_budget_usd=consume["max_budget_usd"])
            if self._keeper is None:
                raise AttachError(AdoptFailure.PROTOCOL, "keeper mode is off")
            handle = await KeptRun.attach(run_dir, runtime=launch.runtime, launch=launch, epoch=self._keeper.epoch,
                                          on_stale=self._on_stale or (lambda reason: None), label=f"worker {run_id}")
            recorder.track_pid(lambda: handle.pid)
            is_verify = agent is AgentType.REVIEWER
            if seat is None and self.room_ops is not None and manifest.get("room_seat"):
                seat = run_seat(manifest, is_verify=is_verify, run=run_id)
            ctx = RunContext(run_id, task_id, step_id, work_dir, "", is_verify, launch, launch.runtime, seat,
                             run_timeout, started_at, False, command,
                             severity=manifest.get("severity") is True, head=manifest.get("head"),
                             verification=manifest.get("verification"),
                             verification_source=manifest.get("verification_source"),
                             attempt_id=record.get("attempt_id"))
            lesson_id = manifest.get("lesson_injection_id") or (record.get("metadata") or {}).get("lesson_injection_id")
            if type(lesson_id) is int:
                delivery = await db_lesson_injection.get_injection(lesson_id)
                if delivery is not None and delivery["task_id"] == task_id and delivery["agent_kind"] == agent.value:
                    ctx.lesson_injection_id = lesson_id
                    ctx.lesson_block = delivery["block"]
                    ctx.lesson_delivered = delivery["state"] == "delivered"
                    if delivery["state"] == "prepared":
                        await db_lesson_injection.mark_uncertain(lesson_id)
            wp = WorkerProcess(worker_id=run_id, task_id=step_id, plan_id=manifest.get("plan_id") or "",
                               role=agent, parent_task_id=task_id, step=manifest.get("step_key") or "",
                               instruction=manifest.get("instruction") or "", task_role=run_role(manifest.get("task_role")),
                               status="running", since=started_at, keepable=True, handle=handle, project_id=project_id,
                               runtime_id=launch.profile.runtime.id, runtime_type=launch.profile.runtime.type)
            if seat is not None:
                reminders = self._room_reminders(task_id, seat)
                for line in (await file_io.read_text(run_dir / keeper.STDIN)).splitlines():
                    message = json.loads(line)
                    reminder_id = message.get("uuid")
                    if isinstance(reminder_id, str) and reminder_id.startswith(REMINDER_PREFIX):
                        reminders.uuids[reminder_id] = uuid_through(reminder_id) or 0
                        reminders.through = max(reminders.through, uuid_through(reminder_id) or 0)
                reminders.pending = True
                self._reminders[run_id] = reminders
            self._active[run_id] = wp
            self._slots[run_id] = (agent, task_id)
            await admission.register(launch.profile.provider.id, admission.Lane.RECOVERY, owner=run_id)
            self._input_ready[run_id] = asyncio.Event()
            task = asyncio.create_task(self._run_adopted(wp, ctx, handle, recorder, reply,
                                                        (record.get("metadata") or {}).get("fallback", [])))
            self._tasks[run_id] = task
            task.add_done_callback(lambda t: self._cleanup_worker(run_id))
            logger.info("adopt run=%s offset=%d", run_id, handle.replay_until)
            return AdoptResult(AdoptOutcome.ADOPTED)
        except AttachError as exc:
            failure, detail = exc.failure, str(exc)
        except RecordNotResumable as exc:
            failure, detail = AdoptFailure.RECORD_NOT_RUNNING, str(exc)
        except KeeperError as exc:
            if exc.code == ErrorCode.STALE_CONTROLLER:
                logger.warning("adopt run=%s refused: a newer control plane holds the run", run_id)
                return AdoptResult(AdoptOutcome.END_PENDING, AdoptFailure.PROTOCOL, str(exc))
            failure, detail = AdoptFailure.PROTOCOL, str(exc)
        except (KeeperGone, ConnectionError, OSError) as exc:
            failure, detail = AdoptFailure.KEEPER_UNREACHABLE, str(exc)
        except (KeyError, TypeError, ValueError) as exc:
            failure, detail = AdoptFailure.FILES, str(exc)
        except Exception as exc:
            failure, detail = AdoptFailure.PROTOCOL, str(exc)
        except BaseException:
            await self._discard_adoption(run_dir, handle, record_id, AdoptFailure.PROTOCOL)
            raise
        ended = await self._discard_adoption(run_dir, handle, record_id, failure)
        return AdoptResult(AdoptOutcome.FAILED if ended else AdoptOutcome.END_PENDING, failure, detail)

    async def _discard_adoption(self, run_dir: Path, handle: KeptRun | None,
                                record_id: int | None, failure: AdoptFailure) -> bool:
        if proc_tree.spawns_fenced():
            logger.warning("adopt run=%s cleanup skipped: the control plane is fenced", run_dir.name)
            return False
        try:
            if handle is not None:
                await handle.end()
            if await asyncio.to_thread(run_dir.exists):
                record = await asyncio.to_thread(kept_dirs.KeeperRecord.read, run_dir / keeper.STATE)
                if record is None:
                    record = await asyncio.to_thread(
                        kept_dirs._recover, run_dir, self._runtime_root / proc_tree.RECORDS_DIR)
                if record is None:
                    raise OSError("cannot identify the unadopted keeper")
                if (self._keeper is not None and record.controller_epoch is not None
                        and record.controller_epoch > self._keeper.epoch):
                    logger.warning("adopt run=%s cleanup skipped: a newer control plane holds the run", run_dir.name)
                    return False
                # end() may swallow a transport/liveness error; confirm the keeper and child ended.
                await kept_dirs.end_keeper(record, run_dir)
            if proc_tree.spawns_fenced():
                return False
            current = await asyncio.to_thread(kept_dirs.KeeperRecord.read, run_dir / keeper.STATE)
            if (self._keeper is not None and current is not None and current.controller_epoch is not None
                    and current.controller_epoch > self._keeper.epoch):
                return False
            if type(record_id) is int:
                await db_llm_records.end_record_interrupted(
                    record_id, f"the run could not be adopted after a restart: {failure.value}")
            await self._end_room_run(run_dir.name)
            if handle is not None:
                await asyncio.to_thread(handle.release)
            else:
                await asyncio.to_thread(shutil.rmtree, run_dir, ignore_errors=True)
            return True
        except Exception:
            # Preserve the detach marker and identity until expiry confirms all cleanup succeeded.
            logger.exception("could not end unadopted run=%s", run_dir.name)
            return False
        finally:
            self._cleanup_worker(run_dir.name)

    async def _run_adopted(self, wp: WorkerProcess, ctx: RunContext, handle: KeptRun,
                           recorder: ClaudeRunRecorder, reply: RunReply,
                           fallbacks: list[dict[str, str]]) -> None:
        async def run() -> dict:
            async with self._record_run(wp.worker_id, recorder):
                if self.room_ops is not None:
                    self.room_ops.bind_subagents(wp.worker_id, recorder, ctx.launch)
                try:
                    return await self._consume(ctx, handle, recorder, start=ConsumeStart.ADOPTED)
                except asyncio.TimeoutError:
                    ctx.run_failure = attempts.RunFailure.TIMEOUT
                    raise
                finally:
                    if not ctx.is_verify and handle.state is not KeptRunState.DETACHED:
                        await attempts.worker_finished(ctx.attempt_id, ctx.outcome, ctx.run_failure)

        try:
            await self._finish_run(wp, ctx.seat, reply, run, fallbacks=fallbacks, severity=ctx.severity)
        finally:
            await admission.release(wp.worker_id)

    async def _listen_loop(self) -> None:
        """Listen for work items addressed to any worker-* queue.

        The Planner publishes WORK_ITEM and VERIFY_REQUEST messages targeting
        specific worker IDs (e.g. worker-abc123). We listen on "worker-pool"
        as a catch-all, but also need to pick up messages to dynamically
        created worker IDs. The Bus auto-creates queues, so we subscribe
        once to a well-known pool queue and also sniff the bus for new
        worker-targeted messages via topic subscription.
        """
        assert self._bus is not None
        # The pool takes delivery of work sent to any worker-<id> address.
        self._bus.subscribe_topic(MessageType.WORK_ITEM, self._on_work_item_topic, consumes=True)
        self._bus.subscribe_topic(MessageType.VERIFY_REQUEST, self._on_verify_topic, consumes=True)
        self._bus.subscribe_topic(MessageType.WORKER_INPUT, self._on_worker_input_topic, consumes=True)
        self._bus.subscribe_topic(MessageType.KILL_WORK, self._on_kill_work_topic, consumes=True)

        try:
            async for envelope in self._bus.subscribe("worker-pool"):
                if not self._running:
                    break
                await self._dispatch(envelope)
        except asyncio.CancelledError:
            pass

    def _on_work_item_topic(self, envelope: MessageEnvelope) -> bool:
        if self._running and envelope.target.agent_type == "worker":
            asyncio.get_event_loop().create_task(self._dispatch(envelope))
            return True
        return False

    def _on_verify_topic(self, envelope: MessageEnvelope) -> bool:
        return self._on_work_item_topic(envelope)

    def _on_worker_input_topic(self, envelope: MessageEnvelope) -> bool:
        if not self._running:
            return False
        task = asyncio.get_event_loop().create_task(self._deliver_input(envelope))
        self._input_deliveries.add(task)
        task.add_done_callback(self._input_deliveries.discard)
        return True

    def _on_kill_work_topic(self, envelope: MessageEnvelope) -> bool:
        # Answered after the pool's stop too (which ended every run): a Planner that stops later gets its reply at
        # once instead of waiting it out.
        if envelope.target.agent_type != "worker":
            return False
        asyncio.get_event_loop().create_task(self._deliver_kill(envelope))
        return True

    async def _deliver_kill(self, envelope: MessageEnvelope) -> None:
        """Stop one running worker and tell the sender whether it was running."""
        assert self._bus is not None
        wp = self._active.get(envelope.target.agent_id)
        killed = await self.kill(envelope.target.agent_id)
        payload: dict[str, Any] = {"killed": killed}
        # Cancellation releases the active entry; retain its handle until the runner has ended and reported drops.
        if killed and wp is not None and wp.handle is not None and (missed := wp.handle.dropped_input()):
            payload["missed_input"] = missed
        await self._bus.publish(MessageEnvelope.create(
            source=envelope.target,
            target=envelope.source,
            message_type=MessageType.KILL_WORK_RESULT,
            payload=payload,
            correlation_id=envelope.correlation_id,
            reply_to=envelope.message_id,
        ))

    async def kill(self, worker_id: str) -> bool:
        """Stop a running worker mid-run, or one waiting for room in its task. Cancelling its task ends its
        process and everything it started (``_execute`` ends the tree when the read is cancelled) and runs the
        done-callback that frees its place. Returns whether a worker was running or waiting; a finished or unknown
        worker returns False. A killed worker publishes no result."""
        lock = self._candidate_locks.get(worker_id)
        if lock is not None:
            async with lock:
                return await self._kill_run(worker_id)
        return await self._kill_run(worker_id)

    async def _kill_run(self, worker_id: str) -> bool:
        candidate = self._candidates.get(worker_id)
        if candidate is not None:
            await self._end_candidate(candidate, "its task stopped it before the run was adopted")
            self._candidates.pop(worker_id)
            self._ending_candidates.discard(worker_id)
            return True
        task = self._tasks.get(worker_id)
        if task is None or task.done():
            return False
        active = getattr(self, "_active", None)
        wp = active.get(worker_id) if isinstance(active, dict) else None
        handle = getattr(wp, "handle", None) if wp is not None else None
        self._inputs.pop(worker_id, None)
        await cancel_tasks([task], again_after=RECANCEL_SEC)
        # The task's own end() can be cancelled before the exit is known. Reach it again.
        if isinstance(handle, KeptRun):
            await handle.end()
        logger.info("worker %s killed", worker_id)
        return True

    async def _deliver_input(self, envelope: MessageEnvelope) -> None:
        """Pass a user turn to a running worker and tell the sender whether it landed."""
        assert self._bus is not None
        result = DeliveryResult.UNKNOWN
        try:
            result = await self.send_input(envelope.target.agent_id, str(envelope.payload.get("text", "")),
                                           uuid=envelope.message_id)
        finally:
            await self._bus.publish(MessageEnvelope.create(
                source=envelope.target,
                target=envelope.source,
                message_type=MessageType.WORKER_INPUT_RESULT,
                payload={"delivered": result.value},
                correlation_id=envelope.correlation_id,
                reply_to=envelope.message_id,
            ))

    def accepts_input(self, worker_id: str) -> bool:
        """True while the worker's Claude run still reads user turns."""
        return worker_id in self._inputs

    async def send_input(self, worker_id: str, text: str, *, uuid: str | None = None) -> DeliveryResult:
        """Reserve the channel's full acceptance timeout before writing a user turn.

        Readiness includes the runtime handshake and is bounded by the pool's deadline. Once sending starts,
        wait for the channel's own acceptance result without shortening its timeout.
        """
        if not text.strip():
            return DeliveryResult.REJECTED
        loop = asyncio.get_running_loop()
        deadline = loop.time() + WORKER_INPUT_DELIVERY_TIMEOUT
        try:
            async with asyncio.timeout_at(deadline):
                if ready := self._input_ready.get(worker_id):
                    await ready.wait()
                channel = self._inputs.get(worker_id)
                if channel is None:
                    return DeliveryResult.REJECTED
                await channel.wait_input_ready()
            if deadline - loop.time() < channel.send_timeout:
                logger.warning("worker %s has insufficient time to accept input before acknowledgement", worker_id)
                return DeliveryResult.REJECTED
            result = await channel.send(text, **({"uuid": uuid} if uuid is not None else {}))
        except TimeoutError:
            logger.warning("worker %s input delivery timed out before acknowledgement", worker_id)
            return DeliveryResult.REJECTED
        except (BrokenPipeError, ConnectionResetError, RuntimeError):
            self._inputs.pop(worker_id, None)
            return DeliveryResult.REJECTED
        logger.info("worker %s input acceptance %s (%d chars)", worker_id, result.name.lower(), len(text))
        return result

    def room_runs(self, task_id: str) -> dict[str, tuple[str, datetime]]:
        """The runs of ``task_id``'s steps this pool has, waiting (``pending``) or ``running``, and since when: who is
        online in the task's room."""
        return {wp.worker_id: (wp.status, wp.since) for wp in self._active.values()
                if wp.parent_task_id == task_id and wp.status in ("pending", "running")}

    def _room_reminders(self, task_id: str, seat: Seat, *, receipt: RoomPush = RoomPush.USER_TURN,
                        receipt_fallback: bool = True) -> _Reminders:
        if self.room_ops is None:
            return _Reminders(receipt=receipt, receipt_fallback=receipt_fallback)
        room = self.room_ops.room
        # Messages can predate the run, so the first tool call or wait must check without a new post.
        return _Reminders(pending=True, next_delivery=lambda after: room.delivery(task_id, seat, after=after),
                          confirm=lambda through: room.confirm(task_id, seat.key, through),
                          receipt=receipt, receipt_fallback=receipt_fallback)

    def room_in_flight(self, worker_id: str) -> int:
        state = self._reminders.get(worker_id)
        return state.through if state else 0

    def room_delivery_state(self, worker_id: str) -> RoomDeliveryState | None:
        return self._reminders.get(worker_id)

    def _drop_reminders(self, worker_id: str) -> None:
        state = self._reminders.pop(worker_id, None)
        if state is not None:
            if state.retry is not None:
                state.retry.cancel()
            self._cancel_room_fallbacks(state)

    @staticmethod
    def _cancel_room_fallbacks(state: _Reminders) -> None:
        for entry in state.steered.values():
            if entry.fallback is not None:
                entry.fallback.cancel()

    async def _room_history_item(self, worker_id: str, state: _Reminders, text: str) -> None:
        if "[Looper room]" not in text:
            return
        ids = {int(value) for value in re.findall(r"^- #(\d+) from ", text, re.MULTILINE)}
        for entry in state.steered.values():
            if entry.delivery.ids and ids.issuperset(entry.delivery.ids):
                entry.observed = True
                if entry.fallback is not None:
                    entry.fallback.cancel()
        await self._confirm_room_prefix(worker_id, state)

    async def _confirm_room_prefix(self, worker_id: str, state: _Reminders) -> None:
        # The room cursor is cumulative: a later receipt must not skip an unseen delivery.
        while state.steered and not state.receipts_closed:
            through, entry = next(iter(state.steered.items()))
            if not entry.observed:
                break
            state.steered.pop(through)
            if entry.fallback is not None and entry.fallback is not asyncio.current_task():
                entry.fallback.cancel()
            await self._confirm_delivery(worker_id, state, through)

    def _room_item_fallback(self, worker_id: str, state: _Reminders, entry: _SteeredDelivery) -> None:
        if (entry.observed or entry.armed or not state.receipt_fallback
                or entry.acceptance is not DeliveryResult.ACCEPTED):
            return
        entry.armed = True

        async def fallback() -> None:
            await asyncio.sleep(ROOM_ITEM_TIMEOUT_SEC)
            if self._reminders.get(worker_id) is not state or worker_id not in self._inputs:
                return
            logger.warning("worker %s room delivery history item timed out after %g s; "
                           "falling back to acknowledgement through %d", worker_id, ROOM_ITEM_TIMEOUT_SEC,
                           entry.delivery.through)
            entry.observed = True
            await self._confirm_room_prefix(worker_id, state)

        entry.fallback = asyncio.create_task(fallback())

    def _retry_reminder(self, worker_id: str, state: _Reminders, delay: float) -> None:
        if state.retry is not None and not state.retry.done() and state.retry is not asyncio.current_task():
            return

        async def retry() -> None:
            try:
                await asyncio.sleep(delay)
                await self._flush_reminder(worker_id)
            finally:
                if state.retry is asyncio.current_task():
                    state.retry = None

        state.retry = asyncio.create_task(retry())

    async def remind(self, worker_id: str) -> bool:
        """Deliver room messages while a tool call runs or a Worker waits between turns.

        Claude folds the delivery into its turn at the next tool result. Pending
        deliveries retry when their interval ends, or at the next eligible event.
        """
        state = self._reminders.get(worker_id)
        if state is None:
            return False
        state.notified += 1
        state.pending = True
        if state.retry is not None and not state.retry.done():
            state.retry.cancel()
            state.retry = None
        return await self._flush_reminder(worker_id)

    async def _flush_reminder(self, worker_id: str) -> bool:
        state = self._reminders.get(worker_id)
        channel = self._inputs.get(worker_id)
        if state is None or channel is None or not state.pending or state.next_delivery is None:
            return False
        sent = False
        async with state.lock:
            while True:
                if not state.pending or (not state.tools_running and not state.waiting):
                    return sent
                notified = state.notified
                try:
                    delivery = await state.next_delivery(state.through)
                except Exception:
                    logger.warning("worker %s failed to read room delivery", worker_id, exc_info=True)
                    return sent
                if delivery is None:
                    state.pending = state.notified != notified
                    continue
                # The room read can outlast the final tool. Leave that delivery
                # pending instead of steering the model while it writes its report.
                if self._inputs.get(worker_id) is not channel or (not state.tools_running and not state.waiting):
                    return sent
                now = _awake_monotonic()
                urgent = getattr(delivery, "is_urgent", delivery.addressed)
                interval = ADDRESSED_INTERVAL_SEC if urgent else REMINDER_INTERVAL_SEC
                if state.last_at + interval > now:
                    self._retry_reminder(worker_id, state, state.last_at + interval - now)
                    return sent
                reminder = delivery_uuid(delivery.through)
                state.uuids[reminder] = delivery.through  # A receipt may arrive while send awaits acceptance.
                if state.receipt in (RoomPush.STEER, RoomPush.RUNNER) and not state.receipts_closed:
                    state.steered[delivery.through] = _SteeredDelivery(delivery)
                try:
                    result = await channel.send(delivery.text, uuid=reminder)
                except (BrokenPipeError, ConnectionResetError, RuntimeError):
                    result = DeliveryResult.REJECTED
                if result is DeliveryResult.REJECTED:
                    state.uuids.pop(reminder, None)
                    state.steered.pop(delivery.through, None)
                    return sent
                state.through = max(state.through, delivery.through)
                state.last_at = now
                state.pending = delivery.more > 0 or state.notified != notified
                if result is DeliveryResult.UNKNOWN:
                    logger.warning("worker %s room delivery acceptance unknown; not retrying", worker_id)
                    return sent
                if state.receipt is RoomPush.STEER and (entry := state.steered.get(delivery.through)) is not None:
                    entry.acceptance = result
                    # Tool results can race the send's acknowledgement on another task.
                    if not state.tools_running:
                        self._room_item_fallback(worker_id, state, entry)
                state.sent += 1
                sent = True
                wp = self._active.get(worker_id)
                if wp is not None and wp.parent_task_id:
                    await self._activity(wp.parent_task_id, worker_id, "phase",
                                         ("Room messages delivered: " + ", ".join(f"#{i}" for i in delivery.ids))[:300],
                                         metadata={"room_delivery": {"ids": list(delivery.ids),
                                                                      "through": delivery.through,
                                                                      "chars": len(delivery.text)}}, category=db_activity.ActivityCategory.PROGRESS)
                # A post may arrive during the read, write or activity await. Read it before releasing the lock.
                if state.notified != notified:
                    continue
                if state.pending:
                    self._retry_reminder(worker_id, state, interval)
                return sent

    async def _confirm_delivery(self, worker_id: str, state: _Reminders, through: int) -> None:
        if state.receipts_closed or through <= state.confirmed or state.confirm is None:
            return
        state.confirmed = through
        confirm = state.confirm
        try:
            # Held while the control plane cannot confirm its lock and run again if that began during the write
            # (output_gate.durable): marking messages read through ``through`` again is harmless.
            await output_gate.durable(lambda: confirm(through))
        except Exception:
            logger.warning("worker %s failed to confirm room delivery through %d", worker_id, through, exc_info=True)
            self._mark_dirty(worker_id)

    @contextlib.asynccontextmanager
    async def slot_for(self, wp: WorkerProcess) -> AsyncIterator[None]:
        """A place under ``wp``'s task's limit of its role for a run of Looper's own (an agent room consult): it
        waits like any run, shows among the runs, and frees its place when it ends."""
        self._active[wp.worker_id] = wp
        task = asyncio.current_task()
        assert task is not None
        self._tasks[wp.worker_id] = task
        try:
            await self._take_slot(wp)
            wp.status, wp.since = "running", datetime.now(timezone.utc)
            yield
        finally:
            self._cleanup_worker(wp.worker_id)

    async def _dispatch(self, envelope: MessageEnvelope) -> None:
        worker_id = envelope.target.agent_id
        if worker_id in self._active or worker_id in self._tasks:
            logger.debug("worker %s already active, skipping", worker_id)
            return

        self._input_ready[worker_id] = asyncio.Event()
        task = asyncio.create_task(self._dispatch_when_serving(envelope))
        self._tasks[worker_id] = task
        task.add_done_callback(lambda t: self._cleanup_worker(worker_id))

    async def _dispatch_when_serving(self, envelope: MessageEnvelope) -> None:
        if self._drain is not None:
            await self._drain.wait_serving()
        role = "reviewer" if envelope.message_type is MessageType.VERIFY_REQUEST else "worker"
        logger.info("dispatching %s %s%s (active=%d)", role, envelope.target.agent_id,
                    _task_step_log(envelope.payload.get("parent_task_id", ""), envelope.payload.get("task_id")),
                    len(self._active))
        await self._run_worker(envelope)

    def _clear_launching_kept(self, worker_id: str, handle: RunHandle | None = None) -> None:
        """Release a KeptRun's launch barrier so detach_kept never waits on a failed or replaced attempt."""
        launching = self._launching_kept.get(worker_id)
        if launching is not None and (handle is None or launching[0] is handle):
            self._launching_kept.pop(worker_id, None)
            launching[1].set()
        wp = self._active.get(worker_id)
        if wp is not None and (handle is None or wp.handle is handle):
            if isinstance(wp.handle, KeptRun):
                wp.keepable = False
                wp.handle = None

    def _cleanup_worker(self, worker_id: str) -> None:
        if ready := self._input_ready.pop(worker_id, None):
            ready.set()  # startup failed or was cancelled: waiting input returns undelivered
        self._tasks.pop(worker_id, None)
        self._active.pop(worker_id, None)
        self._admission_waiting.discard(worker_id)
        if launching := self._launching_kept.pop(worker_id, None):
            launching[1].set()
        held = self._slots.pop(worker_id, None)
        if held is not None:
            self._wake_slot_waiters(held)

    def _wake_slot_waiters(self, place: tuple[AgentType, str] | None = None) -> None:
        """Wake the runs waiting for a place of ``place`` (a role in a task), or every waiting run."""
        for key in [place] if place is not None else list(self._slot_waiters):
            for waiter in self._slot_waiters.pop(key, ()):
                if not waiter.done():
                    waiter.set_result(None)

    def drain_waiting(self) -> dict[str, Any]:
        # Keep the slot counted through result publication, not just subprocess completion.
        return {"runs": [{"worker_id": wp.worker_id, "task_id": wp.parent_task_id or wp.task_id,
                          "step": wp.step, "role": wp.role.value, "since": wp.since.isoformat(),
                          "keepable": wp.keepable and self._ready_to_keep(wid, wp.handle),
                          "runtime_id": wp.runtime_id, "runtime_type": wp.runtime_type}
                         for wid, wp in self._active.items()
                         if wid in self._slots and wid not in self._admission_waiting]}

    def _ready_to_keep(self, worker_id: str, handle: RunHandle | None) -> bool:
        if isinstance(handle, KeptRun) and handle.state is KeptRunState.STARTING:
            return False
        launching = self._launching_kept.get(worker_id)
        if launching is not None and launching[0] is handle:
            return launching[1].is_set()
        ready = self._input_ready.get(worker_id)
        return ready is None or ready.is_set()

    async def recheck(self) -> None:
        """Let every run waiting for room in its task check its task's limit again (a limit changed)."""
        self._wake_slot_waiters()

    async def _take_slot(self, wp: WorkerProcess) -> None:
        """Wait until fewer of the run's role run in its task than the task's limit, read each time, then take a
        place. Runs without a task count together, under the role's default."""
        worker_id, agent, task_id = wp.worker_id, wp.role, wp.parent_task_id
        wp.project_id = await self._project_id(task_id)
        waiting = False
        while True:
            async with self._slot_lock:
                limit = await load_task_limit(agent, task_id or None)
                if self._drain is not None and self._drain.draining:
                    limit = 0
                running = sum(1 for held in self._slots.values() if held == (agent, task_id))
                if running < limit:
                    self._slots[worker_id] = (agent, task_id)
                    return
                waiter = asyncio.get_running_loop().create_future()
                self._slot_waiters.setdefault((agent, task_id), set()).add(waiter)
            if not waiting:
                waiting = True
                label = "Reviewer" if agent is AgentType.REVIEWER else "Worker"
                logger.info("%s %s%s waits: %d %ss run, its limit %d", agent.value, worker_id,
                            _task_step_log(task_id, wp.task_id), running, agent.value, limit)
                if task_id:
                    await self._activity(task_id, worker_id, "phase",
                                         f"{label} waits for room in this task ({running} running, limit {limit})", category=db_activity.ActivityCategory.PROGRESS)
            try:
                await waiter
            finally:
                waiters = self._slot_waiters.get((agent, task_id))
                if waiters is not None:
                    waiters.discard(waiter)
                    if not waiters:
                        del self._slot_waiters[(agent, task_id)]

    @staticmethod
    async def _project_id(task_id: str) -> str | None:
        """The task's project, for the overview; None when it cannot be read."""
        if not task_id:
            return None
        try:
            project = await db_projects.get_task_project(task_id)
        except Exception:
            return None
        return str(project["id"]) if project else None

    async def _run_worker(self, envelope: MessageEnvelope) -> None:
        assert self._bus is not None
        worker_id = envelope.target.agent_id
        payload = envelope.payload
        task_id = payload.get("task_id", "")
        plan_id = payload.get("plan_id", "")

        is_verify = envelope.message_type == MessageType.VERIFY_REQUEST
        parent_task_id = payload.get("parent_task_id", "")

        wp = WorkerProcess(
            worker_id=worker_id,
            task_id=task_id,
            plan_id=plan_id,
            role=AgentType.REVIEWER if is_verify else AgentType.WORKER,
            parent_task_id=parent_task_id,
            step=str(payload.get("step_key") or ""),
            instruction=str(payload.get("instruction") or ""),
            task_role=run_role(payload.get("task_role")),
        )
        self._active[worker_id] = wp

        # Its seat in its task's room: online once it runs, offline once it ends (watches on it fire).
        seat = run_seat(payload, is_verify=is_verify, run=worker_id) if self.room_ops is not None and parent_task_id \
            else None
        await self._take_slot(wp)
        wp.status, wp.since = "running", datetime.now(timezone.utc)
        if seat is not None:
            await self.room_ops.room.presence_changed(parent_task_id, seat, online=True)
        if parent_task_id:
            try:
                label = "Reviewer" if is_verify else "Worker"
                await db_activity.insert_activity(
                    task_id=parent_task_id,
                    worker=worker_id,
                    kind="phase", category=db_activity.ActivityCategory.PROGRESS,
                    summary=f"{label} started execution",
                )
            except Exception:
                pass

        reply = RunReply(envelope.source, envelope.correlation_id, envelope.metadata)
        await self._finish_run(wp, seat, reply,
                               lambda: self._execute(envelope, is_verify=is_verify, started_at=wp.since),
                               severity=payload.get("severity") is True)

    async def _end_room_run(self, worker_id: str, task_id: str | None = None, seat: Seat | None = None) -> None:
        if self.room_ops is None:
            return
        if seat is None and (grant := self.room_ops.export_run(worker_id)) is not None and grant["room"]:
            # (a run whose token only serves the outbound review's hook was never in the room)
            task_id = grant["task_id"]
            data = grant["seat"]
            seat = Seat(**{**data, "kind": MemberKind(data["kind"])})
        # Revoke before awaiting presence, which also closes this run's watches.
        await self.room_ops.end_subagents(worker_id)
        self.room_ops.revoke_run(worker_id)
        if seat is not None:
            try:
                await self.room_ops.room.presence_changed(task_id, seat, online=False)
            except Exception:
                logger.exception("worker %s could not announce it left task %s's room", worker_id, task_id)

    async def _finish_run(self, wp: WorkerProcess, seat: Any, reply: RunReply,
                          run: Callable[[], Awaitable[dict]], *, fallbacks: list[dict[str, str]] | None = None,
                          severity: bool = False) -> None:
        assert self._bus is not None
        worker_id, task_id, plan_id = wp.worker_id, wp.task_id, wp.plan_id
        parent_task_id, is_verify = wp.parent_task_id, wp.role is AgentType.REVIEWER
        try:
            try:
                result = await run()
                wp.status = "completed"
                wp.result = result
            except asyncio.CancelledError:
                if isinstance(wp.handle, KeptRun) and wp.handle.state is KeptRunState.DETACHED:
                    raise
                # A pool stop has no kill reply. Preserve dropped steers through the normal result path instead.
                if self._running or wp.handle is None or not wp.handle.dropped_input():
                    raise
                wp.status = "stopped"
                wp.result = {"status": "stopped", "summary": "The worker pool stopped this run"}
            except asyncio.TimeoutError as exc:
                wp.status = "failed"
                wp.result = {"status": "failed", "error": str(exc) or "worker timeout"}
                wp.result = await self._control_failure(wp.result, failures.TIMED_OUT)
                logger.warning("worker %s timed out on task %s: %s", worker_id, task_id, exc)
            except cost_guard.Held as exc:
                await cost_dispatch.window_held(self, wp, reply, exc)
                return
            except cost_guard.Denied as exc:
                await cost_dispatch.refused(self, wp, reply, exc.admission)
                return
            except Exception as exc:
                wp.status = "failed"
                wp.result = {"status": "failed", "error": str(exc)}
                wp.result = await self._control_failure(wp.result, failures.start_failure(exc))
                logger.exception("worker %s failed on task %s", worker_id, task_id)
            finally:
                if isinstance(wp.handle, KeptRun) and wp.handle.state is KeptRunState.DETACHED:
                    raise asyncio.CancelledError
                self._drop_reminders(worker_id)
                if seat is not None:
                    await self._end_room_run(worker_id, parent_task_id, seat)

            if wp.handle is not None and (missed := wp.handle.dropped_input()):
                wp.result = {**(wp.result or {}), "missed_input": (wp.result or {}).get("missed_input", []) + missed}
            if fallbacks:
                wp.result = {**(wp.result or {}), "fallback": fallbacks}

            if is_verify and severity:
                wp.result = _severity_verdict(wp.result or {})
            signal = self._engine_runs.pop(worker_id, None)
            if signal is not None:
                wp.result = {**(wp.result or {}), "engine_run": signal}
            result_type = MessageType.VERIFY_RESULT if is_verify else MessageType.WORK_RESULT
            result_payload: dict[str, Any] = {
                "task_id": task_id,
                "plan_id": plan_id,
                **(wp.result or {}),
            }
            receipt_persisted = True
            receipt_task_id = parent_task_id or task_id
            if receipt_task_id and task_id:
                from .. import step_receipts
                from ...db.connection import PoolNotInitializedError

                result_kind = "verify_result" if is_verify else "work_result"
                record_id = None
                if isinstance(signal, Mapping) and isinstance(signal.get("record_id"), int):
                    record_id = signal["record_id"]
                try:
                    receipt = await step_receipts.persist_step_result(
                        run_id=worker_id,
                        task_id=receipt_task_id,
                        step_id=task_id,
                        result_kind=result_kind,
                        payload=result_payload,
                        record_id=record_id,
                        producer_epoch=self._keeper.epoch if self._keeper is not None else 0,
                    )
                    if receipt is not None:
                        result_payload["receipt_id"] = receipt.receipt_id
                        if worker_id not in self._persisted_receipt_runs:
                            self._persisted_receipt_runs.append(worker_id)
                            if len(self._persisted_receipt_runs) > 256:
                                del self._persisted_receipt_runs[:-256]
                except PoolNotInitializedError:
                    pass
                except Exception:
                    receipt_persisted = False
                    logger.exception(
                        "failed to persist step result receipt for run=%s task=%s step=%s; retaining keeper dir",
                        worker_id, receipt_task_id, task_id,
                    )
            await self._bus.publish(MessageEnvelope.create(
                source=worker_address(worker_id),
                # Reply to the dispatching per-task Planner (planner-<task_id>).
                target=reply.target,
                message_type=result_type,
                payload=result_payload,
                correlation_id=reply.correlation_id,
                metadata=reply.metadata,
            ))
        finally:
            self._engine_runs.pop(worker_id, None)
            # _execute has waited for or ended the run before its logs can be released.
            # Never delete the keeper directory if persisting the terminal receipt failed.
            if isinstance(wp.handle, KeptRun) and wp.handle.state is not KeptRunState.DETACHED:
                if locals().get("receipt_persisted", True):
                    await asyncio.to_thread(wp.handle.release)
                else:
                    wp.handle.fence()

    @contextlib.asynccontextmanager
    async def _record_run(self, worker_id: str, recorder: ClaudeRunRecorder) -> AsyncIterator[None]:
        self._recorders[worker_id] = recorder
        recorder.on_persist_failure = lambda: self._mark_dirty(worker_id)
        try:
            from .. import network_pause
            if recorder.task_id:
                await network_pause.existing(recorder.task_id)
            async with recorder:
                yield
        finally:
            self._recorders.pop(worker_id, None)
            from .. import network_pause_settings
            if (await network_pause_settings.load()).enabled and recorder.network_unavailable():
                self._engine_runs[worker_id] = {'network_unavailable': {'endpoint': recorder.network_endpoint()}}
                # The cut-off run's tools may have acted already: type it for the re-dispatch's recovery hint.
                with contextlib.suppress(Exception):
                    if await worker_interruption.enabled():
                        await recorder.annotate(
                            {"interruption_reason": worker_interruption.InterruptionReason.NETWORK_FAILURE.value})
            if await failures.typing_mode() is failures.FailureTyping.ACT:
                signal = recorder.execution_signal()
                if signal is not None:
                    self._engine_runs[worker_id] = {**self._engine_runs.get(worker_id, {}), **signal}

    @staticmethod
    async def _control_failure(result: dict[str, Any], found: failures.Failure, *,
                               provider_id: str | None = None) -> dict[str, Any]:
        if await failures.typing_mode() is not failures.FailureTyping.ACT:
            return result
        return {**result, "engine_run": {"outcome": "run_failed", "record_id": None,
                "provider_id": provider_id, "failure": {"class": found.cls.value,
                "cause": found.cause.value, **found.metadata()}}}

    async def _load_previous_attempts(
        self, task_id: str, step_id: str, *, attempt_id: int | None = None
    ) -> list[dict[str, Any]]:
        """Best-effort fetch of previous Worker attempts for rework warm-resume."""
        if not task_id or not step_id:
            return []
        try:
            rows = await db_step_attempts.previous_worker_attempts(
                task_id, step_id, before_attempt_id=attempt_id
            )
            return list(rows) if isinstance(rows, Sequence) else []
        except Exception:
            logger.debug("could not load previous worker attempts for task=%s step=%s", task_id, step_id, exc_info=True)
            return []

    async def _prepare(
        self,
        envelope: MessageEnvelope,
        *,
        is_verify: bool = False,
        started_at: datetime | None = None,
        agent_settings: AgentSettings | None = None,
        fallbacks: list[dict[str, str]] | None = None,
        rework_resume_fallback: bool = False,
    ) -> RunContext | dict[str, Any]:
        """Execute a runtime run with streaming progress; ``started_at`` is the run's start (now without
        one): commits made since count as its work (``judge_result``)."""
        started_at = started_at or datetime.now(timezone.utc)
        payload = envelope.payload
        worker_id = envelope.target.agent_id
        parent_task_id = payload.get("parent_task_id", "")
        context = payload.get("context", {})
        work_dir = str(context.get("work_dir") or "")
        # A task runs only in the directory the user chose; there is no default.
        problem = None
        if not work_dir:
            problem = "No work directory for this step; set the task's work directory"
        else:
            try:
                await asyncio.to_thread(Path(work_dir).mkdir, parents=True, exist_ok=True)
            except OSError as exc:
                problem = f"Cannot create work directory {reported_files.prompt_name(work_dir)}: {exc}"
        git_warnings: list[ref_links.Finding] = []
        if problem is None:
            problem = await _git_dir_refusal(work_dir, git_warnings)
        if problem:
            logger.error("worker %s: %s", worker_id, problem)
            result = (_verify_failed(problem) if is_verify else {"status": "failed", "error": problem})
            return await self._control_failure(result, failures.Failure(failures.FailureCause.RUNTIME_MISSING))

        warned = await self._warn_git_dir(parent_task_id, worker_id, git_warnings)
        # Runtime inputs are project-owned configuration, never a model-supplied copy list.
        project = await self._task_project(parent_task_id, worker_id)
        verification = None
        verification_source = None
        if payload.get("verification") is True and not is_verify:
            verification_source = work_dir
            pending = self._verification_pending(parent_task_id, work_dir)
            for marker in await asyncio.to_thread(lambda: sorted(pending.glob("*.json"))):
                original = await file_io.read_json(marker)
                restored = await asyncio.to_thread(_restore_verification, original["work_dir"],
                                                   Path(original["backup"]))
                if not restored and await asyncio.to_thread(self._discard_verification_checkout,
                        original["work_dir"], Path(original["backup"])):
                    await file_io.unlink(marker, missing_ok=True)
                    continue  # Seed a fresh private checkout below, including after a restart.
                if restored:
                    await file_io.unlink(marker, missing_ok=False)
                error = "Verification changed the code: previous baseline restoration " + (
                    "completed; retry verification" if restored else "failed; repair required")
                return {"status": "failed", "failure": "verification_changed_code", "error": error,
                        "summary": error, "verification": {"restored": restored}}
            try:
                # Before the agent starts nothing writes these directories: each is checked once.
                with git_safe.cached(), git_safe.running_for(parent_task_id, payload.get("task_id")):
                    source = await asyncio.to_thread(_verification_snapshot, work_dir)
                    if source.get("error"):
                        raise OSError(source["error"])
                    if source["git"]:
                        # New attempts get current source; only this run's profile fallback reuses its checkout.
                        execution = ProjectExecution.from_row(project)
                        backup = self._verification_backup(parent_task_id, worker_id, work_dir)
                        work_dir = await asyncio.to_thread(_verification_checkout, work_dir,
                            backup, (*execution.link_paths, *(execution.verification_paths or ())))
                        copied = await file_io.read_json(backup / "runtime-paths.json")
                        await self._activity(parent_task_id, worker_id, "phase",
                            "Verification runtime inputs copied read-only: " + (", ".join(copied) or "none"), category=db_activity.ActivityCategory.PROGRESS)
                    verification = await asyncio.to_thread(_verification_baseline, work_dir,
                        self._verification_backup(parent_task_id, payload.get("task_id"), work_dir))
            except (OSError, ValueError, subprocess.SubprocessError):
                verification = {"git": True, "error": "git_snapshot_unavailable"}
            if verification.get("error"):
                backup = self._verification_backup(parent_task_id, payload.get("task_id"), work_dir)
                changed = (verification["error"] == "verification_baseline_changed"
                           and await asyncio.to_thread((backup / "baseline.json").exists))
                if changed:
                    verification["restored"] = await self._restore_verification_baseline(
                        parent_task_id, payload.get("task_id"), work_dir, verification_source)
                error = ("Verification changed the code: repository baseline changed" if changed
                         else "Verification snapshot unavailable; the agent was not started.")
                return {"status": "failed", "failure": "verification_changed_code" if changed else "verification_unavailable",
                        "error": error, "summary": error, "verification": verification}
        if is_verify:
            prompt = self._build_verify_prompt(payload)
        else:
            prompt = self._build_work_prompt(payload)
            if type(attempt_id := payload.get("attempt_id")) is int and await worker_interruption.enabled():
                previous = await db_step_attempts.previous_worker_run(
                    attempt_id, parent_task_id, payload.get("task_id") or "")
                if previous is not None and worker_interruption.interrupted(previous):
                    line = worker_interruption.instruction(worker_interruption.reason_for(previous))
                    opening, separator, rest = prompt.partition("\n")
                    prompt = opening + "\n" + line + separator + rest

        agent = AgentType.REVIEWER if is_verify else AgentType.WORKER
        # The role its task's Planner defined that the run runs as, when its dispatch names one.
        task_role = TaskRole.from_payload(payload.get("task_role"))
        if payload.get("task_role") is not None and (task_role is None or task_role.kind.agent is not agent):
            problem = f"The dispatch names a role this {agent.value} cannot run as: {payload.get('task_role')!r}"[:500]
            logger.error("worker %s: %s", worker_id, problem)
            if is_verify:
                return {"passed": False, "findings": [problem], "summary": problem}
            return {"status": "failed", "error": problem}
        settings = await _load_settings(agent)
        run_timeout, max_turns = settings.timeout_seconds, settings.max_turns
        # Read as the run starts: a later change reaches the next run, not this one.
        knowledge = await load_knowledge(self._runtime_root, project, work_dir,
                                         notes=ProjectExecution.from_row(project).notes_on)
        project_id = str((project or {}).get("id") or "") or None
        # A run as a role loads the items it names too.
        library = await load_installed(self._runtime_root, agent.value, project_id,
                                       task_role.items if task_role is not None else ())
        # The task's own choice of Agent Profile for this role wins over the layers, then its Planner's for this step,
        # then its Planner's for the rest of the task.
        ladder_profile_id = (payload.get("ladder_profile_id") or None) if agent is AgentType.WORKER else None
        agent_settings = agent_settings or await load_agent_settings(
            agent, project_id, parent_task_id or None, step_id=payload.get("task_id") or None,
            profile_id=ladder_profile_id,
            profile_source=Layer.LADDER_STRONG if ladder_profile_id else None,
            task_role=(task_role.key, task_role.version) if task_role is not None and parent_task_id else None,
            routing_phase="final_review" if is_verify else None,
            routing_text=(prompt[:1000] if prompt else None) if ladder_profile_id is None else None,
            routing_is_readonly=bool(is_verify),
        )
        if parent_task_id and not fallbacks:
            from ..mode_selection import ChoiceSource, OutsideModelMode, check_choice, source_for

            source = source_for(agent_settings)
            if source in (ChoiceSource.PLANNER, ChoiceSource.ROLE):
                try:
                    await check_choice(agent.value, agent_settings.profile.id, source, task_id=parent_task_id)
                except OutsideModelMode as exc:
                    result = _verify_failed(str(exc)) if is_verify else _work_failed(str(exc))
                    return {**result, "refused": exc.details["reason"]}
        room_for_plugins = ProjectExecution.from_row(project).room_on

        async def plugins_checked(settings: AgentSettings) -> AgentSettings:
            # A profile that loads DSH plugins runs only where they load: checked again here (old data, imports),
            # and again for every profile a fallback moves to.
            if settings.profile_error or not settings.profile.engine_options:
                return settings
            from ..runtimes import dsh_sdk_launch

            if problem := await dsh_sdk_launch.launch_problem(settings.profile, agent.value, room_on=room_for_plugins):
                return replace(settings, profile_error=problem)
            return settings

        if agent_settings.error:
            # The layers could not be read: this run would start the built-in default, not a chosen profile.
            use = fallback_policy.use_for(agent.value)
            try:
                unreadable = await fallback_policy.unreadable_settings(use, agent_settings)
            except fallback_policy.UnreadableSettingsRefused as exc:
                self._fallback_refused[worker_id] = exc.code
                logger.warning("worker %s: %s", worker_id, exc)
                if parent_task_id:
                    await self._activity(parent_task_id, worker_id, fallback_policy.REFUSED_EVENT_KIND, str(exc)[:500],
                                         metadata=exc.metadata, category=db_activity.ActivityCategory.PROGRESS)
                agent_settings = replace(agent_settings, profile_error=agent_settings.error)
            else:
                if parent_task_id:
                    await self._activity(parent_task_id, worker_id, fallback_policy.EVENT_KIND,
                                         "Agent settings unreadable; starting the built-in default",
                                         metadata=unreadable, category=db_activity.ActivityCategory.PROGRESS)
        agent_settings = await plugins_checked(agent_settings)
        fallbacks = fallbacks if fallbacks is not None else []
        while agent_settings.profile_error and agent_settings.profile.runtime.type != "acp":
            next_settings = await self._fallback_profile(agent_settings, agent, fallbacks, "profile_error",
                                                         parent_task_id, worker_id)
            if next_settings is None:
                break
            agent_settings = await plugins_checked(next_settings)
        if agent_settings.profile_error and agent_settings.profile.runtime.type != "acp":
            profile_error = agent_settings.profile_error + self._refusal_note(worker_id)
            logger.error("worker %s: %s", worker_id, profile_error)
            if parent_task_id:
                await self._activity(parent_task_id, worker_id, "error", profile_error[:500], category=db_activity.ActivityCategory.PROGRESS)
            result = (_verify_failed(profile_error) if is_verify
                      else {"status": "failed", "error": profile_error})
            return await self._control_failure(result, failures.Failure(failures.FailureCause.PROFILE),
                                               provider_id=agent_settings.resolved_model.provider.id)
        worker_runtime_id = payload.get("worker_runtime_id")
        if is_verify and not worker_runtime_id and payload.get("worker_id") and parent_task_id:
            # Results saved before review panels did not include their developer's runtime.
            records = await db_llm_records.list_records(
                agent_id=payload["worker_id"], task_id=parent_task_id, limit=1)
            metadata = (records[0].get("metadata") or {}) if records else {}
            profile = metadata.get("profile") or metadata.get("agent") or {}
            worker_runtime_id = (profile.get("runtime") or {}).get("id")
        if is_verify and worker_runtime_id == agent_settings.profile.runtime.id:
            member = task_role.key if task_role else "builtin"
            problem = (f"Review member {member!r} resolved runtime {agent_settings.profile.runtime.id!r}, "
                       "the same runtime as the developer; choose a different reviewer runtime")
            return {**_severity_verdict(_verify_failed(problem)), "refused": "same_runtime"}
        profile_runtime = ADAPTERS.get(agent_settings.profile.runtime.type)
        hosted = profile_runtime is not None and profile_runtime.hosts_runs
        # A research task's runs are lowered to local reading (``research.task_access``), or do not start.
        research_access = await research.access_for(parent_task_id, agent)
        try:
            launch = Launch(agent_settings, library, knowledge,
                            role=AgentType.REVIEWER if is_verify else AgentType.WORKER,
                            use_id="reviewer" if is_verify else "worker", access=research_access)
        except RuntimeUnsupported as exc:
            problem = f"cannot start the research task's {agent.value}: {exc}"[:500]
            logger.error("worker %s: %s", worker_id, problem)
            await self._activity(parent_task_id, worker_id, "error", problem, category=db_activity.ActivityCategory.PROGRESS)
            result = _verify_failed(problem) if is_verify else {"status": "failed", "error": problem}
            return await self._control_failure(result, failures.start_failure(exc),
                                               provider_id=agent_settings.resolved_model.provider.id)
        runtime = launch.runtime
        acp_settings = None
        if runtime.type == "acp":
            from ..acp_reviewer_settings import AcpReviewerSettings, read

            try:
                acp_settings = await read()
            except Exception as exc:
                # Keep a refused launch in the normal run recorder; no command will be spawned.
                acp_settings = AcpReviewerSettings()
                agent_settings = replace(agent_settings, profile_error=f"acp_reviewer settings unavailable: {type(exc).__name__}: {exc}")
        if (wp := self._active.get(worker_id)) is not None:
            wp.runtime_id = launch.profile.runtime.id
            wp.runtime_type = launch.profile.runtime.type
        kept = (self._keeper is not None and runtime.keepable and not hosted and not launch.steers
                and launch.exit_code_reliable and bool(parent_task_id) and verification is None)
        token: str | None = None
        # The task's room and knowledge vault share the run's token and MCP entry.
        execution = ProjectExecution.from_row(project)
        room_on = execution.room_on
        subagents_on = subagent_ops.worker_enabled(project, is_verify=is_verify)
        vault_config = await vault.for_project(project) if parent_task_id else None
        from ..ops import optional_capabilities

        browser_on = (
            bool(parent_task_id)
            and optional_capabilities.browser_v1_enabled()
            and optional_capabilities.runtime_supports_browser_path_deny(runtime.type)
            and await optional_capabilities.task_browser_allowed(parent_task_id)
        )
        seat, room_text, vault_text = None, "", ""
        if runtime.type != "acp" and self.room_ops is not None and parent_task_id and (
                room_on or vault_config is not None or subagents_on or browser_on):
            seat = run_seat(payload, is_verify=is_verify, run=worker_id)
            try:
                mode = room_input(launch, is_verify=is_verify)
                token = self.room_ops.issue(
                    parent_task_id, seat, room=room_on, vault=vault_config, kept=kept, mode=mode,
                    **({"subagents": True} if subagents_on else {}),
                    **({"browser": True, "vision": optional_capabilities.runtime_supports_vision(runtime.type)} if browser_on else {}),
                )
                if not hosted:
                    library = await self.room_ops.library_with_server(
                        library, self._runtime_root, token, worker_id, reconnect_seconds=120 if kept else None)
                if room_on:
                    prompt = f"{prompt}\n\n{await self.room_ops.room.first_turn(parent_task_id, seat, mode=mode)}"
                    room_text = room_section(seat, mode)
                if vault_config is not None:
                    vault_text = run_section(vault_config)
                if subagents_on:
                    room_text = "\n\n".join(part for part in (room_text, subagent_ops.WORKER_INSTRUCTIONS) if part)
            except Exception as exc:
                unavailable = ("the task's room" if room_on else "the knowledge vault" if vault_config
                               else "subagents" if subagents_on else "managed browser")
                logger.warning("worker %s: %s is unavailable", worker_id, unavailable, exc_info=True)
                self.room_ops.revoke_run(worker_id)
                seat, token = None, None
                await self._activity(parent_task_id, worker_id, "error",
                                     f"Warning: {unavailable} is unavailable ({type(exc).__name__}: {exc}); this "
                                     "run goes without it"[:500], category=db_activity.ActivityCategory.PROGRESS)
        launch = Launch(agent_settings, library, knowledge,
                        role=AgentType.REVIEWER if is_verify else AgentType.WORKER,
                        use_id="reviewer" if is_verify else "worker", access=research_access)
        if browser_on and token is not None:
            launch = replace(launch, read_deny_paths=optional_capabilities.browser_profile_deny_paths(self._runtime_root))
        if runtime.type == "acp":
            from ..runtimes.acp_policy import report_inspect_roots

            inspect_roots = report_inspect_roots(payload.get("work_result"), work_dir)
            launch = replace(launch, acp_reviewer=acp_settings, read_dirs=inspect_roots)
        from ..llmrec.control import attach
        from .. import credential_broker

        launch = await credential_broker.attach_broker_route(
            launch,
            run_id=worker_id,
            session_key=parent_task_id or worker_id,
        )
        launch = await attach(launch, agent_id=worker_id, task_id=parent_task_id or None,
                              step_id=payload.get("task_id") or None, cwd=work_dir)
        if parent_task_id and outbound_hook.known_enabled() and await db_tasks.untrusted_inputs(parent_task_id):
            # Outside content went into the task: while the review is on, the run's tool calls are checked
            # (RFC section 6.3), or it does not start; the Planner decides what to do then.
            if not launch.runtime.tool_hook or self.room_ops is None:
                problem = (f"This task took in outside content (leads or an intent): while the outbound review is "
                           f"on, its {agent.value} runs on a runtime with a tool hook, and {launch.runtime.label} "
                           "has none. Choose a Claude Code profile for it, change the plan, or fail the step.")
                await self._activity(parent_task_id, worker_id, "error", problem[:500], category=db_activity.ActivityCategory.PROGRESS)
                await self._end_room_run(worker_id)
                await outbound_hook.notify_unsupported(parent_task_id, worker_id, launch.runtime.label)
                return _verify_failed(problem) if is_verify else _work_failed(
                    problem, failure=REVIEW_UNSUPPORTED_RUNTIME)
            if token is None:
                token = self.room_ops.issue(parent_task_id, run_seat(payload, is_verify=is_verify, run=worker_id),
                                            room=False, kept=kept)
            launch = replace(launch, tool_hook=self.room_ops.tool_hook(token, worker_id, self._runtime_root,
                                                                       self._config.claude_bin, launch.library))
        lesson_block = lesson_injection.EMPTY_BLOCK
        lesson_delivery = None
        if parent_task_id and project_id and (project or {}).get("memory_lessons") == "on":
            lesson_block = await lesson_injection.render_for_run(parent_task_id, project_id, agent.value)
            if lesson_block.text:
                lesson_delivery = await db_lesson_injection.prepare_injection(
                    parent_task_id, agent.value, f"run:{uuid.uuid4().hex}", lesson_block,
                    project_id=project_id, step_id=payload.get("task_id") or None)
                lesson_block = lesson_delivery["block"] if lesson_delivery else lesson_injection.EMPTY_BLOCK
        background = str((project or {}).get("background") or "")
        if task_role is None:
            system_prompt = build_system_prompt(
                harness=agent_settings.harness,
                custom_prompt=agent_settings.profile.custom_prompt,
                role_id=agent.value,
                role=settings.system_prompt,
                recommended=settings.recommended,
                project=project,
                task_kind="review" if is_verify else "work",
                task_id=parent_task_id or None,
                step_id=payload.get("task_id") or None,
                task=self._task_section(payload, work_dir, is_verify=is_verify),
                contract_name="REVIEW_CONTRACT" if is_verify else "WORK_CONTRACT",
                contract=(review_contract(payload.get("severity") is True, evidence=bool(payload.get("evidence")),
                                          lessons=lesson_block.text)
                          if is_verify else work_contract(runtime, lessons=lesson_block.text)),
                knowledge=knowledge,
                room=room_text,
                vault=vault_text,
                lessons=lesson_block.text,
            )
        else:
            system_prompt = build_role_prompt(
                harness=agent_settings.harness,
                custom_prompt=agent_settings.profile.custom_prompt,
                boundaries=agent_settings.boundaries,
                task_role=task_role,
                project=project,
                task_kind="review" if is_verify else "work",
                task_id=parent_task_id or None,
                step_id=payload.get("task_id") or None,
                task=self._task_section(payload, work_dir, is_verify=is_verify),
                contract_name="REVIEW_CONTRACT" if is_verify else "WORK_CONTRACT",
                contract=(review_contract(payload.get("severity") is True, evidence=bool(payload.get("evidence")),
                                          lessons=lesson_block.text)
                          if is_verify else work_contract(runtime, lessons=lesson_block.text)),
                knowledge=knowledge,
                room=room_text,
                vault=vault_text,
                lessons=lesson_block.text,
            )
            if parent_task_id:
                await self._activity(parent_task_id, worker_id, "phase",
                                     f"Runs as role {task_role.label} ({task_role.kind.value}; profile "
                                     f"{agent_settings.profile.name}, from {agent_settings.profile_source.value})", category=db_activity.ActivityCategory.PROGRESS)
        if background.strip() and parent_task_id:
            await self._activity(parent_task_id, worker_id, "phase",
                                 f"Project background applied ({len(background)} chars)", category=db_activity.ActivityCategory.PROGRESS)
        if knowledge.documents and parent_task_id:
            await self._activity(parent_task_id, worker_id, "phase",
                                 f"Project knowledge applied ({documents_label(knowledge.documents)})", category=db_activity.ActivityCategory.PROGRESS)
        if knowledge.error and parent_task_id:
            await self._activity(parent_task_id, worker_id, "error",
                                 f"Warning: {knowledge.error}; this run goes without it"[:500], category=db_activity.ActivityCategory.PROGRESS)
        if knowledge.notes is not None and parent_task_id and (note := notes_note(knowledge.notes)):
            await self._activity(parent_task_id, worker_id, "error" if knowledge.notes.error else "phase", note, category=db_activity.ActivityCategory.PROGRESS)
        if (in_project := [item for item in library.items if item.scope == "project"]) and parent_task_id:
            await self._activity(parent_task_id, worker_id, "phase",
                                 f"Project installs applied ({items_label(in_project)})", category=db_activity.ActivityCategory.PROGRESS)
        if library.skipped_deprecated and parent_task_id:
            await self._activity(parent_task_id, worker_id, "phase",
                                 f"Deprecated skills skipped ({', '.join(library.skipped_deprecated)})", category=db_activity.ActivityCategory.PROGRESS)
        if library.error and parent_task_id:
            await self._activity(parent_task_id, worker_id, "error",
                                 f"Warning: {library.error}; this run goes without them"[:500], category=db_activity.ActivityCategory.PROGRESS)
        if agent_settings.error and parent_task_id:
            await self._activity(parent_task_id, worker_id, "error",
                                 f"Warning: {agent_settings.error}; this run uses the built-in defaults"[:500], category=db_activity.ActivityCategory.PROGRESS)
        try:
            prompt_file = system_prompt.write_file(self._runtime_root)
        except OSError as exc:
            if lesson_delivery:
                await db_lesson_injection.abandon_injection(lesson_delivery["id"])
            problem = f"Cannot write the system prompt file: {exc}"
            logger.error("worker %s: %s", worker_id, problem)
            if is_verify:
                return {"passed": False, "findings": [problem], "summary": problem}
            return {"status": "failed", "error": problem}
        # A run in a room keeps its session, for a later consult (Codex and OMP keep none otherwise).
        session_dir = run_session_dir(self._runtime_root, runtime.type, parent_task_id, worker_id) \
            if seat is not None else None
        run_command = runtime.steer_command if launch.steers else runtime.run_command
        hosted_confinement = None
        if hosted:
            from ..process_confinement import ConfinementError

            try:
                hosted_confinement = await worker_confinement.hosted_decision(self._confinement_host, project_id)
            except ConfinementError as exc:
                if lesson_delivery:
                    await db_lesson_injection.abandon_injection(lesson_delivery["id"])
                error, record = await self._confinement_refusal_activity(parent_task_id, worker_id, exc)
                result = _verify_failed(error) if is_verify else _work_failed(error)
                return await self._control_failure(
                    {**result, "process_confinement": record}, failures.Failure(failures.FailureCause.PROFILE),
                    provider_id=launch.profile.provider.id)
            if hosted_confinement and hosted_confinement["mode"] == "exempt" and parent_task_id:
                await self._activity(parent_task_id, worker_id, "phase",
                                     f"Process confinement exempt: {hosted_confinement['detail']}"[:500],
                                     metadata={"process_confinement": hosted_confinement},
                                     category=db_activity.ActivityCategory.PROGRESS)
        rework_resume_session_id: str | None = None
        rework_resume_mode: str | None = None
        attempt_no = int(payload.get("attempt") or 1)
        can_rework_resume = (
            not is_verify
            and attempt_no > 1
            and verification is None
            and not hosted
            and not launch.steers
            and not fallbacks
        )
        if can_rework_resume:
            if rework_resume_fallback:
                rework_resume_mode = "fallback_fresh"
            else:
                raw_previous = payload.get("previous_attempts")
                if isinstance(raw_previous, Sequence) and not isinstance(raw_previous, (str, bytes)):
                    previous_attempts = [item for item in raw_previous if isinstance(item, Mapping)]
                else:
                    previous_attempts = await self._load_previous_attempts(
                        parent_task_id,
                        str(payload.get("task_id") or ""),
                        attempt_id=payload.get("attempt_id") if type(payload.get("attempt_id")) is int else None,
                    )
                prev_session = resolve_rework_resume_session(
                    previous_attempts,
                    runtime_type=runtime.type,
                    profile_id=launch.profile.id,
                    workspace_dir=work_dir,
                    resume_args_fn=runtime.resume_args,
                )
                if prev_session is not None:
                    rework_resume_session_id = prev_session
                    rework_resume_mode = "resumed"
                    prompt = _build_rework_resume_prompt(payload, prompt)

        try:
            if hosted:
                handle = runtime.hosted_run(
                    launch.executable(self._config.claude_bin), cwd=work_dir, prompt_file=prompt_file,
                    launch=launch, max_turns=max_turns, timeout_s=run_timeout, session_dir=session_dir,
                    tools=RoomTurnTools(self.room_ops, token) if token else None,
                    limits=self._run_limits(launch, project, parent_task_id))
                if (wp := self._active.get(worker_id)) is not None:
                    wp.keepable = False
                    if isinstance(wp.handle, KeptRun):
                        wp.handle = None
            else:
                command = await asyncio.to_thread(run_command, launch.executable(self._config.claude_bin), cwd=work_dir,
                                      prompt_file=prompt_file, launch=launch, max_turns=max_turns,
                                      session_dir=session_dir)
                if rework_resume_session_id is not None:
                    command = _apply_resume_args(
                        command, runtime.resume_args(rework_resume_session_id), runtime_type=runtime.type
                    )
                if kept:
                    handle = KeptRun(runtime, command, launch=launch, cwd=work_dir, session_dir=session_dir,
                                     label=f"worker {worker_id}",
                                     run_dir=self._runtime_root / keeper.RUNS_DIR / worker_id,
                                     runtime_root=self._runtime_root, epoch=self._keeper.epoch,
                                     prompt_file=prompt_file, project_id=project_id,
                                     confinement_host=self._confinement_host,
                                     on_stale=self._on_stale or (lambda reason: None),
                                     grant=self.room_ops.export_run(worker_id) if self.room_ops else None)
                    handle.manifest.update({
                        "role": agent.value, "task_id": parent_task_id, "step_id": payload.get("task_id"),
                        "plan_id": payload.get("plan_id"), "step_key": payload.get("step_key"),
                        "instruction": payload.get("instruction"), "task_role": payload.get("task_role"),
                        "is_verify": is_verify, "started_at": started_at.isoformat(),
                        "attempt_id": payload.get("attempt_id"),
                        "severity": payload.get("severity") is True, "head": payload.get("head"),
                        "timeout_s": run_timeout, "max_turns": max_turns, "room_seat": seat is not None,
                        "reply": {"target": {"agent_type": envelope.source.agent_type,
                                             "agent_id": envelope.source.agent_id},
                                  "correlation_id": envelope.correlation_id, "metadata": envelope.metadata},
                        "consume": {"provider_id": launch.profile.provider.id, "model": launch.model,
                                    "launcher": launch.profile.runtime.launcher.value,
                                    "max_budget_usd": launch.max_budget_usd},
                    })
                    if lesson_delivery:
                        handle.manifest["lesson_injection_id"] = lesson_delivery["id"]
                    if verification is not None:
                        handle.manifest["verification"] = verification
                        handle.manifest["verification_source"] = verification_source
                    if (wp := self._active.get(worker_id)) is not None:
                        wp.keepable = True
                        wp.handle = handle  # register before activity and record writes can lose the lock
                else:
                    handle = ProcessRun(runtime, command, launch=launch, cwd=work_dir, session_dir=session_dir,
                                        prompt_file=prompt_file, max_turns=max_turns,
                                        runtime_root=self._runtime_root, project_id=project_id,
                                        confinement_host=self._confinement_host,
                                        task_budget_usd=execution.task_budget_usd if parent_task_id else None,
                                        label=f"worker {worker_id}",
                                        resume_session_id=rework_resume_session_id)
                    if (wp := self._active.get(worker_id)) is not None:
                        wp.keepable = False
                        if isinstance(wp.handle, KeptRun):
                            wp.handle = None
        except (RuntimeUnsupported, OSError) as exc:
            if lesson_delivery:
                await db_lesson_injection.abandon_injection(lesson_delivery["id"])
            problem = f"Cannot prepare {runtime.label}: {exc}"
            logger.error("worker %s: %s", worker_id, problem)
            if parent_task_id:
                await self._activity(parent_task_id, worker_id, "error", problem[:500], category=db_activity.ActivityCategory.PROGRESS)
            next_settings = await self._fallback_profile(agent_settings, agent, fallbacks, "start_error",
                                                         parent_task_id, worker_id)
            if next_settings is not None:
                await self._end_room_run(worker_id)
                return await self._prepare(envelope, is_verify=is_verify, started_at=started_at,
                                           agent_settings=next_settings, fallbacks=fallbacks)
            problem += self._refusal_note(worker_id)
            return _verify_failed(problem) if is_verify else _work_failed(problem)

        command = handle.command
        if parent_task_id:
            prompt_input = "over the runtime's protocol" if launch.steers else "on stdin"
            cmd_display = _display_command(command) + f"  (prompt {prompt_input}, {len(prompt)} chars)"
            try:
                await db_activity.insert_activity(
                    task_id=parent_task_id,
                    worker=worker_id,
                    kind="tool_use", category=db_activity.ActivityCategory.PROGRESS,
                    summary=f"$ {cmd_display}",
                    metadata={"cwd": work_dir},
                )
            except Exception:
                pass

        return RunContext(worker_id, parent_task_id, payload.get("task_id") or None, work_dir, prompt,
                          is_verify, launch, runtime, seat, run_timeout, started_at, hosted, command,
                          handle, system_prompt, severity=payload.get("severity") is True, head=payload.get("head"), git_warnings=warned,
                          verification=verification, verification_source=verification_source,
                          advisor_consult=consult if isinstance(consult := payload.get("advisor_consult"), int)
                          and not isinstance(consult, bool) else None,
                          attempt_id=attempt if type(attempt := payload.get("attempt_id")) is int else None,
                          lesson_block=lesson_block,
                          lesson_injection_id=lesson_delivery["id"] if lesson_delivery else None,
                          hosted_confinement=hosted_confinement,
                          rework_resume_session_id=rework_resume_session_id,
                          rework_resume_mode=rework_resume_mode)

    async def _execute(self, envelope: MessageEnvelope, *, is_verify: bool = False,
                       started_at: datetime | None = None) -> dict[str, Any]:
        fallbacks: list[dict[str, str]] = []
        tried_pool_accounts: set[str] = set()
        missed_input: list[str] = []
        settings = None
        verification = None
        verification_ctx = None
        lane = None
        rework_resume_fallback = False
        while True:
            try:
                ctx = await self._prepare(envelope, is_verify=is_verify, started_at=started_at,
                                          agent_settings=settings, fallbacks=fallbacks,
                                          rework_resume_fallback=rework_resume_fallback)
            except AcpFallbackError as exc:
                return _verify_failed(str(exc)) if is_verify else _work_failed(str(exc))
            if isinstance(ctx, dict):
                result = ctx
                if "engine_run" not in result and not result.get("prompt_blocked") and not result.get("refused"):
                    cause = failures.FailureCause.REPORT if result.get("failure") else failures.FailureCause.PROFILE
                    result = await self._control_failure(result, failures.Failure(cause))
                break
            if ctx.verification is not None:
                verification = verification if verification is not None else ctx.verification
                ctx.verification = verification
                verification_ctx = ctx
                if isinstance(ctx.handle, KeptRun):
                    ctx.handle.manifest["verification"] = verification
            timeout = None
            admission_refused = False
            try:
                if lane is None:
                    lane = await admission.worker_lane(ctx.parent_task_id, envelope.payload, role=ctx.launch.role)
                    if envelope.payload.get("failure_retry"):
                        lane = admission.Lane.RECOVERY
                if admission.enabled():
                    self._admission_waiting.add(ctx.worker_id)
                async with self._host_slot(ctx, lane):
                    async with self._account_slot(ctx, lane):
                        self._admission_waiting.discard(ctx.worker_id)
                        if admission.enabled():
                            ctx.started_at = datetime.now(timezone.utc)
                            if isinstance(ctx.handle, KeptRun):
                                ctx.handle.manifest["started_at"] = ctx.started_at.isoformat()
                        result = await self._execute_once(ctx, fallbacks)
            except _HostWaitExpired as exc:
                if ctx.handle is not None:
                    await ctx.handle.end()
                result = await self._control_failure(
                    _verify_failed(str(exc)) if is_verify else _work_failed(str(exc)),
                    failures.Failure(failures.FailureCause.HOST_OVERLOAD),
                    provider_id=ctx.launch.profile.provider.id)
                break
            except _QuotaWaitExpired as exc:
                if ctx.handle is not None:
                    await ctx.handle.end()
                result = await self._control_failure(
                    _verify_failed(str(exc)) if is_verify else _work_failed(str(exc)),
                    failures.Failure(failures.FailureCause.USAGE_LIMIT), provider_id=ctx.launch.profile.provider.id)
                result["engine_run"]["quota_exhausted"] = True
                break
            except asyncio.TimeoutError as exc:
                ctx.run_failure = attempts.RunFailure.TIMEOUT
                timeout = exc
            except (cost_guard.Denied, cost_guard.Held):
                admission_refused = True
                raise
            except Exception as exc:
                if not fallbacks:
                    raise
                result = _verify_failed(str(exc)) if is_verify else _work_failed(str(exc))
                break
            finally:
                self._admission_waiting.discard(ctx.worker_id)
                if ctx.lesson_injection_id is not None and not ctx.lesson_delivered:
                    # Admission or setup may exit before the transport even starts.
                    # The store changes only prepared rows; unknown sends stay uncertain.
                    await db_lesson_injection.abandon_injection(ctx.lesson_injection_id)
                if not admission_refused and not is_verify and not (isinstance(ctx.handle, KeptRun)
                                          and ctx.handle.state is KeptRunState.DETACHED):
                    await attempts.worker_finished(ctx.attempt_id, ctx.outcome, ctx.run_failure)
                if ctx.verification_writes is not None:
                    ctx.verification_writes.close()
            if timeout is None and result.get("failure") in (
                "verification_changed_code",
                "verification_unavailable",
                "no_progress_loop",
            ):
                break
            if timeout is None and ctx.rework_resume_failed and not rework_resume_fallback:
                rework_resume_fallback = True
                if ctx.parent_task_id:
                    await self._activity(
                        ctx.parent_task_id,
                        ctx.worker_id,
                        "phase",
                        "Rework session resume failed; falling back to a fresh cold launch",
                        metadata={
                            "rework_resume": "fallback_fresh",
                            "rework_resume_session_id": ctx.rework_resume_session_id,
                        },
                        category=db_activity.ActivityCategory.PROGRESS,
                    )
                self._clear_launching_kept(ctx.worker_id, ctx.handle)
                if (wp := self._active.get(ctx.worker_id)) is not None:
                    wp.keepable = False
                    if wp.handle is ctx.handle:
                        wp.handle = None
                    wp.process = None
                self._inputs.pop(ctx.worker_id, None)
                if (ready := self._input_ready.get(ctx.worker_id)) is not None:
                    ready.clear()
                if isinstance(ctx.handle, KeptRun):
                    await asyncio.to_thread(ctx.handle.release)
                if ctx.handle is not None:
                    missed_input.extend(ctx.handle.dropped_input())
                self._drop_reminders(ctx.worker_id)
                await self._end_room_run(ctx.worker_id)
                continue
            if self._engine_runs.get(ctx.worker_id, {}).get('network_unavailable') is not None:
                break  # Network recovery must run before any profile fallback can spend another model call.
            # Tier 1 failover: rotate to another healthy pooled OAuth account within the same Agent Profile
            # before freezing the logical provider or crossing to a fallback Agent Profile.
            pool_acct = getattr(ctx.launch, "pool_account", None)
            if (
                pool_acct is not None
                and ctx.last_failure is not None
                and ctx.last_failure.cause in (failures.FailureCause.RATE_LIMIT, failures.FailureCause.LOGIN)
                and len(tried_pool_accounts) < account_pool.MAX_POOL_HOPS
            ):
                tried_pool_accounts.add(pool_acct.account_id)
                next_acct = await account_pool.handle_account_failure_and_next(
                    pool_acct,
                    ctx.last_failure,
                    model=ctx.launch.model,
                    exclude=tried_pool_accounts,
                    resets_at=ctx.last_failure.resets_at,
                    record_id=ctx.last_record_id,
                    runtime_root=self._runtime_root,
                )
                if next_acct is not None:
                    if ctx.parent_task_id:
                        await self._activity(
                            ctx.parent_task_id,
                            ctx.worker_id,
                            "phase",
                            f"Provider account failover: {pool_acct.label} → {next_acct.label} "
                            f"({next_acct.quota_group} {ctx.last_failure.cause.value})",
                            metadata={
                                "event": "provider_pool_failover",
                                "provider_id": pool_acct.provider_id,
                                "from_account_id": pool_acct.account_id,
                                "to_account_id": next_acct.account_id,
                                "quota_group": next_acct.quota_group,
                                "cause": ctx.last_failure.cause.value,
                            },
                            category=db_activity.ActivityCategory.PROGRESS,
                        )
                    settings = replace(ctx.launch.settings, pool_account=next_acct)
                    self._clear_launching_kept(ctx.worker_id, ctx.handle)
                    if (wp := self._active.get(ctx.worker_id)) is not None:
                        wp.keepable = False
                        if wp.handle is ctx.handle:
                            wp.handle = None
                        wp.process = None
                    self._inputs.pop(ctx.worker_id, None)
                    if (ready := self._input_ready.get(ctx.worker_id)) is not None:
                        ready.clear()
                    if isinstance(ctx.handle, KeptRun):
                        await asyncio.to_thread(ctx.handle.release)
                    if ctx.handle is not None:
                        missed_input.extend(ctx.handle.dropped_input())
                    self._drop_reminders(ctx.worker_id)
                    await self._end_room_run(ctx.worker_id)
                    continue
                if admission.enabled() and ctx.last_failure.cause is failures.FailureCause.RATE_LIMIT:
                    earliest = await account_pool.earliest_pool_reset(pool_acct.provider_id, pool_acct.quota_group)
                    await admission.transition(
                        pool_acct.provider_id,
                        admission.QuotaFailure(earliest or ctx.last_failure.resets_at, ctx.last_record_id),
                    )
            if ctx.fallback_reason is None:
                if timeout is not None:
                    if not fallbacks:
                        raise timeout
                    result = _verify_failed(str(timeout)) if is_verify else _work_failed(str(timeout))
                break
            try:
                settings = await self._fallback_profile(ctx.launch.settings, ctx.launch.role, fallbacks,
                                                        ctx.fallback_reason, ctx.parent_task_id, ctx.worker_id)
            except AcpFallbackError as exc:
                result = _verify_failed(str(exc)) if is_verify else _work_failed(str(exc))
                break
            if settings is None:
                refused_code = self._fallback_refused.pop(ctx.worker_id, None)  # the event is recorded too
                if timeout is not None:
                    if not fallbacks:
                        raise timeout
                    result = _verify_failed(str(timeout)) if is_verify else _work_failed(str(timeout))
                if refused_code:
                    # The run keeps its failure, plus why it ended; the Planner records the refusal from the result.
                    result = {**_with_refusal_code(result, refused_code), "fallback_refused": refused_code}
                break
            self._clear_launching_kept(ctx.worker_id, ctx.handle)
            if (wp := self._active.get(ctx.worker_id)) is not None:
                wp.keepable = False
                if wp.handle is ctx.handle:
                    wp.handle = None
                wp.process = None
            self._inputs.pop(ctx.worker_id, None)
            if (ready := self._input_ready.get(ctx.worker_id)) is not None:
                ready.clear()
            if isinstance(ctx.handle, KeptRun):
                await asyncio.to_thread(ctx.handle.release)
            if ctx.handle is not None:
                missed_input.extend(ctx.handle.dropped_input())
            self._drop_reminders(ctx.worker_id)
            await self._end_room_run(ctx.worker_id)
        if not is_verify and isinstance(ctx, RunContext) and "runtime_id" not in result:
            result.update(head=await asyncio.to_thread(_git_head, ctx.work_dir), runtime_id=ctx.launch.profile.runtime.id)
        elif is_verify and envelope.payload.get("severity") is True:
            result = _severity_verdict(result)
        if verification_ctx is not None and "verification" not in result:
            result = await self._verification_result(verification_ctx, result)
        if missed_input:
            result = {**result, "missed_input": missed_input + result.get("missed_input", [])}
        if signal := self._engine_runs.get(envelope.target.agent_id):
            result = {**result, "engine_run": signal}
        return {**result, "fallback": fallbacks} if fallbacks else result

    @contextlib.asynccontextmanager
    async def _host_slot(self, ctx: RunContext, lane):
        """Host-level admission, taken before the account slot. Off mode is byte-identical (the gate yields at once).

        A background run that exhausts its bounded wait fails with the typed host_overload reason; a user task is
        never failed and asks for the operator instead. A stop while waiting cancels this context immediately.
        """
        if not host_admission.enabled():
            yield
            return
        self._admission_waiting.add(ctx.worker_id)

        async def on_wait(text: str) -> None:
            await self._activity(ctx.parent_task_id, ctx.worker_id, "phase", text,
                                 category=db_activity.ActivityCategory.PROGRESS)

        async def on_attention(reason) -> None:
            await self._activity(
                ctx.parent_task_id, ctx.worker_id, "phase",
                f"Host still overloaded ({reason.value}) after 10 minutes; the run keeps waiting. "
                "An operator can release it with host_admission.release.",
                category=db_activity.ActivityCategory.PROGRESS)

        try:
            async with host_admission.slot(
                    ctx.worker_id, lane,
                    on_wait=on_wait, on_attention=on_attention,
                    draining=lambda: self._drain is not None and self._drain.draining,
                    context={"task_id": ctx.parent_task_id}):
                yield
        except host_admission.HostAdmissionExpired as exc:
            raise _HostWaitExpired(exc.reason.value) from exc
        finally:
            self._admission_waiting.discard(ctx.worker_id)

    @contextlib.asynccontextmanager
    async def _account_slot(self, ctx: RunContext, lane):
        from .. import failure_handling
        from ..turn_admission import scheduled_quota_deadline

        service = failure_handling.get_service()
        act = service is not None and service.mode is failures.FailureTyping.ACT
        task = await db_tasks.get_task(ctx.parent_task_id) if act and ctx.parent_task_id else None
        schedule = (task or {}).get("schedule_id")
        timeout = None

        async def frozen(_):
            if act and schedule:
                deadline = await scheduled_quota_deadline(ctx.parent_task_id, schedule, service)
                timeout.reschedule(asyncio.get_running_loop().time() +
                    max(0, (deadline - datetime.now(timezone.utc)).total_seconds()))

        async def enter():
            slot = admission.slot(ctx.launch.profile.provider.id, lane, owner=ctx.worker_id, task_id=ctx.parent_task_id,
                on_wait=lambda text: self._activity(ctx.parent_task_id, ctx.worker_id, "phase", text, category=db_activity.ActivityCategory.PROGRESS,
                                                    metadata=admission.wait_metadata(ctx.worker_id)),
                draining=lambda: self._drain is not None and self._drain.draining,
                **({"on_frozen": frozen} if act and schedule else {}))
            await stack.enter_async_context(slot)

        async with contextlib.AsyncExitStack() as stack:
            if not act:
                await enter()
                yield
                return
            owner = asyncio.current_task()

            async def cancel_on_change():
                await service.wait_turn(365 * 86400, task_id=ctx.parent_task_id)
                owner.cancel()

            changed = asyncio.create_task(cancel_on_change())
            try:
                async with asyncio.timeout(None) as timeout:
                    await enter()
            except TimeoutError as exc:
                raise _QuotaWaitExpired("Scheduled task exhausted its quota wait deadline") from exc
            except asyncio.CancelledError:
                if service.mode is not failures.FailureTyping.ACT:
                    owner.uncancel()
                    raise RuntimeError("Failure handling mode changed while waiting for the account") from None
                raise
            finally:
                changed.cancel()
                await asyncio.gather(changed, return_exceptions=True)
            yield  # admission timeout covers the wait, never the actual run

    async def _fallback_profile(self, settings: AgentSettings, role: AgentType,
                                fallbacks: list[dict[str, str]], reason: str,
                                task_id: str, worker_id: str) -> AgentSettings | None:
        target = settings.profile.fallback_profile_id
        if target and settings.profile.runtime.type == "acp":
            raise AcpFallbackError("ACP Reviewer pilot cannot enter or leave a Profile fallback")
        if not target or len(fallbacks) >= 3 or target in {entry["from"] for entry in fallbacks} \
                or target == settings.profile.id:
            return None
        use = fallback_policy.use_for(role.value)
        try:
            next_settings = await fallback_settings(settings, role)
        except fallback_policy.CrossRuntimeFallbackRefused as exc:
            self._fallback_refused[worker_id] = exc.code
            logger.warning("worker %s: %s", worker_id, exc)
            if task_id:
                await self._activity(task_id, worker_id, fallback_policy.REFUSED_EVENT_KIND, str(exc)[:500],
                                     metadata={"event": fallback_policy.REFUSED_EVENT_KIND, "use": use,
                                               "from": exc.from_profile, "to": exc.to_profile,
                                               "reason": reason, "code": exc.code},
                                     category=db_activity.ActivityCategory.PROGRESS)
            return None
        if next_settings is not None:
            fallbacks.append({"from": settings.profile.id, "to": next_settings.profile.id, "reason": reason})
            if task_id:
                await self._activity(task_id, worker_id, "phase",
                                     f"Agent Profile fallback: {settings.profile.name} → {next_settings.profile.name} ({reason})",
                                     metadata=fallback_policy.event(use, settings.profile, next_settings.profile, reason),
                                     category=db_activity.ActivityCategory.PROGRESS)
        return next_settings

    def _refusal_note(self, worker_id: str) -> str:
        """The typed code of a refused cross-runtime fallback, as text for the run's failure; empty if none."""
        code = self._fallback_refused.pop(worker_id, None)
        return f" [{code}]" if code else ""

    async def _confinement_refused(self, ctx: RunContext, recorder: ClaudeRunRecorder,
                                  exc: ConfinementError) -> dict[str, Any]:
        ctx.fallback_reason = None
        ctx.run_failure = None
        error, record = await self._confinement_refusal_activity(ctx.parent_task_id, ctx.worker_id, exc)
        await recorder.annotate({**getattr(ctx.handle, "launch_record", {}), "process_confinement": record})
        await recorder.finish(output_text=None, result_event=None, error=error,
                              outcome=RunOutcome.RUN_FAILED.value,
                              failure=failures.Failure(failures.FailureCause.PROFILE))
        result = _verify_failed(error) if ctx.is_verify else _work_failed(error)
        return {**result, "process_confinement": record}

    async def _confinement_refusal_activity(self, task_id: str, worker_id: str,
                                           exc: ConfinementError) -> tuple[str, dict[str, str]]:
        detail = safe_error(redact(str(exc))) or "The process could not be confined."
        reason = exc.reason.value.lower()
        record = {"mode": "enforced", "reason": reason, "detail": detail}
        error = f"Process confinement refused [{reason}]: {detail} Check looper doctor."
        if task_id:
            await self._activity(task_id, worker_id, "error", error[:500],
                                 metadata={"process_confinement": record},
                                 category=db_activity.ActivityCategory.PROGRESS)
        return error, record

    async def _execute_once(self, ctx: RunContext, fallbacks: list[dict[str, str]]) -> dict[str, Any]:
        worker_id, parent_task_id, work_dir, prompt = ctx.worker_id, ctx.parent_task_id, ctx.work_dir, ctx.prompt
        command, launch, runtime, hosted, handle = ctx.command, ctx.launch, ctx.runtime, ctx.hosted, ctx.handle
        is_verify = ctx.is_verify
        role = "reviewer" if is_verify else "worker"
        task_step = _task_step_log(parent_task_id, ctx.step_id)
        assert handle is not None
        if isinstance(handle, KeptRun) and self._detaching_kept:
            raise asyncio.CancelledError  # shutdown won admission before this attempt could spawn
        recorder = ClaudeRunRecorder(
            agent_id=worker_id,
            task_id=parent_task_id,
            command=command,
            cwd=work_dir,
            input_text=prompt,
            step_id=ctx.step_id,
            system_prompt=ctx.system_prompt,
            launch=launch,
            whole_process=True,
            pid_of=lambda: handle.pid,
        )
        async with self._record_run(worker_id, recorder):
            if ctx.lesson_injection_id is not None:
                await db_lesson_injection.bind_injection_record(ctx.lesson_injection_id, recorder.record_id)
                await recorder.annotate({"lesson_injection_id": ctx.lesson_injection_id})
            if is_verify:
                await attempts.link_record(ctx.attempt_id, recorder.record_id)
            else:
                await attempts.worker_started(ctx.attempt_id, recorder.record_id, launch.profile.id)
            if self.room_ops is not None:
                self.room_ops.bind_subagents(worker_id, recorder, launch)
            if ctx.advisor_consult is not None:
                await recorder.annotate({"advisor_consult": ctx.advisor_consult})
            if ctx.rework_resume_mode is not None:
                await recorder.annotate({
                    "rework_resume": ctx.rework_resume_mode,
                    **({"rework_resume_session_id": ctx.rework_resume_session_id}
                       if ctx.rework_resume_session_id else {}),
                })
            if fallbacks:
                await recorder.annotate({"fallback_from": fallbacks[-1]["from"], "fallback": list(fallbacks)})
                if ctx.seat is not None and self.room_ops is not None:
                    await self.room_ops.room.presence_changed(parent_task_id, ctx.seat, online=True)
            logger.info("%s %s%s starting run: %s (cwd=%s)", role, worker_id, task_step, command[0], work_dir)
            try:
                if ctx.verification is not None and ctx.verification["git"]:
                    try:
                        root, paths = await asyncio.to_thread(_verification_write_paths, work_dir)
                        ctx.verification_writes = VerificationWrites(root, paths)
                        ctx.verification_writes.start()
                    except (OSError, subprocess.SubprocessError):
                        logger.warning("worker %s cannot start verification write monitoring", worker_id, exc_info=True)
                        if ctx.verification_writes is not None:
                            ctx.verification_writes.close()
                        if ctx.lesson_injection_id is not None:
                            await db_lesson_injection.abandon_injection(ctx.lesson_injection_id)
                        error = "Verification write monitoring unavailable; the agent was not started."
                        await handle.end()
                        await recorder.finish(output_text=None, result_event=None, error=error,
                                              outcome=RunOutcome.RUN_FAILED.value)
                        return {"status": "failed", "failure": "verification_unavailable", "error": error,
                                "summary": error, "verification": ctx.verification}
                if isinstance(handle, KeptRun):
                    handle.set_record(recorder.record_id)
                    self._launching_kept[worker_id] = (handle, asyncio.Event())
                if ctx.hosted_confinement:
                    await recorder.annotate({"process_confinement": ctx.hosted_confinement})
                await handle.launch()
                if manifest := getattr(handle, "launch_record", None):
                    await recorder.annotate(manifest)
                    confinement = manifest.get("process_confinement")
                    if parent_task_id and confinement and confinement["mode"] == "exempt":
                        reason = confinement.get("detail") or confinement["reason"]
                        await self._activity(parent_task_id, worker_id, "phase",
                                             f"Process confinement exempt: {reason}"[:500],
                                             metadata={"process_confinement": confinement},
                                             category=db_activity.ActivityCategory.PROGRESS)
                logger.info("%s %s%s run started (pid=%s)", role, worker_id, task_step, handle.pid)
                wp = self._active.get(worker_id)
                if wp is not None:
                    wp.handle = handle
                    if isinstance(handle, ProcessRun):
                        wp.process = handle.process
            except RuntimeUnsupported as exc:
                self._clear_launching_kept(worker_id, handle)
                if ctx.lesson_injection_id is not None:
                    await db_lesson_injection.abandon_injection(ctx.lesson_injection_id)
                ctx.fallback_reason = "start_error"
                await handle.end()
                error = f"Cannot prepare {runtime.label}: {exc}"
                await recorder.finish(output_text=None, result_event=None, error=error,
                                      outcome=RunOutcome.RUN_FAILED.value, failure=failures.start_failure(exc))
                result = _verify_failed(error) if is_verify else _work_failed(error)
                return await self._verification_result(ctx, result) if ctx.verification is not None else result
            except RunStartError as exc:
                self._clear_launching_kept(worker_id, handle)
                if ctx.lesson_injection_id is not None:
                    await db_lesson_injection.abandon_injection(ctx.lesson_injection_id)
                from ..process_confinement import ConfinementError

                if isinstance(exc, ConfinementError):
                    await handle.end()
                    result = await self._confinement_refused(ctx, recorder, exc)
                    return await self._verification_result(ctx, result) if ctx.verification is not None else result
                ctx.fallback_reason = None if runtime.type == "acp" else "start_error"
                if ctx.rework_resume_mode == "resumed" and runtime.type != "acp":
                    ctx.rework_resume_failed = True
                    ctx.fallback_reason = None
                if runtime.type == "acp":
                    await recorder.annotate(handle.launch_record)
                    await handle.end()
                if hosted:
                    await handle.end()
                logger.error("worker %s failed to start run: %s", worker_id, exc)
                error = f"Cannot start {runtime.label}: {exc}"
                await recorder.finish(output_text=None, result_event=None, error=error,
                                      outcome=RunOutcome.RUN_FAILED.value, failure=failures.start_failure(exc))
                result = _verify_failed(error) if is_verify and runtime.type == "acp" else {"status": "failed", "error": error}
                if runtime.type == "acp":
                    result["acp_write_policy"] = handle.launch_record.get("acp_write_policy")
                return await self._verification_result(ctx, result) if ctx.verification is not None else result
            except BaseException as exc:
                self._clear_launching_kept(worker_id, handle)
                if ctx.lesson_injection_id is not None:
                    await db_lesson_injection.mark_uncertain(ctx.lesson_injection_id)
                # Launch can fail after it has started a process. Stop it before
                # draining writes, just as the consuming path does on interruption.
                await handle.end()
                if ctx.verification is not None:
                    result = await self._verification_result(ctx, {"status": "failed", "error": str(exc)})
                    if not isinstance(exc, asyncio.CancelledError) and result.get("failure") == "verification_changed_code":
                        return result
                raise

            return await self._consume(ctx, handle, recorder, start=ConsumeStart.NEW)

    async def _consume(self, ctx: RunContext, handle: RunHandle, recorder: ClaudeRunRecorder, *,
                       start: ConsumeStart) -> dict[str, Any]:
        try:
            result = await self._consume_once(ctx, handle, recorder, start=start)
        except (asyncio.CancelledError, Exception) as exc:
            if isinstance(handle, KeptRun) and handle.state is KeptRunState.DETACHED:
                raise
            if ctx.verification is None:
                raise
            result = await self._verification_result(ctx, {"status": "failed", "error": str(exc)})
            if isinstance(exc, asyncio.CancelledError) or result.get("failure") not in (
                    "verification_changed_code", "verification_unavailable"):
                raise
            return result
        if ctx.verification is not None and "verification" not in result:
            result = await self._verification_result(ctx, result)
        git_warnings: list[ref_links.Finding] = []
        refused = await _git_dir_refusal(ctx.work_dir, git_warnings)
        if refused is None:
            await self._warn_git_dir(ctx.parent_task_id, ctx.worker_id, git_warnings, said=ctx.git_warnings)
        else:
            ctx.fallback_reason = None
            if ctx.parent_task_id:
                await self._activity(ctx.parent_task_id, ctx.worker_id, "error", refused[:500], category=db_activity.ActivityCategory.PROGRESS)
            failed = _verify_failed(refused) if ctx.is_verify else _work_failed(refused)
            return {**result, **failed}
        return result

    async def _warn_git_dir(self, task_id: str, worker_id: str, warnings: Sequence[ref_links.Finding],
                            said: Sequence[ref_links.Finding] = ()) -> tuple[ref_links.Finding, ...]:
        """Say once, in the task's activity, what of ``warnings`` was not already ``said``; every place said so far."""
        new = tuple(item for item in dict.fromkeys(warnings) if item not in said)
        if new:
            text = _git_dir_warning(new)
            logger.warning("worker %s: %s", worker_id, text)
            if task_id:
                await self._activity(task_id, worker_id, "error", text[:500], category=db_activity.ActivityCategory.PROGRESS)
        return (*said, *new)

    async def _consume_once(self, ctx: RunContext, handle: RunHandle, recorder: ClaudeRunRecorder, *,
                            start: ConsumeStart) -> dict[str, Any]:
        worker_id, parent_task_id, work_dir, prompt = ctx.worker_id, ctx.parent_task_id, ctx.work_dir, ctx.prompt
        is_verify, launch, runtime, seat = ctx.is_verify, ctx.launch, ctx.runtime, ctx.seat
        run_timeout, started_at, command = ctx.run_timeout, ctx.started_at, ctx.command
        waited, ended = False, False
        stderr: str | None = None
        attempt_stderr: list[str] = []
        resume_session_id: str | None = None
        restarted = False

        async def _end_run() -> None:
            nonlocal ended
            if not ended:
                ended = True
                await handle.end()

        channel = handle.channel
        input_ended = False
        can_wait = not is_verify and waits_without_turns(runtime) and channel is not None
        waiting: WaitingReport | None = None
        # Keep the interrupted wait until its turn reports, including a repair turn.
        waiting_turn: WaitingReport | None = None
        waiting_deadline: SleepAwareDeadline | None = None
        repairs = 0
        check_task: asyncio.Task | None = None
        storm_error: _ProcessStormError | None = None
        storm_task: asyncio.Task[None] | None = None
        storm_guard = (
            proc_tree.ProcessStormGuard(self._config.max_descendants)
            if not ctx.hosted and self._config.max_descendants and self._config.max_descendants > 0
            and self._config.storm_check_interval > 0
            else None
        )
        no_progress_detector = (
            no_progress.NoProgressDetector(
                max_identical_calls=self._config.no_progress_max_identical_calls,
                max_identical_errors=self._config.no_progress_max_identical_errors,
            )
            if self._config.no_progress_max_identical_calls
            and self._config.no_progress_max_identical_calls > 0
            and self._config.no_progress_max_identical_errors
            and self._config.no_progress_max_identical_errors > 0
            else None
        )
        tool_names_by_id: dict[str, str] = {}

        def _end_input() -> None:
            # Without this Claude would wait on stdin for another user turn.
            nonlocal input_ended
            self._inputs.pop(worker_id, None)
            if (reminders := self._reminders.get(worker_id)) is not None:
                if reminders.retry is not None:
                    reminders.retry.cancel()
                self._cancel_room_fallbacks(reminders)
            if not input_ended:
                channel.end_input()
                input_ended = True

        async def _waiting_activity(summary: str, metadata: dict[str, Any]) -> None:
            if parent_task_id:
                try:
                    await db_activity.insert_activity(task_id=parent_task_id, worker=worker_id, kind="phase", category=db_activity.ActivityCategory.PROGRESS,
                                                      summary=summary, metadata=metadata)
                except Exception:
                    logger.debug("failed to insert waiting activity", exc_info=True)

        async def _send_control(text: str) -> None:
            try:
                if await channel.send(text) is not DeliveryResult.REJECTED:
                    return
                logger.warning("worker %s rejected waiting input", worker_id)
            except Exception:
                logger.warning("worker %s waiting input failed", worker_id, exc_info=True)
            _end_input()

        async def _send_check() -> None:
            if waiting is not None and not input_ended:
                report = waiting
                delivered = await self._flush_reminder(worker_id)
                if delivered or waiting is not report or input_ended:
                    return
                await _send_control(
                    f"[Looper] {waiting.check_after_seconds} s have passed since you began waiting for: "
                    f"{waiting.waiting_for}. Check on it, then go on, wait again with a waiting report, "
                    "or end with your report.")

        def _cancel_check() -> None:
            if check_task is not None:
                check_task.cancel()

        def _arm_check() -> None:
            nonlocal check_task
            _cancel_check()
            report = waiting

            async def check() -> None:
                await _waiting_sleep(waiting_deadline.remaining() if waiting_deadline is not None else 0.0)
                if waiting is report:
                    await _send_check()

            check_task = asyncio.create_task(check())

        result_event: dict[str, Any] | None = None
        finished: dict[str, Any] | None = None  # the last result Claude wrote (result_event, unless capped)
        # The last result, for the run's cost (a session's totals), when a later turn answered only room
        # reminders: result_event stays the outcome then.
        last_result: dict[str, Any] | None = None

        replay_events, replay_started = 0, _awake_monotonic()

        async def _read_stream() -> None:
            nonlocal result_event, finished, last_result, replay_events
            nonlocal waiting, waiting_turn, waiting_deadline, repairs
            async for event in channel.events():
                model_event = runtime.is_model_event(event)
                ctx.model_events += int(model_event)
                # Replayed output cannot confirm a delivery left uncertain by a host crash.
                replaying = isinstance(handle, KeptRun) and handle.replaying
                if replaying:
                    recorder.account(event, replayed=True)
                    replay_events += 1
                else:
                    # On adoption the replay's usage must stop the first live event before any writes.
                    if recorder.cap_stop is None:
                        await recorder.record(event)
                if blocked := prompt_block(event, work_dir):
                    raise blocked
                if not replaying and (capped := recorder.cap_stop) is not None:
                    ctx.run_failure = attempts.RunFailure.RUN_CAP
                    # Over its per-run cap at the provider's prices: stopped now, ending with the cap's result.
                    # That result is Looper's, not a line the process wrote, so the transcript has to keep it.
                    result_event = capped.result_event
                    await recorder.record(result_event)
                    _end_input()
                    await _end_run()
                    return

                event_type = event.get("type", "")
                if event_type == "system" and event.get("subtype") == "user_message_receipt" \
                        and (reminders := self._reminders.get(worker_id)) is not None \
                        and reminders.receipt is RoomPush.STEER:
                    await self._room_history_item(worker_id, reminders, event.get("text") or "")
                # Background agents stream their own messages before the lead resumes.
                if waiting is not None and not event.get("parent_tool_use_id") and (event_type == "assistant" or
                        (event_type == "system" and event.get("subtype") == "init")):
                    _cancel_check()
                    waiting_turn, waiting = waiting, None
                    if (reminders := self._reminders.get(worker_id)) is not None:
                        reminders.waiting = False
                    if not replaying:
                        await _waiting_activity("Worker resumed while waiting", {"state": "resumed"})

                if event_type == "system" and parent_task_id and not replaying:
                    runner = event.get("runner") or {}
                    reminders = self._reminders.get(worker_id)
                    if reminders is not None and reminders.receipt is RoomPush.RUNNER \
                            and runner.get("message_id") in reminders.uuids:
                        through = reminders.uuids[runner["message_id"]]
                        if event.get("subtype") == "steer_applied":
                            if (entry := reminders.steered.get(through)) is not None:
                                entry.observed = True
                                await self._confirm_room_prefix(worker_id, reminders)
                                await self._activity(parent_task_id, worker_id, "phase",
                                                     "Room messages " + ", ".join(f"#{i}" for i in entry.delivery.ids)
                                                     + f" reached the model (after request {runner.get('after_request_id')})", category=db_activity.ActivityCategory.PROGRESS)
                        elif event.get("subtype") == "steer_dropped":
                            # Confirming any later delivery would also mark this dropped prefix read.
                            reminders.receipts_closed = True
                            reminders.steered.clear()
                            await self._activity(parent_task_id, worker_id, "phase",
                                                 f"Room delivery dropped ({runner.get('reason')}); its messages stay unread", category=db_activity.ActivityCategory.PROGRESS)
                    elif event.get("subtype") == "steer_applied":
                        await self._activity(parent_task_id, worker_id, "phase",
                                             "Planner message reached the model in the run's turn "
                                             f"(after request {runner.get('after_request_id')})", category=db_activity.ActivityCategory.PROGRESS)
                    elif event.get("subtype") == "steer_dropped":
                        await self._activity(parent_task_id, worker_id, "phase",
                                             f"Planner message dropped ({runner.get('reason')}); "
                                             "kept for the Planner's decision", category=db_activity.ActivityCategory.PROGRESS)

                if event_type == "assistant":
                    msg = event.get("message", {})
                    content_blocks = msg.get("content", [])
                    if not isinstance(content_blocks, list):
                        content_blocks = []
                    if (reminders := self._reminders.get(worker_id)) is not None and (
                            calls := sum(1 for b in content_blocks if b.get("type") == "tool_use")):
                        # A tool call runs: a reminder written now is folded into this turn.
                        reminders.tools_running += calls
                        if not replaying:
                            if reminders.receipt is RoomPush.STEER:
                                # RPC acknowledgements are read by this same events iterator.
                                self._retry_reminder(worker_id, reminders, 0)
                            else:
                                await self._flush_reminder(worker_id)
                    for block in content_blocks:
                        block_type = block.get("type", "")
                        if block_type == "tool_use":
                            tool_name = block.get("name", "unknown")
                            tool_input = block.get("input", {})
                            tool_use_id = block.get("id")
                            if isinstance(tool_use_id, str) and tool_use_id:
                                tool_names_by_id[tool_use_id] = tool_name
                            summary = runtime.tool_summary(tool_name, tool_input)
                            if parent_task_id and not replaying:
                                try:
                                    await db_activity.insert_activity(
                                        task_id=parent_task_id,
                                        worker=worker_id,
                                        kind="tool_use", category=db_activity.ActivityCategory.PROGRESS,
                                        summary=summary,
                                    )
                                except Exception:
                                    logger.debug("failed to insert tool_use activity", exc_info=True)
                            if no_progress_detector is not None:
                                tripped = no_progress_detector.observe_tool_call(tool_name, tool_input)
                                if tripped is not None and not replaying:
                                    logger.warning("worker %s: no_progress_loop tripped on tool_use (%s)",
                                                   worker_id, tripped.summary)
                                    raise _NoProgressLoopError(tripped)
                        elif block_type == "text":
                            text = block.get("text", "")
                            if text:
                                if parent_task_id and not replaying and len(text.strip()) > 5:
                                    try:
                                        await db_activity.insert_activity(
                                            task_id=parent_task_id,
                                            worker=worker_id,
                                            # Worker output is progress: only a message addressed to the operator makes a task unread.
                                            kind="text", category=db_activity.ActivityCategory.PROGRESS,
                                            summary=text[:300],
                                        )
                                    except Exception:
                                        logger.debug("failed to insert text activity", exc_info=True)

                elif event_type == "user":
                    content = (event.get("message") or {}).get("content")
                    if no_progress_detector is not None and isinstance(content, list):
                        for block in content:
                            if not isinstance(block, dict) or block.get("type") != "tool_result":
                                continue
                            tool_use_id = block.get("tool_use_id")
                            tool_name = (
                                tool_names_by_id.pop(tool_use_id, "")
                                if isinstance(tool_use_id, str) and tool_use_id
                                else ""
                            ) or str(block.get("name") or "")
                            tripped = no_progress_detector.observe_tool_result(
                                tool_name,
                                bool(block.get("is_error")),
                                no_progress.extract_tool_result_text(block.get("content")),
                            )
                            if tripped is not None and not replaying:
                                logger.warning("worker %s: no_progress_loop tripped on tool_result (%s)",
                                               worker_id, tripped.summary)
                                raise _NoProgressLoopError(tripped)
                    if (reminders := self._reminders.get(worker_id)) is not None:
                        if reminders.receipt is not RoomPush.RUNNER and event.get("isReplay") is True \
                                and event.get("uuid") in reminders.uuids:
                            if (through := uuid_through(event.get("uuid"))) is not None:
                                if reminders.receipt is RoomPush.STEER:
                                    if (entry := reminders.steered.get(through)) is not None:
                                        entry.observed = True
                                    await self._confirm_room_prefix(worker_id, reminders)
                                else:
                                    await self._confirm_delivery(worker_id, reminders, through)
                        done = sum(1 for b in content if isinstance(b, dict) and b.get("type") == "tool_result") \
                            if isinstance(content, list) else 0
                        reminders.tools_running = max(0, reminders.tools_running - done)
                        if done and not reminders.tools_running and reminders.receipt is RoomPush.STEER:
                            for entry in reminders.steered.values():
                                self._room_item_fallback(worker_id, reminders, entry)

                elif event_type == "result":
                    # Background work (an agent team's teammates) can end in turns of Claude's own after this
                    # one, each with a result of its own, also once stdin is closed: the run's last result is
                    # its outcome, unless its turn only answered room reminders after input ended or without
                    # a status report. While input is open, a reminder can wake a waiting Worker to report.
                    reminders = self._reminders.get(worker_id)
                    if reminders is not None and reminders.receipt is not RoomPush.RUNNER:
                        for value in event.get("user_message_uuids") or []:
                            if value in reminders.uuids and (through := uuid_through(value)) is not None:
                                await self._confirm_delivery(worker_id, reminders, through)
                    reminder_only = result_event is not None and reminders is not None \
                        and answers_only_reminders(event, reminders.uuids) \
                        and (input_ended or extract_report(str(event.get("result") or ""), "status") is None)
                    if reminder_only:
                        last_result = finished = event
                        logger.info("worker %s: a turn that only answered room reminders keeps the outcome "
                                    "before it", worker_id)
                    else:
                        result_event = finished = event
                        last_result = None
                    if input_ended:
                        continue
                    if reminder_only and (waiting is not None or waiting_turn is not None):
                        waiting, waiting_turn = waiting or waiting_turn, None
                        reminders.waiting = True
                        if not replaying:
                            _arm_check()
                        continue
                    found = waiting_report(event) if can_wait else None
                    if isinstance(found, WaitingReport):
                        waiting, waiting_turn, repairs = found, None, 0
                        waiting_deadline = SleepAwareDeadline(found.check_after_seconds, clock=_awake_monotonic)
                        if reminders is not None:
                            reminders.waiting = True
                            if not replaying:
                                await self._flush_reminder(worker_id)
                        if not replaying:
                            _arm_check()
                            await _waiting_activity(
                                f"Worker waits for: {found.waiting_for} "
                                f"(checks again in {found.check_after_seconds / 60:g} min)",
                                {"state": "waiting", "check_after_seconds": found.check_after_seconds})
                    else:
                        missing = can_wait and (waiting is not None or waiting_turn is not None) \
                            and not event.get("is_error") and event.get("subtype") == "success" \
                            and extract_report(str(event.get("result") or ""), "status") is None
                        if repairs == 0 and (isinstance(found, str) or missing):
                            repairs = 1
                            if not replaying:
                                await _send_control(
                                    f"[Looper] Your waiting report was not taken: {found}. End your message "
                                    "with a valid waiting report or with your report." if isinstance(found, str) else
                                    "[Looper] Your message ended without a JSON report while you were waiting. "
                                    "End it with a waiting report to keep waiting, or with your report.")
                        else:
                            _cancel_check()
                            _end_input()

        async def _read_output() -> None:
            nonlocal result_event
            if start is ConsumeStart.NEW:
                await _read_stream()
                return
            reading = asyncio.create_task(_read_stream())
            boundary = asyncio.create_task(handle.replay_finished.wait())
            try:
                await asyncio.wait((reading, boundary), return_when=asyncio.FIRST_COMPLETED)
                if boundary.done():
                    logger.info("adopt run=%s replay_events=%d replay_ms=%d", worker_id, replay_events,
                                int((_awake_monotonic() - replay_started) * 1000))
                    if waiting is not None:
                        _cancel_check()
                        if (capped := recorder.cap_stop) is not None:
                            ctx.run_failure = attempts.RunFailure.RUN_CAP
                            result_event = capped.result_event
                            await recorder.record(result_event)
                            _end_input()
                            await _end_run()
                            return
                        await _send_check()
                await reading
            finally:
                reading.cancel()
                boundary.cancel()
                await asyncio.gather(reading, boundary, return_exceptions=True)

        async def _report_finished(event: dict[str, Any]) -> None:
            # The run's cost as recorded: Claude Code's figure, or its tokens at the provider's prices.
            cost = run_usage(event, price=launch.price).cost_usd if launch.price is not None \
                else event.get("total_cost_usd", event.get("cost_usd"))
            duration_ms = event.get("duration_ms")
            if parent_task_id:
                try:
                    parts = ["Worker finished"]
                    if cost is not None:
                        parts[0] = f"Worker finished (cost: ${cost:.4f})"
                    meta: dict[str, Any] = {}
                    if cost is not None:
                        meta["cost_usd"] = cost
                    if duration_ms is not None:
                        meta["duration_ms"] = duration_ms
                    await db_activity.insert_activity(
                        task_id=parent_task_id,
                        worker=worker_id,
                        kind="phase", category=db_activity.ActivityCategory.PROGRESS,
                        summary=parts[0],
                        metadata=meta or None,
                    )
                except Exception:
                    logger.debug("failed to insert result activity", exc_info=True)

        async def _read_monitored() -> None:
            nonlocal storm_error, storm_task
            if storm_guard is None:
                await _read_output()
                return
            read_task = asyncio.create_task(_read_output())

            async def _watch_storm() -> None:
                nonlocal storm_error
                interval = self._config.storm_check_interval
                while not read_task.done():
                    await asyncio.sleep(interval)
                    if read_task.done():
                        return
                    pid = handle.pid
                    if pid is None:
                        continue
                    tripped, count = await asyncio.to_thread(storm_guard.check, pid)
                    if tripped:
                        storm_error = _ProcessStormError(pid, count, storm_guard.max_descendants)
                        logger.error("worker %s: %s", worker_id, storm_error)
                        read_task.cancel()
                        return

            storm_task = asyncio.create_task(_watch_storm())
            try:
                await read_task
            except asyncio.CancelledError:
                if storm_error is not None:
                    raise storm_error from None
                raise
            finally:
                if storm_task is not None and not storm_task.done():
                    storm_task.cancel()
                if storm_task is not None:
                    await asyncio.gather(storm_task, return_exceptions=True)
                    storm_task = None
                if not read_task.done():
                    read_task.cancel()
                    await asyncio.gather(read_task, return_exceptions=True)

        try:
            remaining = run_timeout
            if start is ConsumeStart.ADOPTED and run_timeout > 0:
                remaining -= (datetime.now(timezone.utc) - started_at).total_seconds()
                if remaining <= 0:
                    raise asyncio.TimeoutError
            deadline = SleepAwareDeadline(remaining, clock=_awake_monotonic) if run_timeout > 0 else None
            while True:
                attempt_model_events = ctx.model_events
                try:
                    if start is ConsumeStart.NEW:
                        if isinstance(channel, CursorChannel) and resume_session_id:
                            await channel.start(CONTINUATION_PROMPT, resume=True)
                        else:
                            await channel.start(prompt)
                        if ctx.lesson_injection_id is not None and not ctx.lesson_delivered:
                            await db_lesson_injection.mark_delivered(ctx.lesson_injection_id,
                                                                    record_id=recorder.record_id)
                            ctx.lesson_delivered = True
                    self._inputs[worker_id] = channel
                    if ready := self._input_ready.get(worker_id):
                        ready.set()
                    if seat is not None and (push := room_push(launch)) is not RoomPush.NONE:
                        self._reminders.setdefault(worker_id, self._room_reminders(
                            parent_task_id, seat, receipt=push,
                            receipt_fallback=runtime.room_receipt_fallback))
                except (BrokenPipeError, ConnectionResetError):
                    if ctx.lesson_injection_id is not None and not ctx.lesson_delivered:
                        await db_lesson_injection.mark_uncertain(ctx.lesson_injection_id)
                    # The process exited before reading; its output decides the outcome.
                    logger.warning("worker %s: Claude closed stdin before the prompt was sent", worker_id)
                if (ready := self._input_ready.get(worker_id)) is not None:
                    ready.set()
                launching = self._launching_kept.get(worker_id)
                if launching is not None and launching[0] is handle:
                    launching[1].set()

                await asyncio.wait_for(_read_monitored(), timeout=deadline.remaining()
                                       if deadline is not None else None)
                _end_input()
                if runtime.type == "acp":
                    # A v1 prompt response ends the review, not necessarily the CLI process.
                    await _end_run()
                    return_code = await handle.wait()
                else:
                    return_code = await asyncio.wait_for(handle.wait(), timeout=deadline.remaining()
                                                         if deadline is not None else None)
                waited = True
                result_ok = (result_event is not None and not result_event.get("is_error")
                             and result_event.get("subtype") == "success")
                if not result_ok:
                    # Diagnose failures within this run's budget, including non-Cursor exits.
                    stderr = await asyncio.wait_for(handle.error_output(), timeout=deadline.remaining()
                                                    if deadline is not None else None)
                if runtime.type != "cursor-agent" or result_event is not None:
                    break
                assert stderr is not None
                attempt_stderr.append(stderr)
                # Init names a chat before Cursor stores the task. Only model
                # output from this attempt proves a continuation has its context.
                if isinstance(channel, CursorChannel) and ctx.model_events > attempt_model_events:
                    resume_session_id = channel.stream.session_id or resume_session_id
                else:
                    resume_session_id = None
                if ended or return_code not in (0, 1) or cursor_failure(result_event, stderr) is None \
                        or not isinstance(handle, ProcessRun) or len(attempt_stderr) > 3 \
                        or (not resume_session_id and restarted):
                    if len(attempt_stderr) > 1:
                        stderr = retry_stderr(*attempt_stderr)
                    break
                # The CLI exited; keep this run's helper and original deadline.
                ended = True
                if deadline is not None and deadline.expired():
                    raise asyncio.TimeoutError
                event = retry_event(stderr, attempt=len(attempt_stderr),
                                    mode="resume" if resume_session_id else "restart")
                restarted = restarted or not resume_session_id
                await recorder.record(event)
                if parent_task_id:
                    await self._activity(parent_task_id, worker_id, "phase", event["summary"], category=db_activity.ActivityCategory.PROGRESS)
                if deadline is not None and deadline.expired():
                    raise asyncio.TimeoutError
                # Reuse the prepared inputs and this run's private directory. Only
                # the process and its channel are fresh; this is still one run.
                retry_command = (
                    _apply_resume_args(command, runtime.resume_args(resume_session_id), runtime_type=runtime.type)
                    if resume_session_id
                    else list(command)
                )
                handle = ProcessRun(runtime, retry_command, launch=launch, cwd=work_dir,
                                    session_dir=handle._session_dir, prompt_file=handle._prompt_file,
                                    max_turns=handle._max_turns, label=f"worker {worker_id}",
                                    runtime_root=handle._runtime_root, project_id=handle._project_id,
                                    confinement_host=handle._confinement_host,
                                    resume_session_id=resume_session_id)
                waited, ended, input_ended = False, False, False
                await handle.launch()
                channel = handle.channel
                if (wp := self._active.get(worker_id)) is not None:
                    wp.handle, wp.process = handle, handle.process
        except BaseException as exc:
            if ctx.lesson_injection_id is not None and not ctx.lesson_delivered:
                await db_lesson_injection.mark_uncertain(ctx.lesson_injection_id)
            if isinstance(handle, KeptRun) and handle.state is KeptRunState.DETACHED:
                recorder.detach()
                raise
            _end_input()
            # Never leave Claude, or anything it started, running unsupervised once the worker gives up.
            await _end_run()
            from ..process_confinement import ConfinementError

            if isinstance(exc, ConfinementError):
                return await self._confinement_refused(ctx, recorder, exc)
            if isinstance(exc, _ProcessStormError):
                ctx.fallback_reason = None
                ctx.run_failure = attempts.RunFailure.CRASH
                error = str(exc)
                storm_meta = {
                    "reason": "process_storm",
                    "pid": exc.pid,
                    "descendants": exc.count,
                    "limit": exc.limit,
                }
                await recorder.annotate({"process_storm": storm_meta})
                await recorder.finish(output_text=None, result_event=result_event, error=error,
                                      outcome=RunOutcome.RUN_FAILED.value, status=ended_by(exc))
                if parent_task_id:
                    await self._activity(parent_task_id, worker_id, "error", error,
                                         metadata=storm_meta, category=db_activity.ActivityCategory.PROGRESS)
                failed = _verify_failed(error) if is_verify else _work_failed(error, failure="process_storm")
                return {**failed, "failure": "process_storm", "process_storm": storm_meta}
            if isinstance(exc, _NoProgressLoopError):
                ctx.fallback_reason = None
                ctx.rework_resume_failed = False
                error = str(exc)
                no_progress_meta = exc.tripped.to_metadata()
                await recorder.annotate({"no_progress": no_progress_meta})
                await recorder.finish(output_text=None, result_event=result_event, error=error,
                                      outcome=RunOutcome.RUN_FAILED.value, status=ended_by(exc))
                if parent_task_id:
                    await self._activity(parent_task_id, worker_id, "error", error[:500],
                                         metadata={"no_progress": no_progress_meta},
                                         category=db_activity.ActivityCategory.PROGRESS)
                failed = _verify_failed(error) if is_verify else _work_failed(error, failure="no_progress_loop")
                return {**failed, "failure": "no_progress_loop", "no_progress": no_progress_meta}
            if isinstance(exc, TurnBlocked):
                error = str(exc)
                await recorder.finish(output_text=None, result_event=result_event, error=error,
                                      outcome=RunOutcome.RUN_FAILED.value)
                if parent_task_id:
                    await self._activity(parent_task_id, worker_id, "error", error, category=db_activity.ActivityCategory.PROGRESS)
                failed = _verify_failed(error) if is_verify else _work_failed(error)
                return {**failed, "error": error,
                        "prompt_blocked": {"reason": exc.reason, "work_dir": exc.work_dir}}
            timed_out = isinstance(exc, asyncio.TimeoutError)
            error = (
                f"{runtime.label if runtime.type == 'acp' else 'Claude'} ran longer than the {run_timeout} s limit (timeout_seconds)" if timed_out
                else str(exc) if isinstance(exc, KeeperLost)
                else f"worker stopped reading Claude: {type(exc).__name__}"
            )
            if waiting is not None:
                error += f"; the Worker ended while waiting for: {waiting.waiting_for[:200]}"
            if not is_verify and isinstance(exc, asyncio.CancelledError):
                # Detached runs returned above; guidance metadata must not prevent record closure.
                with contextlib.suppress(Exception):
                    if await worker_interruption.enabled():
                        reason = (worker_interruption.InterruptionReason.DEPLOY_DRAIN
                                  if self._drain is not None and self._drain.draining
                                  else worker_interruption.InterruptionReason.RUN_STOPPED)
                        await recorder.annotate({"interruption_reason": reason.value})
            await recorder.finish(output_text=None, result_event=result_event, error=error,
                                  outcome=RunOutcome.RUN_FAILED.value, status=ended_by(exc),
                                  failure=failures.TIMED_OUT if timed_out else None)
            if timed_out:
                raise asyncio.TimeoutError(error) from exc
            raise
        finally:
            _cancel_check()
            if check_task is not None:
                await asyncio.gather(check_task, return_exceptions=True)
            if storm_task is not None:
                storm_task.cancel()
                await asyncio.gather(storm_task, return_exceptions=True)
            self._inputs.pop(worker_id, None)
            launching = self._launching_kept.get(worker_id)
            if launching is not None and launching[0] is handle:
                self._launching_kept.pop(worker_id, None)
                launching[1].set()
            if not waited or ctx.verification is not None or runtime.type == "acp":
                # Successful CLIs can leave children behind. End the whole run
                # before the write monitor drains, including their final writes.
                await _end_run()
        if finished is not None and finished in (result_event, last_result):
            await _report_finished(finished)
        # The cost is the last result's (the session's totals); the outcome is result_event's.
        recorded = last_result or result_event
        if (result_event or {}).get("subtype") == "error_max_budget_usd":
            ctx.run_failure = attempts.RunFailure.RUN_CAP
        elif result_event is None and return_code != 0:
            ctx.run_failure = attempts.RunFailure.CRASH

        final_text = str((result_event or {}).get("result") or "") or None
        # A successful result decides the outcome even when the process then
        # exits non-zero: Claude Code can exit 1 for reasons unrelated to the
        # work (an MCP server or hook erroring on teardown, for example). Only
        # when there is no usable result does the exit code become the failure.
        detail = (runtime.failure_detail(result_event, launch=launch, command=command, pid=handle.pid)
                  if not result_ok else None)
        errors = (result_event or {}).get("errors") or []
        if isinstance(runtime, CodexRuntime) and result_event is not None and result_event.get("is_error"):
            detail = safe_error(redact("\n".join(str(error) for error in errors))) or detail
        # A launcher can report a model refusal as a zero-turn error even when it exits 0.
        # Codex's failed results omit num_turns; model events below remain the work boundary.
        launch_refused = (result_event is not None and result_event.get("is_error") is True
                          and ((type(result_event.get("num_turns")) is int and result_event["num_turns"] == 0)
                               or (isinstance(runtime, CodexRuntime) and "num_turns" not in result_event)))
        launch_ended_without_result = not launch.exit_code_reliable and result_event is None
        if ((return_code != 0 or launch_refused or launch_ended_without_result)
                and runtime.first_event_known and ctx.model_events == 0
                and not result_ok and runtime.budget_error(result_event) is None):
            message = safe_error(redact(detail or (str(errors[0]) if errors else "") or stderr or ""), limit=None)
            message = message or f"{runtime.label} exited with code {return_code}"
            ctx.fallback_reason = f"exited before any model event: {message.splitlines()[0]}"[:299]
        if (
            ctx.rework_resume_mode == "resumed"
            and not result_ok
            and runtime.budget_error(result_event) is None
        ):
            resume_error_text = "\n".join(
                part for part in (
                    stderr or "",
                    detail or "",
                    *(str(item) for item in errors),
                    str((result_event or {}).get("result") or ""),
                )
                if part
            )
            if (return_code != 0 and ctx.model_events == 0) or _is_session_resume_error(resume_error_text):
                ctx.rework_resume_failed = True
                ctx.fallback_reason = None
        # A run stopped at its spend cap exits non-zero too; its result says why.
        if ((return_code != 0 or not launch.exit_code_reliable or result_event is None or len(attempt_stderr) > 1)
                and not result_ok
                and runtime.budget_error(result_event) is None and not detail):
            stderr = safe_error(redact(stderr or ""), limit=None)
            error = (f"{runtime.label} through TTADK ended without a result" if not launch.exit_code_reliable
                     else f"{runtime.label} ended without a result" if return_code == 0 and result_event is None
                     else f"{runtime.label} exited with code {return_code}")
            if not launch.exit_code_reliable:
                from ..runtimes.ttadk import error_tail

                stderr = error_tail(stderr)
                if stderr:
                    error += f": {stderr}"
            elif len(attempt_stderr) > 1:
                error += f": {stderr}"
            elif stderr.strip():
                error += f": {stderr.strip()[:500]}"
            await recorder.finish(output_text=final_text, result_event=recorded, error=error,
                                  outcome=RunOutcome.RUN_FAILED.value)
            if getattr(launch, "pool_account", None) is not None and hasattr(recorder, "failure_signal"):
                ctx.last_failure = recorder.failure_signal()
                ctx.last_record_id = getattr(recorder, "record_id", None)
            return {"status": "failed", "error": error,
                    "stderr": stderr[:500] if launch.exit_code_reliable and len(attempt_stderr) <= 1 else stderr}
        if return_code != 0 and result_ok:
            logger.warning(
                "worker %s: Claude exited %d but produced a successful result; judging the result",
                worker_id, return_code,
            )

        outcome = await asyncio.to_thread(judge_result, result_event, work_dir=Path(work_dir), is_verify=is_verify,
                                          started_at=started_at, runtime_label=runtime.label, runtime_type=runtime.type,
                                          failure_detail=detail,
                                          severity=ctx.severity,
                                          **({"lesson_ids": ctx.lesson_block.candidate_ids}
                                             if ctx.lesson_delivered else {}))
        if ctx.lesson_delivered and ctx.lesson_injection_id is not None:
            report = (extract_report(str((result_event or {}).get("result") or ""),
                                     "passed" if is_verify else "status") or {}) if (
                result_event and result_event.get("subtype") == "success" and not result_event.get("is_error")) else {}
            refs = lesson_injection.parse_references(report, ctx.lesson_block.candidate_ids)
            reference_result = await db_lesson_injection.apply_references(ctx.lesson_injection_id, refs)
            await recorder.annotate({"lesson_references": reference_result})
        if not is_verify:
            outcome.update(head=await asyncio.to_thread(_git_head, work_dir), runtime_id=launch.profile.runtime.id)
        elif ctx.head is not None and await asyncio.to_thread(_git_head, work_dir) != ctx.head:
            outcome = {**outcome, "passed": False, "failure": "head_moved",
                       "findings": [*outcome.get("findings", []),
                                    {"severity": "blocking", "where": "HEAD", "text": "head_moved"}]}
        if ctx.verification is not None:
            report = extract_report(str((result_event or {}).get("result") or ""), "status")
            outcome = await self._verification_result(ctx, outcome, report=report)
        if (elsewhere := reported_files.locations(outcome.get("found_elsewhere"))) and parent_task_id:
            places = []
            for item in elsewhere:
                where = (f"in worktree {item['worktree']} on {item['branch']}" if item["where"] == "worktree"
                         else f"in commit {item['commit'][:12]}")
                places.append(f"{item['path']} {'deleted ' if item['deleted'] else ''}{where}")
            await self._activity(parent_task_id, worker_id, "phase",
                                 ("Reported files found outside the working directory: "
                                  + "; ".join(places))[:500], category=db_activity.ActivityCategory.PROGRESS)
        # A review that says "not passed" is still a successful run; a runtime
        # failure is a run error for either role.
        error = outcome.get("error") if not is_verify and outcome.get("status") == "failed" else None
        if is_verify and result_event is not None and result_event.get("is_error"):
            error = outcome.get("summary")
        diagnostics = _ReportDiagnostics()
        ctx.outcome = run_outcome(result_event, outcome, is_verify=is_verify, diagnostics=diagnostics)
        await recorder.finish(output_text=final_text, result_event=recorded, error=error,
                              outcome=ctx.outcome.value)
        if getattr(launch, "pool_account", None) is not None and hasattr(recorder, "failure_signal"):
            ctx.last_failure = recorder.failure_signal()
            ctx.last_record_id = getattr(recorder, "record_id", None)
        if diagnostics.repaired:
            await recorder.annotate({"report_repaired": True})
        return outcome

    async def _verification_result(self, ctx: RunContext, result: dict[str, Any], *,
                                   report: dict[str, Any] | None = None) -> dict[str, Any]:
        before = ctx.verification
        assert before is not None
        writes = getattr(ctx, "verification_writes", None)
        written_paths = []
        monitoring_error = False
        if writes is not None:
            try:
                written_paths = writes.finish()
            except OSError:
                monitoring_error = True
        after = await asyncio.to_thread(_verification_snapshot, ctx.work_dir)
        details = {**before, "head_after": after["head"], "status_sha256_after": after["status_sha256"],
                   "content_sha256_after": after.get("content_sha256"), "written_paths": written_paths}
        reported = report if report is not None else result
        reasons = []
        if written_paths:
            reasons.append("file writes recorded during verification")
        if any(source.get("changed_files") or source.get("deleted_files") for source in (reported, result)):
            reasons.append("reported file changes")
        if before.get("error") or (before["git"] and (not after["git"] or after.get("error"))):
            reasons.append("repository state unavailable")
        if before["git"] and before["head"] != after["head"]:
            reasons.append("HEAD changed")
        if before["git"] and before["status_sha256"] != after["status_sha256"]:
            reasons.append("working tree changed")
        if before["git"] and any(before.get(key) != after.get(key) for key in ("content_sha256", "index_sha256")):
            reasons.append("file contents or index changed")
        if reasons:
            if before["git"]:
                details["restored"] = await self._restore_verification_baseline(
                    ctx.parent_task_id, ctx.step_id, ctx.work_dir,
                    getattr(ctx, "verification_source", None) or ctx.work_dir)
                if not details["restored"]:
                    reasons.append("baseline restoration failed; repair required")
            error = "Verification changed the code: " + "; ".join(reasons)
            result = {**result, "status": "failed", "failure": "verification_changed_code",
                      "error": error, "summary": error}
            if ctx.parent_task_id:
                await self._activity(ctx.parent_task_id, ctx.worker_id, "error", error, category=db_activity.ActivityCategory.PROGRESS)
        if before.get("limitation") == "report_only":
            note = "Verification guard: report only (working directory is not a Git repository)."
            result = {**result, "summary": f"{result.get('summary') or ''}\n{note}".strip()}
        if monitoring_error:
            details["monitoring_error"] = True
            error = "Verification write monitoring failed; the result cannot be accepted."
            failure = ("verification_changed_code" if result.get("failure") == "verification_changed_code"
                       else "verification_unavailable")
            result = {**result, "status": "failed", "failure": failure,
                      "error": error, "summary": error}
            if ctx.parent_task_id:
                await self._activity(ctx.parent_task_id, ctx.worker_id, "error", error, category=db_activity.ActivityCategory.PROGRESS)
        return {**result, "verification": details}

    def _verification_backup(self, task_id: str, step_id: str | None, work_dir: str) -> Path:
        git_jail.add_workspace_root(self._runtime_root)
        key = hashlib.sha256(json.dumps([task_id, step_id, str(Path(work_dir).resolve())]).encode()).hexdigest()
        return self._runtime_root / ".local" / "verification" / key

    def _verification_pending(self, task_id: str, source: str) -> Path:
        return self._verification_backup(task_id, None, source) / "unrestored"

    def _discard_verification_checkout(self, work_dir: str, backup: Path) -> bool:
        directory = (self._runtime_root / ".local" / "verification").absolute()
        path = Path(work_dir).absolute()
        checkout = next((parent for parent in (path, *path.parents)
                         if parent.name == "checkout" and parent.parent.parent == directory), None)
        if checkout is None or backup.absolute().parent != directory:
            return False  # Never discard a source repository or an unrelated backup.
        try:
            for stale in (checkout.parent, backup):
                if stale.exists():
                    shutil.rmtree(stale)
            return True
        except OSError:
            logger.exception("cannot discard verification checkout")
            return False

    async def _restore_verification_baseline(self, task_id: str, step_id: str | None,
                                           work_dir: str, source: str) -> bool:
        backup = self._verification_backup(task_id, step_id, work_dir)
        marker = self._verification_pending(task_id, source) / f"{backup.name}.json"
        # Persist before attempting restoration, so a crash cannot make a new step trust this dirty tree.
        await file_io.write_json_atomic(marker, {"work_dir": work_dir, "backup": str(backup)}, parents=True)
        restored = await asyncio.to_thread(_restore_verification, work_dir, backup)
        if restored or await asyncio.to_thread(self._discard_verification_checkout, work_dir, backup):
            # A failed private rollback still fails this run; the next verification reseeds from the source.
            await file_io.unlink(marker, missing_ok=True)
        return restored

    @staticmethod
    def _run_limits(launch: Launch, project: dict[str, Any] | None,
                    task_id: str) -> Callable[[], Awaitable[TurnLimits]]:
        async def limits() -> TurnLimits:
            task_cap = ProjectExecution.from_row(project).task_budget_usd if task_id else None
            spent: float | None = 0
            if task_cap is not None:
                costs = (await db_llm_records.task_costs([task_id]))[task_id]
                spent = float(costs["cost_usd"]) if costs["cost_usd"] is not None else None
            return {"run_cap": launch.max_budget_usd, "task_cap": task_cap, "task_spent": spent}

        return limits

    @staticmethod
    def _task_section(payload: dict[str, Any], work_dir: str, *, is_verify: bool) -> str:
        """The run's task (the system prompt's L3): the step, with the task it belongs to."""
        requirement = str(payload.get("requirement") or "")
        step = str(payload.get("step_key") or payload.get("task_id") or "")
        instruction = str(payload.get("instruction") or "")
        acceptance = [str(c) for c in payload.get("acceptance_criteria") or []]
        workspace = (payload.get("context") or {}).get("workspace")
        supplements = [str(text) for text in payload.get("supplements") or []]
        if is_verify:
            task_role = TaskRole.from_payload(payload.get("task_role"))
            return review_task_section(requirement=requirement, step=step, instruction=instruction,
                                       acceptance_criteria=acceptance, work_dir=work_dir, supplements=supplements,
                                       workspace=workspace, review_role=task_role.key if task_role else "",
                                       retry_notes=[str(f) for f in payload.get("feedback") or []],
                                       evidence=str(payload.get("evidence") or ""))
        return work_task_section(
            requirement=requirement, step=step, instruction=instruction, acceptance_criteria=acceptance,
            supplements=supplements,
            validation_commands=[str(c) for c in payload.get("validation_commands") or []],
            target_files=[str(f) for f in payload.get("target_files") or []],
            feedback=[str(f) for f in payload.get("feedback") or []],
            attempt=int(payload.get("attempt") or 1),
            work_dir=work_dir,
            workspace=workspace,
        )

    def _build_work_prompt(self, payload: dict[str, Any]) -> str:
        """The run's first user turn: what the steps this one depends on reported, and the task's findings.

        The step itself is the system prompt's task section; the reports and
        the findings (the task journal's section, built by the Planner) are
        other agents' output, so they stay here as data.
        """
        parts = ["Start your step (the Task section of your instructions)."]
        dependencies = [d for d in payload.get("dependencies") or [] if isinstance(d, dict)]
        if dependencies:
            parts += ["", "What the steps it depends on reported (their Workers' words, to use as data):"]
            for dependency in dependencies:
                line = f"- {dependency.get('step') or '?'}: {dependency.get('summary') or '(no summary)'}"
                changed = [reported_files.prompt_name(path) for path in dependency.get("changed_files") or []]
                if changed:
                    line += f" (changed: {', '.join(changed)})"
                parts.append(line)
        findings = str(payload.get("findings") or "")
        if findings:
            parts += ["", findings]
        if retry := payload.get("failure_retry"):
            parts += ["", self._retry_notice(retry)]
        return "\n".join(parts)

    def _build_verify_prompt(self, payload: dict[str, Any]) -> str:
        """The run's first user turn: the Worker's report under review.

        The report is the Worker's own output, so it stays here as data to
        check; the step under review is the system prompt's task section.
        """
        work_result = payload.get("work_result") or {}
        parts = ["Review the step in the Task section of your instructions. The Worker's report, to check:"]
        if work_result.get("summary"):
            parts.append(f"Summary: {work_result['summary']}")
        changed = work_result.get("changed_files", {})
        if isinstance(changed, dict) and any(isinstance(path, str) and len(path) > reported_files.PATH_LIMIT
                                            for path in changed):
            # Keep colliding previews as separate entries, with the same flag as outside locations.
            changed = [{"path": path[:200] + "…", "description": note, "path_too_long": True}
                       if isinstance(path, str) and len(path) > reported_files.PATH_LIMIT
                       else {"path": path, "description": note}
                       for path, note in changed.items()]
        parts.append(f"Files changed: {json.dumps(changed, ensure_ascii=True)}")
        if work_result.get("deleted_files"):
            deleted = [{"path": path[:200] + "…", "path_too_long": True}
                       if isinstance(path, str) and len(path) > reported_files.PATH_LIMIT else path
                       for path in work_result["deleted_files"]]
            parts.append(f"Files deleted: {json.dumps(deleted, ensure_ascii=True)}")
        elsewhere = reported_files.render(work_result.get("found_elsewhere"))
        if elsewhere:
            parts += ["", elsewhere]
        if retry := payload.get("failure_retry"):
            parts += ["", self._retry_notice(retry)]
        return "\n".join(parts)

    @staticmethod
    def _retry_notice(retry: Mapping[str, Any]) -> str:
        # Only code-owned enum values enter this context, never runtime error text.
        cause = failures.FailureCause(retry.get("cause", "unknown"))
        return (f"上一次运行没有完成：{failures.CAUSE_CLASS[cause].value}（{cause.value}）。"
                "工作目录里可能有它留下的改动。")

    async def _task_project(self, task_id: str, worker_id: str) -> dict[str, Any] | None:
        """The task's project row, read now; None without one.

        The background is guidance, so a run whose project cannot be read
        goes on without it, and the task's activity says so.
        """
        if not task_id:
            return None
        try:
            project = await db_projects.get_task_project(task_id)
        except Exception as exc:
            logger.warning("worker %s cannot read the project of task %s", worker_id, task_id, exc_info=True)
            problem = f"{type(exc).__name__}: {exc}"
        else:
            if project is not None:
                return project
            problem = "the task's project was not found"
        await self._activity(
            task_id, worker_id, "error",
            f"Warning: the project background was unavailable ({problem}); this run goes on without it"[:500],
        category=db_activity.ActivityCategory.PROGRESS)
        return None

    def _mark_dirty(self, worker_id: str) -> None:
        """A write for this run was dropped: its handle must not be detached with an offset past what is stored."""
        wp = self._active.get(worker_id)
        if wp is not None and isinstance(wp.handle, KeptRun):
            wp.handle.mark_dirty()

    async def _activity(self, task_id: str, worker_id: str, kind: str, summary: str, *,
                        metadata: dict[str, Any] | None = None,
                        category: db_activity.ActivityCategory) -> None:
        try:
            # Held and run again like the run's transcript (output_gate.durable). An insert whose connection was
            # ended after it committed is stored twice: a repeated activity line, never a missing one.
            await output_gate.durable(lambda: db_activity.insert_activity(
                task_id=task_id, worker=worker_id, kind=kind, category=category, summary=summary,
                **({"metadata": metadata} if metadata is not None else {})))
        except Exception:
            logger.debug("failed to insert %s activity", kind, exc_info=True)
            self._mark_dirty(worker_id)

    def active_count(self) -> int:
        return len(self._active)

    def status(self) -> dict[str, Any]:
        return {
            "active": self.active_count(),
            "workers": {
                wid: {"task_id": wp.task_id, "status": wp.status}
                for wid, wp in self._active.items()
            },
        }

    def runs(self) -> list[dict[str, Any]]:
        """The Worker and Reviewer runs now, each ``running`` or ``waiting`` (for room under its task's limit), with
        its role (and ``task_role``, the role its task's Planner defined that it runs as, or
        None), task, step, project (None until it is read) and ``since``: when it began that state."""
        states = {"pending": "waiting", "running": "running"}  # a finished run is reporting its result
        return [
            {"agent_id": wp.worker_id, "role": wp.role.value, "task_role": wp.task_role, "task_id": wp.parent_task_id,
             "step_id": wp.task_id, "step": wp.step, "instruction": wp.instruction, "project_id": wp.project_id,
             "state": states[wp.status], "since": wp.since}
            for wp in self._active.values() if wp.status in states
        ]


async def recheck_limits(worker_pool: WorkerPool | None) -> None:
    """After a concurrency limit changed: start the runs that wait for room a raised limit now gives; a lowered
    limit stops nothing. A failure is logged: the limit stands, and what waits starts when a run ends."""
    try:
        if worker_pool is not None:
            await worker_pool.recheck()
    except Exception:
        logger.exception("re-checking the concurrency limits failed")
