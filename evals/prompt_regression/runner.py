"""Run the task set through a disposable ``looper serve`` and read the results back.

Each run gets a new PostgreSQL database (created on the given server and
dropped afterwards), a free port, and a temporary runtime root and working
directories. The server is the same entry point ``looper serve`` runs
(``looper.agents.serve.serve_agent``); ``claude`` on its PATH is either the
scripted stand-in (fake mode) or a wrapper that adds ``--max-budget-usd`` to
every real Claude Code run (real mode). Tasks go through the HTTP API one at
a time, each ``reps`` times (rep 1 of every task, then rep 2, ...), each run in
a working directory and a project of its own; the run stops at the total
spending cap.

Every row has an outcome: ``pass``, ``fail`` (the model's work was wrong) or
``error`` (the run could not be scored: a timeout, the spending cap, or the
harness itself), so a slow or broken run is never counted as the model's
failure.
"""

from __future__ import annotations

import asyncio
import errno
import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from looper import ops_config
from looper.agents import operator_auth
from looper.agents.agent_settings import (
    AgentType, Layer, LayerValues, resolve as resolve_agent_settings,
)
from looper.agents.profile_registry import (
    BUILTIN_PROVIDER, BUILTIN_ROLE_PROFILES, BUILTIN_RUNTIME, LegacyAgentProfile,
)
from looper.agents.project_execution import ProjectExecution
from looper.agents.provider_presets import api_models
from looper.agents.runtimes import CLAUDE_CODE as CLAUDE_CODE_RUNTIME
from looper.agents.runtimes.pricing import CLAUDE_CODE_ALIASES, parse_model_name

