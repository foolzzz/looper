"""What a machine still needs before Looper can run, and how to fix it.

``looper doctor`` prints these checks and exits 1 when one failed. ``looper
serve`` checks PostgreSQL first, then runs advisory checks after HTTP listens.
An unreachable PostgreSQL no longer stops the process: serve stays up in a
typed degraded state (``looper.agents.degraded``) and retries the database
with backoff; a missing Claude Code CLI or login is logged as a warning, the
dashboard still starts, and ``POST /api/v1/system/status`` reports every
result under ``checks``. The
``pg_dump`` check matters only when the schema is about to change: serve then
backs the database up first and does not start without a way to
(``db_backup``); doctor reports it as a warning otherwise.

Nothing here spends money: the Claude login is read with
``claude auth status``, which reads the local credentials and makes no model
call. The Codex login (``codex_login``) is checked only when an Agent Profile
uses it, with ``codex login status`` in a probe home; the Grok login (``grok_login``)
likewise, by whether its login file is there. A forked Codex or Grok login that a
run recorded is a failure until the operator clears it. The Cursor login
(``cursor_login``) is checked only when an Agent Profile uses it, with
``cursor-agent status``.

The git checks matter for projects whose parallel steps work in worktrees of
their own (``step_workspaces``): git 2.40 or later (serve checks it too), and,
in doctor only, whether each such project's default directory can have them
now (``step_workspaces.inspect``) and has the paths it links.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from .. import child_env
from ..ops_config import OpsConfig
from . import db_backup, git_confinement
from .log_redaction import redact_diagnostic

if TYPE_CHECKING:
    from .runtimes import agy_login, coco_login, cursor_login, grok_login
    from .runtimes.codex_login import LoginStatus

logger = logging.getLogger(__name__)

OK, WARN, FAIL, SKIP, PENDING = "ok", "warn", "fail", "skip", "pending"
CheckStatus = Literal["ok", "warn", "fail", "skip", "pending"]

# The install command and documentation the Claude Code package's own README names.
CLAUDE_INSTALL_FIX = (
    "install Claude Code: npm install -g @anthropic-ai/claude-code "
    "(docs: https://code.claude.com/docs/en/overview)"
)
CLAUDE_LOGIN_FIX = "run `claude auth login`, or export ANTHROPIC_API_KEY for looper"
DATABASE_FIX = (
    "start PostgreSQL if it is not running, for example with Docker:\n"
    "  docker run -d --name agentbox-postgres -e POSTGRES_DB=loopx -e POSTGRES_USER=postgres "
    "-e POSTGRES_PASSWORD=postgres -p 54329:5432 postgres:16\n"
    "then point Looper at it in the ops file (<runtime root>/ops/server.toml; `looper config init-ops` writes it):\n"
    '  [database]\n'
    '  url = "postgresql://postgres:postgres@localhost:54329/loopx"'
)
LARK_CLI_FIX = "install lark-cli and sign in, or turn the Lark channel off on the Settings page"
CODEX_LOGIN_FIX = "run `codex login` and sign in with ChatGPT, or give the Agent Profiles an API key provider"
CURSOR_LOGIN_FIX = "run `cursor-agent login` on this machine"
AGY_LOGIN_FIX = "agy 登录失效，请在终端运行 agy 重新登录"  # the notice of ``agy_login.SIGNED_OUT_NOTICE``
CURSOR_MCP_FIX = "remove the servers from ~/.cursor/mcp.json, or give the Agent Profiles another runtime"
GROK_LOGIN_FIX = "run `grok login` on this machine, or give the Agent Profiles another runtime"
GIT_FIX = "install git 2.40 or later: https://git-scm.com/downloads"
STEP_WORKTREES_FIX = ("put the project's default directory on a branch of a git checkout with nothing in progress, "
                      "or set its parallel steps to share the task directory")
# Shown with the provider-quota warnings: one paragraph, when the row is stored as anything but true.
TURN_CONTEXT_OFF_DETAIL = (
    "manager.turn_context.enabled is stored off. The model no longer sees the per-turn context "
    "or the prompt-level authorisation and privacy rules. Code-level speaker identification and "
    "the refusal of high-risk confirmations from non-operators stay in force. "
    "Turn it on with `loopercli turn-context-settings update --turn-context-enabled true`, "
    "or in Settings → Chat, enable 「每轮上下文」."
)

_COMMAND_TIMEOUT_SECONDS = 15.0
_DATABASE_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class Check:
    id: str
    label: str
    status: CheckStatus
    detail: str
    fix: str = ""
    # The exception behind a failed database probe, for the start-up failure classification. It is not part of
    # the serialized self-check (see ``to_dict``): never let an exception object reach the status API.
    error: BaseException | None = field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        # Sanitize before either direct display or serialization (including refreshed checks).
        if self.id in CLAUDE_CHECK_IDS or self.id in LOGIN_CHECKS:
            object.__setattr__(self, "detail", redact_diagnostic(self.detail))
            object.__setattr__(self, "fix", redact_diagnostic(self.fix))

    def to_dict(self) -> dict[str, str]:
        return {"id": self.id, "label": self.label, "status": self.status,
                "detail": self.detail, "fix": self.fix}


def mask_dsn(dsn: str) -> str:
    """``dsn`` with its password, in the user part or the query, replaced by ``***``."""
    try:
        parts = urllib.parse.urlsplit(dsn)
        has_password = parts.password is not None
    except ValueError:
        return "<unparseable database URL>"
    netloc = parts.netloc
    if has_password:
        userinfo, _, host = netloc.rpartition("@")
        netloc = f"{userinfo.partition(':')[0]}:***@{host}"
    query = re.sub(r"(?i)(^|&)(password=)[^&]*", r"\1\2***", parts.query)
    return urllib.parse.urlunsplit(parts._replace(netloc=netloc, query=query))


def _without_password(text: str, dsn: str) -> str:
    try:
        password = urllib.parse.urlsplit(dsn).password
    except ValueError:
        password = None
    return text.replace(password, "***") if password else text


class DatabaseStartError(RuntimeError):
    """Typed base for the two ways a start-up database probe can fail.

    The distinction decides whether ``looper serve`` stays up in the degraded retry state or exits as it always
    did: an unreachable server may answer again, while a wrong DSN, credential or database name cannot fix
    itself by retrying.
    """


class DatabaseUnreachable(DatabaseStartError):
    """The server cannot be reached right now (connection refused, timeout, DNS failure, starting up)."""


class DatabaseMisconfigured(DatabaseStartError):
    """The DSN, credentials or target database are wrong (bad DSN, authentication failure, unknown database)."""


# Transport-level failures that mean the server itself is not reachable. Every one is an ``OSError``; the plain
# ``OSError`` fallback stays a configuration error so an unknown failure keeps the old exit instead of degrading.
_UNREACHABLE_OS_ERRORS: tuple[type[OSError], ...] = (
    ConnectionRefusedError, ConnectionResetError, ConnectionAbortedError, TimeoutError, socket.gaierror,
)


def classify_database_error(exc: BaseException) -> type[DatabaseStartError]:
    """Which typed start-up failure ``exc`` is, by exception class only — never by matching message text.

    Unreachable: transport/DNS/timeout errors, the PostgreSQL connection-exception family (SQLSTATE 08xxx), and
    the transient operator-intervention states (server shutting down, crashed or still starting up). Everything
    else — authentication and catalog errors, invalid DSNs and any unknown exception — is a configuration error.
    """
    import asyncpg

    if isinstance(exc, _UNREACHABLE_OS_ERRORS):
        return DatabaseUnreachable
    if isinstance(exc, (asyncpg.PostgresConnectionError, asyncpg.CannotConnectNowError,
                        asyncpg.AdminShutdownError, asyncpg.CrashShutdownError)):
        return DatabaseUnreachable
    return DatabaseMisconfigured


def is_unreachable_database_error(exc: BaseException | None) -> bool:
    """Whether ``exc`` is a typed unreachable failure that justifies the degraded state."""
    return exc is not None and classify_database_error(exc) is DatabaseUnreachable


# Fixed, type-derived phrases: the degraded log never echoes ``str(exc)``, which can carry a host, port or DSN.
def redacted_database_cause(exc: BaseException) -> str:
    """The exception class with a connection-detail-free phrase; no password, host, port or URL can appear."""
    import asyncpg

    if isinstance(exc, asyncpg.CannotConnectNowError):
        phrase = "the database server is starting up"
    elif isinstance(exc, (asyncpg.AdminShutdownError, asyncpg.CrashShutdownError)):
        phrase = "the database server is shutting down"
    elif isinstance(exc, asyncpg.PostgresConnectionError):
        sqlstate = getattr(exc, "sqlstate", None)
        phrase = f"server connection failure (SQLSTATE {sqlstate})" if sqlstate else "server connection failure"
    elif isinstance(exc, TimeoutError):
        phrase = "connection timed out"
    elif isinstance(exc, ConnectionRefusedError):
        phrase = "connection refused"
    elif isinstance(exc, ConnectionResetError):
        phrase = "connection reset by peer"
    elif isinstance(exc, ConnectionAbortedError):
        phrase = "connection aborted"
    elif isinstance(exc, socket.gaierror):
        phrase = "host name resolution failed"
    elif isinstance(exc, OSError):
        phrase = "network connection failed"
    else:
        phrase = "connection failed"
    return f"{type(exc).__name__}: {phrase}"


def database_failure_check(dsn: str, exc: BaseException) -> Check:
    """The FAIL check for a probe exception, carrying the exception so callers can classify it. The detail is the
    same redacted text a cold failed start prints, so a configuration error exits with the identical message."""
    reason = _without_password(f"{type(exc).__name__}: {exc}".strip(), dsn)
    return Check("database", "PostgreSQL", FAIL,
                 f"cannot connect to {mask_dsn(dsn)} ({reason})", DATABASE_FIX, error=exc)


async def database_connection_error(dsn: str) -> BaseException | None:
    """The exception from opening a connection to ``dsn``, or None when it answers."""
    import asyncpg

    try:
        conn = await asyncpg.connect(dsn, timeout=_DATABASE_TIMEOUT_SECONDS)
    except Exception as exc:  # any failure to connect is the caller's answer
        return exc
    await conn.close()
    return None


async def check_database(dsn: str) -> Check:
    """Can Looper open a connection to ``dsn``? A FAIL check carries the typed exception in ``error``."""
    exc = await database_connection_error(dsn)
    if exc is not None:
        return database_failure_check(dsn, exc)
    return Check("database", "PostgreSQL", OK, mask_dsn(dsn))


def _run(argv: list[str]) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, env=child_env.inherited(),
            timeout=_COMMAND_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _first_line(text: str) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


CLAUDE_CODE = "claude-code"  # the runtime type
NO_CLAUDE_PROFILE = "not checked: no Agent Profile in use runs on Claude Code"


def check_claude(claude_bin: str = "claude", in_use: bool | None = None) -> list[Check]:
    """Is the Claude Code CLI installed, and is it signed in? Two checks, CLI first. ``in_use``: whether an Agent
    Profile that runs can use a Claude Code runtime (``None``: unknown, so checked); when none does, neither is."""
    if in_use is False:
        return [Check("claude_cli", "Claude Code CLI", SKIP, NO_CLAUDE_PROFILE),
                Check("claude_login", "Claude login", SKIP, NO_CLAUDE_PROFILE)]
    path = shutil.which(claude_bin)
    if path is None:
        return [
            Check("claude_cli", "Claude Code CLI", FAIL, f"`{claude_bin}` is not on PATH", CLAUDE_INSTALL_FIX),
            Check("claude_login", "Claude login", SKIP, "not checked: no Claude Code CLI"),
        ]
    version = _run([path, "--version"])
    if version is None or version.returncode != 0:
        reason = _first_line(version.stderr or version.stdout) if version else "did not finish"
        return [
            Check("claude_cli", "Claude Code CLI", FAIL, f"`{claude_bin} --version` failed: {reason}",
                  CLAUDE_INSTALL_FIX),
            Check("claude_login", "Claude login", SKIP, "not checked: the Claude Code CLI does not run"),
        ]
    return [Check("claude_cli", "Claude Code CLI", OK, _first_line(version.stdout)), _check_login(path)]


def _check_login(path: str) -> Check:
    # `--help` never calls a model. A CLI without `auth status` would read the
    # words as a prompt, so the subcommand is confirmed before it is run.
    usage = _run([path, "auth", "--help"])
    if usage is None or "Usage: claude auth" not in usage.stdout or "status" not in usage.stdout:
        return Check("claude_login", "Claude login", SKIP,
                     "not checked: this Claude Code has no `claude auth status`, and a model call would cost money")
    status = _run([path, "auth", "status", "--json"])
    try:
        payload = json.loads(status.stdout) if status else None
    except json.JSONDecodeError:
        payload = None
    if not isinstance(payload, dict) or not isinstance(payload.get("loggedIn"), bool):
        reason = _first_line(status.stderr) if status else "did not finish"
        return Check("claude_login", "Claude login", SKIP,
                     f"not checked: `claude auth status` gave no answer ({reason or 'no JSON'})")
    if payload["loggedIn"]:
        return Check("claude_login", "Claude login", OK, f"logged in ({payload.get('authMethod') or 'unknown method'})")
    return Check("claude_login", "Claude login", FAIL, "not logged in", CLAUDE_LOGIN_FIX)


def check_codex_login(profiles: int | None, problem: dict[str, str] | None, probe: Callable[[], LoginStatus | None]) -> Check:
    """Can the Agent Profiles that use Codex's own login run? ``profiles``: how many there are (``None``:
    unknown); ``problem``: the forked login a run recorded; ``probe`` reads ``codex login status``."""
    from .runtimes.codex_login import PROBLEM_FIX, LoginState

    if profiles is None:
        return Check("codex_login", "Codex login", SKIP,
                     "not checked: the Agent Profiles are stored in PostgreSQL, which is unreachable")
    if not profiles:
        return Check("codex_login", "Codex login", SKIP, "not checked: no Agent Profile uses the Codex login")
    if problem is not None:
        return Check("codex_login", "Codex login", FAIL,
                     f"unavailable since {problem.get('at') or '?'}: {problem.get('detail')}", PROBLEM_FIX)
    status = probe()
    if status is None:
        return Check("codex_login", "Codex login", PENDING, "checking")
    if status.state is LoginState.CHATGPT:
        return Check("codex_login", "Codex login", OK, status.detail)
    if status.state is LoginState.UNKNOWN:
        return Check("codex_login", "Codex login", WARN, f"not checked: {status.detail}", CODEX_LOGIN_FIX)
    return Check("codex_login", "Codex login", FAIL, status.detail, CODEX_LOGIN_FIX)


async def claude_runtime_in_use(*, pool: Any = None) -> bool | None:
    """Can an Agent Profile of a Claude Code runtime run (``None``: the profiles cannot be read)?"""
    from ..db import profile_registry
    from .agent_settings import AgentType
    from .profile_registry import BUILTIN_PROFILE

    try:
        return CLAUDE_CODE in await profile_registry.runtime_types_in_use(
            BUILTIN_PROFILE.id, [role.value for role in AgentType], pool=pool)
    except Exception:
        logger.warning("cannot read whether an Agent Profile uses Claude Code", exc_info=True)
        return None


async def claude_check(claude_bin: str = "claude") -> list[Check]:
    """``check_claude`` with the server's pool, for the profiles in use now."""
    return await asyncio.to_thread(check_claude, claude_bin, await claude_runtime_in_use())

