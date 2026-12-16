"""Autonomous exponential-backoff poller for ``EntityWatch`` rows.

Monitors active entity watches without requiring an external webhook tunnel:
- Zero overhead when ``entity_watches`` has no active rows (sweep is a no-op);
- Bounded exponential backoff per watch: starts at 3 minutes (``180s``), doubles
  on unchanged polls up to a 1-hour cap (``3600s``), and resets immediately to
  ``180s`` when an actionable change is observed;
- Pluggable ``EntityWatchAdapter`` protocol with a built-in read-only GitHub PR
  adapter and a generic operator-configured ``CommandEntityWatchAdapter`` that
  runs external commands via ``asyncio.create_subprocess_exec`` (never a shell)
  under bounded ``asyncio.timeout(...)``;
- Auto-resolves watches to ``WatchState.RESOLVED`` when the remote entity is
  ``MERGED``, ``CLOSED``, or ``RESOLVED`` and clears the polling schedule;
- Auto-pauses watches to ``WatchState.HUMAN_TAKEOVER_PAUSED`` via
  ``entity_watch.record_human_activity`` when human takeover is detected;
- Automatic 3-strike circuit breaker on repeated adapter failures via
  ``entity_watch.transition_watch(..., increment_attempt=True)``;
- Keeps ``last_fingerprint`` synchronized for the 409 fingerprint drift gate
  (``entity_watch.verify_action_fingerprint``);
- Dispatches unified ``InboundEvent`` records via ``inbound_bus.process_inbound_event``
  for newly failing checks and new human or allowlisted-bot review comments
  (filtering non-allowlisted bot noise via ``entity_watch.is_bot_comment_allowed``).

Never uses ``asyncio.wait_for`` (uses ``asyncio.timeout`` everywhere).
Zero model or provider identifiers appear here (RFC 0001).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import json
import logging
import math
import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol, runtime_checkable

from ..db import digital_employee_autonomy as db_autonomy
from . import entity_watch, inbound_bus, log_redaction

logger = logging.getLogger(__name__)

INITIAL_INTERVAL_SECONDS = 180.0
MAX_INTERVAL_SECONDS = 3600.0
SWEEP_INTERVAL_SECONDS = 30.0
FETCH_TIMEOUT_SECONDS = 15.0
COMMAND_WATCH_ADAPTERS_ENV_VAR = "LOOPER_ENTITY_WATCH_ADAPTERS"

SUPPORTED_GITHUB_PR_KINDS: frozenset[str] = frozenset({"pull_request", "github_pr"})
ACTIVE_POLL_STATES: frozenset[str] = frozenset({
    entity_watch.WatchState.WATCHING.value,
    entity_watch.WatchState.TRIAGING.value,
    entity_watch.WatchState.WAITING_GATE.value,
    entity_watch.WatchState.ACTING.value,
})
TERMINAL_ENTITY_STATES: frozenset[str] = frozenset({"MERGED", "CLOSED", "RESOLVED"})

_GH_PR_JSON_FIELDS = "state,headRefOid,mergeStateStatus,statusCheckRollup,latestReviews,comments,commits"
_FAILING_CHECK_STATES: frozenset[str] = frozenset({
    "FAILURE",
    "ERROR",
    "TIMED_OUT",
    "CANCELLED",
    "ACTION_REQUIRED",
    "STARTUP_FAILURE",
    "STALE",
})
_MAX_SEEN_COMMENT_IDS = 200
_MAX_BODY_PREVIEW = 2000
_MAX_COMMAND_OUTPUT_BYTES = 1_048_576
_MAX_STDERR_EXCERPT = 500
_SUBPROCESS_REAP_TIMEOUT_SECONDS = 2.0

_BASE_ENV_PASSTHROUGH: frozenset[str] = frozenset({
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "TMPDIR",
    "LANG",
    "LANGUAGE",
    "XDG_CONFIG_HOME",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "SSH_AUTH_SOCK",
})

_GH_ENV_PASSTHROUGH: frozenset[str] = _BASE_ENV_PASSTHROUGH | frozenset({
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_HOST",
    "GH_CONFIG_DIR",
    "GH_ENTERPRISE_TOKEN",
})

_REPO_SEGMENT = r"[A-Za-z0-9_.-]+"
_SHORTHAND_PR_RE = re.compile(rf"^({_REPO_SEGMENT})/({_REPO_SEGMENT})#([1-9][0-9]*)$")
_GITHUB_URL_PR_RE = re.compile(
    rf"^https://github\.com/({_REPO_SEGMENT})/({_REPO_SEGMENT})/pull/([1-9][0-9]*)(?:[/?#].*)?$"
)
_TEMPLATE_PLACEHOLDER_RE = re.compile(
    r"\{(watch_id|manager_id|entity_kind|entity_ref|state|last_fingerprint)\}"
)


# --- Typed adapter errors ---


class CommandWatchConfigError(ValueError):
    """Raised when an operator-configured command watch adapter is invalid."""


class WatchAdapterError(RuntimeError):
    """Base typed error raised by an ``EntityWatchAdapter`` during snapshot polling."""

    code: str = "adapter_error"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class CommandWatchTimeoutError(WatchAdapterError):
    """Raised when an external command watch adapter exceeds its timeout."""

    code: str = "command_timeout"


class CommandWatchExecutionError(WatchAdapterError):
    """Raised when an external command watch adapter fails to start or exits non-zero."""

    code: str = "command_exit_error"

    def __init__(
        self,
        message: str,
        *,
        returncode: int,
        stderr_excerpt: str = "",
    ) -> None:
        super().__init__(message)
        self.returncode = returncode
        self.stderr_excerpt = stderr_excerpt


class CommandWatchOutputError(WatchAdapterError):
    """Raised when an external command watch adapter emits malformed or invalid JSON output."""

    code: str = "invalid_json_output"


# --- Reference parsing & backoff ---


def _valid_repo_part(segment: str) -> bool:
    return bool(segment) and segment not in (".", "..") and ".." not in segment


def parse_github_pr_ref(entity_ref: str) -> tuple[str, int] | None:
    """Parse ``owner/repo#123`` or ``https://github.com/owner/repo/pull/123``.

    Returns ``("owner/repo", 123)`` or ``None`` for malformed or non-GitHub refs.
    """
    if not isinstance(entity_ref, str):
        return None
    cleaned = entity_ref.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        return None
    match = _SHORTHAND_PR_RE.match(cleaned) or _GITHUB_URL_PR_RE.match(cleaned)
    if not match:
        return None
    owner, repo, num_text = match.groups()
    if not (_valid_repo_part(owner) and _valid_repo_part(repo)):
        return None
    number = int(num_text)
    if number <= 0:
        return None
    return f"{owner}/{repo}", number


def next_backoff_interval(current_interval: float, *, changed: bool) -> float:
    """Compute the next poll interval using bounded exponential backoff.

    Resets to ``INITIAL_INTERVAL_SECONDS`` (180s) when ``changed=True``;
    otherwise doubles up to ``MAX_INTERVAL_SECONDS`` (3600s).
    """
    if changed:
        return INITIAL_INTERVAL_SECONDS
    if isinstance(current_interval, bool) or not isinstance(current_interval, (int, float)):
        return INITIAL_INTERVAL_SECONDS
    value = float(current_interval)
    if not math.isfinite(value) or value <= 0.0:
        return INITIAL_INTERVAL_SECONDS
    return min(MAX_INTERVAL_SECONDS, max(INITIAL_INTERVAL_SECONDS, value * 2.0))


def _gh_env(token: str | None = None) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key in _GH_ENV_PASSTHROUGH or key.startswith("LC_")
    }
    env["GH_PROMPT_DISABLED"] = "1"
    env["NO_COLOR"] = "1"
    if token:
        env["GH_TOKEN"] = token
    return env


def _fetch_github_pr_snapshot(
    repo: str,
    number: int,
    *,
    token: str | None = None,
) -> dict[str, Any] | None:
    """Read-only GitHub PR snapshot via ``gh pr view --json ...`` (never mutates remote state)."""
    if not isinstance(repo, str) or not parse_github_pr_ref(f"{repo}#{number}"):
        return None
    try:
        proc = subprocess.run(
            [
                "gh",
                "pr",
                "view",
                str(int(number)),
                "--repo",
                repo,
                "--json",
                _GH_PR_JSON_FIELDS,
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=FETCH_TIMEOUT_SECONDS,
            check=False,
            env=_gh_env(token),
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        logger.debug("entity_watch_poller: gh pr view failed for %s#%s", repo, number, exc_info=True)
        return None
    if proc.returncode != 0 or not proc.stdout:
        logger.debug(
            "entity_watch_poller: gh pr view exited %d for %s#%s",
            proc.returncode,
            repo,
            number,
        )
        return None
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


# --- Snapshot extraction & normalization ---


def _normalize_actor(name: str) -> str:
    return (name or "").strip().lower().lstrip("@")


def _extract_author_and_bot(raw_author: Any) -> tuple[str, bool]:
    if isinstance(raw_author, Mapping):
        login = str(raw_author.get("login") or raw_author.get("name") or "").strip()
        typename = str(raw_author.get("type") or raw_author.get("__typename") or "").strip().lower()
        is_bot = bool(
            raw_author.get("is_bot")
            or typename == "bot"
            or login.lower().endswith("[bot]")
        )
        return login, is_bot
    if isinstance(raw_author, str):
        login = raw_author.strip()
        return login, login.lower().endswith("[bot]")
    return "", False


def _extract_failing_checks(snapshot: Mapping[str, Any]) -> list[str]:
    failing: set[str] = set()
    direct = snapshot.get("failing_checks")
    if isinstance(direct, Sequence) and not isinstance(direct, (str, bytes)):
        for entry in direct:
            if isinstance(entry, Mapping):
                name = str(entry.get("name") or entry.get("context") or "").strip()
            else:
                name = str(entry or "").strip()
            if name:
                failing.add(name)

    rollup = snapshot.get("statusCheckRollup")
    if isinstance(rollup, Sequence) and not isinstance(rollup, (str, bytes)):
        for idx, entry in enumerate(rollup):
            if not isinstance(entry, Mapping):
                continue
            conclusion = str(entry.get("conclusion") or "").strip().upper()
            state = str(entry.get("state") or entry.get("status") or "").strip().upper()
            bucket = str(entry.get("bucket") or "").strip().lower()
            if bucket == "fail" or conclusion in _FAILING_CHECK_STATES or state in _FAILING_CHECK_STATES:
                name = str(entry.get("name") or entry.get("context") or f"check-{idx}").strip()
                if name:
                    failing.add(name)
    return sorted(failing)


def _extract_comment_entries(snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _append(entry: dict[str, Any]) -> None:
        item_id = entry["id"]
        if item_id in seen:
            return
        seen.add(item_id)
        entries.append(entry)

    reviews = snapshot.get("latestReviews")
    if reviews is None:
        reviews = snapshot.get("reviews")
    if isinstance(reviews, Sequence) and not isinstance(reviews, (str, bytes)):
        for idx, rev in enumerate(reviews):
            if not isinstance(rev, Mapping):
                continue
            review_state = str(rev.get("state") or "").strip().upper()
            if review_state == "DISMISSED":
                continue
            body = str(rev.get("body") or "").strip()
            if not body and review_state not in ("CHANGES_REQUESTED", "APPROVED"):
                continue
            author, is_bot = _extract_author_and_bot(rev.get("author"))
            if not is_bot and bool(rev.get("is_bot")):
                is_bot = True
            rev_id = str(rev.get("id") or f"review:{idx}:{author}:{review_state}")
            _append({
                "id": rev_id,
                "kind": str(rev.get("kind") or "pull_request_review"),
                "author": author,
                "is_bot": is_bot,
                "body": body[:_MAX_BODY_PREVIEW],
                "state": review_state or "COMMENTED",
                "created_at": str(rev.get("submittedAt") or rev.get("createdAt") or rev.get("created_at") or ""),
            })

    comments = snapshot.get("comments")
    if isinstance(comments, Sequence) and not isinstance(comments, (str, bytes)):
        for idx, comment in enumerate(comments):
            if not isinstance(comment, Mapping):
                continue
            body = str(comment.get("body") or "").strip()
            if not body:
                continue
            author, is_bot = _extract_author_and_bot(comment.get("author"))
            if not is_bot and bool(comment.get("is_bot")):
                is_bot = True
            comment_id = str(comment.get("id") or f"comment:{idx}:{author}")
            _append({
                "id": comment_id,
                "kind": str(comment.get("kind") or "pr_comment"),
                "author": author,
                "is_bot": is_bot,
                "body": body[:_MAX_BODY_PREVIEW],
                "state": str(comment.get("state") or "COMMENTED"),
                "created_at": str(comment.get("createdAt") or comment.get("created_at") or ""),
            })

    return entries


def _extract_latest_commit_author(snapshot: Mapping[str, Any]) -> tuple[str, bool]:
    for direct_key in ("latest_actor", "latest_commit_author"):
        if direct_key in snapshot and snapshot.get(direct_key) is not None:
            login, is_bot = _extract_author_and_bot(snapshot.get(direct_key))
            if not is_bot and bool(snapshot.get("latest_actor_is_bot")):
                is_bot = True
            if login:
                return login, is_bot
    commits = snapshot.get("commits")
    if not isinstance(commits, Sequence) or isinstance(commits, (str, bytes)) or not commits:
        return "", False
    latest = commits[-1]
    if not isinstance(latest, Mapping):
        return "", False
    authors = latest.get("authors")
    if isinstance(authors, Sequence) and not isinstance(authors, (str, bytes)) and authors:
        login, is_bot = _extract_author_and_bot(authors[0])
        if login:
            return login, is_bot
    for key in ("author", "committer"):
        if key in latest:
            login, is_bot = _extract_author_and_bot(latest.get(key))
            if login:
                return login, is_bot
    return "", False


@dataclass(frozen=True)
class EntityWatchSnapshot:
    """Normalized read-only snapshot produced by any ``EntityWatchAdapter``."""

    state: str = "OPEN"
    fingerprint: str = ""
    failing_checks: tuple[str, ...] = ()
    comments: tuple[dict[str, Any], ...] = ()
    latest_actor: str = ""
    latest_actor_is_bot: bool = False
    human_takeover: bool = False
    resolved: bool = False
    source_kind: inbound_bus.SourceKind = inbound_bus.SourceKind.WEBHOOK
    source_ref: str = ""
    subject_key: str = ""
    check_actor: str = "ci"
    extra: Mapping[str, Any] = field(default_factory=dict)

    @property
    def is_terminal(self) -> bool:
        return self.resolved or self.state in TERMINAL_ENTITY_STATES

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, Any],
        *,
        default_source_kind: inbound_bus.SourceKind = inbound_bus.SourceKind.WEBHOOK,
        default_source_ref: str = "",
        default_subject_key: str = "",
        default_check_actor: str = "ci",
    ) -> EntityWatchSnapshot:
        """Normalize a raw JSON mapping (generic or GitHub-shaped) into ``EntityWatchSnapshot``."""
        if not isinstance(raw, Mapping):
            raise CommandWatchOutputError("watch adapter snapshot must be a JSON object")

        raw_state = raw.get("state")
        if raw_state is not None and not isinstance(raw_state, str):
            raise CommandWatchOutputError("snapshot field 'state' must be a string")
        state = (raw_state or "OPEN").strip().upper() or "OPEN"

        raw_resolved = raw.get("resolved", False)
        if not isinstance(raw_resolved, bool):
            raise CommandWatchOutputError("snapshot field 'resolved' must be a boolean")

        raw_human_takeover = raw.get("human_takeover", False)
        if not isinstance(raw_human_takeover, bool):
            raise CommandWatchOutputError("snapshot field 'human_takeover' must be a boolean")

        fingerprint = ""
        for fp_key in ("fingerprint", "headRefOid", "head_sha", "revision"):
            if fp_key in raw and raw.get(fp_key) is not None:
                fp_val = raw.get(fp_key)
                if not isinstance(fp_val, str):
                    raise CommandWatchOutputError(f"snapshot field {fp_key!r} must be a string")
                fingerprint = fp_val.strip()
                break

        for seq_key in ("failing_checks", "statusCheckRollup", "comments", "latestReviews", "reviews", "commits"):
            val = raw.get(seq_key)
            if val is not None and (not isinstance(val, Sequence) or isinstance(val, (str, bytes))):
                raise CommandWatchOutputError(f"snapshot field {seq_key!r} must be a JSON array")

        raw_source_kind = raw.get("source_kind")
        if raw_source_kind is not None:
            try:
                source_kind = inbound_bus.parse_source_kind(raw_source_kind)
            except inbound_bus.InboundBusError as exc:
                raise CommandWatchOutputError(str(exc)) from None
        else:
            source_kind = default_source_kind

        raw_source_ref = raw.get("source_ref")
        if raw_source_ref is not None and not isinstance(raw_source_ref, str):
            raise CommandWatchOutputError("snapshot field 'source_ref' must be a string")
        source_ref = (raw_source_ref or default_source_ref).strip()

        raw_subject_key = raw.get("subject_key")
        if raw_subject_key is not None and not isinstance(raw_subject_key, str):
            raise CommandWatchOutputError("snapshot field 'subject_key' must be a string")
        subject_key = (raw_subject_key or default_subject_key or source_ref).strip()

        raw_check_actor = raw.get("check_actor")
        if raw_check_actor is not None and not isinstance(raw_check_actor, str):
            raise CommandWatchOutputError("snapshot field 'check_actor' must be a string")
        check_actor = (raw_check_actor or default_check_actor).strip() or "ci"

        failing_checks = tuple(_extract_failing_checks(raw))
        comments = tuple(_extract_comment_entries(raw))
        latest_actor, latest_actor_is_bot = _extract_latest_commit_author(raw)

        extra: dict[str, Any] = {}
        raw_summary = raw.get("summary")
        if raw_summary is not None:
            if not isinstance(raw_summary, Mapping):
                raise CommandWatchOutputError("snapshot field 'summary' must be a JSON object")
            extra.update(dict(raw_summary))
        if "mergeStateStatus" in raw:
            extra["merge_state_status"] = raw.get("mergeStateStatus")

        return cls(
            state=state,
            fingerprint=fingerprint,
            failing_checks=failing_checks,
            comments=comments,
            latest_actor=latest_actor,
            latest_actor_is_bot=latest_actor_is_bot,
            human_takeover=raw_human_takeover,
            resolved=raw_resolved,
            source_kind=source_kind,
            source_ref=source_ref,
            subject_key=subject_key,
            check_actor=check_actor,
            extra=extra,
        )


def compute_snapshot_signature(snapshot: EntityWatchSnapshot | Mapping[str, Any]) -> str:
    """Compute a deterministic digest of entity state, fingerprint, failing checks, and comments."""
    if isinstance(snapshot, EntityWatchSnapshot):
        pr_state = snapshot.state
        head_sha = snapshot.fingerprint
        failing_checks = list(snapshot.failing_checks)
        comments = list(snapshot.comments)
    else:
        pr_state = str(snapshot.get("state") or "").strip().upper()
        head_sha = str(
            snapshot.get("fingerprint")
            or snapshot.get("headRefOid")
            or snapshot.get("head_sha")
            or snapshot.get("revision")
            or ""
        ).strip()
        failing_checks = _extract_failing_checks(snapshot)
        comments = _extract_comment_entries(snapshot)
    latest_id = comments[-1]["id"] if comments else ""
    canonical = json.dumps(
        {
            "state": pr_state,
            "head_sha": head_sha,
            "failing_checks": failing_checks,
            "comment_count": len(comments),
            "latest_id": latest_id,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


# --- Pluggable EntityWatchAdapter protocol & implementations ---


@runtime_checkable
class EntityWatchAdapter(Protocol):
    """Protocol implemented by pluggable ``EntityWatch`` snapshot adapters."""

    def supports(self, watch: entity_watch.EntityWatch) -> bool:
        """Return True if this adapter handles ``watch``."""
        ...

    async def fetch_snapshot(self, watch: entity_watch.EntityWatch) -> EntityWatchSnapshot:
        """Fetch a normalized snapshot for ``watch``, raising ``WatchAdapterError`` on failure."""
        ...


class GitHubPREntityWatchAdapter:
    """Built-in read-only adapter for ``pull_request`` / ``github_pr`` watches."""

    def __init__(
        self,
        *,
        fetcher: Callable[..., Any] | None = None,
        token: str | None = None,
        timeout_seconds: float = FETCH_TIMEOUT_SECONDS,
    ) -> None:
        self._fetcher = fetcher
        self._token = token
        self.timeout_seconds = timeout_seconds

    def supports(self, watch: entity_watch.EntityWatch) -> bool:
        return watch.entity_kind in SUPPORTED_GITHUB_PR_KINDS

    async def fetch_snapshot(self, watch: entity_watch.EntityWatch) -> EntityWatchSnapshot:
        parsed = parse_github_pr_ref(watch.entity_ref)
        if parsed is None:
            raise WatchAdapterError(
                f"invalid GitHub PR reference: {watch.entity_ref!r}",
                code="invalid_github_pr_ref",
            )
        repo, number = parsed
        raw = await _invoke_fetcher(self._fetcher, repo, number, token=self._token)
        if raw is None:
            raise WatchAdapterError(
                f"GitHub PR snapshot unavailable for {repo}#{number}",
                code="snapshot_unavailable",
            )
        ref = f"github:{repo}#{number}"
        return EntityWatchSnapshot.from_mapping(
            raw,
            default_source_kind=inbound_bus.SourceKind.GITHUB,
            default_source_ref=ref,
            default_subject_key=ref,
            default_check_actor="github-ci",
        )


def _validate_env_name(name: Any, *, field_name: str) -> str:
    if not isinstance(name, str) or not name.strip() or "=" in name or "\x00" in name:
        raise CommandWatchConfigError(f"invalid environment variable name in {field_name}: {name!r}")
    return name.strip()


def _validate_entity_kinds(entity_kinds: str | Sequence[str]) -> frozenset[str]:
    if isinstance(entity_kinds, str):
        items: Sequence[Any] = (entity_kinds,)
    elif isinstance(entity_kinds, Sequence) and not isinstance(entity_kinds, bytes):
        items = entity_kinds
    else:
        raise CommandWatchConfigError("entity_kinds must be a non-empty string or sequence of strings")
    cleaned: set[str] = set()
    for item in items:
        if not isinstance(item, str) or not item.strip() or "\x00" in item:
            raise CommandWatchConfigError(f"invalid entity_kind: {item!r}")
        cleaned.add(item.strip())
    if not cleaned:
        raise CommandWatchConfigError("entity_kinds must contain at least one entity kind")
    return frozenset(cleaned)


def _validate_argv(argv: Sequence[str]) -> tuple[str, ...]:
    if not isinstance(argv, Sequence) or isinstance(argv, (str, bytes)) or not argv:
        raise CommandWatchConfigError("argv must be a non-empty sequence of strings (shell=True is never used)")
    normalized: list[str] = []
    for idx, part in enumerate(argv):
        if not isinstance(part, str) or "\x00" in part:
            raise CommandWatchConfigError(f"argv[{idx}] must be a string without NUL bytes")
        if idx == 0 and not part.strip():
            raise CommandWatchConfigError("argv[0] (executable) must be non-empty")
        normalized.append(part)
    return tuple(normalized)


def _validate_timeout(timeout_seconds: Any) -> float:
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)):
        raise CommandWatchConfigError("timeout_seconds must be a positive number")
    val = float(timeout_seconds)
    if not math.isfinite(val) or val <= 0.0:
        raise CommandWatchConfigError("timeout_seconds must be a finite positive number")
    return val


class CommandEntityWatchAdapter:
    """Generic operator-configured command adapter implementing ``EntityWatchAdapter``.

    Executes ``argv`` directly via ``asyncio.create_subprocess_exec`` (never
    ``shell=True``) under ``asyncio.timeout(...)``, passes watch target context
    via template placeholders, ``LOOPER_WATCH_*`` env vars, and optional stdin
    JSON without leaking host secrets, and normalizes structured JSON stdout
    into an ``EntityWatchSnapshot``.
    """

    def __init__(
        self,
        *,
        entity_kinds: str | Sequence[str],
        argv: Sequence[str],
        timeout_seconds: float = FETCH_TIMEOUT_SECONDS,
        source_kind: inbound_bus.SourceKind | str = inbound_bus.SourceKind.WEBHOOK,
        env_passthrough: Sequence[str] = (),
        extra_env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        pass_context_stdin: bool = True,
        max_output_bytes: int = _MAX_COMMAND_OUTPUT_BYTES,
        name: str = "",
    ) -> None:
        self._entity_kinds = _validate_entity_kinds(entity_kinds)
        self._argv = _validate_argv(argv)
        self._timeout_seconds = _validate_timeout(timeout_seconds)
        try:
            self._source_kind = inbound_bus.parse_source_kind(source_kind)
        except inbound_bus.InboundBusError as exc:
            raise CommandWatchConfigError(str(exc)) from None

        if isinstance(env_passthrough, (str, bytes)) or not isinstance(env_passthrough, Sequence):
            raise CommandWatchConfigError("env_passthrough must be a sequence of environment variable names")
        self._env_passthrough = frozenset(
            _validate_env_name(k, field_name="env_passthrough") for k in env_passthrough
        )

        validated_extra: dict[str, str] = {}
        if extra_env is not None:
            if not isinstance(extra_env, Mapping):
                raise CommandWatchConfigError("extra_env must be a mapping of string keys to string values")
            for k, v in extra_env.items():
                key = _validate_env_name(k, field_name="extra_env")
                if not isinstance(v, str) or "\x00" in v:
                    raise CommandWatchConfigError(f"invalid extra_env value for {key!r}")
                validated_extra[key] = v
        self._extra_env = validated_extra

        if cwd is not None and (not isinstance(cwd, str) or not cwd.strip() or "\x00" in cwd):
            raise CommandWatchConfigError("cwd must be a non-empty string path without NUL bytes")
        self._cwd = cwd.strip() if isinstance(cwd, str) else None

        if not isinstance(pass_context_stdin, bool):
            raise CommandWatchConfigError("pass_context_stdin must be a boolean")
        self._pass_context_stdin = pass_context_stdin

        if isinstance(max_output_bytes, bool) or not isinstance(max_output_bytes, int) or max_output_bytes < 1024:
            raise CommandWatchConfigError("max_output_bytes must be an integer >= 1024")
        self._max_output_bytes = max_output_bytes
        self._name = str(name or "").strip() or f"command:{sorted(self._entity_kinds)[0]}"

    @property
    def entity_kinds(self) -> frozenset[str]:
        return self._entity_kinds

    @property
    def argv(self) -> tuple[str, ...]:
        return self._argv

    @property
    def timeout_seconds(self) -> float:
        return self._timeout_seconds

    @property
    def source_kind(self) -> inbound_bus.SourceKind:
        return self._source_kind

    @property
    def name(self) -> str:
        return self._name

    def supports(self, watch: entity_watch.EntityWatch) -> bool:
        return watch.entity_kind in self._entity_kinds

    def _template_values(self, watch: entity_watch.EntityWatch) -> dict[str, str]:
        return {
            "watch_id": watch.watch_id,
            "manager_id": watch.manager_id,
            "entity_kind": watch.entity_kind,
            "entity_ref": watch.entity_ref,
            "state": watch.state.value,
            "last_fingerprint": watch.last_fingerprint,
        }

    def _render_argv(self, watch: entity_watch.EntityWatch) -> list[str]:
        values = self._template_values(watch)
        rendered: list[str] = []
        for part in self._argv:
            item = _TEMPLATE_PLACEHOLDER_RE.sub(lambda match: values[match.group(1)], part)
            if "\x00" in item:
                raise WatchAdapterError("rendered watch command argument contains NUL byte", code="invalid_watch_ref")
            rendered.append(item)
        return rendered

    def _build_env(self, watch: entity_watch.EntityWatch) -> dict[str, str]:
        allowed = _BASE_ENV_PASSTHROUGH | self._env_passthrough
        env = {
            key: value
            for key, value in os.environ.items()
            if key in allowed or key.startswith("LC_")
        }
        env.update(self._extra_env)
        env["NO_COLOR"] = "1"
        env["LOOPER_WATCH_ID"] = watch.watch_id
        env["LOOPER_WATCH_MANAGER_ID"] = watch.manager_id
        env["LOOPER_WATCH_ENTITY_KIND"] = watch.entity_kind
        env["LOOPER_WATCH_ENTITY_REF"] = watch.entity_ref
        env["LOOPER_WATCH_STATE"] = watch.state.value
        env["LOOPER_WATCH_FINGERPRINT"] = watch.last_fingerprint
        return env

    @staticmethod
    def _context_stdin(watch: entity_watch.EntityWatch) -> bytes:
        payload = {
            "watch_id": watch.watch_id,
            "manager_id": watch.manager_id,
            "entity_kind": watch.entity_kind,
            "entity_ref": watch.entity_ref,
            "state": watch.state.value,
            "last_fingerprint": watch.last_fingerprint,
            "attempt_count": watch.attempt_count,
            "max_attempts": watch.max_attempts,
            "bot_allowlist": list(watch.bot_allowlist),
        }
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    async def fetch_snapshot(self, watch: entity_watch.EntityWatch) -> EntityWatchSnapshot:
        """Execute the configured command and parse its structured JSON stdout."""
        resolved_argv = self._render_argv(watch)
        env = self._build_env(watch)
        stdin_bytes = self._context_stdin(watch) if self._pass_context_stdin else None
        try:
            proc = await asyncio.create_subprocess_exec(
                *resolved_argv,
                stdin=asyncio.subprocess.PIPE if self._pass_context_stdin else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                cwd=self._cwd,
            )
        except OSError as exc:
            raise CommandWatchExecutionError(
                f"command watch adapter {self._name!r} failed to start: {exc}",
                returncode=-1,
                stderr_excerpt=log_redaction.redact_diagnostic(log_redaction.redact(str(exc)))[:_MAX_STDERR_EXCERPT],
            ) from None

        try:
            async with asyncio.timeout(self._timeout_seconds):
                stdout_bytes, stderr_bytes = await proc.communicate(stdin_bytes)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(TimeoutError, ProcessLookupError):
                async with asyncio.timeout(_SUBPROCESS_REAP_TIMEOUT_SECONDS):
                    await proc.wait()
            raise CommandWatchTimeoutError(
                f"command watch adapter {self._name!r} timed out after {self._timeout_seconds:g}s"
            ) from None

        returncode = proc.returncode if proc.returncode is not None else -1
        if returncode != 0:
            raw_stderr = (stderr_bytes or b"").decode("utf-8", errors="replace").strip()
            excerpt = log_redaction.redact_diagnostic(log_redaction.redact(raw_stderr))[:_MAX_STDERR_EXCERPT]
            raise CommandWatchExecutionError(
                f"command watch adapter {self._name!r} exited with status {returncode}",
                returncode=returncode,
                stderr_excerpt=excerpt,
            )

        if len(stdout_bytes) > self._max_output_bytes:
            raise CommandWatchOutputError(
                f"command watch adapter {self._name!r} output exceeded {self._max_output_bytes} bytes"
            )

        stdout_text = stdout_bytes.decode("utf-8", errors="replace").strip()
        if not stdout_text:
            raise CommandWatchOutputError(f"command watch adapter {self._name!r} returned empty stdout")

        try:
            parsed = json.loads(stdout_text)
        except ValueError as exc:
            raise CommandWatchOutputError(
                f"command watch adapter {self._name!r} returned invalid JSON: {exc}"
            ) from None

        if not isinstance(parsed, Mapping):
            raise CommandWatchOutputError(
                f"command watch adapter {self._name!r} must emit a JSON object"
            )

        default_ref = f"{watch.entity_kind}:{watch.entity_ref}"
        return EntityWatchSnapshot.from_mapping(
            parsed,
            default_source_kind=self._source_kind,
            default_source_ref=default_ref,
            default_subject_key=default_ref,
            default_check_actor="command-watch",
        )


@dataclass(frozen=True)
class CommandWatchAdapterConfig:
    """Declarative operator configuration for one ``CommandEntityWatchAdapter``."""

    entity_kinds: tuple[str, ...]
    argv: tuple[str, ...]
    timeout_seconds: float = FETCH_TIMEOUT_SECONDS
    source_kind: inbound_bus.SourceKind = inbound_bus.SourceKind.WEBHOOK
    env_passthrough: tuple[str, ...] = ()
    extra_env: Mapping[str, str] = field(default_factory=dict)
    cwd: str | None = None
    pass_context_stdin: bool = True
    max_output_bytes: int = _MAX_COMMAND_OUTPUT_BYTES
    name: str = ""

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> CommandWatchAdapterConfig:
        if not isinstance(raw, Mapping):
            raise CommandWatchConfigError("command watch adapter config entry must be a JSON object")
        raw_kinds = raw.get("entity_kinds")
        if raw_kinds is None:
            raw_kinds = raw.get("entity_kind")
        if raw_kinds is None:
            raise CommandWatchConfigError("command watch adapter config requires 'entity_kind' or 'entity_kinds'")
        kinds = tuple(sorted(_validate_entity_kinds(raw_kinds)))

        raw_argv = raw.get("argv")
        if raw_argv is None:
            raw_argv = raw.get("command")
        argv = _validate_argv(raw_argv)

        timeout_seconds = _validate_timeout(raw.get("timeout_seconds", FETCH_TIMEOUT_SECONDS))
        raw_source = raw.get("source_kind", inbound_bus.SourceKind.WEBHOOK.value)
        try:
            source_kind = inbound_bus.parse_source_kind(raw_source)
        except inbound_bus.InboundBusError as exc:
            raise CommandWatchConfigError(str(exc)) from None

        raw_passthrough = raw.get("env_passthrough", ())
        if isinstance(raw_passthrough, (str, bytes)) or not isinstance(raw_passthrough, Sequence):
            raise CommandWatchConfigError("env_passthrough must be a list of environment variable names")
        env_passthrough = tuple(_validate_env_name(k, field_name="env_passthrough") for k in raw_passthrough)

        raw_extra = raw.get("extra_env") or {}
        if not isinstance(raw_extra, Mapping):
            raise CommandWatchConfigError("extra_env must be a mapping")
        extra_env = {}
        for k, v in raw_extra.items():
            key = _validate_env_name(k, field_name="extra_env")
            if not isinstance(v, str) or "\x00" in v:
                raise CommandWatchConfigError(f"invalid extra_env value for {key!r}")
            extra_env[key] = v

        raw_cwd = raw.get("cwd")
        if raw_cwd is not None and (not isinstance(raw_cwd, str) or not raw_cwd.strip() or "\x00" in raw_cwd):
            raise CommandWatchConfigError("cwd must be a non-empty string path")

        pass_context_stdin = raw.get("pass_context_stdin", True)
        if not isinstance(pass_context_stdin, bool):
            raise CommandWatchConfigError("pass_context_stdin must be a boolean")

        max_output_bytes = raw.get("max_output_bytes", _MAX_COMMAND_OUTPUT_BYTES)
        if isinstance(max_output_bytes, bool) or not isinstance(max_output_bytes, int) or max_output_bytes < 1024:
            raise CommandWatchConfigError("max_output_bytes must be an integer >= 1024")

        return cls(
            entity_kinds=kinds,
            argv=argv,
            timeout_seconds=timeout_seconds,
            source_kind=source_kind,
            env_passthrough=env_passthrough,
            extra_env=extra_env,
            cwd=raw_cwd.strip() if isinstance(raw_cwd, str) else None,
            pass_context_stdin=pass_context_stdin,
            max_output_bytes=max_output_bytes,
            name=str(raw.get("name") or "").strip(),
        )

    def build(self) -> CommandEntityWatchAdapter:
        return CommandEntityWatchAdapter(
            entity_kinds=self.entity_kinds,
            argv=self.argv,
            timeout_seconds=self.timeout_seconds,
            source_kind=self.source_kind,
            env_passthrough=self.env_passthrough,
            extra_env=self.extra_env,
            cwd=self.cwd,
            pass_context_stdin=self.pass_context_stdin,
            max_output_bytes=self.max_output_bytes,
            name=self.name,
        )


def build_command_watch_adapters(
    configs: Sequence[CommandWatchAdapterConfig | Mapping[str, Any]],
) -> tuple[CommandEntityWatchAdapter, ...]:
    """Build validated ``CommandEntityWatchAdapter`` instances from operator config entries."""
    if isinstance(configs, (str, bytes)) or not isinstance(configs, Sequence):
        raise CommandWatchConfigError("configs must be a sequence of adapter config mappings")
    built: list[CommandEntityWatchAdapter] = []
    for entry in configs:
        cfg = (
            entry
            if isinstance(entry, CommandWatchAdapterConfig)
            else CommandWatchAdapterConfig.from_mapping(entry)
        )
        built.append(cfg.build())
    return tuple(built)


def load_command_watch_adapters_from_env(
    env: Mapping[str, str] | None = None,
    *,
    var_name: str = COMMAND_WATCH_ADAPTERS_ENV_VAR,
) -> tuple[CommandEntityWatchAdapter, ...]:
    """Load operator-configured command watch adapters from a JSON environment variable.

    Accepts either a JSON array of adapter config objects or a JSON object mapping
    ``entity_kind -> adapter_config``. Returns an empty tuple when unset/blank.
    """
    source = os.environ if env is None else env
    raw = source.get(var_name)
    if raw is None or not str(raw).strip():
        return ()
    try:
        parsed = json.loads(str(raw))
    except ValueError as exc:
        raise CommandWatchConfigError(f"{var_name} must contain valid JSON: {exc}") from None
    if isinstance(parsed, Mapping):
        entries: list[Mapping[str, Any]] = []
        for kind, spec in parsed.items():
            if not isinstance(spec, Mapping):
                raise CommandWatchConfigError(f"{var_name}[{kind!r}] must be a JSON object")
            merged = dict(spec)
            merged.setdefault("entity_kind", str(kind))
            entries.append(merged)
        return build_command_watch_adapters(entries)
    if isinstance(parsed, Sequence) and not isinstance(parsed, (str, bytes)):
        return build_command_watch_adapters(parsed)
    raise CommandWatchConfigError(f"{var_name} must be a JSON array or object")


# --- Time, persistence & fetcher helpers ---


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _current_interval(meta: Mapping[str, Any]) -> float:
    raw = meta.get("poll_interval_seconds")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return INITIAL_INTERVAL_SECONDS
    val = float(raw)
    if not math.isfinite(val) or val <= 0.0:
        return INITIAL_INTERVAL_SECONDS
    return min(MAX_INTERVAL_SECONDS, max(INITIAL_INTERVAL_SECONDS, val))


async def _invoke_fetcher(
    fetcher: Callable[..., Any] | None,
    repo: str,
    number: int,
    *,
    token: str | None = None,
) -> dict[str, Any] | None:
    try:
        async with asyncio.timeout(FETCH_TIMEOUT_SECONDS + 2.0):
            if fetcher is None:
                res = await asyncio.to_thread(_fetch_github_pr_snapshot, repo, number, token=token)
            elif inspect.iscoroutinefunction(fetcher):
                res = await fetcher(repo, number)
            else:
                res = fetcher(repo, number)
                if inspect.isawaitable(res):
                    res = await res
    except TimeoutError:
        logger.debug("entity_watch_poller: snapshot fetch timed out for %s#%d", repo, number)
        return None
    except Exception:
        logger.debug("entity_watch_poller: snapshot fetch raised for %s#%d", repo, number, exc_info=True)
        return None
    return dict(res) if isinstance(res, Mapping) else None


async def _persist_watch(watch: entity_watch.EntityWatch, *, pool=None) -> dict[str, Any]:
    return await db_autonomy.upsert_watch(
        watch_id=watch.watch_id or None,
        manager_id=watch.manager_id,
        entity_kind=watch.entity_kind,
        entity_ref=watch.entity_ref,
        state=watch.state.value,
        last_fingerprint=watch.last_fingerprint,
        attempt_count=watch.attempt_count,
        max_attempts=watch.max_attempts,
        human_takeover=watch.human_takeover,
        bot_allowlist=watch.bot_allowlist,
        metadata=watch.metadata,
        pool=pool,
    )


def _resolve_adapter(
    watch: entity_watch.EntityWatch,
    *,
    fetcher: Callable[..., Any] | None = None,
    adapter: EntityWatchAdapter | None = None,
    adapters: Sequence[EntityWatchAdapter] | None = None,
    token: str | None = None,
) -> EntityWatchAdapter | None:
    if adapter is not None:
        return adapter if adapter.supports(watch) else None
    if adapters:
        for candidate in adapters:
            if candidate.supports(watch):
                return candidate
    if watch.entity_kind in SUPPORTED_GITHUB_PR_KINDS:
        return GitHubPREntityWatchAdapter(fetcher=fetcher, token=token)
    return None


def _adapter_timeout(adapter: EntityWatchAdapter | None) -> float:
    raw = getattr(adapter, "timeout_seconds", FETCH_TIMEOUT_SECONDS)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return FETCH_TIMEOUT_SECONDS
    val = float(raw)
    return val if math.isfinite(val) and val > 0.0 else FETCH_TIMEOUT_SECONDS


# --- Single-watch poll & poller service ---


async def poll_watch_once(
    watch_row: entity_watch.EntityWatch | Mapping[str, Any],
    *,
    fetcher: Callable[..., Any] | None = None,
    adapter: EntityWatchAdapter | None = None,
    adapters: Sequence[EntityWatchAdapter] | None = None,
    now: datetime | None = None,
    token: str | None = None,
    pool=None,
) -> dict[str, Any]:
    """Poll one ``EntityWatch`` record once and apply state/backoff/event transitions."""
    watch = (
        watch_row
        if isinstance(watch_row, entity_watch.EntityWatch)
        else entity_watch.EntityWatch.from_mapping(watch_row)
    )
    now_dt = _utc_now(now)
    now_iso = now_dt.isoformat()

    if watch.state.value not in ACTIVE_POLL_STATES:
        return {
            "watch_id": watch.watch_id,
            "entity_ref": watch.entity_ref,
            "status": "skipped",
            "changed": False,
            "state": watch.state.value,
            "dispatched_events": 0,
            "next_interval_seconds": None,
            "next_poll_at": None,
            "reason": f"inactive_state:{watch.state.value}",
        }

    resolved_adapter = _resolve_adapter(
        watch,
        fetcher=fetcher,
        adapter=adapter,
        adapters=adapters,
        token=token,
    )
    if resolved_adapter is None:
        return {
            "watch_id": watch.watch_id,
            "entity_ref": watch.entity_ref,
            "status": "skipped",
            "changed": False,
            "state": watch.state.value,
            "dispatched_events": 0,
            "next_interval_seconds": None,
            "next_poll_at": None,
            "reason": "unsupported_entity_kind",
        }

    is_github_pr = isinstance(resolved_adapter, GitHubPREntityWatchAdapter)
    github_parsed: tuple[str, int] | None = None
    if is_github_pr:
        github_parsed = parse_github_pr_ref(watch.entity_ref)
        if github_parsed is None:
            return {
                "watch_id": watch.watch_id,
                "entity_ref": watch.entity_ref,
                "status": "skipped",
                "changed": False,
                "state": watch.state.value,
                "dispatched_events": 0,
                "next_interval_seconds": None,
                "next_poll_at": None,
                "reason": "invalid_github_pr_ref",
            }

    meta = dict(watch.metadata)
    cur_interval = _current_interval(meta)

    try:
        snapshot = await resolved_adapter.fetch_snapshot(watch)
    except WatchAdapterError as exc:
        error_code = exc.code or "snapshot_unavailable"
        logger.info(
            "entity_watch_poller: adapter failed for watch %s (%s %s): %s (%s)",
            watch.watch_id,
            watch.entity_kind,
            watch.entity_ref,
            error_code,
            exc,
        )
        broken_or_active, tripped = entity_watch.transition_watch(
            watch,
            watch.state,
            increment_attempt=True,
            reason=error_code,
        )
        err_meta = dict(broken_or_active.metadata)
        err_meta["last_polled_at"] = now_iso
        err_meta["last_poll_error"] = error_code
        if isinstance(exc, CommandWatchExecutionError) and exc.stderr_excerpt:
            err_meta["last_poll_error_detail"] = exc.stderr_excerpt
        else:
            err_meta.pop("last_poll_error_detail", None)

        if tripped:
            err_meta.pop("poll_interval_seconds", None)
            err_meta.pop("next_poll_at", None)
            next_interval: float | None = None
            next_poll_at: str | None = None
            reason = f"circuit_broken:{error_code}"
            logger.warning(
                "entity_watch_poller: circuit breaker tripped for watch %s (%s %s) after %d/%d failures (%s)",
                watch.watch_id,
                watch.entity_kind,
                watch.entity_ref,
                broken_or_active.attempt_count,
                broken_or_active.max_attempts,
                error_code,
            )
        else:
            next_interval = next_backoff_interval(cur_interval, changed=False)
            next_poll_at = (now_dt + timedelta(seconds=next_interval)).isoformat()
            err_meta["poll_interval_seconds"] = next_interval
            err_meta["next_poll_at"] = next_poll_at
            reason = error_code

        updated_err = entity_watch.EntityWatch.from_mapping(
            {**broken_or_active.to_dict(), "metadata": err_meta}
        )
        persisted = await _persist_watch(updated_err, pool=pool)
        return {
            "watch_id": watch.watch_id,
            "entity_ref": watch.entity_ref,
            "status": "error",
            "changed": tripped,
            "state": updated_err.state.value,
            "dispatched_events": 0,
            "next_interval_seconds": next_interval,
            "next_poll_at": next_poll_at,
            "reason": reason,
            "watch": persisted,
        }

    sig = compute_snapshot_signature(snapshot)
    entity_state = snapshot.state
    head_sha = snapshot.fingerprint
    failing_checks = list(snapshot.failing_checks)
    comment_entries = list(snapshot.comments)
    display_ref = f"{github_parsed[0]}#{github_parsed[1]}" if github_parsed is not None else watch.entity_ref
    source_ref = snapshot.source_ref or (
        f"github:{display_ref}" if github_parsed is not None else f"{watch.entity_kind}:{watch.entity_ref}"
    )
    subject_key = snapshot.subject_key or source_ref

    # Case 1: Terminal state (MERGED / CLOSED / RESOLVED) -> transition cleanly to RESOLVED and clear schedule.
    if snapshot.is_terminal:
        resolve_reason = (
            f"pr_{entity_state.lower()}" if is_github_pr else f"entity_{entity_state.lower()}"
        )
        resolved_model, _ = entity_watch.transition_watch(
            watch,
            entity_watch.WatchState.RESOLVED,
            fingerprint=head_sha or None,
            reason=resolve_reason,
        )
        resolved_meta = dict(resolved_model.metadata)
        resolved_meta.pop("poll_interval_seconds", None)
        resolved_meta.pop("next_poll_at", None)
        resolved_meta.pop("last_poll_error", None)
        resolved_meta.pop("last_poll_error_detail", None)
        resolved_meta["last_polled_at"] = now_iso
        resolved_meta["last_polled_sig"] = sig
        if is_github_pr:
            resolved_meta["resolved_pr_state"] = entity_state
        else:
            resolved_meta["resolved_entity_state"] = entity_state
        final_resolved = entity_watch.EntityWatch.from_mapping(
            {**resolved_model.to_dict(), "metadata": resolved_meta}
        )
        persisted = await _persist_watch(final_resolved, pool=pool)
        logger.info(
            "entity_watch_poller: auto-resolved watch %s (%s state=%s)",
            watch.watch_id,
            display_ref,
            entity_state,
        )
        return {
            "watch_id": watch.watch_id,
            "entity_ref": watch.entity_ref,
            "status": "resolved",
            "changed": True,
            "state": entity_watch.WatchState.RESOLVED.value,
            "dispatched_events": 0,
            "next_interval_seconds": None,
            "next_poll_at": None,
            "reason": resolve_reason,
            "watch": persisted,
        }

    head_changed = bool(head_sha and watch.last_fingerprint and head_sha != watch.last_fingerprint)

    # Case 2: Human takeover detection (explicit signal or human commit/activity on fingerprint change).
    detect_human = bool(meta.get("detect_human_commits") or meta.get("detect_human_activity"))
    if snapshot.human_takeover or (head_changed and detect_human):
        commit_author, commit_is_bot = snapshot.latest_actor, snapshot.latest_actor_is_bot
        raw_agent_authors = meta.get("agent_authors")
        agent_authors = (
            {_normalize_actor(str(a)) for a in raw_agent_authors if _normalize_actor(str(a))}
            if isinstance(raw_agent_authors, Sequence) and not isinstance(raw_agent_authors, (str, bytes))
            else set()
        )
        norm_author = _normalize_actor(commit_author)
        explicit_human = snapshot.human_takeover
        inferred_human = (
            bool(norm_author)
            and not commit_is_bot
            and norm_author not in agent_authors
            and not inbound_bus.is_self_bot_author(commit_author)
        )
        if explicit_human or inferred_human:
            actor_label = commit_author or "operator"
            summary_prefix = f"human commit {head_sha[:12]}" if is_github_pr else f"human activity {head_sha[:12]}".strip()
            paused_model = entity_watch.record_human_activity(
                watch,
                actor=actor_label,
                summary=f"{summary_prefix} on {display_ref}",
            )
            paused_meta = dict(paused_model.metadata)
            paused_meta.pop("poll_interval_seconds", None)
            paused_meta.pop("next_poll_at", None)
            paused_meta.pop("last_poll_error", None)
            paused_meta.pop("last_poll_error_detail", None)
            paused_meta["last_polled_at"] = now_iso
            paused_meta["last_polled_sig"] = sig
            final_paused = entity_watch.EntityWatch.from_mapping(
                {
                    **paused_model.to_dict(),
                    "last_fingerprint": head_sha or watch.last_fingerprint,
                    "metadata": paused_meta,
                }
            )
            persisted = await _persist_watch(final_paused, pool=pool)
            logger.info(
                "entity_watch_poller: paused watch %s due to human activity by %s on %s",
                watch.watch_id,
                actor_label,
                display_ref,
            )
            pause_reason = f"human_commit:{actor_label}" if is_github_pr else f"human_takeover:{actor_label}"
            return {
                "watch_id": watch.watch_id,
                "entity_ref": watch.entity_ref,
                "status": "human_takeover_paused",
                "changed": True,
                "state": entity_watch.WatchState.HUMAN_TAKEOVER_PAUSED.value,
                "dispatched_events": 0,
                "next_interval_seconds": None,
                "next_poll_at": None,
                "reason": pause_reason,
                "watch": persisted,
            }

    # Evaluate newly failing checks and newly arrived comments/reviews.
    raw_seen_failing = meta.get("seen_failing_checks")
    prev_failing = (
        set()
        if head_changed
        else (
            {str(item) for item in raw_seen_failing}
            if isinstance(raw_seen_failing, Sequence) and not isinstance(raw_seen_failing, (str, bytes))
            else set()
        )
    )
    new_failing = [name for name in failing_checks if name not in prev_failing]

    raw_seen_comments = meta.get("seen_comment_ids")
    seen_comment_list = (
        [str(item) for item in raw_seen_comments]
        if isinstance(raw_seen_comments, Sequence) and not isinstance(raw_seen_comments, (str, bytes))
        else []
    )
    seen_comment_set = set(seen_comment_list)

    actionable_comments: list[dict[str, Any]] = []
    for entry in comment_entries:
        cid = entry["id"]
        if cid in seen_comment_set:
            continue
        seen_comment_set.add(cid)
        seen_comment_list.append(cid)
        author = entry["author"]
        is_bot = bool(entry["is_bot"])
        if inbound_bus.is_self_bot_author(author):
            continue
        if not entity_watch.is_bot_comment_allowed(watch, author=author, is_bot=is_bot):
            continue
        actionable_comments.append(entry)

    bounded_seen_comments = seen_comment_list[-_MAX_SEEN_COMMENT_IDS:]
    next_fingerprint = head_sha or watch.last_fingerprint

    # Case 3: Actionable new failing checks, new allowlisted/human review comments, or fingerprint advance.
    if new_failing or actionable_comments or head_changed:
        events_to_dispatch: list[inbound_bus.InboundEvent] = []
        if new_failing:
            checks_key = ",".join(new_failing)
            check_payload: dict[str, Any] = {
                "event": "failing_checks",
                "head_sha": head_sha,
                "fingerprint": head_sha,
                "failing_checks": new_failing,
            }
            if github_parsed is not None:
                check_payload["repo"] = github_parsed[0]
                check_payload["pr_number"] = github_parsed[1]
            if snapshot.extra:
                check_payload.update(snapshot.extra)
            events_to_dispatch.append(
                inbound_bus.InboundEvent(
                    source_kind=snapshot.source_kind,
                    dedupe_key=f"ewpoll:{watch.watch_id}:checks:{head_sha or 'nohead'}:{checks_key}",
                    source_ref=source_ref,
                    subject_key=subject_key,
                    author_id=snapshot.check_actor,
                    is_bot=False,
                    is_human_takeover_signal=False,
                    routed_manager_id=watch.manager_id,
                    entity_kind=watch.entity_kind,
                    entity_ref=watch.entity_ref,
                    fingerprint=next_fingerprint,
                    title=(
                        f"PR {display_ref} failing checks: {', '.join(new_failing)}"
                        if is_github_pr
                        else f"{watch.entity_kind} {display_ref} failing checks: {', '.join(new_failing)}"
                    ),
                    body=f"Failing checks detected on {display_ref}: {', '.join(new_failing)}",
                    payload_summary=check_payload,
                )
            )
        for item in actionable_comments:
            comment_payload: dict[str, Any] = {
                "event": item["kind"],
                "comment_id": item["id"],
                "review_state": item.get("state"),
                "head_sha": head_sha,
                "fingerprint": head_sha,
            }
            if github_parsed is not None:
                comment_payload["repo"] = github_parsed[0]
                comment_payload["pr_number"] = github_parsed[1]
            events_to_dispatch.append(
                inbound_bus.InboundEvent(
                    source_kind=snapshot.source_kind,
                    dedupe_key=f"ewpoll:{watch.watch_id}:comment:{item['id']}",
                    source_ref=source_ref,
                    subject_key=subject_key,
                    author_id=item["author"],
                    is_bot=bool(item["is_bot"]),
                    is_human_takeover_signal=False,
                    routed_manager_id=watch.manager_id,
                    entity_kind=watch.entity_kind,
                    entity_ref=watch.entity_ref,
                    fingerprint=next_fingerprint,
                    title=(
                        f"PR {display_ref} {item['kind']} by {item['author'] or 'reviewer'}"
                        if is_github_pr
                        else f"{watch.entity_kind} {display_ref} {item['kind']} by {item['author'] or 'reviewer'}"
                    ),
                    body=item["body"],
                    payload_summary=comment_payload,
                )
            )

        dispatched = 0
        for ev in events_to_dispatch:
            res = await inbound_bus.process_inbound_event(ev, pool=pool)
            if res.decision is inbound_bus.EventDecision.DISPATCHED:
                dispatched += 1

        next_interval = next_backoff_interval(cur_interval, changed=True)
        next_poll_at = (now_dt + timedelta(seconds=next_interval)).isoformat()
        meta["last_polled_at"] = now_iso
        meta["last_polled_sig"] = sig
        meta["poll_interval_seconds"] = next_interval
        meta["next_poll_at"] = next_poll_at
        meta["seen_failing_checks"] = failing_checks
        meta["seen_comment_ids"] = bounded_seen_comments
        meta.pop("last_poll_error", None)
        meta.pop("last_poll_error_detail", None)
        updated_watch = entity_watch.EntityWatch.from_mapping(
            {
                **watch.to_dict(),
                "last_fingerprint": next_fingerprint,
                "metadata": meta,
            }
        )
        persisted = await _persist_watch(updated_watch, pool=pool)
        reasons: list[str] = []
        if new_failing:
            reasons.append("failing_checks")
        if actionable_comments:
            reasons.append("review_comments")
        if head_changed:
            reasons.append("head_sha_changed" if is_github_pr else "fingerprint_changed")
        return {
            "watch_id": watch.watch_id,
            "entity_ref": watch.entity_ref,
            "status": "changed",
            "changed": True,
            "state": watch.state.value,
            "dispatched_events": dispatched,
            "next_interval_seconds": next_interval,
            "next_poll_at": next_poll_at,
            "reason": ",".join(reasons),
            "watch": persisted,
        }

    # Case 4: No actionable change -> double backoff interval up to MAX_INTERVAL_SECONDS.
    next_interval = next_backoff_interval(cur_interval, changed=False)
    next_poll_at = (now_dt + timedelta(seconds=next_interval)).isoformat()
    meta["last_polled_at"] = now_iso
    meta["last_polled_sig"] = sig
    meta["poll_interval_seconds"] = next_interval
    meta["next_poll_at"] = next_poll_at
    meta["seen_failing_checks"] = failing_checks
    meta["seen_comment_ids"] = bounded_seen_comments
    meta.pop("last_poll_error", None)
    meta.pop("last_poll_error_detail", None)
    unchanged_watch = entity_watch.EntityWatch.from_mapping(
        {
            **watch.to_dict(),
            "last_fingerprint": next_fingerprint,
            "metadata": meta,
        }
    )
    persisted = await _persist_watch(unchanged_watch, pool=pool)
    return {
        "watch_id": watch.watch_id,
        "entity_ref": watch.entity_ref,
        "status": "unchanged",
        "changed": False,
        "state": watch.state.value,
        "dispatched_events": 0,
        "next_interval_seconds": next_interval,
        "next_poll_at": next_poll_at,
        "reason": "no_change",
        "watch": persisted,
    }


class EntityWatchPoller:
    """Background exponential-backoff poller for active ``EntityWatch`` rows (no-op when empty)."""

    def __init__(
        self,
        *,
        sweep_interval_seconds: float = SWEEP_INTERVAL_SECONDS,
        fetcher: Callable[..., Any] | None = None,
        adapters: Sequence[EntityWatchAdapter] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._sweep_interval = max(1.0, float(sweep_interval_seconds))
        self._fetcher = fetcher
        self._adapters: list[EntityWatchAdapter] = list(adapters or ())
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    @classmethod
    def from_env(
        cls,
        *,
        sweep_interval_seconds: float = SWEEP_INTERVAL_SECONDS,
        env: Mapping[str, str] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> EntityWatchPoller:
        """Create a poller wired with any operator-configured command adapters from env."""
        adapters = load_command_watch_adapters_from_env(env)
        return cls(
            sweep_interval_seconds=sweep_interval_seconds,
            adapters=adapters,
            clock=clock,
        )

    @property
    def adapters(self) -> tuple[EntityWatchAdapter, ...]:
        return tuple(self._adapters)

    def register_adapter(self, adapter: EntityWatchAdapter) -> None:
        """Register an additional ``EntityWatchAdapter`` for subsequent sweeps."""
        self._adapters.append(adapter)

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="looper-entity-watch-poller")

    async def stop(self) -> None:
        self._stop_event.set()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                async with asyncio.timeout(5.0):
                    await asyncio.gather(task, return_exceptions=True)
            except TimeoutError:
                pass

    async def poll_now(
        self,
        *,
        watch_id: str | None = None,
        manager_id: str | None = None,
        force: bool = False,
        pool=None,
    ) -> dict[str, Any]:
        """Run one polling sweep across due active watches (or a specific ``watch_id``)."""
        now_dt = _utc_now(self._clock())
        if watch_id is not None:
            row = await db_autonomy.get_watch(watch_id, pool=pool)
            if row is None:
                raise LookupError(f"entity watch {watch_id!r} not found")
            rows = [row]
        else:
            rows = await db_autonomy.list_watches(manager_id, pool=pool)

        active_rows = [r for r in rows if str(r.get("state") or "") in ACTIVE_POLL_STATES]
        if not active_rows and watch_id is None:
            return {
                "polled": 0,
                "changed": 0,
                "resolved": 0,
                "paused": 0,
                "skipped": len(rows),
                "errors": 0,
                "results": [],
            }

        polled = changed = resolved = paused = skipped = errors = 0
        results: list[dict[str, Any]] = []

        candidates = rows if watch_id is not None else active_rows
        if watch_id is None:
            skipped += len(rows) - len(active_rows)

        for row in candidates:
            if not force:
                meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
                next_due = _parse_iso_utc(meta.get("next_poll_at"))
                if next_due is not None and next_due > now_dt:
                    skipped += 1
                    results.append({
                        "watch_id": str(row.get("watch_id") or ""),
                        "entity_ref": str(row.get("entity_ref") or ""),
                        "status": "skipped",
                        "changed": False,
                        "state": str(row.get("state") or ""),
                        "dispatched_events": 0,
                        "next_interval_seconds": _current_interval(meta),
                        "next_poll_at": next_due.isoformat(),
                        "reason": "not_due",
                    })
                    continue

            watch_obj = entity_watch.EntityWatch.from_mapping(row)
            chosen = _resolve_adapter(watch_obj, fetcher=self._fetcher, adapters=self._adapters)
            outer_timeout = max(FETCH_TIMEOUT_SECONDS, _adapter_timeout(chosen)) + 5.0

            try:
                async with asyncio.timeout(outer_timeout):
                    outcome = await poll_watch_once(
                        watch_obj,
                        fetcher=self._fetcher,
                        adapters=self._adapters,
                        now=now_dt,
                        pool=pool,
                    )
            except TimeoutError:
                errors += 1
                results.append({
                    "watch_id": str(row.get("watch_id") or ""),
                    "entity_ref": str(row.get("entity_ref") or ""),
                    "status": "error",
                    "changed": False,
                    "state": str(row.get("state") or ""),
                    "dispatched_events": 0,
                    "next_interval_seconds": None,
                    "next_poll_at": None,
                    "reason": "poll_timeout",
                })
                continue

            status = outcome["status"]
            if status == "skipped":
                skipped += 1
            elif status == "error":
                errors += 1
            else:
                polled += 1
                if status == "resolved":
                    resolved += 1
                    changed += 1
                elif status == "human_takeover_paused":
                    paused += 1
                    changed += 1
                elif status == "changed":
                    changed += 1
            results.append(outcome)

        return {
            "polled": polled,
            "changed": changed,
            "resolved": resolved,
            "paused": paused,
            "skipped": skipped,
            "errors": errors,
            "results": results,
        }

    async def _loop(self) -> None:
        # Initial brief delay so server startup stays snappy.
        try:
            async with asyncio.timeout(10.0):
                await self._stop_event.wait()
                return
        except TimeoutError:
            pass

        while not self._stop_event.is_set():
            try:
                await self.poll_now(force=False)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("entity_watch_poller: periodic sweep failed", exc_info=True)
            try:
                async with asyncio.timeout(self._sweep_interval):
                    await self._stop_event.wait()
                    return
            except TimeoutError:
                pass