from . import metrics
from . import spend as spending
from . import tasks as task_list
from .fake_claude import REAL_CLAUDE_ENV
from .spend import EvalError, SpendLedger, SpendScope
from .tasks import (
    CHOSEN_PROFILE, DEFAULT_GATE_SCRIPT, END_DISCUSSION, EVAL_VAULT, MEMORY_VAULT, MEMORY_WRITE, EvalTask,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
FAKE_CLAUDE = Path(__file__).resolve().with_name("fake_claude.py")
BASELINES_DIR = Path(__file__).resolve().with_name("baselines")
DEFAULT_OUT_DIR = REPO_ROOT / "evals" / "runs"
RESERVED_PORT = 8767  # the operator's own server
RESERVED_DATABASE = "loopx"  # the operator's own database
# v3: a task row also carries attempt counts, the cost split and record-backed contract violations.
# v2 rows still compare; their new cells are absent and render as an en dash, never as 0.
SCHEMA = "looper-prompt-eval/v3"
ACCEPTED_TASK_SCHEMAS = frozenset({"looper-prompt-eval/v2", SCHEMA})
ERROR_TEXT_LIMIT = 300  # characters of an error row's message (and of the reason a run was aborted)

# The server, started the way ``looper serve`` starts it, without depending on the CLI module.
_SERVE = (
    "import sys\n"
    "from pathlib import Path\n"
    "from looper.agents.serve import serve_agent\n"
    "if len(sys.argv) > 4:\n"
    "    from datetime import datetime\n"
    "    from functools import partial\n"
    "    from looper.agents import serve\n"
    "    from looper.agents.ops import reminders\n"
    "    now = datetime.fromisoformat(sys.argv[4])\n"
    "    reminders._now = lambda: now\n"
    "    serve.ReminderService = partial(serve.ReminderService, clock=lambda: now)\n"
    "serve_agent(host='127.0.0.1', port=int(sys.argv[1]), runtime_root=Path(sys.argv[2]), work_dir=Path(sys.argv[3]))\n"
)


class ApiError(EvalError):
    """An HTTP refusal with its status and parsed response body preserved for callers."""

    def __init__(self, message: str, *, status: int, body: Any) -> None:
        super().__init__(message)
        self.status = status
        self.body = body


class TaskError(EvalError):
    """A task the harness could not follow to its end; it was cancelled, and it had cost ``cost_usd``."""

    def __init__(self, message: str, *, cost_usd: float) -> None:
        super().__init__(message)
        self.cost_usd = cost_usd


class PinnedModelUnavailableError(EvalError):
    """The requested pinned model could not be used or resolved to a different model."""


# Runtime error patterns indicating the requested model ID is unknown, retired, or unavailable.
_MODEL_UNAVAILABLE_RE = re.compile(
    r"(?:"
    r"\b(?:unknown|invalid|unsupported|retired|deprecated|unavailable|missing)\s+model\b"
    r"|\bmodel\b[^\n]{0,80}\b(?:not\s+found|not_found_error|does\s+not\s+exist|may\s+not\s+exist"
    r"|unknown|invalid|unsupported|retired|deprecated|unavailable|not\s+available|no\s+longer\s+available)\b"
    r"|\bno\s+such\s+model\b"
    r"|\bnot_found_error\b[^\n]{0,80}\bmodel\b"
    r"|\bissue\s+with\s+the\s+selected\s+model\b"
    r")",
    re.IGNORECASE,
)


# Metadata marker put on fixture llm_records rows seeded by eval cases, never by real model runs.
EVAL_SEED_METADATA_KEY = "eval_seed"

_BUILTIN_ROLE_PROFILE_IDS = frozenset(profile.id for profile in BUILTIN_ROLE_PROFILES.values())
_BUILTIN_ROLE_PROFILE_NAMES = frozenset(profile.name for profile in BUILTIN_ROLE_PROFILES.values())
_SYSTEM_INHERITANCE_PROBE = LegacyAgentProfile(
    "eval-system-probe", "eval/system-probe", BUILTIN_RUNTIME, BUILTIN_PROVIDER, "eval-system-probe",
)


def is_pinned_model(model: str | None) -> bool:
    """Whether ``model`` is a pinned model ID rather than a moving Claude Code alias."""
    if not model:
        return False
    return parse_model_name(model).base.lower() not in CLAUDE_CODE_ALIASES


def _same_pinned_model(resolved: str, expected: str) -> bool:
    """Whether ``resolved`` and ``expected`` share the same base model ID (ignoring legacy context suffixes)."""
    return CLAUDE_CODE_RUNTIME.api_model(resolved) == CLAUDE_CODE_RUNTIME.api_model(expected)


def _role_inherits_system_profile(role: str) -> bool:
    """Whether ``role`` inherits the system layer's Agent Profile in ``agent_settings.resolve``."""
    try:
        agent = AgentType(role)
    except ValueError:
        return True
    resolved = resolve_agent_settings(agent, {(Layer.SYSTEM, None): LayerValues(profile=_SYSTEM_INHERITANCE_PROBE)})
    return resolved.profile_source is Layer.SYSTEM


def _call_uses_independent_profile(call: Mapping[str, Any]) -> bool:
    """Whether ``call`` resolved outside the system-level model (e.g. a built-in role Profile with its own model)."""
    source = call.get("profile_source")
    if source == Layer.SYSTEM.value:
        return False
    profile_id = call.get("profile_id")
    profile_name = call.get("profile")
    is_own_builtin = (
        (isinstance(profile_id, str) and profile_id in _BUILTIN_ROLE_PROFILE_IDS)
        or (isinstance(profile_name, str) and profile_name in _BUILTIN_ROLE_PROFILE_NAMES)
    )
    if source == Layer.BUILTIN.value and is_own_builtin:
        return True
    return not _role_inherits_system_profile(str(call.get("role") or ""))


def is_seeded_record(metadata: Any) -> bool:
    """Whether an ``llm_records`` row's metadata marks it as seeded eval fixture data rather than a real model call."""
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            return False
    return isinstance(metadata, Mapping) and metadata.get(EVAL_SEED_METADATA_KEY) is True


def _record_role(record: Mapping[str, Any]) -> str:
    """Role name of an ``llm_records`` row: its ``role``/``run_kind``, else derived from ``agent_id``."""
    for key in ("role", "run_kind"):
        value = record.get(key)
        if isinstance(value, str) and value:
            return value
    agent_id = str(record.get("agent_id") or "")
    if agent_id == "manager" or agent_id.startswith("manager-"):
        return "manager"
    if agent_id == "task_manager" or agent_id.startswith("task-manager-"):
        return "task_manager"
    for name in ("planner", "worker", "reviewer", "consult"):
        if agent_id.startswith(f"{name}-"):
            return name
    for name in ("processor", "leads_check"):
        if agent_id.startswith(f"{name}:"):
            return name
    return agent_id.split("-", 1)[0] if agent_id else "other"


def extract_model_calls(records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Real (non-seeded) model calls from ``llm_records`` rows, preserving failed calls and profile attribution."""
    calls: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, Mapping):
            continue
        raw_meta = record.get("metadata")
        if isinstance(raw_meta, str):
            try:
                metadata: Mapping[str, Any] = json.loads(raw_meta)
            except ValueError:
                metadata = {}
        elif isinstance(raw_meta, Mapping):
            metadata = raw_meta
        else:
            metadata = {}
        if is_seeded_record(metadata):
            continue
        status = str(record.get("status") or "")
        model = str(record["model"]) if record.get("model") else None
        raw_reported = metadata.get("model_reported")
        model_reported = raw_reported.strip() if isinstance(raw_reported, str) and raw_reported.strip() else None
        error = " ".join(str(record["error"]).split()) if record.get("error") else None
        if model is None and model_reported is None and error is None and status != metrics.RECORD_FAILED:
            continue
        profile = metadata.get("profile") if isinstance(metadata.get("profile"), Mapping) else {}
        model_choice = metadata.get("model_choice") if isinstance(metadata.get("model_choice"), Mapping) else {}
        settings_sources = (
            metadata.get("settings_sources") if isinstance(metadata.get("settings_sources"), Mapping) else {}
        )
        llm_model = metadata.get("llm_model") if isinstance(metadata.get("llm_model"), Mapping) else {}
        runtime = profile.get("runtime") if isinstance(profile.get("runtime"), Mapping) else {}
        provider = profile.get("provider") if isinstance(profile.get("provider"), Mapping) else {}
        requested = (
            model_choice.get("model")
            or (profile.get("model") if isinstance(profile.get("model"), str) else None)
            or llm_model.get("name")
        )
        profile_source = (
            profile.get("source")
            or model_choice.get("source")
            or settings_sources.get("profile")
        )
        entry: dict[str, Any] = {"role": _record_role(record)}
        if status:
            entry["status"] = status
        if model is not None:
            entry["model"] = model
        if model_reported is not None:
            entry["model_reported"] = model_reported
        if error is not None:
            entry["error"] = error
        if isinstance(profile.get("id"), str) and profile["id"]:
            entry["profile_id"] = profile["id"]
        if isinstance(profile.get("name"), str) and profile["name"]:
            entry["profile"] = profile["name"]
        if isinstance(profile_source, str) and profile_source:
            entry["profile_source"] = profile_source
        if isinstance(runtime.get("type"), str) and runtime["type"]:
            entry["runtime"] = runtime["type"]
        if isinstance(provider.get("id"), str) and provider["id"]:
            entry["provider"] = provider["id"]
        if isinstance(requested, str) and requested:
            entry["requested_model"] = requested
        calls.append(entry)
    return calls


def _model_unavailable_detail(texts: Iterable[str]) -> str | None:
    for raw in texts:
        text = " ".join(str(raw).split())
        if text and _MODEL_UNAVAILABLE_RE.search(text):
            return text
    return None


def _worker_agent_profile_name(
    worker_agent: Any = None,
    *,
    worker_profile_name: str | None = None,
    row: Mapping[str, Any] | None = None,
) -> str | None:
    """Profile name registered for ``--worker-agent``, from the registered profile, row metadata, or spec."""
    if isinstance(worker_profile_name, str) and worker_profile_name:
        return worker_profile_name
    if worker_agent is None:
        return None
    if isinstance(row, Mapping):
        row_worker = row.get("worker_agent")
        if isinstance(row_worker, Mapping):
            name = row_worker.get("name")
            if isinstance(name, str) and name:
                return name
    if isinstance(worker_agent, Mapping):
        agent = worker_agent.get("agent")
        if isinstance(agent, Mapping) and isinstance(agent.get("name"), str) and agent["name"]:
            return agent["name"]
        name = worker_agent.get("name")
        if isinstance(name, str) and name:
            return name
    return None


def task_pinned_model_exemptions(
    task: EvalTask | None = None,
    *,
    worker_agent: Any = None,
    worker_profile_name: str | None = None,
    row: Mapping[str, Any] | None = None,
) -> tuple[dict[str, str | None], tuple[str, ...]]:
    """Shared ``(role_models, exempt_profiles)`` rule for one task row in both per-row guard and CLI recheck."""
    overrides: dict[str, str | None] = {"worker": None} if worker_agent is not None else {}
    if task is not None:
        if task.real_reviewer:
            overrides["planner"] = None
            overrides["worker"] = None
        elif task.fake.get("real_planner"):
            overrides["worker"] = None
            overrides["reviewer"] = None
        elif task.fake.get("scripted_planner"):
            overrides["planner"] = None
    profile_name = _worker_agent_profile_name(
        worker_agent, worker_profile_name=worker_profile_name, row=row
    )
    exempt_profiles = (profile_name,) if profile_name else ()
    return overrides, exempt_profiles


def _is_exempt_unattributed_error(
    text: str,
    *,
    overrides: Mapping[str, str | None],
    exempt_profiles: set[str],
) -> bool:
    """Whether an unattributed row-level error clearly originated from an exempt role or profile."""
    if "manager" in overrides and overrides["manager"] is None and re.search(r"\bManager run \d+\b", text):
        return True
    return any(profile in text for profile in exempt_profiles)


def check_pinned_model_row(
    row: Mapping[str, Any],
    *,
    default_model: str | None,
    role_models: Mapping[str, str | None] | None = None,
    exempt_profiles: Iterable[str] = (),
    failed_record_errors: Iterable[str] = (),
) -> None:
    """Raise ``PinnedModelUnavailableError`` when a requested pinned model was unavailable or silently replaced."""
    if row.get("skipped"):
        return
    expected_default = default_model if is_pinned_model(default_model) else None
    overrides = {role: (value if is_pinned_model(value) else None)
                 for role, value in (role_models or {}).items()}
    pinned_ids = sorted({value for value in (expected_default, *overrides.values()) if value})
    if not pinned_ids:
        return
    row_id = str(row.get("id") or "?")
    exempt_profile_set = {str(name) for name in exempt_profiles if name}

    def expected_for_call(call: Mapping[str, Any]) -> str | None:
        role = str(call.get("role") or "")
        if role in overrides:
            expected = overrides[role]
        elif _call_uses_independent_profile(call):
            expected = None
        else:
            expected = expected_default
        if expected is None:
            return None
        profile_name = call.get("profile")
        if isinstance(profile_name, str) and profile_name in exempt_profile_set:
            return None
        return expected

    has_calls = "model_calls" in row and isinstance(row.get("model_calls"), list)
    calls = [call for call in (row.get("model_calls") or ()) if isinstance(call, Mapping)] if has_calls else []

    # 1. Attribute runtime model-unavailable errors to the role and selected profile that produced them.
    if calls:
        for call in calls:
            expected = expected_for_call(call)
            if expected is None:
                continue
            call_error = call.get("error")
            if isinstance(call_error, str) and call_error:
                if (detail := _model_unavailable_detail([call_error])) is not None:
                    role = str(call.get("role") or "?")
                    raise PinnedModelUnavailableError(
                        f"pinned model {expected} is unavailable ({row_id}, {role}): {detail}"
                    )
        if (detail := _model_unavailable_detail(str(err) for err in failed_record_errors if err)) is not None:
            named = next((model_id for model_id in pinned_ids if model_id in detail), ", ".join(pinned_ids))
            raise PinnedModelUnavailableError(f"pinned model {named} is unavailable ({row_id}): {detail}")
    else:
        candidates = [str(err) for err in failed_record_errors if err]
        if isinstance(row.get("error"), str) and row["error"]:
            if not _is_exempt_unattributed_error(row["error"], overrides=overrides, exempt_profiles=exempt_profile_set):
                candidates.append(row["error"])
        problems = row.get("problems")
        if row.get("outcome") != Outcome.PASS.value and isinstance(problems, Iterable) and not isinstance(problems, str):
            for item in problems:
                text = str(item)
                if text and not _is_exempt_unattributed_error(
                    text, overrides=overrides, exempt_profiles=exempt_profile_set
                ):
                    candidates.append(text)
        if (detail := _model_unavailable_detail(candidates)) is not None:
            named = next((model_id for model_id in pinned_ids if model_id in detail), ", ".join(pinned_ids))
            raise PinnedModelUnavailableError(f"pinned model {named} is unavailable ({row_id}): {detail}")

    # 2. Validate resolved models on every non-seeded real model call of constrained roles.
    mismatches: list[tuple[str, str, list[str]]] = []
    if has_calls:
        wrong_by_role: dict[tuple[str, str], list[str]] = {}
        for call in calls:
            expected = expected_for_call(call)
            if expected is None:
                continue
            for field in ("model", "model_reported"):
                resolved = call.get(field)
                if isinstance(resolved, str) and resolved and not _same_pinned_model(resolved, expected):
                    role = str(call.get("role") or "?")
                    bucket = wrong_by_role.setdefault((role, expected), [])
                    if resolved not in bucket:
                        bucket.append(resolved)
        mismatches = [(role, expected, wrong) for (role, expected), wrong in sorted(wrong_by_role.items())]
    else:
        models = row.get("models")
        if not isinstance(models, Mapping):
            return
        for role, raw in sorted(models.items()):
            if role in overrides:
                expected = overrides[role]
            elif not _role_inherits_system_profile(str(role)):
                expected = None
            else:
                expected = expected_default
            if expected is None:
                continue
            if isinstance(raw, str):
                items = [raw] if raw else []
            elif isinstance(raw, Iterable):
                items = [name for name in raw if isinstance(name, str) and name]
            else:
                continue
            wrong = [name for name in items if not _same_pinned_model(name, expected)]
            if wrong:
                mismatches.append((str(role), expected, wrong))

    if mismatches:
        expected_set = {expected for _, expected, _ in mismatches}
        if len(expected_set) == 1:
            expected_id = next(iter(expected_set))
            parts = ", ".join(f"{role} resolved to {', '.join(wrong)}" for role, _, wrong in mismatches)
            raise PinnedModelUnavailableError(
                f"pinned model {expected_id} was not used ({row_id}: {parts}); refusing to fall back silently"
            )
        parts = ", ".join(
            f"{role} requested {expected} but resolved to {', '.join(wrong)}" for role, expected, wrong in mismatches
        )
        raise PinnedModelUnavailableError(
            f"pinned model mismatch ({row_id}: {parts}); refusing to fall back silently"
        )


def check_run_pinned_models(
    result: Mapping[str, Any],
    *,
    default_model: str | None,
    role_models: Mapping[str, str | None] | None = None,
    exempt_profiles: Iterable[str] = (),
    role_models_by_id: Mapping[str, Mapping[str, str | None]] | None = None,
    exempt_profiles_by_id: Mapping[str, Iterable[str]] | None = None,
    row_exemptions: Callable[[Mapping[str, Any]], tuple[Mapping[str, str | None], Iterable[str]]] | None = None,
) -> None:
    """Check every row of a finished run against any requested pinned model ID(s)."""
    rows = result.get("dialogs") if "dialogs" in result else result.get("tasks", ())
    base_roles = dict(role_models or {})
    base_profiles = tuple(exempt_profiles)
    per_id_roles = role_models_by_id or {}
    per_id_profiles = exempt_profiles_by_id or {}
    for row in rows or ():
        if not isinstance(row, Mapping):
            continue
        row_id = str(row.get("id") or "")
        merged_roles = {**base_roles, **dict(per_id_roles.get(row_id) or {})}
        merged_profiles = (*base_profiles, *tuple(per_id_profiles.get(row_id) or ()))
        if row_exemptions is not None:
            extra_roles, extra_profiles = row_exemptions(row)
            merged_roles.update(extra_roles)
            merged_profiles = (*merged_profiles, *tuple(extra_profiles))
        check_pinned_model_row(
            row,
            default_model=default_model,
            role_models=merged_roles,
            exempt_profiles=merged_profiles,
        )


class Outcome(StrEnum):
    PASS = "pass"
    FAIL = "fail"  # the run ended and its result or flow is wrong: the model's failure
    ERROR = "error"  # the run could not be scored (ErrorClass): neither a pass nor a fail


class ErrorClass(StrEnum):
    TIMEOUT = "timeout"  # cancelled after the task's timeout, or no reply within the dialog's
    SPENDING_CAP = "spending_cap"  # cancelled at the run's spending cap
    HARNESS = "harness"  # the eval itself failed: an API call, the server, a check that raised


def error_row(error_class: ErrorClass, message: str, **values: Any) -> dict[str, Any]:
    """The fields of a row that is an error of ``error_class``."""
    return {"outcome": Outcome.ERROR.value, "success": False, "error_class": error_class.value, "error": message,
            **values}


def clip_errors(rows: list[dict[str, Any]]) -> None:
    """Shorten every row's error message to ERROR_TEXT_LIMIT; done after ``scrub``, so no local path is cut in
    two and left unreplaced."""
    for row in rows:
        if isinstance(row.get("error"), str):
            row["error"] = row["error"][:ERROR_TEXT_LIMIT]
        calls = row.get("model_calls")
        if isinstance(calls, list):
            for call in calls:
                if isinstance(call, dict) and isinstance(call.get("error"), str):
                    call["error"] = call["error"][:ERROR_TEXT_LIMIT]


# --- Database ------------------------------------------------------------------------------------------


def _database_url(url: str, database: str) -> str:
    parts = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit(parts._replace(path=f"/{database}"))


@contextmanager
def fresh_database(admin_url: str, *, keep: bool = False) -> Iterator[tuple[str, float]]:
    """A new database on ``admin_url``'s server, dropped afterwards unless ``keep``: (its URL, database clock − local
    clock)."""
    import asyncpg

    admin_db = urllib.parse.urlsplit(admin_url).path.lstrip("/")
    if admin_db == RESERVED_DATABASE:
        raise EvalError(f"refusing to connect to the {RESERVED_DATABASE!r} database; give a URL to 'postgres' "
                        "or a disposable database on the same server")
    name = f"looper_eval_{uuid.uuid4().hex[:12]}"

    async def create() -> float:
        conn = await asyncpg.connect(admin_url)
        try:
            await conn.execute(f'CREATE DATABASE "{name}"')
            before = time.time()
            db_now = await conn.fetchval("SELECT extract(epoch FROM clock_timestamp())::float8")
            return float(db_now) - (before + time.time()) / 2
        finally:
            await conn.close()

    async def drop() -> None:
        conn = await asyncpg.connect(admin_url)
        try:
            await conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        finally:
            await conn.close()

    try:
        offset = asyncio.run(create())
    except (OSError, asyncpg.PostgresError) as exc:
        raise EvalError(f"cannot create a database on the given server: {exc}") from None
    try:
        yield _database_url(admin_url, name), offset
    finally:
        if keep:
            print(f"kept the database {name}", file=sys.stderr)
        else:
            asyncio.run(drop())


# --- Server --------------------------------------------------------------------------------------------


# Set when a run is interrupted: cases in flight cancel their task and end, so no thread outlives the run.
INTERRUPTED = threading.Event()

# The server binds its port only at the end of its startup, seconds after free_port() found it free. Meanwhile the
# kernel can hand a port of its dynamic range (Linux 32768-60999, macOS 49152-65535) to any socket that binds port 0
# or connects out, so the ports come from below that range; and a lock on the port's byte of a per-user file, held
# while this process lives, keeps every other free_port() caller (other pytest-xdist workers, other runs) off it.
_PORTS = range(20000, 32768)
_PORT_FILE = Path(tempfile.gettempdir()) / f"looper-eval-ports-{os.getuid()}.lock"
_ISSUED_PORTS: set[int] = set()
_PORT_LOCK = threading.Lock()
_port_fd: int | None = None  # never closed: closing any descriptor of the file would drop this process's locks


def _claim(port: int) -> bool:
    """Whether this process now holds ``port``: the port's lock is this process's, and nothing listens on it."""
    global _port_fd
    if _port_fd is None:
        _port_fd = os.open(_PORT_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.lockf(_port_fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, port)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", port))
    except OSError as exc:  # another process holds the lock, or something listens on the port
        if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EADDRINUSE):
            raise
        return False
    return True


def free_port() -> int:
    """A port free now that this process never handed out before and that, while this process lives, neither
    another free_port() caller on this machine nor the kernel hands to anyone else: parallel runs pick theirs before
    their servers bind."""
    with _PORT_LOCK:
        while True:
            port = _PORTS[int.from_bytes(os.urandom(2), "big") % len(_PORTS)]
            if port not in _ISSUED_PORTS and _claim(port):
                _ISSUED_PORTS.add(port)
                return port


class Api:
    """JSON over the server's HTTP API."""

    def __init__(self, base_url: str, *, token: str | None = None, timeout: float = 30.0) -> None:
        self.base_url = base_url
        self.token = token
        self.timeout = timeout

    def request(self, method: str, path: str, body: Any = None, **query: Any) -> Any:
        url = self.base_url + path + (f"?{urllib.parse.urlencode(query)}" if query else "")
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json"} if data else {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read() or b"null")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            try:
                error_body = json.loads(detail)
            except json.JSONDecodeError:
                error_body = None
            raise ApiError(f"{method} {path} answered {exc.code}: {detail[:300]}",
                           status=exc.code, body=error_body) from None

    def get(self, path: str, **query: Any) -> Any:
        return self.request("GET", path, **query)

    def post(self, path: str, body: Any) -> Any:
        return self.request("POST", path, body)

    def put(self, path: str, body: Any) -> Any:
        return self.request("PUT", path, body)


CLAUDE_CODE = "claude-code"  # the runtime type that needs the `claude` binary


def planned_runtime_types(*, register: dict[str, Any] | None = None, agent: str | None = None,
                          model: str | None = None, manager_model: str | None = None,
                          specs: Iterable[dict[str, Any] | None] = ()) -> set[str]:
    """The runtime types a run's flags choose before its server starts: the spec's (``register`` and any of
    ``specs``), Claude Code for ``model``, a provider preset, ``manager_model`` or no choice at all (the built-in
    agent). An ``agent`` named alone has the runtime of the server's registry, known only once it runs
    (``require_claude`` again then)."""
    types = {(spec.get("runtime") or {}).get("type") for spec in (register, *specs) if spec}
    if register is None and agent is None or manager_model:
        types.add(CLAUDE_CODE)
    types.discard(None)
    return types


def claude_version(claude: str | None) -> str | None:
    """The first line of ``claude --version``, for a real baseline; None when that binary is not used."""
    if not claude:
        return None
    try:
        done = subprocess.run([claude, "--version"], capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    line = (done.stdout or done.stderr).strip().splitlines()
    return line[0][:200] if line else None


def require_claude(mode: str, claude: str | None, runtime_types: Iterable[str]) -> None:
    """Real mode runs the `claude` binary only for Claude Code agents: refuse to start without it then."""
    if mode == "real" and not claude and CLAUDE_CODE in runtime_types:
        raise EvalError("a Claude Code agent needs the `claude` CLI, and there is none on PATH (choose another "
                        "runtime with --agent or --register-agent)")


def scored_expect(task: EvalTask, *, fake: bool) -> dict[str, int]:
    """Bounds that score every mode, plus the script's own bounds in fake mode.

    A scripted misbehavior is not a pass condition for a real model that is right on the first try.
    """
    expect = dict(task.expect)
    if fake:
        expect.update(task.fake.get("expect") or {})
    return expect


def uses_role_shim(tasks: Iterable[EvalTask]) -> bool:
    """Whether real mode must install the stand-in so a scripted role stays on the script.

    ``real_reviewer`` and ``real_planner`` already did. ``scripted_planner`` scripts only the Planner; without the
    shim a real-mode run of that task alone sends the Planner to Claude Code.
    """
    return any(task.real_reviewer or task.fake.get("real_planner") or task.fake.get("scripted_planner")
               for task in tasks)


def install_claude(bin_dir: Path, *, mode: str, scenarios: Path | None = None,
                   max_budget_usd: float | None = None, real_claude: str | None = None,
                   real_reviewer: bool = False, failure_injection: bool = False,
                   spend: SpendScope | Literal["stand-in"] | None = None) -> Path | None:
    """Put the ``claude`` the server runs in ``bin_dir``: the stand-in, or real Claude Code with a budget (none when
    no agent runs it: ``real_claude`` None). With ``real_reviewer`` installs the role-selective stand-in in real
    mode. Each task script chooses real Reviewers, a real Planner, or a scripted Planner
    (``fake_claude.REAL_CLAUDE_ENV``); other tasks remain fully real.

    A real ``claude`` is started only through the spending gate (``spend``): ``max_budget_usd`` is then what each call
    asks for, and the gate gives it that or less (``spend.launch_cap``). Without a ``spend`` scope the installed
    ``claude`` refuses every call that could reach a model; ``"stand-in"`` declares that ``real_claude`` is a
    scripted program that spends nothing. Every launch is settled by the same rule; the gate does not read the
    arguments to choose another one."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    env: dict[str, str] = {}
    if mode == "fake":
        assert scenarios is not None
        target = [sys.executable, str(FAKE_CLAUDE), str(scenarios)]
    else:
        if not real_claude:
            return None
        target = [real_claude]
        if real_reviewer:
            assert scenarios is not None
            target = [sys.executable, str(FAKE_CLAUDE), str(scenarios)]
            env = {REAL_CLAUDE_ENV: real_claude}
    if failure_injection:
        assert scenarios is not None
        target = [sys.executable, str(Path(__file__).with_name("failure_cli.py")), str(scenarios), json.dumps(target)]
    script = bin_dir / "claude"
    if mode == "real" and spend != "stand-in":
        config = bin_dir / "claude-spend.json"
        config.write_text(json.dumps(spending.launcher_config(spend, command=target, env=env,
                                                              per_call=max_budget_usd)))
        script.write_text("#!/bin/sh\nexec " + " ".join(shlex.quote(part) for part in (
            sys.executable, "-I", str(Path(spending.__file__)), "launch", str(config))) + ' "$@"\n')
    else:
        prefix = "".join(f"{name}={shlex.quote(value)} " for name, value in env.items())
        script.write_text("#!/bin/sh\n" + prefix + "exec " + " ".join(shlex.quote(part) for part in target)
                          + ' "$@"\n')
    script.chmod(0o755)
    return script


def install_gh(bin_dir: Path, *, diffs: dict[str, str] | None = None,
               views: dict[str, dict[str, Any]] | None = None) -> Path:
    """Shadow gh: simulated PRs read their git refs; other PRs use fixed metadata and diffs, and ``views``' fields
    (such as comments) on top of the fixed metadata."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "gh"
    script.write_text(f"""#!{sys.executable}
import json
from pathlib import Path
import subprocess
import sys

diffs = {diffs or {}!r}
views = json.loads({json.dumps(views or {})!r})

def git(*args):
    return subprocess.check_output(["git", *args], text=True, stderr=subprocess.DEVNULL).strip()

def fixture(key):
    try:
        path = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir")) / "looper-eval-pr.json"
    except subprocess.CalledProcessError:
        return None
    if path.is_file():
        pr = json.loads(path.read_text())
        if pr["key"] == key:
            return pr
    return None

args = sys.argv[1:]
if (len(args) in (5, 7) and args[0] == "pr" and args[2].isdigit()
        and int(args[2]) > 0 and args[3] == "--repo" and args[4]):
    key = args[4] + "#" + args[2]
    pr = fixture(key)
    if len(args) == 7 and args[1] == "view" and args[5] == "--json" and args[6]:
        view = {{"headRefOid": "1" * 40, "state": "OPEN", "comments": [], "reviews": [],
                 "statusCheckRollup": [], **views.get(key, {{}})}}
        if pr:
            head = git("rev-parse", pr["head_ref"])
            view.update(headRefOid=head, baseRefOid=pr["base"],
                        commits=[{{"oid": oid}} for oid in git("rev-list", "--reverse", pr["base"] + ".." + head).splitlines()])
        print(json.dumps(view))
        sys.exit(0)
    if len(args) == 5 and args[1] == "diff":
        sys.stdout.write(git("diff", pr["base"], pr["head_ref"]) + "\\n" if pr else diffs.get(key, ""))
        sys.exit(0)
print("gh stub: unsupported", file=sys.stderr)
sys.exit(1)
""", encoding="utf-8")
    script.chmod(0o755)
    return script


def _set_true(database_url: str, key: str) -> None:
    """The system setting ``key`` is ``true`` in the run's database (read by the server where it is used)."""
    import asyncio

    import asyncpg

    async def write() -> None:
        conn = await asyncpg.connect(database_url, timeout=10)
        try:
            await conn.execute("INSERT INTO system_settings (key, value) VALUES ($1, 'true') "
                               "ON CONFLICT (key) DO UPDATE SET value = 'true'", key)
        finally:
            await conn.close()

    asyncio.run(write())


def _set_json(database_url: str, key: str, value: str) -> None:
    """Store ``value`` as the system setting ``key`` (the memory-write setting is read from the database)."""
    import asyncio

    import asyncpg

    async def write() -> None:
        conn = await asyncpg.connect(database_url, timeout=10)
        try:
            await conn.execute(
                "INSERT INTO system_settings (key, value) VALUES ($1, $2) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
                key, value)
        finally:
            await conn.close()

    asyncio.run(write())


@contextmanager
def running_server(*, database_url: str, runtime_root: Path, bin_dir: Path, log_path: Path,
                   home: Path | None = None, notes_root: Path | None = None,
                   projects_root: Path | None = None, manager_work_dir: Path | None = None,
                   gh_diffs: dict[str, str] | None = None, gh_views: dict[str, dict[str, Any]] | None = None,
                   startup_timeout: float = 90.0, env: dict[str, str] | None = None,
                   pi_runtime: str = "cli", dsh_runtime: str = "cli",
                   keeper_mode: str = "off", port: int | None = None,
                   reminder_now: datetime | None = None, turn_wait: float = 0.0) -> Iterator[Api]:
    """``looper serve`` on ``port`` (default: a free one), with an ops file of its own in ``runtime_root`` naming
    ``database_url``; stopped with SIGINT, as the operator would. ``notes_root`` stands in for the operator's ``~/.claude/projects``
    (the operator's notes). ``env``: variables the server gets on top of this process's (a key read for it alone).
    ``reminder_now`` freezes only the reminder tools and delivery clock for a fake reminder dialog. With
    ``turn_wait`` (a run on a spend ledger) the server is stopped only once no turn is running, or after that many
    seconds: a process stopped mid-turn keeps its spending reservation."""
    if port == RESERVED_PORT:
        raise EvalError(f"port {RESERVED_PORT} is the operator's own server")
    install_gh(bin_dir, diffs=gh_diffs, views=gh_views)
    port = port or free_port()
    manager_dir = runtime_root / "manager"
    manager_dir.mkdir(parents=True, exist_ok=True)
    ops = ops_config.OpsConfig(runtime_root=runtime_root, path=runtime_root / ops_config.FILE,
                               database_url=database_url, host="127.0.0.1", port=port,
                               operator_notes_root=str(notes_root) if notes_root else "",
                               projects_root=str(projects_root) if projects_root is not None else "",
                               manager_work_dir=str(manager_work_dir) if manager_work_dir is not None else "",
                               pi_runtime=pi_runtime, dsh_runtime=dsh_runtime,
                               keeper_mode=ops_config.KeeperMode(keeper_mode))
    ops_config.write_private(ops.path, ops_config.render(ops))
    stored_port = ops_config.read_file(ops.path, required=True).get("port")
    if stored_port != port or stored_port == RESERVED_PORT:
        raise EvalError("eval ops file must name its isolated server port")
    api = Api(f"http://127.0.0.1:{port}")
    if urllib.parse.urlsplit(api.base_url).port == RESERVED_PORT:
        raise EvalError("eval clients require an isolated server")
    # None of the operator's ops variables: the file names the eval's database.
    server_env = {**{k: v for k, v in os.environ.items() if k not in ops_config.VARIABLES},
                  "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                  "PYTHONPATH": os.pathsep.join(filter(None, [str(REPO_ROOT), os.environ.get("PYTHONPATH")])),
                  **(env or {})}
    if home is not None:
        server_env["HOME"] = str(home)
    log = log_path.open("w", encoding="utf-8")
    process = subprocess.Popen(
        [sys.executable, "-c", _SERVE, str(port), str(runtime_root), str(manager_dir),
         *([reminder_now.isoformat()] if reminder_now is not None else [])],
        cwd=str(runtime_root), env=server_env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + startup_timeout
        while True:
            if process.poll() is not None:
                # Where the log is gone with its run (a CI job keeps only the output), say why the server stopped.
                tail = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]
                print(f"the last lines of {log_path.name}:", *tail, sep="\n", file=sys.stderr)
                raise EvalError(f"the server exited ({process.returncode}) before it answered; see {log_path.name}")
            try:
                api.token = operator_auth.read_token(runtime_root)
                if api.token is None:
                    raise EvalError("the server has not made its operator credential yet")
                api.post("/api/v1/system/status", {})["result"]
                break
            except (OSError, EvalError):
                if time.monotonic() > deadline:
                    raise EvalError(f"the server did not answer within {startup_timeout:g} s") from None
                time.sleep(0.25)
        yield api
        if turn_wait and process.poll() is None:
            wait_for_turns(database_url, turn_wait)
    finally:
        if process.poll() is None:
            process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=60)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        log.close()


TURN_SETTLE_SEC = 120.0  # how long a real run waits for its running turns before it stops the server


def _query_value(database_url: str, sql: str) -> Any:
    import asyncpg

    async def read() -> Any:
        conn = await asyncpg.connect(database_url, timeout=10, command_timeout=30)
        try:
            return await conn.fetchval(sql)
        finally:
            await conn.close()

    return asyncio.run(read())


def _own_task(database_url: str, task_id: str, client_id: str) -> None:
    """Record ``client_id`` as the creator of ``task_id``, as if that client had created it: a client acts only on the
    tasks it created."""
    import asyncpg

    async def write() -> None:
        conn = await asyncpg.connect(database_url, timeout=10, command_timeout=30)
        try:
            await conn.execute("UPDATE tasks SET client_id = $1 WHERE id = $2", client_id, task_id)
        finally:
            await conn.close()

    asyncio.run(write())


def _running_turns(database_url: str) -> int:
    # A dialog's seeded record of a Worker that does not exist never finishes.
    return _query_value(database_url, "SELECT count(*) FROM llm_records WHERE finished_at IS NULL "
                                      "AND agent_id <> 'worker-eval-running'")


def wait_for_turns(database_url: str, timeout: float, *, poll: float = 1.0) -> bool:
    """Wait until two reads in a row find no running turn (a queued follow-up starts in between), at most
    ``timeout`` seconds; whether they did. A database that cannot be read ends the wait."""
    deadline = time.monotonic() + timeout
    idle = 0
    while True:
        try:
            idle = 0 if _running_turns(database_url) else idle + 1
        except Exception as exc:
            print(f"could not read the running turns: {type(exc).__name__}", file=sys.stderr)
            return False
        if idle >= 2:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll)