CLAUDE_CHECK_IDS = ("claude_cli", "claude_login")


async def refresh_claude(previous: list[dict[str, str]], claude_bin: str = "claude") -> list[Check] | None:
    """The Claude checks again for the profiles in use now, or ``None`` when ``previous`` (the last published
    answers) still holds: the CLI and login probes run only when the answer flips between "no profile uses Claude
    Code" and "one does", so a poll costs one profile query."""
    in_use = await claude_runtime_in_use()
    was_skipped = any(check.get("detail") == NO_CLAUDE_PROFILE for check in previous)
    if in_use is False and not was_skipped or in_use is not False and was_skipped:
        return await asyncio.to_thread(check_claude, claude_bin, in_use)
    return None


async def _pooled_oauth_coverage(runtime_type: str, *, pool: Any = None) -> tuple[bool, int]:
    """Return ``(all_providers_covered, active_account_count)`` for OAuth providers of ``runtime_type``.

    When every OAuth provider of ``runtime_type`` used by Agent Profiles has at least one ``active``
    account in ``provider_pool_accounts``, runs execute on isolated pooled credentials rather than
    the host machine's single-account login file.
    """
    from ..db.connection import get_pool
    from . import account_pool

    try:
        await account_pool.hydrate_bindings()
        conn = pool or get_pool()
        rows = await conn.fetch(
            """
            SELECT DISTINCT p.id AS provider_id
            FROM agent_profiles ap
            JOIN llm_models m ON m.id = ap.model_id
            JOIN llm_providers p ON p.id = m.provider_id
            WHERE p.auth = 'oauth' AND p.oauth_runtime_type = $1
            """,
            runtime_type,
        )
        provider_ids = [r["provider_id"] for r in rows]
        if not provider_ids:
            return False, 0
        counts = await conn.fetch(
            """
            SELECT provider_id, count(*) AS cnt
            FROM provider_pool_accounts
            WHERE provider_id = ANY($1::text[]) AND status = 'active'
            GROUP BY provider_id
            """,
            provider_ids,
        )
        by_provider = {
            r["provider_id"]: (
                0 if account_pool.get_provider_auth_mode(r["provider_id"]) == "host" else int(r["cnt"])
            )
            for r in counts
        }
        if all(by_provider.get(pid, 0) > 0 for pid in provider_ids):
            return True, sum(by_provider.values())
        return False, sum(by_provider.values())
    except Exception:
        return False, 0