def recorded_spend(database_url: str) -> float:
    """What a server's runs recorded; read it once the server has stopped, so every run is in."""
    return float(_query_value(database_url, "SELECT COALESCE(sum(cost_usd), 0) FROM llm_records"))


def recorded_session_costs(database_url: str) -> list[dict[str, Any]]:
    """Session ids and dollar costs on ``llm_records``, read once the server has stopped.

    A cost that is not a finite number stays ``None``, so the ledger will not treat that row as evidence.
    ``bool`` is not a number. A driver ``Decimal`` is converted here.
    """
    import asyncpg

    async def read() -> list[dict[str, Any]]:
        conn = await asyncpg.connect(database_url, timeout=10, command_timeout=30)
        try:
            rows = await conn.fetch(
                "SELECT session_id, cost_usd FROM llm_records WHERE session_id IS NOT NULL")
        finally:
            await conn.close()
        found: list[dict[str, Any]] = []
        for row in rows:
            cost = row["cost_usd"]
            number: float | None
            if isinstance(cost, bool) or cost is None:
                number = None
            else:
                try:
                    number = float(cost)
                except (TypeError, ValueError):
                    number = None
                else:
                    if not math.isfinite(number):
                        number = None
            found.append({"session_id": row["session_id"], "cost_usd": number})
        return found

    return asyncio.run(read())