async def codex_login_check() -> Check:
    """``check_codex_login`` with the server's pool, read now (``/api/v1/system/status`` asks on every poll; the probe's
    answer is reused for a while)."""
    from ..db import profile_registry
    from .runtimes import codex_login

    try:
        profiles = await profile_registry.login_profile_count("codex")
        if profiles:
            all_pooled, active_count = await _pooled_oauth_coverage("codex")
            if all_pooled and active_count > 0:
                return Check("codex_login", "Codex login", OK, f"managed by account pool ({active_count} active)")
        problem = await codex_login.recorded_problem()
    except Exception:
        logger.warning("cannot read whether an Agent Profile uses the Codex login", exc_info=True)
        profiles, problem = None, None
    return check_codex_login(profiles, problem, codex_login.cached_status)


def check_coco_login(profiles: int | None, problem: dict[str, str] | None,
                     probe: Callable[[], coco_login.LoginStatus | None]) -> Check:
    """Check coco's machine login only when an Agent Profile uses it."""
    from .runtimes.coco_login import PROBLEM_FIX, LoginState

    if profiles is None:
        return Check("coco_login", "coco login", SKIP,
                     "not checked: the Agent Profiles are stored in PostgreSQL, which is unreachable")
    if not profiles:
        return Check("coco_login", "coco login", SKIP, "not checked: no Agent Profile uses the coco login")
    if problem is not None:
        return Check("coco_login", "coco login", FAIL,
                     f"unavailable since {problem.get('at') or '?'}: {problem.get('detail')}", PROBLEM_FIX)
    status = probe()
    if status is None:
        return Check("coco_login", "coco login", PENDING, "checking")
    if status.state is LoginState.LOGGED_IN:
        return Check("coco_login", "coco login", OK, status.detail)
    if status.state is LoginState.UNKNOWN:
        return Check("coco_login", "coco login", WARN, status.detail, PROBLEM_FIX)
    return Check("coco_login", "coco login", FAIL,
                 "coco is not logged in on this machine: run `coco login`", PROBLEM_FIX)


async def coco_login_check() -> Check:
    from ..db import profile_registry
    from .runtimes import coco_login

    try:
        profiles = await profile_registry.login_profile_count("coco")
        problem = await coco_login.recorded_problem()
    except Exception:
        logger.warning("cannot read whether an Agent Profile uses the coco login", exc_info=True)
        profiles, problem = None, None
    return check_coco_login(profiles, problem, coco_login.cached_status)


def check_grok_login(profiles: int | None, problem: dict[str, str] | None,
                     probe: Callable[[], grok_login.LoginStatus]) -> Check:
    """Can the Agent Profiles that use Grok's own login run? ``profiles``: how many there are (``None``: unknown);
    ``problem``: the forked login a run recorded; ``probe`` says whether the login file is there."""
    from .runtimes.grok_login import PROBLEM_FIX, LoginState

    if profiles is None:
        return Check("grok_login", "Grok login", SKIP,
                     "not checked: the Agent Profiles are stored in PostgreSQL, which is unreachable")
    if not profiles:
        return Check("grok_login", "Grok login", SKIP, "not checked: no Agent Profile uses the Grok login")
    if problem is not None:
        return Check("grok_login", "Grok login", FAIL,
                     f"unavailable since {problem.get('at') or '?'}: {problem.get('detail')}", PROBLEM_FIX)
    status = probe()
    if status.state is LoginState.LOGGED_IN:
        return Check("grok_login", "Grok login", OK, status.detail)
    return Check("grok_login", "Grok login", FAIL, status.detail, GROK_LOGIN_FIX)


async def grok_login_check() -> Check:
    """``check_grok_login`` with the server's pool, read now (``/api/v1/system/status`` asks on every poll)."""
    from ..db import profile_registry
    from .runtimes import grok_login

    try:
        profiles = await profile_registry.login_profile_count("grok")
        if profiles:
            all_pooled, active_count = await _pooled_oauth_coverage("grok")
            if all_pooled and active_count > 0:
                return Check("grok_login", "Grok login", OK, f"managed by account pool ({active_count} active)")
        problem = await grok_login.recorded_problem()
    except Exception:
        logger.warning("cannot read whether an Agent Profile uses the Grok login", exc_info=True)
        profiles, problem = None, None
    return await asyncio.to_thread(check_grok_login, profiles, problem, grok_login.cached_probe)


def check_cursor_login(profiles: int | None, probe: Callable[[], cursor_login.LoginStatus | None],
                       refusal: str | None = None) -> Check:
    """Check Cursor's existing login only when an Agent Profile uses it. ``refusal``: why Cursor Agent cannot start
    on this system whatever the login (``cursor_login.user_mcp_refusal``)."""
    from .runtimes.cursor_login import LoginState

    if profiles is None:
        return Check("cursor_login", "Cursor login", SKIP,
                     "not checked: the Agent Profiles are stored in PostgreSQL, which is unreachable")
    if not profiles:
        return Check("cursor_login", "Cursor login", SKIP, "not checked: no Agent Profile uses the Cursor login")
    if refusal is not None:
        return Check("cursor_login", "Cursor login", FAIL, f"Cursor Agent unavailable: {refusal}", CURSOR_MCP_FIX)
    status = probe()
    if status is None:
        return Check("cursor_login", "Cursor login", PENDING, "checking")
    if status.state is LoginState.LOGGED_IN:
        return Check("cursor_login", "Cursor login", OK, status.detail)
    if status.state is LoginState.UNKNOWN:
        return Check("cursor_login", "Cursor login", WARN, f"not checked: {status.detail}",
                     "run `cursor-agent status` on this machine")
    return Check("cursor_login", "Cursor login", FAIL, status.detail, CURSOR_LOGIN_FIX)