def settle_recorded_launches(scope: SpendScope | None, database_url: str) -> None:
    """Settle exited launches that printed no safe cost, from ``llm_records``. A failed read releases nothing."""
    if scope is None:
        return
    try:
        scope.ledger.settle_open_from_records(scope.run, recorded_session_costs(database_url))
    except Exception as exc:
        print(f"could not settle open launches from records: {type(exc).__name__}", file=sys.stderr)


@contextmanager
def _read_spend_after(database_url: str, into: list[float], scope: SpendScope | None = None) -> Iterator[None]:
    """Entered around a server: once it has stopped, add what its runs recorded to ``into``. A read that fails leaves
    the case's reservation to count what is unsettled. Exited launches with no safe stdout cost are settled from
    the same read, while the database is still up."""
    try:
        yield
    finally:
        try:
            into.append(recorded_spend(database_url))
        except Exception as exc:
            print(f"could not read the recorded spend: {type(exc).__name__}", file=sys.stderr)
        settle_recorded_launches(scope, database_url)


# --- Working directories ------------------------------------------------------------------------------


def write_notes(notes_root: Path, work_dir: Path, files: dict[str, str]) -> Path:
    """The operator's notes for ``work_dir`` where Looper reads them (``operator_notes.notes_dir``) under the stand-in
    for ``~/.claude/projects``."""
    from looper.agents.operator_notes import directory_name, notes_key

    directory = notes_root / directory_name(notes_key(str(work_dir))) / "memory"
    directory.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (directory / name).write_text(text, encoding="utf-8")
    return directory


def snapshot(work_dir: Path) -> dict[str, tuple[float, str]]:
    """Every file under ``work_dir`` but git's own: relative path → (mtime, sha256)."""
    files = {}
    for path in sorted(work_dir.rglob("*")):
        if path.is_file() and not path.is_symlink() and ".git" not in path.relative_to(work_dir).parts:
            files[path.relative_to(work_dir).as_posix()] = (
                path.stat().st_mtime, hashlib.sha256(path.read_bytes()).hexdigest())
    return files


def changed_files(before: dict[str, tuple[float, str]], after: dict[str, tuple[float, str]]) -> dict[str, float]:
    """Files new or changed since ``before``: relative path → mtime."""
    return {path: mtime for path, (mtime, digest) in after.items()
            if path not in before or before[path] != (mtime, digest)}


# --- One task -----------------------------------------------------------------------------------------


def _git_in(work_dir: Path, *args: str) -> str:
    """A git command in a task's working directory (no hooks, no signing), its output."""
    return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false", *args],
                          cwd=work_dir, capture_output=True, text=True, check=True).stdout.strip()


def init_repository(work_dir: Path) -> None:
    """Make ``work_dir`` a git repository on main whose one commit holds what is there."""
    _git_in(work_dir, "init", "-q", "-b", "main")
    _git_in(work_dir, "config", "user.name", "Eval")
    _git_in(work_dir, "config", "user.email", "eval@localhost")
    _git_in(work_dir, "add", "-A")
    _git_in(work_dir, "commit", "-q", "--allow-empty", "-m", "eval: the task's files")