async def cursor_login_check() -> Check:
    """``check_cursor_login`` with the server's pool, read now (``/api/v1/system/status`` asks on every poll)."""
    from ..db import profile_registry
    from .runtimes import cursor_login

    try:
        profiles = await profile_registry.login_profile_count("cursor-agent")
    except Exception:
        logger.warning("cannot read whether an Agent Profile uses the Cursor login", exc_info=True)
        profiles = None
    return check_cursor_login(profiles, cursor_login.cached_status, cursor_login.user_mcp_refusal())


def check_agy_login(profiles: int | None, status: agy_login.LoginStatus | None) -> Check:
    """Show login evidence from an Agy run when a profile uses that login."""
    from .runtimes.agy_login import LoginState, UNCHECKED_DETAIL

    if profiles is None:
        return Check("agy_login", "Agy login", SKIP,
                     "not checked: the Agent Profiles are stored in PostgreSQL, which is unreachable")
    if not profiles:
        return Check("agy_login", "Agy login", SKIP, "not checked: no Agent Profile uses the agy login")
    if status is None:
        return Check("agy_login", "Agy login", SKIP, UNCHECKED_DETAIL)
    if status.state is LoginState.LOGGED_IN:
        return Check("agy_login", "Agy login", OK, status.detail)
    return Check("agy_login", "Agy login", FAIL, status.detail, AGY_LOGIN_FIX)


async def agy_login_check() -> Check:
    """``check_agy_login`` with the server's pool and the default agy, read now."""
    from ..db import profile_registry
    from .runtimes import agy_login
    from .runtimes.agy import DEFAULT_EXECUTABLE

    if shutil.which(DEFAULT_EXECUTABLE) is None:
        return Check("agy_login", "Agy login", SKIP, "not checked: Agy is not installed")
    try:
        profiles = await profile_registry.login_profile_count("agy")
        if profiles:
            all_pooled, active_count = await _pooled_oauth_coverage("agy")
            if all_pooled and active_count > 0:
                return Check("agy_login", "Agy login", OK, f"managed by account pool ({active_count} active)")
    except Exception:
        logger.warning("cannot read whether an Agent Profile uses the agy login", exc_info=True)
        profiles = None
    return check_agy_login(profiles, agy_login.observed_status())


async def _ttadk_runtime_rows(*, pool: Any = None) -> list[dict[str, Any]]:
    from ..db import profile_registry
    from .agent_settings import AgentType
    from .profile_registry import BUILTIN_PROFILE

    if not await profile_registry.launcher_profile_count("ttadk", pool=pool):
        return []
    rows = [row for row in await profile_registry.list_runtimes(pool=pool)
            if row["launcher"] == "ttadk" and row["profile_count"]]
    if not rows:
        return []
    try:
        in_use = await profile_registry.runtimes_in_use(
            BUILTIN_PROFILE.id, [role.value for role in AgentType], pool=pool)
    except Exception:
        logger.warning("cannot read which TTADK Agent Profiles are actively used", exc_info=True)
        return [{**row, "active": row.get("active", True)} for row in rows]
    active_ids = {r["id"] for r in in_use if r.get("id")}
    active_pairs = {(r["type"], r.get("executable", "")) for r in in_use}
    result: list[dict[str, Any]] = []
    for row in rows:
        if "active" in row:
            active = bool(row["active"])
        elif row.get("id") is not None and (active_ids or not in_use):
            active = row["id"] in active_ids
        else:
            active = (row["type"], row.get("executable", "")) in active_pairs
        result.append({**row, "active": active})
    return result


async def check_ttadk(runtimes: list[dict[str, Any]] | None, *, wait: bool = True) -> Check:
    """Check the TTADK tools used by saved Agent Profiles, without launching a model.

    Auth/launcher failures on saved TTADK profiles that no active role, manager, or task references are
    reported as ``WARN`` rather than a blocking ``FAIL``.
    """
    from .runtimes import adapter, ttadk

    if runtimes is None:
        return Check("ttadk", "TTADK", SKIP,
                     "not checked: the Agent Profiles are stored in PostgreSQL, which is unreachable")
    if not runtimes:
        return Check("ttadk", "TTADK", OK, "no Agent Profile uses a TTADK runtime")
    details: list[str] = []
    fixes: list[str] = []
    status: CheckStatus = OK
    for runtime in runtimes:
        tool = adapter(runtime["type"]).ttadk_tool
        problem = await ttadk.sign_in_problem(runtime["executable"] or "ttadk", tool, wait=wait)
        if problem is not None:
            active = bool(runtime.get("active", True))
            detail = problem.detail(runtime["type"])
            if not active and problem is not ttadk.TtadkProblem.CHECKING:
                detail = f"{detail} (no active role, manager, or task uses this profile)"
            if detail and detail not in details:
                details.append(detail)
            fix = problem.fix(runtime["type"])
            if fix and fix not in fixes:
                fixes.append(fix)
            if problem is ttadk.TtadkProblem.CHECKING:
                if status == OK:
                    status = PENDING
            elif problem is ttadk.TtadkProblem.CHECK_FAILED or not active:
                if status in (OK, PENDING):
                    status = WARN
            else:
                status = FAIL
    if details:
        return Check("ttadk", "TTADK", status, "; ".join(details), "; ".join(fixes))
    return Check("ttadk", "TTADK", OK, "signed in for the TTADK runtimes used by Agent Profiles")


async def ttadk_check() -> Check:
    """Read TTADK usage with the server's pool, then check its cached sign-in."""
    try:
        runtimes = await _ttadk_runtime_rows()
    except Exception:
        logger.warning("cannot read whether an Agent Profile uses TTADK", exc_info=True)
        runtimes = None
    return await check_ttadk(runtimes, wait=False)


_storage_cache: tuple[Any, float, tuple[int, float]] | None = None
_storage_refresh: tuple[Any, asyncio.Task] | None = None


async def _llmrec_storage(conn=None, *, cached: bool = True):
    from .llmrec import settings
    from ..db import llm_requests
    from ..db.connection import get_pool

    global _storage_cache, _storage_refresh
    source = conn if conn is not None else get_pool()
    if cached and _storage_cache is not None and _storage_cache[0] is source:
        if time.monotonic() - _storage_cache[1] < 60:
            return _storage_cache[2]

    async def read():
        global _storage_cache
        result = await llm_requests.logical_bytes(source), await settings.max_total_mb(conn)
        if cached:
            _storage_cache = (source, time.monotonic(), result)
        return result

    if not cached:
        return await read()
    # Share cold scans across polls; a request timeout must not cancel the scan.
    if _storage_refresh is None or _storage_refresh[0] is not source or _storage_refresh[1].done():
        _storage_refresh = (source, asyncio.create_task(read()))
    return await asyncio.shield(_storage_refresh[1])


async def llmrec_check(*, runtime_root: Path | None = None, database_url: str = "",
                       proxy_status: dict | None = None, cached: bool = False) -> Check:
    """Request recording is advisory; forwarding and writer counters expose missing captures."""
    from .llmrec.control import controller
    from ..db import system_settings

    control = controller()
    try:
        storage = None
        if proxy_status is not None:
            enabled, proxy = proxy_status.get("enabled", False), proxy_status.get("proxy", {"state": "unavailable"})
        elif control is None:
            if database_url:
                import asyncpg

                conn = await asyncpg.connect(database_url, timeout=_DATABASE_TIMEOUT_SECONDS)
                try:
                    values = await system_settings.get_settings(["llmrec.enabled"], pool=conn)
                    storage = await _llmrec_storage(conn, cached=False)
                finally:
                    await conn.close()
            else:
                values = await system_settings.get_settings(["llmrec.enabled"])
            enabled = values.get("llmrec.enabled", "true") == "true"
            proxy = {"state": "unavailable"}
            if enabled and runtime_root is not None:
                from .llmrec.control import ProxyControl

                temporary = ProxyControl(runtime_root, "", enabled=True)
                try:
                    proxy = (await temporary.status(cached=cached))["proxy"]
                finally:
                    temporary.release_state_file()
        else:
            status = await control.status(cached=cached)
            enabled, proxy = status["enabled"], status["proxy"]
        if enabled and proxy["state"] == "unknown":
            reason = proxy.get("reason") or "process identity could not be checked"
            return Check("llmrec", "Model request recording", WARN,
                         f"recording proxy identity could not be checked ({reason})")
        if enabled and proxy["state"] in ("unavailable", "stopped"):
            errors = f"; write_errors={proxy['write_errors']} since proxy startup" if proxy.get("write_errors") else ""
            return Check("llmrec", "Model request recording", FAIL, "recording proxy unavailable" + errors)
        warnings = []
        if enabled and (proxy["state"] == "outdated" or proxy.get("dropped", 0) or proxy.get("write_errors", 0)
                        or proxy.get("gaps", 0)):
            reasons = proxy.get("gap_reasons", {})
            common = max(reasons, key=reasons.get) if reasons else "unknown"
            warnings.append(f"{proxy['state']}; dropped={proxy.get('dropped', 0)}, "
                            f"write_errors={proxy.get('write_errors', 0)}, gaps={proxy.get('gaps', 0)} "
                            f"since proxy startup, most_common_gap={common}")
        stored, cap = storage if storage is not None else await _llmrec_storage(cached=cached)
        usage = f"recorded requests use {stored / (1024 * 1024):.1f} MiB of {cap:g} MiB cap"
        if warnings or stored > 0.9 * cap * 1024 * 1024:
            return Check("llmrec", "Model request recording", WARN, "; ".join([*warnings, usage]))
        detail = ("proxy running" if enabled else "off") + "; " + usage
        return Check("llmrec", "Model request recording", OK if enabled else SKIP, detail)
    except Exception:
        return Check("llmrec", "Model request recording", WARN, "recording status unavailable")


async def _translated_profile_rows(*, pool=None):
    from ..db.connection import get_pool

    pool = pool if pool is not None else get_pool()
    return await pool.fetch("""SELECT r.type, m.protocol FROM agent_profiles p
        JOIN agent_runtimes r ON r.id = p.runtime_id
        JOIN llm_models m ON m.id = p.model_id""")


async def gateway_check(*, runtime_root: Path | None = None, database_url: str = "",
                        proxy_status: dict | None = None, cached: bool = False) -> Check:
    """A translated profile requires a gateway that can start on demand, even with recording disabled."""
    from .llmrec.control import controller, ProxyControl
    from looper.db import system_settings
    from .runtimes import adapter, ApiProtocol, ModelPath, model_path

    try:
        if database_url:
            import asyncpg

            conn = await asyncpg.connect(database_url, timeout=_DATABASE_TIMEOUT_SECONDS)
            try:
                rows = await _translated_profile_rows(pool=conn)
                values = await system_settings.get_settings(["gateway.enabled", "gateway.port"], pool=conn)
            finally:
                await conn.close()
        else:
            rows = await _translated_profile_rows()
            values = await system_settings.get_settings(["gateway.enabled", "gateway.port"])
        external = values.get("gateway.enabled") == "true"
        if not external and not any(model_path(adapter(row["type"]), ApiProtocol(row["protocol"])) is ModelPath.TRANSLATED
                   for row in rows):
            return Check("gateway", "Local gateway", SKIP, "no Agent Profile requires translation")
        control = controller()
        temporary = None
        if control is None and runtime_root is not None:
            control = temporary = ProxyControl(runtime_root, "", enabled=False)
        try:
            status = proxy_status if proxy_status is not None else (
                await control.status(cached=cached) if control is not None else {})
        finally:
            if temporary is not None:
                temporary.release_state_file()
        proxy = status.get("proxy", {})
        if proxy.get("state") is None:
            return Check("gateway", "Local gateway", WARN, "gateway status unavailable")
        if proxy["state"] == "unknown":
            reason = proxy.get("reason") or "process identity could not be checked"
            return Check("gateway", "Local gateway", WARN,
                         f"local gateway identity could not be checked ({reason})")
        if external and (proxy["state"] != "running" or str(proxy.get("port")) != values.get("gateway.port")):
            return Check("gateway", "Local gateway", FAIL, "local gateway endpoint port unavailable")
        if proxy["state"] == "stopped":
            return Check("gateway", "Local gateway", OK, "gateway starts on the first translated run")
        if proxy["state"] == "unavailable":
            return Check("gateway", "Local gateway", FAIL, "local gateway unavailable; translated runs cannot start")
        if proxy["state"] == "outdated":
            return Check("gateway", "Local gateway", FAIL,
                         "an older gateway is kept alive by running agents; translated runs cannot start; "
                         "it is replaced once they finish")
        if status.get("auth_failures", 0):
            return Check("gateway", "Local gateway", WARN,
                         f"auth_failures={status['auth_failures']} since proxy startup; check client credentials")
        missing = status.get("translate", {}).get("usage_missing", 0)
        if missing:
            return Check("gateway", "Local gateway", WARN,
                         f"usage_missing={missing} since proxy startup; model spending is underestimated")
        return Check("gateway", "Local gateway", OK, "gateway running")
    except Exception:
        return Check("gateway", "Local gateway", WARN, "gateway status unavailable")


# The checks of the runtimes' own logins, by id: what reads each now (``/api/v1/system/status`` reads them on every poll).
LOGIN_CHECKS = {"codex_login": codex_login_check, "grok_login": grok_login_check,
                "cursor_login": cursor_login_check, "coco_login": coco_login_check, "ttadk": ttadk_check,
                "llmrec": llmrec_check, "gateway": gateway_check, "agy_login": agy_login_check}

async def provider_limit_checks_for_database(database_url: str) -> list[Check]:
    import asyncpg

    conn = None
    try:
        conn = await asyncpg.connect(database_url, timeout=_DATABASE_TIMEOUT_SECONDS)
        return [*(await provider_limit_checks(pool=conn)), *(await admission_checks(pool=conn)),
                *(await failure_handling_checks(pool=conn))]
    except (asyncpg.PostgresError, OSError, TimeoutError):
        return []  # database readiness is reported separately; this probe is advisory
    finally:
        if conn is not None:
            await conn.close()


async def admission_checks(*, pool=None) -> list[Check]:
    """One advisory line for account admission; never sends a model request."""
    from ..db import system_settings
    from ..db.connection import get_pool
    from . import admission
    from .failures import FailureTyping, effective_mode

    values = await system_settings.get_settings(
        ["engine.admission.enabled", "engine.failure_typing"], pool=pool or get_pool())
    if values.get("engine.admission.enabled") != "true":
        return []
    over = admission.daily_overadmissions()
    # No row is the built-in record. An explicit off, or a value this version does not know, is off.
    typing_off = effective_mode(values.get("engine.failure_typing")) is FailureTyping.OFF
    detail = ("Failure typing is off; quota failures cannot freeze accounts." if typing_off else
              f"Account slots, lanes and quota freezes enabled; {over} interactive over-admissions today. "
              "Planner and Manager turns are not admitted yet.")
    return [Check("admission", "Account admission", WARN if typing_off or over > 3 else OK, detail)]


async def failure_handling_checks(*, pool=None) -> list[Check]:
    """Failure holds and today's breaker count, only while typed recovery is active."""
    from . import failure_handling
    from .failures import FailureTyping
    from ..db import step_failures

    service = failure_handling.get_service()
    if service is None or service.known_mode() is not FailureTyping.ACT:
        return []
    try:
        figures = await step_failures.stats(pool=pool or service.pool)
    except Exception:
        logger.warning("Could not read failure handling self-check", exc_info=True)
        return [Check("failure_handling", "Failure recovery", WARN,
                      "Failure history is unavailable", "Check the database and failure recovery logs")]
    count = figures['breakers_today']
    detail = (f"{figures['holds']} holds; longest wait {figures['longest_wait_seconds']:.0f}s; "
              f"{figures['automatic_retries']} automatic retries today; {count} breakers today")
    return [Check("failure_handling", "Failure recovery", WARN if count > 5 else OK, detail,
                  "Review typed failure history and recovery decisions" if count > 5 else "")]