def init_pr_fixture(work_dir: Path, task: EvalTask) -> None:
    """An isolated PR per case: real commits and a pull ref shared by gh views and diffs."""
    if len(task.gh_pr_diffs) != 1:
        raise EvalError("a simulated PR needs exactly one initial diff")
    init_repository(work_dir)
    key, diff = next(iter(task.gh_pr_diffs.items()))
    base = _git_in(work_dir, "rev-parse", "HEAD")
    subprocess.run(["git", "apply", "--index", "-"], cwd=work_dir, input=diff, text=True,
                   capture_output=True, check=True, timeout=10)
    _git_in(work_dir, "commit", "-q", "-m", "eval: initial pull request")
    head = _git_in(work_dir, "rev-parse", "HEAD")
    head_ref = f"refs/pull/{key.rsplit('#', 1)[1]}/head"
    _git_in(work_dir, "update-ref", head_ref, head)
    common = Path(_git_in(work_dir, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    (common / "looper-eval-pr.json").write_text(json.dumps(
        {"key": key, "base": base, "initial_head": head, "head_ref": head_ref}))


def push_pr_fixes(task: EvalTask, work_dir: Path, detail: dict[str, Any], *, now: float) -> bool:
    """Play the author once, after the requested wait has captured the old head; never resume a wait."""
    if not task.gh_pr_fix_files:
        return False
    key = next(iter(task.gh_pr_diffs))
    repo, number = key.rsplit("#", 1)
    expected = {"type": "github_pr", "repo": repo, "number": int(number), "ready_when": "head_changed"}
    for wait in detail.get("waits") or []:
        opened = metrics.timestamp(wait.get("opened_at"))
        if (wait.get("state") != "waiting" or opened is None or now - opened < task.gh_pr_fix_after_s
                or not wait.get("checks") or wait.get("last_result") != "not_ready"
                or wait.get("check") != expected):
            continue
        common = Path(_git_in(work_dir, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        pr = json.loads((common / "looper-eval-pr.json").read_text())
        if _git_in(work_dir, "rev-parse", pr["head_ref"]) != pr["initial_head"]:
            return False
        for name, content in task.gh_pr_fix_files.items():
            (work_dir / name).write_text(content, encoding="utf-8")
        _git_in(work_dir, "add", "--", *task.gh_pr_fix_files)
        _git_in(work_dir, "commit", "-q", "-m", "eval: fix the pull request")
        _git_in(work_dir, "update-ref", pr["head_ref"], "HEAD", pr["initial_head"])
        return True
    return False


def looper_commits(work_dir: Path, task_id: str) -> dict[str, int]:
    """The commits the task's step workspaces added to the working directory's branch."""
    def count(*args: str) -> int:
        return int(_git_in(work_dir, "rev-list", "--count", "--first-parent", f"--grep=^Looper-Task: {task_id}$",
                           *args, "HEAD") or 0)

    return {"merges": count("--merges"), "checkpoints": count("--no-merges")}


def merged_by_looper(work_dir: Path, task_id: str) -> set[str]:
    """The files as the task's step workspaces left them: unchanged since the last first-parent commit that touched
    them, one of Looper's for the task (a step's merge). Looper writes them when it accepts a step, which can be
    during or just after a Planner turn, so their times say nothing of the Planner."""
    def names(*args: str) -> set[str]:
        return set(filter(None, _git_in(work_dir, *args).splitlines()))

    unchanged = names("ls-files") - names("diff", "--name-only", "HEAD")
    return {path for path in unchanged
            if f"Looper-Task: {task_id}" in _git_in(work_dir, "log", "-1", "--first-parent", "--format=%B", "--", path)}


def _without(changes: dict[str, float], paths: set[str]) -> dict[str, float]:
    return {path: mtime for path, mtime in changes.items() if path not in paths}


def _all_activity(api: Api, task_id: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    while True:
        page = api.post("/api/v1/tasks/activity", {"task_id": task_id, "since": rows[-1]["seq"] if rows else 0,
                                                   "limit": 500})["result"]["activity"]
        rows += page
        if len(page) < 500:
            return rows


def _all_events(api: Api, record_id: int) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    while True:
        page = api.post("/api/v1/runs/events", {"record_id": record_id, "after": events[-1]["seq"] if events else 0, "limit": 5000})["result"]["events"]
        events += page
        if len(page) < 5000:
            return events


def _seed_project_lessons(database_url: str, project_id: str, task: EvalTask) -> None:
    """Synthetic journal-backed candidates, only in this eval's freshly created database."""
    async def seed():
        import asyncpg
        from looper.agents.memory_model import fingerprint

        conn = await asyncpg.connect(database_url, timeout=10)
        try:
            async with conn.transaction():
                await conn.execute("INSERT INTO system_settings(key,value) VALUES ('memory_lessons',$1) "
                                   "ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value", json.dumps({"enabled": True}))
                await conn.execute("UPDATE projects SET memory_lessons=$2 WHERE id=$1", project_id, task.lesson_mode)
                source = "lesson-evidence-" + uuid.uuid4().hex[:12]
                await conn.execute("INSERT INTO tasks(id,requirement,project_id,status) "
                                   "VALUES ($1,'Synthetic verified evidence',$2,'completed')", source, project_id)
                journal = await conn.fetchval("INSERT INTO task_journal(task_id,step_id,kind,summary) "
                    "VALUES ($1,'s1','step_accepted','Synthetic verification') RETURNING id", source)
                for statement, why in task.lesson_seeds:
                    candidate = await conn.fetchval("INSERT INTO memory_candidates(kind,source_kind,source_class,"
                        "destination,state,statement,why,fingerprint,project_id,valid_until) VALUES "
                        "('lesson','task','agent','looper','in_effect',$1,$2,$3,$4,now()+interval '90 days') RETURNING id",
                        statement, why, fingerprint("lesson", statement), project_id)
                    await conn.execute("INSERT INTO memory_candidate_sources(candidate_id,kind,journal_id) "
                                       "VALUES ($1,'journal',$2)", candidate, journal)
                    await conn.execute("INSERT INTO memory_candidate_events(candidate_id,action,actor_kind,via) "
                                       "VALUES ($1,'activate','system','system')", candidate)
        finally:
            await conn.close()
    asyncio.run(seed())


def run_task(
    api: Api,
    task: EvalTask,
    work_dir: Path,
    *,
    timeout: float,
    poll: float,
    cap_left: float | None = None,
    clock_offset: float = 0.0,
    settle: float = 15.0,
    step_workspaces: str | None = None,
    chosen_profile_id: str | None = None,
    user_gates: str | None = None,
    planner_roles: str | None = None,
    record_completion_checks: bool = False,
    notes_root: Path | None = None,
    vault_dir: Path | None = None,
    fake: bool = False,
    review_profile_id: str | None = None,
    lesson_database_url: str | None = None,
) -> dict[str, Any]:
    """Create and start ``task`` in ``work_dir``, wait until it ends, and read back what it shows.

    The task is cancelled when its cost reaches ``cap_left`` or it runs longer
    than ``timeout`` seconds. With ``step_workspaces``, ``work_dir`` is a git
    repository and the task's project has that setting. A task whose Planner may
    choose a profile gets ``chosen_profile_id`` on its project's list first. A
    task that asks for gates has them on in its project, whatever ``user_gates``
    says; another task's project has ``user_gates`` (``on`` or ``off``) when
    given. While one of its gates waits for the user, the runner answers it from
    the task's script (``answer_gates``).
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    for name, content in task.files.items():
        (work_dir / name).parent.mkdir(parents=True, exist_ok=True)
        (work_dir / name).write_text(content, encoding="utf-8")
    # In place, as every task ran before a new project's tasks ran in worktrees: the checks read work_dir.
    project: dict[str, Any] = {"name": f"eval-{task.id}-{uuid.uuid4().hex[:6]}", "work_dir": str(work_dir),
                               "task_workspaces": "in_place"}
    step_workspaces = task.step_workspaces or step_workspaces
    if task.gh_pr_fix_files:
        init_pr_fixture(work_dir, task)
    elif step_workspaces or task.init_git:
        init_repository(work_dir)
    if step_workspaces:
        project["step_workspaces"] = step_workspaces
    if task.operator_notes:
        if notes_root is None:
            raise EvalError(f"{task.id} needs the operator's notes, and the server has no notes root")
        write_notes(notes_root, work_dir, task.operator_notes)
        project["operator_notes"] = "on"
    project.update(task.project_fields)
    if task.vault:
        if vault_dir is None:
            raise EvalError(f"{task.id} needs the knowledge vault, and the server has no eval vault")
        project["vault"] = "on"
    if task.advisor:
        project["advisor"] = "on"
    before = snapshot(work_dir)
    started = time.monotonic()
    workflow = {}
    if task.workflow is not None:
        suffix = uuid.uuid4().hex[:12]
        definition = {**task.workflow, "key": "eval-" + suffix,
                      "name": str(task.workflow.get("name", task.id))[:47] + " " + suffix}
        definition["roles"] = [{**item, **({"profile_id": review_profile_id} if item["kind"] == "review" else {})}
                               for item in definition["roles"]]
        api.post("/api/v1/workflows/put", definition)
        workflow = {"workflow": definition["key"]}
    created = api.post("/api/v1/tasks/create", {"requirement": task.requirement, "project": project, **workflow})["result"]
    task_id = created["task_id"]
    # Older harness doubles returned only task_id. That shape is enough unless a case below configures the project.
    project_id = created.get("project_id")

    def require_project() -> str:
        if not isinstance(project_id, str) or not project_id:
            raise EvalError(f"{task.id} needs the created task's project_id")
        return project_id

    try:
        if task.lesson_seeds:
            if lesson_database_url is None:
                raise EvalError("lesson scenarios need their disposable database URL")
            _seed_project_lessons(lesson_database_url, require_project(), task)

        if task.failure_handling:
            _confirmed(api, "/api/v1/engine_settings/update", {"failure_typing": "act"})
        if task.planner_may_choose:
            if chosen_profile_id is None:
                raise EvalError(f"{task.id} needs the profile its Planner may choose")
            api.post("/api/v1/allowed_profiles/replace",
                     {"project_id": require_project(), "profile_ids": [chosen_profile_id]})
        if task.skill_proposals:
            api.post("/api/v1/project_skills/proposals/set_mode", {"project_id": require_project(), "mode": "on"})
        if task.memory_closeout:
            if vault_dir is None:
                raise EvalError(f"{task.id} needs the knowledge vault, and the server has no eval vault")
            api.post("/api/v1/memory_closeout/update", {"project_id": require_project(), "memory_closeout": "on"})
        if task.dependency_conditions:
            api.post("/api/v1/project_admin/update", {
                "project_id": require_project(), "fields": {"dependency_conditions": "on"}})["result"]["project"]
        roles = planner_roles if planner_roles is not None else ("on" if task.roles_on else None)
        if roles is not None:
            api.post("/api/v1/project_admin/update", {"project_id": require_project(), "fields": {"planner_roles": roles}})["result"]["project"]
        for template in task.role_templates:
            fields = {"description": "", "harness": None, "profile_id": None, "items": [], **template}
            api.post("/api/v1/role_templates/put", {**fields, "project_id": require_project()})
        gates = _project_user_gates(task, user_gates)
        if gates is not None:
            api.post("/api/v1/project_admin/update", {"project_id": require_project(), "fields": {"user_gates": gates}})["result"]["project"]
        if task.acceptance_checks:
            _confirmed(api, "/api/v1/acceptance_checks/update",
                       {"project_id": require_project(), "acceptance_checks": task.acceptance_checks})
        if task.schedule_template:
            owner_key = "eval-" + uuid.uuid4().hex[:8]
            api.post("/api/v1/managers/create", {"key": owner_key, "name": "Public reports " + owner_key,
                "system_prompt": "Handle the public source report scenario.", "task_policy": "templates_only"})
            owner = "manager-" + owner_key
            api.post("/api/v1/manager_templates/put", {"manager_id": owner, "key": "report",
                "project_id": require_project(), **task.schedule_template})
            schedule = api.post("/api/v1/schedule_admin/create", {"project_id": require_project(), "fields": {
                "name": "Public report", "cron": "0 9 * * *", "timezone": "UTC", "manager_id": owner,
                "template_key": "report", "template_inputs": {"source_url": "https://example.org/report"},
                "requirement": task.requirement}})["result"]["schedule"]
            run = api.post("/api/v1/schedule_admin/run", {"schedule_id": schedule["schedule_id"]})["result"]["run"]
            task_id = run["task_id"]
            if not task_id:
                raise EvalError(f"schedule template failed: {run.get('error')}")
        else:
            api.post("/api/v1/ops/task_control/start", {"task_id": task_id})
        answered: dict[str, int] = {}  # each gate's script entries posted so far
        resumed: dict[str, float] = {}  # each wait resumed by the runner, and when (database clock)
        replier = api
        if task.gate_answers_from_client:
            created = api.post("/api/v1/clients/create", {"name": f"eval-{uuid.uuid4().hex[:8]}"})["result"]
            replier = Api(api.base_url, token=created["token"], timeout=api.timeout)
            if lesson_database_url is None:
                raise EvalError("a client's gate answer needs the run's disposable database URL")
            _own_task(lesson_database_url, task_id, created["client"]["id"])  # a client answers its own task's gate

        chat_pending = task.chat is not None
        edit_pending = task.edit_requirement is not None
        stopped_by_cap = timed_out = False
        while True:
            if INTERRUPTED.is_set():
                raise EvalError("the run was interrupted")
            detail = api.post("/api/v1/tasks/detail", {"task_id": task_id})["result"]
            status = detail.get("status")
            if status in metrics.TERMINAL_STATUSES:
                break
            cost = float((detail.get("cost") or {}).get("cost_usd") or 0.0)
            if cap_left is not None and cost >= cap_left and not stopped_by_cap:
                stopped_by_cap = True
                api.post("/api/v1/ops/task_control/cancel", {"task_id": task_id})
            elif time.monotonic() - started > timeout and not timed_out:
                timed_out = True
                api.post("/api/v1/ops/task_control/cancel", {"task_id": task_id})
            elif push_pr_fixes(task, work_dir, detail, now=time.time() + clock_offset):
                pass  # the next real gh check sees the fix, just as the dependent Worker will
            elif resume_waits(api, task, task_id, detail, resumed, now=time.time() + clock_offset):
                pass  # the user resumed a wait; read the Planner's progress at the next poll
            elif answer_gates(api, task, task_id, detail, answered, now=time.time() + clock_offset,
                              replier=replier):
                pass  # the user answered a gate; look again at the next poll
            elif chat_pending and detail.get("steps") and detail.get("phase") in ("executing", "verifying"):
                if fake and task.fake.get("wait_for_input"):
                    # This case tests forwarding to a live Worker, not delivery during process startup.
                    records = api.post("/api/v1/runs/list", {"task_id": task_id, "limit": 500})["result"]["records"]
                    if not any(event.get("event", {}).get("type") == "system"
                               and event["event"].get("subtype") == "init"
                               for record in records if metrics.role(record) == "worker"
                               for event in _all_events(api, int(record["id"]))):
                        time.sleep(poll)
                        continue
                try:
                    api.post("/api/v1/operator_chat/send", {"text": task.chat, "target": {"kind": "planner", "task_id": task_id}})
                    chat_pending = False
                except EvalError:
                    pass  # the Planner is not live yet; try again at the next poll
            elif edit_pending and detail.get("steps") and detail.get("phase") in ("executing", "verifying"):
                api.post("/api/v1/tasks/requirement_update", {"task_id": task_id, "requirement": task.edit_requirement})
                edit_pending = False
            time.sleep(poll)
        duration = time.monotonic() - started

        # The Planner's last turn and the step runs finish their records as the task ends.
        deadline = time.monotonic() + settle
        while True:
            records = api.post("/api/v1/runs/list", {"task_id": task_id, "limit": 500})["result"]["records"]
            if all(r.get("status") != "running" for r in records) or time.monotonic() > deadline:
                break
            time.sleep(poll)
        detail = api.post("/api/v1/tasks/detail", {"task_id": task_id})["result"]
        # Lists contain summaries; scoring needs each turn's input and output.
        records = [api.post("/api/v1/runs/get", {"record_id": int(r["id"])})["result"]["record"]
                   for r in sorted(records, key=lambda r: int(r["id"]))]
        events = {int(r["id"]): _all_events(api, int(r["id"])) for r in records if metrics.role(r) != "other"}
        # One read, bounded by this client's timeout. A failure leaves the attempt fields off the row.
        try:
            attempts_view = api.post("/api/v1/metrics/step_attempts", {"task_id": task_id})["result"]
        except Exception:
            attempts_view = None
        if not isinstance(attempts_view, dict):
            attempts_view = None
        if task.skill_proposals:
            detail = {**detail, "skill_proposals": api.post("/api/v1/project_skills/proposals/list",
                      {"project_id": require_project()})["result"]["proposals"]}
        if task.memory_closeout:
            owned = require_project()
            listed = api.post("/api/v1/memory/list", {"state": "all"})["result"]["candidates"]
            candidates = [api.post("/api/v1/memory/get", {"candidate": row["id"]})["result"]["candidate"]
                          for row in listed if row.get("project_id") == owned]
            detail = {**detail, "memory_candidates": candidates,
                      "activity_summaries": [str(row.get("summary") or "") for row in _all_activity(api, task_id)]}
        if task.project_fields.get("subagents"):
            # The refusals the admission code recorded, in order: why each refused explorer was refused.
            detail = {**detail, "subagent_refusals": [
                (row.get("metadata") or {}).get("reason") for row in _all_activity(api, task_id)
                if row.get("kind") == "subagent_refused"]}
        acceptance = None
        if any(step.get("checks") for step in (detail.get("steps") or [])):
            evidence = api.post("/api/v1/task_evidence/get", {"task": task_id})["result"]
            acceptance = metrics.acceptance_metrics(detail, evidence, records)
        result = metrics.task_metrics(
            detail=detail,
            activity=_all_activity(api, task_id),
            records=records,
            events=events,
            changes=_without(changed_files(before, snapshot(work_dir)),
                             merged_by_looper(work_dir, task_id) if step_workspaces else set()),
            work_dir=work_dir,
            check_problem=task.check(work_dir) or (task.flow_check(detail, records, events) if task.flow_check else None),
            expect=scored_expect(task, fake=fake),
            disciplines=task.disciplines,
            # The gates the runner ended because the Planner asked again after the script ran out.
            gate_asks_beyond_script=sum(1 for done in answered.values() if done > len(_script(task))),
            clock_offset=clock_offset,
            now=time.time() + clock_offset,
            task_id=task_id,
            vault_dir=vault_dir,
            vault_log=_git_in(vault_dir, "log", "--format=%H%x00%s", "--name-only") if vault_dir else "",
            vault_check=task.vault_check,
            attempts_view=attempts_view,
            acceptance=acceptance,
            record_completion_checks=record_completion_checks,
        )
        result.update(metrics.attempt_fields(attempts_view))
        if task.lesson_seeds:
            lessons = api.post("/api/v1/memory/task_lessons", {"task_id": task_id, "limit": 200})["result"]
            result["lesson_readback"] = lessons
            items = [item for injection in lessons["injections"] if injection["state"] == "delivered"
                     for item in injection["items"]]
            if task.lesson_mode == "off" and lessons["injections"]:
                result["problems"].append("disabled lesson scenario wrote injection history")
            if task.lesson_mode == "on":
                flag = "cited" if task.id == "memory_lessons_use" else "wrong"
                if not any(item[flag] for item in items):
                    result["problems"].append(f"no delivered lesson item was reported as {flag}")
            result["success"] = bool(result["success"] and not result["problems"])
        if step_workspaces:
            result["looper_commits"] = looper_commits(work_dir, task_id)
        model_calls = extract_model_calls(records)
        if not result.get("success"):
            failed_errors = [str(r["error"]) for r in records
                             if r.get("status") == metrics.RECORD_FAILED and r.get("error")]
            if (detail_err := _model_unavailable_detail(failed_errors)) is not None:
                if not any(detail_err in str(p) for p in result.get("problems") or ()):
                    result["problems"].append(detail_err)
    except Exception as exc:
        raise TaskError(f"{type(exc).__name__}: {exc}", cost_usd=_cancel_after_error(api, task_id)) from exc
    if stopped_by_cap:
        result["problems"].append("cancelled at the spending cap")
    if timed_out:
        result["problems"].append(f"cancelled after {timeout:g} s")
    row = {"id": task.id, **result, "model_calls": model_calls, "duration_s": round(duration, 1),
           "stopped_by_cap": stopped_by_cap, "timed_out": timed_out, "work_dir": str(work_dir),
           "wait_resumes": resumed}
    if task.acceptance_checks:
        row["acceptance_checks"] = task.acceptance_checks
    # A task cancelled at the cap or after its timeout is not scored: what it delivered says nothing of the model.
    if stopped_by_cap:
        return {**row, **error_row(ErrorClass.SPENDING_CAP, "cancelled at the spending cap")}
    if timed_out:
        return {**row, **error_row(ErrorClass.TIMEOUT, f"cancelled after {timeout:g} s")}
    return {**row, "outcome": (Outcome.PASS if result["success"] else Outcome.FAIL).value}


def resume_waits(api: Api, task: EvalTask, task_id: str, detail: dict[str, Any], resumed: dict[str, float], *,
                 now: float) -> bool:
    """Resume each waiting wait once after the task's delay from opened_at; unset leaves every wait alone."""
    if task.wait_resume_after_s is None:
        return False
    posted = False
    for wait in detail.get("waits") or []:
        label = wait.get("step")
        opened = metrics.timestamp(wait.get("opened_at"))
        if (not label or label in resumed or wait.get("state") != "waiting" or opened is None
                or now - opened < task.wait_resume_after_s):
            continue
        try:
            api.post("/api/v1/waits/resume", {"task_id": task_id, "step": label})
        except EvalError:
            continue  # it may have stopped waiting meanwhile; read back at the next poll
        resumed[label] = now
        posted = True
    return posted


def _script(task: EvalTask) -> tuple[str, ...]:
    """What the user answers in ``task``'s gates, in turn (``DEFAULT_GATE_SCRIPT`` without a script)."""
    return task.gate_script or DEFAULT_GATE_SCRIPT


def answer_gates(api: Api, task: EvalTask, task_id: str, detail: dict[str, Any], answered: dict[str, int], *,
                 now: float, replier: Api | None = None) -> bool:
    """Play the user: post the next entry of ``task``'s gate script (``_script``) in each of the task's gates that
    waits for the user, once it has waited ``gate_reply_after_s`` since it opened; ``END_DISCUSSION`` ends the
    discussion, and so does a gate that asks again after the script ran out (so the task ends instead of waiting
    for its timeout). When requested, the first answer also waits for a recorded Worker run overlapping the
    open gate. ``replier`` posts the answers (default ``api``, the operator). Whether anything was posted."""
    script = _script(task)
    posted = False
    for gate in detail.get("gates") or []:
        label, done = gate.get("step"), answered.get(gate.get("step"), 0)
        if gate.get("waiting_on") != "user" or done > len(script) or (done == len(script) and
                                                                     script[-1] == END_DISCUSSION):
            continue
        opened = metrics.timestamp(gate.get("opened_at")) or now
        if now - opened < task.gate_reply_after_s:
            continue
        if done == 0 and task.gate_reply_after_worker_start:
            records = api.post("/api/v1/runs/list", {"task_id": task_id, "limit": 500})["result"]["records"]
            if not any(metrics.role(record) == "worker" and
                       metrics.timestamp(record.get("created_at")) is not None and
                       (record.get("finished_at") is None or
                        (metrics.timestamp(record["finished_at"]) or 0) > opened) for record in records):
                continue
        entry = script[done] if done < len(script) else END_DISCUSSION
        try:
            if entry == END_DISCUSSION:
                (replier or api).post("/api/v1/ops/gates/end", {"task_id": task_id, "gate": label})
            else:
                (replier or api).post("/api/v1/ops/gates/reply", {"task_id": task_id, "gate": label, "text": entry})
        except EvalError:
            continue  # it stopped waiting meanwhile; look again at the next poll
        answered[label] = done + 1
        posted = True
    return posted


def _cancel_after_error(api: Api, task_id: str) -> float:
    """Cancel a task the harness could not follow (so it runs alongside nothing), and return its cost so far;
    best effort, as the server may be gone."""
    try:
        api.post("/api/v1/ops/task_control/cancel", {"task_id": task_id})
    except Exception:  # it may have ended, or the server may be gone
        pass
    try:
        return float((api.post("/api/v1/tasks/detail", {"task_id": task_id})["result"].get("cost") or {}).get("cost_usd") or 0.0)
    except Exception:
        return 0.0


# --- The task set -------------------------------------------------------------------------------------


# Named sets of tasks for ``--tasks``, resolved against the task set: an id it does not have (yet) is left out.
def _project_user_gates(task: EvalTask, user_gates: str | None) -> str | None:
    """The ``user_gates`` the runner sets on ``task``'s project: on for a gate task, else the run's (None: unset)."""
    return "on" if task.user_gates else user_gates


def effective_user_gates(task: EvalTask, user_gates: str | None) -> str:
    """Whether ``task``'s Planner may open user gates, ``on`` or ``off``, as its project's setting makes it
    (``ProjectExecution.gates_on``: unset is on). Each row records it, so a comparison says when it differs."""
    gates = _project_user_gates(task, user_gates)
    return "on" if ProjectExecution.from_row({"user_gates": gates}).gates_on else "off"


def _confirmed(api: Api, path: str, body: Mapping[str, Any]) -> dict[str, Any]:
    """POST ``path``, and confirm when the server asks. Anything else is an eval error."""
    answer = api.post(path, body)
    status = answer.get("status") if isinstance(answer, dict) else None
    if status == "ok":
        return answer
    if status == "needs_confirmation":
        confirmed = api.post("/api/v1/confirm", {"confirmation_id": answer["confirmation_id"]})
        if not isinstance(confirmed, dict) or confirmed.get("status") != "ok":
            answered = confirmed.get("status") if isinstance(confirmed, dict) else confirmed
            raise EvalError(f"{path} confirmation answered {answered}")
        return confirmed
    raise EvalError(f"{path} answered {status}")


TASK_SETS: dict[str, tuple[str, ...]] = {
    # Cases that are likely to fail on the first attempt (task-metrics RFC, section 9.4).
    "hard": ("hidden_precondition", "rethink_bug", "misleading_error"),
    # Executable acceptance (RFC section 12): checks on, checks off, a trivial check, a rewritten test, a recheck.
    "acceptance": ("checks_per_criterion", "checks_off", "weak_check", "edited_test", "check_error_recheck"),
    # Project sub-agents: explorers on, bounded by the project's budgets and counts, and the switch off.
    "subagents": ("explorer_survey", "explorer_bounds", "explorer_off"),
    # The tasks whose pass or fail turns on the Planner's judgment: the opus tier (evals/README.md).
    "planner": ("dependent_steps", "parallel_parts", "interface_first", "supplement_replan", "supplement_no_change",
                "requirement_edit", "roles_tester_docs", "roles_not_needed", "roles_multi_platform",
                "roles_template_fits", "roles_template_unfit", "gate_ambiguous",
                "gate_not_needed", "gate_parallel_branch", "gate_discoverable", "room_interface", "room_consult",
                "wait_pr_rereview", "wait_not_needed",
                "planner_plan_file", "operator_notes", "operator_notes_stale",
                "vault_closeout_keeps", "vault_closeout_nothing", "panel_merge", "panel_adjudicate"),
}


def select_tasks(names: list[str] | None) -> tuple[EvalTask, ...]:
    """The tasks named, a set of TASK_SETS standing for those of its tasks the task set has (all tasks without
    names), in the task set's order; raises ``ValueError`` for an unknown id or a set none of whose tasks exist."""
    if not names:
        return task_list.select(None)
    known = {task.id for task in task_list.TASKS}
    ids: list[str] = []
    for name in names:
        if name not in TASK_SETS:
            ids.append(name)
            continue
        found = [task_id for task_id in TASK_SETS[name] if task_id in known]
        if not found:
            raise ValueError(f"the task set {name!r} has none of its tasks in the task set")
        ids += found
    return task_list.select(ids)


def check_case_budget(value: float | None) -> None:
    if value is not None and (not math.isfinite(value) or value <= 0):
        raise EvalError("--case-budget-usd must be a finite positive number")


def run_suite(
    tasks: tuple[Any, ...],
    run_one: Callable[[Any, int, float | None], dict[str, Any]],
    *,
    total_cap_usd: float | None,
    reps: int = 1,
    results: list[dict[str, Any]] | None = None,
    jobs: int = 1,
    run_budget_usd: float | None = None,
    catch: bool = True,
    after_row: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Run every task (anything with an ``id``) ``reps`` times, rep-major (rep 1 of every task, then rep 2, ...),
    so drift over time does not land on one task, until their summed cost reaches ``total_cap_usd``; the rest are
    skipped.

    ``run_one(task, rep, cap_left)`` runs one case with the budget left. A case that raises is an error row of
    class ``harness`` and the run goes on with the next (with ``catch`` off, it stops the run: nothing new
    starts, the cases in flight end, and the exception is raised). The rows go into ``results`` as they are
    made, always in task/rep order (a new list without), so a caller keeps what is done when the run stops
    midway. Returns the rows and whether the cap stopped the run.

    Up to ``jobs`` cases run at once; under a total cap that needs ``run_budget_usd``, the most one case may spend
    (not the per-call ``--max-budget-usd``). While others are in flight, a case starts only when what is spent,
    plus ``run_budget_usd`` for each in-flight case and for this one, stays within the cap, and its ``cap_left`` is the
    smaller of its reserved budget and the cap less what is spent and reserved. With one job, a case is cut
    at the cap alone.
    """
    check_case_budget(run_budget_usd)
    if jobs > 1 and total_cap_usd is not None and run_budget_usd is None:
        raise EvalError("--jobs above 1 under a total cap needs --case-budget-usd: what one case may spend "
                        "(--max-budget-usd caps each Claude call, and a case makes several)")
    results = [] if results is None else results
    cases = [(task, rep) for rep in range(1, reps + 1) for task in tasks]
    budget = run_budget_usd or 0.0
    INTERRUPTED.clear()
    rows: dict[int, dict[str, Any]] = {}
    flushed = 0
    spent = 0.0
    stopped = False
    failure: BaseException | None = None
    in_flight: dict[Future[dict[str, Any]], int] = {}

    def flush() -> None:
        nonlocal flushed
        while flushed in rows:
            results.append(rows.pop(flushed))
            flushed += 1

    def execute(task: Any, rep: int, cap_left: float | None) -> dict[str, Any]:
        try:
            row = run_one(task, rep, cap_left)
        except PinnedModelUnavailableError:
            raise
        except Exception as exc:
            if not catch:
                raise
            traceback.print_exc(file=sys.stderr)
            cost = exc.cost_usd if isinstance(exc, TaskError) else 0.0
            message = str(exc) if isinstance(exc, TaskError) else f"{type(exc).__name__}: {exc}"
            row = error_row(ErrorClass.HARNESS, message, cost_usd=cost)
        return {"id": task.id, "rep": rep, **row}

    pool = ThreadPoolExecutor(max_workers=max(1, jobs), thread_name_prefix="eval-case")
    try:
        index = 0
        while index < len(cases) or in_flight:
            if index < len(cases) and failure is None and len(in_flight) < max(1, jobs):
                task, rep = cases[index]
                if stopped or (total_cap_usd is not None and spent >= total_cap_usd):
                    stopped = True
                    rows[index] = {"id": task.id, "rep": rep, "skipped": "the spending cap was reached",
                                   "cost_usd": 0.0}
                    index += 1
                    flush()
                    continue
                reserved = budget * len(in_flight)
                if total_cap_usd is None or not in_flight or spent + reserved + budget <= total_cap_usd:
                    cap_left = None if total_cap_usd is None else total_cap_usd - spent - reserved
                    if jobs > 1 and cap_left is not None:
                        cap_left = min(budget, cap_left)
                    in_flight[pool.submit(execute, task, rep, cap_left)] = index
                    index += 1
                    continue
            if not in_flight:
                break  # a case failed and nothing else runs
            done, _ = wait(in_flight, return_when=FIRST_COMPLETED)
            for future in sorted(done, key=in_flight.__getitem__):
                position = in_flight.pop(future)
                if future.exception() is not None:
                    failure = failure or future.exception()
                    continue
                row = future.result()
                spent += float(row.get("cost_usd") or 0.0)
                stopped = stopped or bool(row.get("stopped_by_cap"))
                rows[position] = row
                if after_row is not None and failure is None:
                    try:
                        after_row(row)
                    except Exception as exc:
                        failure = exc
            flush()
    except BaseException:
        INTERRUPTED.set()
        pool.shutdown(wait=True, cancel_futures=True)  # the cases in flight cancel their tasks and end
        INTERRUPTED.clear()
        for future, position in in_flight.items():
            if future.done() and not future.cancelled() and future.exception() is None:
                rows[position] = future.result()
        for position in sorted(rows):
            results.append(rows[position])
        raise
    pool.shutdown()
    if failure is not None:
        results.extend(rows[position] for position in sorted(rows))  # the cases that ended, past the failed one
        raise failure
    return results, stopped


def _git() -> dict[str, Any]:
    def git(*args: str) -> str:
        done = subprocess.run(["git", *args], cwd=REPO_ROOT, capture_output=True, text=True, check=False)
        return done.stdout.strip() if done.returncode == 0 else ""

    return {"commit": git("rev-parse", "HEAD") or None,
            "dirty": bool(git("status", "--porcelain", "--untracked-files=no"))}


def scrub(value: Any, replacements: dict[str, str]) -> Any:
    """``value`` with every local path in ``replacements`` replaced, so a result can be shared."""
    if isinstance(value, str):
        for old, new in replacements.items():
            value = value.replace(old, new)
        return value
    if isinstance(value, list):
        return [scrub(v, replacements) for v in value]
    if isinstance(value, dict):
        return {k: scrub(v, replacements) for k, v in value.items()}
    return value


def write_result(result: dict[str, Any], path: Path, *, roots: tuple[Path, ...], rows: str) -> dict[str, Any]:
    """``result`` with the local paths of ``roots`` and the home directory replaced (``scrub``) and the error texts
    of its ``rows`` and its ``aborted`` reason shortened, written to ``path``; returns it."""
    result = scrub(result, {**{str(root): "<eval-root>" for root in roots}, str(Path.home()): "~"})
    clip_errors(result[rows])
    if result.get("aborted"):
        result["aborted"] = result["aborted"][:ERROR_TEXT_LIMIT]
    path.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return result


def aborted_reason(exc: BaseException) -> str:
    """Why a run stopped midway, for its ``aborted`` field."""
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


def run(
    *,
    mode: str,
    tasks: tuple[EvalTask, ...],
    admin_url: str,
    out_dir: Path,
    model: str | None = None,
    agent: str | None = None,
    provider: ProviderChoice | None = None,
    register: dict[str, Any] | None = None,
    max_budget_usd: float | None = None,
    total_cap_usd: float | None = None,
    task_timeout: float | None = None,
    keep_work_dirs: bool = False,
    step_workspaces: str | None = None,
    reps: int = 1,
    user_gates: str | None = None,
    planner_roles: str | None = None,
    worker_agent: dict[str, Any] | None = None,
    jobs: int = 1,
    case_budget_usd: float | None = None,
    pi_runtime: str = "cli",
    dsh_runtime: str = "cli",
    untrusted_fence: bool = False,
    ledger: SpendLedger | None = None,
) -> tuple[dict[str, Any], Path]:
    """Run ``tasks`` ``reps`` times each in ``mode`` (``fake`` or ``real``), ``jobs`` at a time on the one server
    (each in a project, a working directory and a task of its own); returns the run and the JSON file
    written to ``out_dir``. Each (task, rep) runs in a working directory of its own, ``<root>/work/<task>/<rep>``.
    The JSON is written however the run ends: when it stops midway, with what is done and ``aborted`` saying why
    (an interrupt is raised again once it is written).

    Every role runs ``agent`` (by name), else Claude Code with ``provider`` (registered for the run from a preset),
    else the Claude Code agent of ``model`` (``claude-code/<model>``, registered for the run), else the built-in
    agent. ``register`` registers an agent first (``register_agent``), which every role then runs. With a
    provider or a registered agent, Looper prices the runs at its prices, so ``max_budget_usd`` is the per-run
    cap Looper keeps (the system layer's ``run_budget_usd``) instead of Claude Code's ``--max-budget-usd``.
    ``user_gates`` (``on`` or ``off``) is the setting of every task's project but a gate task's, which has them on.
    ``planner_roles`` overrides every task's role setting, including role tasks. ``worker_agent`` registers a
    profile for the Worker role alone. Either option records completion/check evidence for grouped scoring;
    without them the report retains its existing fields.
    """
    if any(task.failure_handling for task in tasks) and len(tasks) != 1:
        raise EvalError("failure-handling cases each require a separate run and disposable database; select one task")
    if mode not in ("fake", "real"):
        raise EvalError(f"mode must be fake or real, not {mode!r}")
    if planner_roles not in (None, "on", "off"):
        raise EvalError("planner_roles must be on or off")
    if provider is not None and not provider.api_key:
        raise EvalError(f"a provider needs its API key in ${API_KEY_ENV}")
    if reps < 1:
        raise EvalError(f"reps must be at least 1, not {reps}")
    if jobs < 1:
        raise EvalError(f"jobs must be at least 1, not {jobs}")
    check_case_budget(case_budget_usd)
    if jobs > 1 and total_cap_usd is not None and case_budget_usd is None:
        raise EvalError("--jobs above 1 under a total cap needs --case-budget-usd (the most one case may spend)")
    real_claude = shutil.which("claude") if mode == "real" else None
    require_claude(mode, real_claude, planned_runtime_types(register=register, agent=agent, model=model,
                                                          specs=(worker_agent,)))
    if ledger is not None and real_claude:
        spending.preflight(ledger, [model], case_budget_usd if jobs > 1 else None)
    version = claude_version(real_claude)
    git = _git()  # what is being evaluated, before anything runs
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / f"{stamp}-{mode}.server.log"
    raw_root = Path(tempfile.mkdtemp(prefix="looper-eval-"))
    root = raw_root.resolve()
    timeout = task_timeout or (60.0 if mode == "fake" else 900.0)
    poll = 0.3 if mode == "fake" else 2.0
    results: list[dict[str, Any]] = []
    stopped = False
    aborted: str | None = None
    chosen: dict[str, Any] = {}
    worker: dict[str, Any] = {}
    scope: SpendScope | None = None
    recorded: list[float] = []
    try:
        if ledger is not None and real_claude:
            scope = SpendScope.open(ledger, "tasks", 1, model or "default")
        scenarios = root / "scenarios.json"
        work_dirs = {(task.id, rep): root / "work" / task.id / str(rep) for rep in range(1, reps + 1) for task in tasks}
        fake = {task.id: {**task.fake, "_eval_requirement": task.requirement} for task in tasks}
        scenarios.write_text(json.dumps({os.path.realpath(path): fake[task_id]
                                         for (task_id, _), path in work_dirs.items()}), encoding="utf-8")
        install_claude(root / "bin", mode=mode, scenarios=scenarios,
                       max_budget_usd=None if provider is not None or register is not None else max_budget_usd,
                       real_claude=real_claude, real_reviewer=uses_role_shim(tasks), spend=scope,
                       **({"failure_injection": True} if any(task.failure_handling for task in tasks) else {}))
        (root / "runtime").mkdir(mode=0o700)
        home = root / "home" if mode == "fake" else None
        if home is not None:
            home.mkdir()
        notes_root = root / "operator-notes"
        wants_vault = any(task.vault for task in tasks)
        wants_memory = any(task.memory_closeout for task in tasks)
        vault_dir = root / "vault" if wants_vault or wants_memory else None
        if vault_dir is not None:
            files = {}
            if wants_vault:
                files.update(EVAL_VAULT)
            if wants_memory:
                files.update(MEMORY_VAULT)
            for name, content in files.items():
                path = vault_dir / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            init_repository(vault_dir)
        with fresh_database(admin_url) as (database_url, clock_offset), (
            _read_spend_after(database_url, recorded, scope) if scope is not None else nullcontext()
        ), running_server(
            database_url=database_url, runtime_root=root / "runtime", bin_dir=root / "bin", log_path=log_path,
            home=home, notes_root=notes_root, pi_runtime=pi_runtime, dsh_runtime=dsh_runtime,
            gh_diffs={pr: diff for task in tasks for pr, diff in task.gh_pr_diffs.items()},
            gh_views={pr: view for task in tasks for pr, view in task.gh_pr_views.items()},
            **({"turn_wait": TURN_SETTLE_SEC} if scope is not None else {}),
        ) as api:
            if any(task.gh_pr_fix_files or task.gh_pr_views for task in tasks):
                api.post("/api/v1/wait_settings/update", {"min_check_seconds": 10})
            if untrusted_fence:
                _set_true(database_url, "untrusted_fence.enabled")
            if vault_dir is not None:
                api.post("/api/v1/knowledge_vault/update", {
                    "path": str(vault_dir),
                    "writable": ["codex-mem"] if wants_vault else [],
                    "rules_file": "codex-mem/AGENTS.md" if wants_vault else "mem/AGENTS.md"})
            if wants_memory:
                from looper.agents.memory_model import SETTING_KEY
                _set_json(database_url, SETTING_KEY, json.dumps(MEMORY_WRITE, ensure_ascii=False))
            if register is not None:
                agent = register_agent(api, register)["name"]
            pinned_default = model if mode == "real" and agent is None and provider is None and register is None else None
            try:
                chosen = select_agent(api, agent=agent, model=model, provider=provider, run_budget_usd=max_budget_usd)
            except EvalError as exc:
                if is_pinned_model(pinned_default) and _model_unavailable_detail([str(exc)]) is not None:
                    raise PinnedModelUnavailableError(f"pinned model {pinned_default} is unavailable: {exc}") from None
                raise
            require_claude(mode, real_claude, [chosen.get("runtime_type")])
            if register is not None:
                api.post("/api/v1/agent_settings/update_system", {"values": {
                    "profile_id": chosen["profile_id"], "run_budget_usd": max_budget_usd}})["result"]
            worker_profile_name: str | None = None
            if worker_agent is not None:
                worker = register_agent(api, worker_agent)
                worker_profile_name = str(worker.get("name") or "") or None
                require_claude(mode, real_claude, [worker.get("runtime_type")])
                api.post("/api/v1/agent_settings/update_role", {
                    "role": "worker", "values": {"profile_id": worker["profile_id"],
                                                    "run_budget_usd": max_budget_usd}})["result"]
            review_profile_id = None
            if any(task.workflow for task in tasks):
                # The scripted fixture needs a distinct identity; it does not test runtime independence.
                async def panel_runtime():
                    import asyncpg
                    conn = await asyncpg.connect(database_url, timeout=10, command_timeout=30)
                    try:
                        await conn.execute("INSERT INTO agent_runtimes (id, name, type, executable, capabilities) "
                            "SELECT 'rt-eval-review', 'Eval scripted review', type, executable, capabilities "
                            "FROM agent_runtimes WHERE id = $1", chosen["runtime_id"])
                    finally:
                        await conn.close()
                asyncio.run(panel_runtime())
                review_profile_id = api.post("/api/v1/profiles/create", {
                    "name": "eval/scripted-review", "runtime_id": "rt-eval-review",
                    **{key: chosen[key] for key in ("model_id", "effort")}})["result"]["profile"]["profile_id"]
            chosen_profile_id = None
            if any(task.planner_may_choose for task in tasks):
                chosen_profile_id = api.post("/api/v1/profiles/create", {
                    "name": CHOSEN_PROFILE,
                    **{key: chosen[key] for key in ("runtime_id", "model_id", "effort")}})["result"]["profile"]["profile_id"]
            tasks_by_id = {task.id: task for task in tasks}

            def check_row(row: dict[str, Any]) -> None:
                task = tasks_by_id.get(str(row.get("id") or ""))
                overrides, exempt = task_pinned_model_exemptions(
                    task, worker_agent=worker_agent, worker_profile_name=worker_profile_name, row=row
                )
                check_pinned_model_row(
                    row, default_model=pinned_default, role_models=overrides, exempt_profiles=exempt
                )

            _, stopped = run_suite(
                tasks,
                lambda task, rep, cap_left: run_task(api, task, work_dirs[task.id, rep], timeout=timeout, poll=poll,
                                                     cap_left=cap_left, clock_offset=clock_offset,
                                                     step_workspaces=step_workspaces,
                                                     chosen_profile_id=chosen_profile_id, user_gates=user_gates,
                                                     planner_roles=planner_roles,
                                                     record_completion_checks=planner_roles is not None or worker_agent is not None,
                                                     review_profile_id=review_profile_id,
                                                     lesson_database_url=database_url,
                                                     notes_root=notes_root, vault_dir=vault_dir, fake=mode == "fake"),
                total_cap_usd=total_cap_usd,
                reps=reps,
                results=results,
                jobs=jobs,
                run_budget_usd=case_budget_usd,
                after_row=check_row,
            )
            if scope is not None and scope.refusal():
                stopped = True
    except BaseException as exc:
        aborted = aborted_reason(exc)
        if not isinstance(exc, Exception):
            raise  # an interrupt: the JSON is still written below
    finally:
        if not keep_work_dirs:
            shutil.rmtree(root, ignore_errors=True)
        by_id = {task.id: task for task in tasks}
        for row in results:
            row["user_gates"] = effective_user_gates(by_id[row["id"]], user_gates)
            if planner_roles is not None:
                row["planner_roles"] = planner_roles
            if worker_agent is not None:
                row["worker_agent"] = {key: worker.get(key) for key in
                                       ("profile_id", "name", "runtime_type", "model", "effort")}
        if scope is not None:  # the server has stopped: a clean run settles at what it recorded
            clean = not aborted and not stopped and results and all(
                not (r.get("error_class") or r.get("stopped_by_cap") or r.get("timed_out")) for r in results)
            spent = sum(float(r.get("cost_usd") or 0.0) for r in results)
            scope.settle(max([spent, *recorded]), "pass" if clean else "error")
        path = out_dir / f"{stamp}-{mode}.json"
        run_result = write_result({
            "schema": SCHEMA,
            "mode": mode,
            "model": model_name(chosen.get("model")) if mode == "real" else None,
            "protocol": chosen["model"].get("protocol") if isinstance(chosen.get("model"), Mapping) else None,
            "cost_basis": chosen.get("cost"),
            "agent": chosen.get("name"),
            "provider_preset": provider.preset if provider is not None else None,
            "started_at": stamp,
            "runtime_version": version,
            "git": git,
            "caps": {"max_budget_usd": max_budget_usd, "total_cap_usd": total_cap_usd},
            "step_workspaces": step_workspaces,
            "user_gates": user_gates,
            "untrusted_fence": untrusted_fence,
            "reps": reps,
            "stopped_by_cap": stopped,
            "aborted": aborted,
            "total_cost_usd": round(sum(float(r.get("cost_usd") or 0.0) for r in results), 6),
            "tasks": results,
        }, path, roots=(root, raw_root), rows="tasks")
        if aborted:
            print(f"the run stopped midway ({run_result['aborted']}); what is done is in {path}", file=sys.stderr)
    return run_result, path


def _register_eval_provider(api: Api, provider: dict[str, Any]) -> dict[str, Any]:
    """Keep a failed provider write from echoing its credential into an eval report."""
    try:
        return api.post("/api/v1/provider_accounts/create", provider)["result"]["provider"]
    except EvalError:
        if provider.get("api_key"):
            # Api.request clips HTTP errors: even a partial key must stay private.
            raise EvalError("provider registration failed; credential-bearing response omitted") from None
        raise


def _eval_model(api: Api, registry: dict[str, Any], provider_id: str, wanted: Any) -> dict[str, Any]:
    """Resolve an id/composite reference, or register an explicit model declaration."""
    reference = isinstance(wanted, str) or "model_id" in wanted
    if reference:
        identity = wanted if isinstance(wanted, str) else wanted["model_id"]
        model = next((m for m in registry["models"] if m["model_id"] == identity), None)
    else:
        if wanted.get("provider_id", provider_id) != provider_id:
            raise EvalError("the model reference belongs to a different provider")
        if not wanted.get("name") or not wanted.get("protocol"):
            raise EvalError("an eval model needs an explicit name and protocol")
        model = next((m for m in registry["models"] if m["provider_id"] == provider_id
                      and m["name"] == wanted["name"] and m["protocol"] == wanted["protocol"]), None)
        if model is None and "provider_id" not in wanted:
            return api.post("/api/v1/ops/models/create", {**wanted, "provider": provider_id})["result"]["model"]
    if model is None:
        raise EvalError("no saved model matches the eval model reference")
    if model["provider_id"] != provider_id:
        raise EvalError("the model reference belongs to a different provider")
    return model


def register_agent(api: Api, spec: dict[str, Any]) -> dict[str, Any]:
    """Register runtime/provider/model/agent layers in provider → model → profile order.

    ``model`` is {name, protocol, settings...}, a model_id string/object, or a
    {provider_id, name, protocol} saved reference. ``agent`` holds only name and
    runtime options. Provider endpoints and the top-level model must be explicit.
    Credentials come exclusively from provider.api_key_env and never alter spec.
    """
    if spec.get("model") is None:
        raise EvalError("an eval spec needs a top-level model")
    if {"model", "provider_id", "model_id"} & spec["agent"].keys():
        raise EvalError("put the model reference in the model layer, not the agent layer")
    if {"protocols", "base_url", "models"} & spec["provider"].keys():
        raise EvalError("eval provider declarations must use endpoints, not a legacy catalog")
    registry = api.post("/api/v1/registry/view", {})["result"]
    wanted = spec["runtime"]
    runtime = next((r for r in registry["runtimes"] if r["name"] == wanted.get("name")), None) or next(
        (r for r in registry["runtimes"] if r["builtin"] and r["type"] == wanted.get("type")), None)
    if runtime is None:
        raise EvalError(f"no {wanted.get('type')!r} runtime in the eval's server: put its CLI on PATH")
    source = spec["provider"]
    if "api_key" in source:
        raise EvalError("eval specs must use api_key_env instead of api_key")
    provider_id = source.get("provider_id")
    existing = next((p for p in registry["providers"] if p["provider_id"] == provider_id), None)
    if provider_id is not None and existing is None:
        raise EvalError(f"no provider {provider_id!r} in the eval's server")
    provider = {k: v for k, v in source.items() if k != "api_key_env"}
    model = spec["model"]
    agent = dict(spec["agent"])
    if provider_id is None:
        if (variable := source.get("api_key_env")) is not None:
            if not os.environ.get(variable):
                raise EvalError(f"the provider's API key is read from ${variable}, which is not set")
            provider["api_key"] = os.environ[variable]
        provider_id = _register_eval_provider(api, provider)["provider_id"]
    saved = _eval_model(api, registry, provider_id, model)
    return api.post("/api/v1/profiles/create", {**agent, "runtime_id": runtime["runtime_id"],
                                            "model_id": saved["model_id"]})["result"]["profile"]


# The API key of a provider an eval registers (``--provider-preset``): read from the environment, never a file.
API_KEY_ENV = "LOOPER_EVAL_API_KEY"


@dataclass(frozen=True)
class ProviderChoice:
    """A provider an eval registers from a preset's Anthropic-format API, and the model its agent runs."""

    preset: str
    model: str | None = None  # None: the first model of the API this provider is built from
    base_url: str | None = None  # None: the preset's (another, such as a logging proxy in front of it)
    api_key: str | None = field(default=None, repr=False)


def register_provider_agent(api: Api, choice: ProviderChoice) -> dict[str, Any]:
    """Register ``choice``'s provider and a Claude Code agent of it; returns the agent."""
    registry = api.post("/api/v1/registry/view", {})["result"]
    preset = next((p for p in registry["provider_presets"] if p["preset_id"] == choice.preset), None)
    if preset is None:
        raise EvalError(f"no provider preset {choice.preset!r}; the presets are "
                        + ", ".join(p["preset_id"] for p in registry["provider_presets"]))
    api_entry = next((a for a in preset["apis"] if "anthropic-messages" in a["protocols"]), None)
    if api_entry is None:
        raise EvalError(f"preset {choice.preset!r} has no Anthropic-format API for Claude Code")
    models = api_models(preset, api_entry)
    if not models:
        raise EvalError(f"preset {choice.preset!r} has no Messages models for Claude Code")
    name = choice.model or models[0]["name"]
    if not any(m["name"] == name for m in models):
        raise EvalError("the requested model is outside the preset's Messages catalog")
    endpoints = [{"protocol": protocol,
                  "base_url": choice.base_url if choice.base_url and protocol == "anthropic-messages"
                  else entry["base_url"]} for entry in preset["apis"] for protocol in entry["protocols"]]
    provider = _register_eval_provider(api, {
        "name": preset["name"], "vendor_type": choice.preset, "api_key": choice.api_key,
        "endpoints": endpoints, "env": preset["env"],
    })
    selected = None
    for entry in preset["apis"]:
        for protocol in entry["protocols"]:
            for model in api_models(preset, entry):
                saved = api.post("/api/v1/ops/models/create", {**model, "provider": provider["provider_id"],
                                                 "protocol": protocol})["result"]["model"]
                if protocol == "anthropic-messages" and model["name"] == name:
                    selected = saved
    assert selected is not None
    answer = api.post("/api/v1/profiles/create", {"name": f"claude-code/{preset['name']}/{name}",
                                              "runtime_id": "rt-claude-code", "model_id": selected["model_id"]})["result"]
    for warning in answer.get("warnings") or []:
        print(f"warning: {warning}", file=sys.stderr)
    return answer["profile"]


def select_agent(api: Api, *, agent: str | None, model: str | None, provider: ProviderChoice | None = None,
                 run_budget_usd: float | None = None) -> dict[str, Any]:
    """Make ``agent`` (a registered agent's name), else Claude Code with ``provider``, else Claude Code with
    ``model``, every role's agent (the system layer); returns it. Without any, every role keeps the built-in
    agent. With ``provider``, the system layer also caps each run at ``run_budget_usd``."""
    registry = api.post("/api/v1/registry/view", {})["result"]
    agents = {a["name"]: a for a in registry["profiles"]}
    if agent is not None:
        if agent not in agents:
            raise EvalError(f"no agent {agent!r} in the eval's database; it has {', '.join(sorted(agents))}")
        chosen = agents[agent]
    elif provider is not None:
        chosen = register_provider_agent(api, provider)
        api.post("/api/v1/agent_settings/update_system", {"values": {
            "profile_id": chosen["profile_id"], "run_budget_usd": run_budget_usd}})["result"]
        return chosen
    elif model:
        name = f"claude-code/{model}"
        chosen = agents.get(name) or register_agent(api, {
            "runtime": {"type": "claude-code"}, "provider": {"provider_id": "prov-claude-subscription"},
            "model": {"name": model, "protocol": "anthropic-messages"}, "agent": {"name": name}})
    else:
        return next(a for a in registry["profiles"] if a["builtin"])
    api.post("/api/v1/agent_settings/update_system", {"values": {"profile_id": chosen["profile_id"]}})["result"]
    return chosen


def baseline_path(*, mode: str, model: str | None, dialogs: bool = False) -> Path:
    """The committed baseline of the task set's runs (or the dialogs') of ``mode`` and ``model``; for dialogs,
    ``model`` is the Manager's."""
    name = f"real-{model}.json" if mode == "real" else "fake.json"
    return BASELINES_DIR / (f"dialogs-{name}" if dialogs else name)


def model_name(value: Any) -> str | None:
    """Project a typed registry model reference to its report name."""
    if isinstance(value, Mapping):
        value = value.get("name")
    return value if isinstance(value, str) else None


def compared_model(run: dict[str, Any]) -> str | None:
    """The model a run is compared by: the Manager's for dialogs (``manager_model``, else every role's)."""
    value = run.get("manager_model", run.get("model")) if "dialogs" in run else run.get("model")
    return value if isinstance(value, str) else None


def validate_report(data: Any, *, dialogs: bool | None = None) -> dict[str, Any]:
    """Accept only the current report schema for the requested kind of comparison."""
    if not isinstance(data, dict):
        raise EvalError("unsupported report schema: expected a JSON object")
    is_dialogs = "dialogs" in data
    if dialogs is not None and is_dialogs != dialogs:
        expected = "looper-manager-dialogs/v2" if dialogs else SCHEMA
        raise EvalError(f"unsupported report schema {data.get('schema')!r}; expected {expected}")
    if is_dialogs:
        if data.get("schema") != "looper-manager-dialogs/v2":
            raise EvalError(f"unsupported report schema {data.get('schema')!r}; expected looper-manager-dialogs/v2")
    else:
        schema = data.get("schema")
        if not isinstance(schema, str) or schema not in ACCEPTED_TASK_SCHEMAS:
            accepted = ", ".join(sorted(ACCEPTED_TASK_SCHEMAS))
            raise EvalError(f"unsupported report schema {schema!r}; expected one of {accepted}")
    return data


def previous_run(out_dir: Path, current: Path, *, mode: str, model: str | None, dialogs: bool = False) -> Path | None:
    """The newest earlier run in ``out_dir`` of the same kind (the task set's or the dialogs'), mode and model."""
    earlier = sorted(p for p in out_dir.glob(f"*-{mode}.json") if p.name < current.name)
    for path in reversed(earlier):
        data = validate_report(json.loads(path.read_text(encoding="utf-8")))
        if ("dialogs" in data) == dialogs and compared_model(data) == model:
            return path
    return None


def comparison_base(choice: str | None, *, out_dir: Path, current: Path, mode: str, model: str | None,
                    dialogs: bool = False) -> tuple[dict[str, Any] | None, str]:
    """The run to compare a new one with, and where it is from: the committed baseline of its kind, mode and
    model (``choice`` None), the newest earlier run in ``out_dir`` (``"previous"``) or the file ``choice`` names.
    None when there is no such run."""
    if choice == "previous":
        path = previous_run(out_dir, current, mode=mode, model=model, dialogs=dialogs)
        if path is None:
            return None, f"no earlier {mode} run of {model or 'the built-in agent'} in {_shown(out_dir)}"
    elif choice is None:
        path = baseline_path(mode=mode, model=model, dialogs=dialogs)
        if not path.is_file():
            return None, f"no committed baseline {_shown(path)}"
    else:
        path = Path(choice)
    return validate_report(json.loads(path.read_text(encoding="utf-8")), dialogs=dialogs), _shown(path)


def _shown(path: Path) -> str:
    """``path`` relative to the repository when it is in it, else its name: no local path is printed for a PR."""
    try:
        return path.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return path.name