async def turn_context_off_checks(*, pool=None) -> list[Check]:
    """One warning when ``manager.turn_context.enabled`` is stored as anything other than ``true``.

    A missing row is on and adds nothing. A stored ``true`` adds nothing. A read failure adds nothing.
    A stored ``false``, ``0``, or any other text is off, the same rule as ``chat_settings._stored_flag``.
    Same list and warning status as a provider quota problem (``provider_limit_checks``).
    """
    from ..db import system_settings
    from ..db.connection import get_pool
    from .chat_settings import TURN_CONTEXT_KEY

    try:
        stored = await system_settings.get_settings([TURN_CONTEXT_KEY], pool=pool or get_pool())
    except Exception:
        logger.warning("cannot read manager.turn_context.enabled for the health check", exc_info=True)
        return []
    raw = stored.get(TURN_CONTEXT_KEY)
    if raw is None or raw == "true":
        return []
    return [Check("turn_context_off", "Turn context", WARN, TURN_CONTEXT_OFF_DETAIL,
                  "loopercli turn-context-settings update --turn-context-enabled true")]


async def turn_context_off_checks_for_database(database_url: str) -> list[Check]:
    """``turn_context_off_checks`` on a short connection, for ``looper doctor``. A failed open adds nothing."""
    import asyncpg

    conn = None
    try:
        conn = await asyncpg.connect(database_url, timeout=_DATABASE_TIMEOUT_SECONDS)
        return await turn_context_off_checks(pool=conn)
    except (asyncpg.PostgresError, OSError, TimeoutError):
        return []
    finally:
        if conn is not None:
            await conn.close()


async def provider_limit_checks(*, pool=None) -> list[Check]:
    """One advisory line per enabled account whose runtime can emit a quota signal.

    Only while collection is enabled. Other account types are omitted. A signal
    account with no run in the last seven days is ok and is not logged. Never calls a model.
    """
    from datetime import datetime, timedelta, timezone
    from ..db import provider_limits
    from ..db.connection import get_pool
    from . import limit_signals

    pool = pool or get_pool()
    if not await limit_signals.enabled(pool=pool):
        return []
    rows = await provider_limits.windows(pool=pool)
    accounts = await pool.fetch(
        "SELECT id, name, vendor_type FROM llm_providers WHERE enabled ORDER BY id")
    now = datetime.now(timezone.utc)
    # Seek idx_llm_records_provider_day: the provider expression is the index's first column.
    signal = [account for account in accounts if account["vendor_type"] in limit_signals.SIGNAL_VENDORS]
    signal_ids = [account["id"] for account in signal]
    ran: set[str] = set()
    last_runs: dict[str, datetime] = {}
    if signal_ids:
        found = await pool.fetch(
            "SELECT metadata->'profile'->'provider'->>'id' AS provider_id, "
            "max(created_at) AS last_run_at "
            "FROM llm_records "
            "WHERE created_at >= $1 AND metadata->'profile'->'provider'->>'id' = ANY($2::text[]) "
            "GROUP BY 1",
            now - timedelta(days=7), signal_ids)
        for row in found:
            pid = row["provider_id"]
            if pid:
                ran.add(pid)
                last_run_at = row.get("last_run_at") if hasattr(row, "get") else (
                    row["last_run_at"] if "last_run_at" in row.keys() else None
                )
                if isinstance(last_run_at, datetime):
                    last_runs[pid] = last_run_at
    result = []
    for account in signal:
        account_id = account["id"]
        raw_windows = [row for row in rows if row["provider_id"] == account_id]
        if not raw_windows and account_id not in ran:
            result.append(Check("provider_limits:" + account_id, account["name"] + " quota",
                                OK, "No runs yet; quota is read from the first run"))
            continue
        # When a provider has a fresher active observation source (e.g. codex_wham_usage),
        # ignore superseded expired windows left behind by an older source (e.g. codex_app_server).
        active_windows = [
            row for row in raw_windows
            if row["observed_at"] >= now - timedelta(days=1)
            and (row["resets_at"] is None or row["resets_at"] > now)
        ]
        active_sources = {row.get("source") for row in active_windows if row.get("source")}
        newest_active_obs = max((row["observed_at"] for row in active_windows), default=None)
        if active_sources and newest_active_obs is not None:
            windows = [
                row for row in raw_windows
                if not (
                    row.get("source") not in active_sources
                    and row["resets_at"] is not None
                    and row["resets_at"] <= now
                    and row["observed_at"] < newest_active_obs
                )
            ]
        else:
            windows = raw_windows
        last_run_at = last_runs.get(account_id)
        detail, warning = [], not windows
        for row in windows:
            value = row["utilization"]
            resets_at = row["resets_at"]
            observed_at = row["observed_at"]
            stale = observed_at < now - timedelta(days=1)
            expired = resets_at is not None and resets_at <= now
            stale_despite_runs = (
                stale
                and last_run_at is not None
                and last_run_at > observed_at + timedelta(hours=1)
            )
            expired_despite_runs = (
                expired
                and last_run_at is not None
                and last_run_at > resets_at
            )
            if value is None:
                row_warning = True
                state = ""
            elif value == 0.0 or resets_at is None:
                # 0% used or no reset timestamp means the window is unused/reset; only warn
                # on explicit high/non-allowed status or active-traffic collection outage.
                row_warning = row["status"] != "allowed" or value >= .9 or stale_despite_runs
                state = "; stale" if stale_despite_runs else ""
            elif expired:
                # Idle rollover past resets_at means quota has refreshed; only warn if runs
                # happened after reset/observation without producing a fresh signal.
                row_warning = expired_despite_runs or stale_despite_runs
                state = "; expired" if row_warning else "; reset passed"
            else:
                row_warning = value >= .9 or row["status"] != "allowed" or stale_despite_runs
                state = "; stale" if stale_despite_runs else ""
            warning |= row_warning
            amount = "unknown" if value is None else f"{value:.0%} used"
            detail.append(f"{row['window_name']}: {amount}{state}")
        result.append(Check("provider_limits:" + account_id, account["name"] + " quota",
                            WARN if warning else OK, "; ".join(detail) or "No quota signal observed",
                            "Review the account's quota and observation time in Settings → LLM Providers" if warning else ""))
    return result


def check_lark_cli(lark_enabled: bool | None) -> Check:
    """Does the enabled Lark channel have ``lark-cli``? ``None``: whether it is enabled is unknown."""
    if lark_enabled is None:
        return Check("lark_cli", "Lark channel", SKIP,
                     "not checked: whether Lark is enabled is stored in PostgreSQL, which is unreachable")
    if not lark_enabled:
        return Check("lark_cli", "Lark channel", SKIP, "not enabled")
    if shutil.which("lark-cli"):
        return Check("lark_cli", "Lark channel", OK, "enabled, lark-cli found")
    return Check("lark_cli", "Lark channel", WARN, "enabled, but `lark-cli` is not on PATH; it will not start",
                 LARK_CLI_FIX)


def check_projects_root(root: str) -> Check:
    """Report whether the configured parent directory can hold new projects, without creating anything."""
    if not root:
        return Check("projects_root", "Projects root", SKIP, "projects root unset")
    path = Path(root)
    fix = "Create the directory and make it writable by the user running Looper, or change [projects] root."
    try:
        directory = path.is_dir()
    except OSError as exc:
        return Check("projects_root", "Projects root", WARN, f"{root}: {exc}", fix)
    if not directory:
        return Check("projects_root", "Projects root", WARN, f"{root}: directory does not exist or is not a directory", fix)
    if not os.access(path, os.W_OK | os.X_OK):
        return Check("projects_root", "Projects root", WARN, f"{root}: directory is not writable", fix)
    return Check("projects_root", "Projects root", OK, root)


def check_git() -> Check:
    """Is git there, and new enough for step worktrees? Without it, Looper still runs."""
    from .step_workspaces import GIT_MIN_VERSION

    needed = ".".join(map(str, GIT_MIN_VERSION))
    consequence = "projects whose parallel steps work in worktrees run their steps one at a time"
    path = shutil.which("git")
    if path is None:
        return Check("git", "git", WARN, f"`git` is not on PATH: {consequence}", GIT_FIX)
    version = _run([path, "--version"])
    match = re.search(r"(\d+)\.(\d+)", version.stdout) if version and version.returncode == 0 else None
    if match is None:
        return Check("git", "git", WARN, f"`git --version` gave no version: {consequence}", GIT_FIX)
    if (int(match.group(1)), int(match.group(2))) < GIT_MIN_VERSION:
        return Check("git", "git", WARN, f"{_first_line(version.stdout)} is older than {needed}: {consequence}",
                     GIT_FIX)
    return Check("git", "git", OK, _first_line(version.stdout))


async def check_step_worktrees(projects: Sequence[Mapping[str, Any]] | None) -> Check:
    """Can the projects whose parallel steps work in worktrees have them in their default directories now, and do
    those have the paths they link? ``projects``: such projects' rows (``None``: unknown)."""
    from . import step_workspaces as ws

    label = "Step worktrees"
    if projects is None:
        return Check("step_workspaces", label, SKIP,
                     "not checked: the projects are stored in PostgreSQL, which is unreachable")
    if not projects:
        return Check("step_workspaces", label, SKIP, "no project runs its parallel steps in worktrees")
    problems: list[str] = []
    fine: list[str] = []
    for project in projects:
        name, work_dir = project.get("name") or project.get("id"), str(project.get("work_dir") or "")
        if not work_dir:
            fine.append(f"{name}: no default directory, each task's is checked when it runs")
            continue
        found = await ws.inspect(work_dir)
        if isinstance(found, ws.Unusable):
            effect = "its steps run one at a time" if found.repository else "its steps share the task directory"
            problems.append(f"{name}: {found.reason} ({effect})")
            continue
        size = ws._size_text(await ws.checkout_size(found.toplevel))
        text = f"{name}: {ws.short_branch(found.branch)}, {size} checkout"
        missing = [path for path in project.get("workspace_links") or ()
                   if not os.path.lexists(Path(work_dir) / path)]
        if missing:
            problems.append(f"{text}, nothing to link at {', '.join(missing)}")
        else:
            fine.append(text)
    return Check("step_workspaces", label, WARN if problems else OK, "; ".join(problems + fine),
                 STEP_WORKTREES_FIX if problems else "")


def pg_dump_fix(server_major: int | None) -> str:
    """How to give Looper a pg_dump for the server, or do without one."""
    version = f"{server_major} or newer" if server_major else "of at least the server's major version"
    install = (
        'macOS: brew install libpq, then put it on PATH: export PATH="$(brew --prefix libpq)/bin:$PATH"'
        if sys.platform == "darwin" else
        f"Debian/Ubuntu: apt install postgresql-client-{server_major or '<major>'} (from apt.postgresql.org)"
    )
    return (
        f"install pg_dump {version}. {install}\n"
        "or name a pg_dump in the ops file's [backup] (pg_dump = \"/path/to/pg_dump\"); with PostgreSQL in Docker, "
        "dump inside its container:\n"
        '  command = ["docker", "exec", "<container>", "pg_dump", "--format=custom", "-U", "{user}", "{dbname}"]\n'
        "(the dump is then listed with `docker exec -i <container> pg_restore --list`; for another command set "
        "verify_command, which reads the dump on stdin)\n"
        "or migrate once without a backup: looper serve --skip-backup"
    )


def check_pg_dump(server_version_num: int | None, pending: bool | None,
                  ops: OpsConfig | None = None) -> tuple[Check, db_backup.Dumper | None]:
    """Can Looper back the database up before it changes the schema? With the way it would, when it can.

    ``pending``: whether the schema is about to change (``None``: unknown); ``ops``: the ops settings (``[backup]``).
    Without a way to back up, ``looper serve`` refuses only then, so only then
    is this a failure.
    """
    server_major = server_version_num // 10000 if server_version_num else None
    try:
        dumper = db_backup.find_dumper(server_major, ops)
    except db_backup.NoDumper as exc:
        if pending:
            return Check("pg_dump", "pg_dump", FAIL,
                         f"{exc}; the database schema is about to change, and Looper backs it up first",
                         pg_dump_fix(server_major)), None
        return Check("pg_dump", "pg_dump", WARN,
                     f"{exc}; after an upgrade that changes the database schema, `looper serve` backs the database "
                     "up first and will not start without it",
                     pg_dump_fix(server_major)), None
    verifier = dumper.verifier
    if verifier is None:
        problem = f"{dumper.detail}: {db_backup.NO_VERIFIER}"
        return Check("pg_dump", "pg_dump", FAIL if pending else WARN, problem,
                     pg_dump_fix(server_major)), None
    unchecked = "" if server_major or dumper.command else "; not compared with the server, which is unreachable"
    return Check("pg_dump", "pg_dump", OK,
                 f"{dumper.detail}{unchecked}; backup verified by {verifier}"), dumper


@dataclass(frozen=True)
class _DatabaseFacts:
    schema_error: str | None = None
    lark_enabled: bool | None = None
    server_version_num: int | None = None
    schema_change_pending: bool | None = None
    codex_login_profiles: int | None = None
    codex_login_problem: dict[str, str] | None = None
    codex_pooled_active: int = 0
    grok_login_profiles: int | None = None
    grok_login_problem: dict[str, str] | None = None
    grok_pooled_active: int = 0
    cursor_login_profiles: int | None = None
    coco_login_profiles: int | None = None
    coco_login_problem: dict[str, str] | None = None
    claude_in_use: bool | None = None
    ttadk_runtimes: list[dict[str, Any]] | None = None
    worktree_projects: list[dict[str, Any]] | None = None


async def _database_facts(dsn: str, command: OpsConfig | None = None) -> _DatabaseFacts:
    """``command``: the ops settings of a command that goes on to run git in the projects, so what confines that git is
    read with them (``git_confinement.load_for_command``). None inside ``looper serve``, which reads its own."""
    import asyncpg

    from ..db.connection import RegistrySchemaVersionError, schema_change_pending
    from ..db.profile_registry import login_profile_count
    from .runtimes import coco_login, grok_login
    from ..db.projects import worktree_projects
    from .runtimes.codex_login import recorded_problem

    try:
        conn = await asyncpg.connect(dsn, timeout=_DATABASE_TIMEOUT_SECONDS)
    except Exception:
        return _DatabaseFacts()
    try:
        try:
            pending = await schema_change_pending(conn)
        except RegistrySchemaVersionError as exc:
            return _DatabaseFacts(schema_error=str(exc))
        try:
            lark_enabled = bool(await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM channel_configs WHERE channel_type = 'lark' AND enabled)"))
        except asyncpg.UndefinedTableError:  # a database `looper serve` has not set up yet
            lark_enabled = False
        try:
            profiles: int | None = await login_profile_count("codex", pool=conn)
            codex_pooled, codex_pooled_active = await _pooled_oauth_coverage("codex", pool=conn)
            problem = None if (codex_pooled and codex_pooled_active > 0) else await recorded_problem(pool=conn)
            grok_profiles: int | None = await login_profile_count("grok", pool=conn)
            grok_pooled, grok_pooled_active = await _pooled_oauth_coverage("grok", pool=conn)
            grok_problem = None if (grok_pooled and grok_pooled_active > 0) else await grok_login.recorded_problem(pool=conn)
            cursor_profiles: int | None = await login_profile_count("cursor-agent", pool=conn)
            coco_profiles: int | None = await login_profile_count("coco", pool=conn)
            coco_problem = await coco_login.recorded_problem(pool=conn)
        except asyncpg.UndefinedTableError:  # a genuinely empty database
            profiles, problem, grok_profiles, grok_problem = 0, None, 0, None
            codex_pooled, codex_pooled_active, grok_pooled, grok_pooled_active = False, 0, False, 0
            cursor_profiles = 0
            coco_profiles, coco_problem = 0, None
        claude_in_use = await claude_runtime_in_use(pool=conn)
        try:
            ttadk_runtimes = await _ttadk_runtime_rows(pool=conn)
        except (asyncpg.UndefinedTableError, asyncpg.UndefinedColumnError):
            # Empty databases and baselines awaiting the launcher upgrade have no TTADK rows.
            ttadk_runtimes = []
        if command is not None:
            await git_confinement.load_for_command(command, conn)
        try:
            worktrees: list[dict[str, Any]] | None = await worktree_projects(pool=conn)
        except asyncpg.UndefinedTableError:
            worktrees = []
        return _DatabaseFacts(
            lark_enabled=lark_enabled,
            server_version_num=int(await conn.fetchval("SELECT current_setting('server_version_num')")),
            schema_change_pending=pending,
            codex_login_profiles=profiles,
            codex_login_problem=problem,
            codex_pooled_active=codex_pooled_active if codex_pooled else 0,
            grok_login_profiles=grok_profiles,
            grok_login_problem=grok_problem,
            grok_pooled_active=grok_pooled_active if grok_pooled else 0,
            cursor_login_profiles=cursor_profiles,
            coco_login_profiles=coco_profiles,
            coco_login_problem=coco_problem,
            claude_in_use=claude_in_use,
            ttadk_runtimes=ttadk_runtimes,
            worktree_projects=worktrees,
        )
    finally:
        await conn.close()


async def check_process_confinement(database_ok: bool, database_url: str = "") -> Check:
    """The global process-confinement switch. Off is the default and does not probe the host sandbox.

    A failed host is reported and does not stop ``looper serve``. The fix text names ``looper doctor``.
    """
    label = "Process confinement"
    if not database_ok:
        return Check("process_confinement", label, SKIP, "not checked: database unavailable")
    from ..db import system_settings
    from ..db.connection import PoolNotInitializedError, get_pool
    from .process_confinement import DEFAULT_MODE, MODE_KEY, ConfinementMode, host_status

    try:
        try:
            pool = get_pool()
        except PoolNotInitializedError:
            pool = None
        if pool is not None:
            stored = await system_settings.get_settings([MODE_KEY], pool=pool)
        elif database_url:
            import asyncpg

            conn = await asyncpg.connect(database_url, timeout=_DATABASE_TIMEOUT_SECONDS)
            try:
                stored = await system_settings.get_settings([MODE_KEY], pool=conn)
            finally:
                await conn.close()
        else:
            return Check("process_confinement", label, SKIP, "not checked: database unavailable")
    except Exception:
        return Check("process_confinement", label, SKIP, "not checked: database unavailable")
    raw = stored.get(MODE_KEY)
    invalid = raw is not None and raw not in ("enforced", "off")
    mode = DEFAULT_MODE if raw is None or invalid else ConfinementMode(raw)
    if mode is not ConfinementMode.ENFORCED:
        detail = "the stored mode is invalid; the switch is off" if invalid else "the switch is off"
        return Check("process_confinement", label, OK, detail)
    status = host_status(enforced=True)
    detail = status["detail"]
    if status["self_check"] != "ok":
        logger.error("SELF-CHECK FAIL %s: %s", label, detail)
        return Check("process_confinement", label, FAIL, detail, "run looper doctor")
    if status["mechanism"] == "linux-bwrap-fs":
        return Check("process_confinement", label, WARN, detail)
    return Check("process_confinement", label, OK, detail)


async def run_checks(ops: OpsConfig, *, claude_bin: str = "claude", command: bool = False) -> list[Check]:
    """Every check with the ops settings ``ops``, reading only what it can: the channel settings and the schema state
    need the database. ``command``: the checks run for ``looper doctor``, not inside ``looper serve``."""
    database = await check_database(ops.database_url)
    facts = (await _database_facts(ops.database_url, ops if command else None) if database.status == OK
             else _DatabaseFacts())
    if facts.schema_error:
        database = Check("database", "PostgreSQL", FAIL, facts.schema_error)
    from .runtimes import coco_login, cursor_login, grok_login
    from .runtimes.codex_login import probe_login

    claude = await asyncio.to_thread(check_claude, claude_bin, facts.claude_in_use)
    codex = (
        Check("codex_login", "Codex login", OK, f"managed by account pool ({facts.codex_pooled_active} active)")
        if facts.codex_login_profiles and facts.codex_pooled_active > 0
        else await asyncio.to_thread(check_codex_login, facts.codex_login_profiles, facts.codex_login_problem,
                                     probe_login)
    )
    grok = (
        Check("grok_login", "Grok login", OK, f"managed by account pool ({facts.grok_pooled_active} active)")
        if facts.grok_login_profiles and facts.grok_pooled_active > 0
        else check_grok_login(facts.grok_login_profiles, facts.grok_login_problem, grok_login.probe_login)
    )
    cursor = await asyncio.to_thread(check_cursor_login, facts.cursor_login_profiles, cursor_login.probe_login,
                                    cursor_login.user_mcp_refusal())
    coco = await asyncio.to_thread(check_coco_login, facts.coco_login_profiles, facts.coco_login_problem,
                                   coco_login.probe_login)
    pg_dump, _ = await asyncio.to_thread(check_pg_dump, facts.server_version_num, facts.schema_change_pending, ops)
    git = await asyncio.to_thread(check_git)
    return [database, *claude, codex, grok, cursor, coco, await check_ttadk(facts.ttadk_runtimes),
            await llmrec_check(runtime_root=ops.runtime_root, database_url=ops.database_url, cached=False),
            await gateway_check(runtime_root=ops.runtime_root, database_url=ops.database_url, cached=False),
            check_lark_cli(facts.lark_enabled),
            pg_dump, git, check_projects_root(ops.projects_root),
            await check_step_worktrees(facts.worktree_projects),
            *(await provider_limit_checks_for_database(ops.database_url) if database.status == OK else []),
            *(await turn_context_off_checks_for_database(ops.database_url) if database.status == OK else []),
            await check_process_confinement(database.status == OK, ops.database_url)]


def format_checks(checks: list[Check]) -> str:
    width = max(len(check.label) for check in checks)
    lines = []
    for check in checks:
        lines.append(f"{check.status:<5} {check.label:<{width}}  {check.detail}")
        if check.fix and check.status != OK:
            fix = check.fix.splitlines()
            lines.append(f"      fix: {fix[0]}")
            lines.extend(f"           {line}" for line in fix[1:])
    return "\n".join(lines)


def log_problems(checks: list[Check]) -> None:
    """Log every check that is not ok or skipped, loudly."""
    for check in checks:
        if check.status in (FAIL, WARN):
            consequence = (" Agents cannot run until this is fixed." if check.id.startswith("claude") else
                           f" Agent Profiles with the {check.label} cannot run until this is fixed."
                           if check.id in LOGIN_CHECKS else "")
            logger.warning("SELF-CHECK %s %s: %s.%s Fix: %s", check.status.upper(), check.label, check.detail,
                           consequence, check.fix.replace("\n", " "))


def doctor(ops: OpsConfig, claude_bin: str = "claude") -> int:
    """``looper doctor`` with the ops settings ``ops``: print every check, and whether the background service runs; 1
    when one failed."""
    from .service import doctor_check

    checks = [*asyncio.run(run_checks(ops, claude_bin=claude_bin, command=True)), doctor_check()]
    print(format_checks(checks))
    return 1 if any(check.status == FAIL for check in checks) else 0
