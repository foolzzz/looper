"""Provider Multi-Account Login Pool (Phase E1): file-isolated credential vault,
non-destructive host import, per-runtime staging, CAS token refresh write-back,
quota-group selection and thundering-herd-safe intra-pool failover.

Security invariants:
- Raw OAuth tokens, refresh tokens and API keys are NEVER persisted in PostgreSQL,
  logged, returned by HTTP APIs, or stored inside git worktrees.
- Credentials live only under ``<runtime_root>/.local/accounts/<runtime>/<account_id>/``
  with mode ``0700`` directories and ``0600`` regular files written atomically via
  ``O_NOFOLLOW`` temporary files + ``os.replace``.
- When a provider has 0 rows in ``provider_pool_accounts``, selection returns
  ``None`` and runtimes stay byte-identical on the host's single runtime login.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..db import profile_registry as db_registry
from ..db import provider_pool as db_pool
from ..db import system_settings as db_system_settings
from .failures import Failure, FailureCause
from .runtimes import instructions

logger = logging.getLogger(__name__)

ACCOUNTS_SUBDIR = Path(".local") / "accounts"
SUPPORTED_RUNTIMES = frozenset({"agy", "claude-code", "codex", "grok"})

AGY_LEGACY_TOKEN_FILE = "antigravity-oauth-token"
AGY_UNIFIED_TOKEN_FILE = "antigravity-oauth-token-unified"
AGY_UNIFIED_SESSION_FILE = "antigravity-oauth-token-unified-session"
AGY_DESKTOP_UNIFIED_SESSION_FILE = "antigravity-unified-session"
AGY_INSTALLATION_ID_FILE = "installation_id"
AGY_LOGIN_ARTIFACTS = frozenset({
    AGY_LEGACY_TOKEN_FILE,
    AGY_UNIFIED_TOKEN_FILE,
    AGY_UNIFIED_SESSION_FILE,
})
AGY_TEMP_RE = re.compile(r"^antigravity-oauth-token(?:-unified(?:-session)?)?\..+\.tmp$")

CLAUDE_CREDENTIALS_FILE = ".credentials.json"
CODEX_CREDENTIALS_FILE = "auth.json"
GROK_CREDENTIALS_FILE = "auth.json"

MAX_CREDENTIAL_BYTES = 64 * 1024
MAX_INSTALLATION_ID_BYTES = 4096
MAX_POOL_HOPS = 3
FRESH_WINDOW_MAX_AGE = timedelta(minutes=20)
MAX_WINDOW_CYCLE_AGE = timedelta(days=8)
NEW_SESSION_MAX_UTILIZATION = 0.97
BACKOFF_MINUTES = (5, 10, 20, 40, 60)
HOST_RESYNC_MIN_INTERVAL_SECONDS = 30.0
HOST_RESYNC_MIN_VALIDITY = timedelta(seconds=60)
AUTH_REFRESH_RETRY_SECONDS = (60, 120, 300)
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)

_GEMINI_MODEL_RE = re.compile(r"^(?:google/)?(?:gemini|gemma)-|^tab_", re.IGNORECASE)
_THIRD_PARTY_MODEL_RE = re.compile(r"^(?:anthropic/|openai/)?(?:claude-|gpt-|o[134](?:-|$))", re.IGNORECASE)
_ACCOUNT_ID_RE = re.compile(r"^acct_[0-9a-f]{12,32}$")
_STAGE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{4,64}$")
_HEX_RE = re.compile(r"^(?:[0-9a-f]{2})+$", re.IGNORECASE)

PROFILE_BINDINGS_SETTING_KEY = "provider_pool.profile_bindings"
SESSION_PINS_SETTING_KEY = "provider_pool.session_pins"
AUTH_MODES_SETTING_KEY = "provider_pool.auth_modes"
VALID_PROVIDER_AUTH_MODES = frozenset({"pool", "host"})
HOST_LOGIN_ACCOUNT_ID = "__host__"
STAGING_IDLE_SEC = 24 * 3600

_KEYCHAIN_UNLOCK_JXA = (
    'ObjC.import("Security");'
    "function run(argv) {"
    "  var status = Ref();"
    "  var err = $.SecKeychainGetStatus(null, status);"
    '  if (err !== 0) return "error";'
    '  return (status[0] & 1) ? "unlocked" : "locked";'
    "}"
)

# Per-(provider_id, account_id, quota_group) locks prevent concurrent 429s from
# triggering cascading skips across multiple healthy backup accounts.
_failover_locks: dict[tuple[str, str, str], asyncio.Lock] = {}
_refresh_locks: dict[str, asyncio.Lock] = {}
_host_resync_last_attempt: dict[str, float] = {}
_session_account_pins_lock = threading.Lock()
_session_account_pins: dict[str, str] = {}
_profile_account_bindings: dict[str, str] = {}
_provider_auth_modes: dict[str, str] = {}
_bindings_hydrated = False
_bindings_dirty_sessions: set[str] = set()
_bindings_dirty_profiles: set[str] = set()
_bindings_dirty_modes: set[str] = set()


def reset_host_resync_state() -> None:
    """Clear per-provider host credential auto-resync throttle timestamps (for tests)."""
    _host_resync_last_attempt.clear()
_AUTH_URL_RE = re.compile(r"https://[^\s\"'<>)\]]+")
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_DEVICE_CODE_RE = re.compile(r"\b([A-Z0-9]{4,6}-[A-Z0-9]{4,6})\b")
_OAUTH_JOB_TTL_SECONDS = 1800.0


@dataclass
class OAuthLoginJob:
    """In-memory background isolated OAuth login session."""

    job_id: str
    provider_id: str
    runtime_type: str
    label: str
    priority: int
    runtime_root: Path
    mode: str = "browser"  # "browser" | "code"
    needs_code: bool = False
    state: str = "pending"  # "pending" | "awaiting_auth" | "completed" | "failed"
    auth_url: str | None = None
    device_code: str | None = None
    redirect_uri: str | None = None
    account_id: str | None = None
    message: str = "正在启动隔离登录流程…"
    error: str | None = None
    created_at: float = 0.0
    finished_at: float | None = None
    temp_dir: Path | None = None
    task: asyncio.Task[None] | None = None
    process: asyncio.subprocess.Process | None = None


_oauth_jobs: dict[str, OAuthLoginJob] = {}


class AccountPoolError(ValueError):
    """Safe, credential-free error raised for pool configuration or import failures."""


@dataclass(frozen=True)
class PoolAccountSelection:
    """Resolved pooled OAuth account attached to a Launch for one attempt."""

    account_id: str
    provider_id: str
    runtime_type: str
    label: str
    auth_slot: str
    storage_relpath: str
    quota_group: str = "all"
    stage_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12], compare=False)
    selection_source: str = field(default="pool", compare=False)
    fallback_note: str | None = field(default=None, compare=False)

    def account_dir(self, runtime_root: Path | None = None) -> Path:
        root = runtime_root if runtime_root is not None else instructions.runtime_root()
        vault_dir = resolve_account_dir(root, self.storage_relpath)
        if runtime_root is None and self.runtime_type == "claude-code":
            return stage_claude_config_dir(self.staging_dir(root), vault_dir, allow_missing=True)
        return vault_dir

    def staging_dir(self, runtime_root: Path | None = None) -> Path:
        root = runtime_root if runtime_root is not None else instructions.runtime_root()
        return resolve_staging_dir(root, self.runtime_type, self.account_id, self.stage_id)


@dataclass(frozen=True)
class ParsedClaudeCredential:
    """Parsed structure of a Claude Code ``.credentials.json`` payload."""

    raw_json: str
    access_token: str
    refresh_token: str | None
    expires_at: datetime | None
    email_hint: str
    subject_hash: str


@dataclass(frozen=True)
class ParsedCodexFamilyCredential:
    """Parsed structure of a Codex or Grok ``auth.json`` payload."""

    runtime_type: str
    raw_json: str
    access_token: str
    refresh_token: str | None
    account_claim: str
    sub: str
    email_hint: str
    expiry: datetime | None
    last_refresh: datetime | None
    subject_hash: str


@dataclass(frozen=True)
class ParsedAgyCredential:
    """Parsed structure of an Agy OAuth token file or Keychain entry."""

    raw_json: str
    auth_slot: str  # "legacy" | "unified"
    auth_method: str
    access_token: str
    refresh_token: str | None
    expiry: datetime | None
    email_hint: str
    subject_hash: str


def _failover_lock(provider_id: str, account_id: str, quota_group: str) -> asyncio.Lock:
    key = (provider_id, account_id, quota_group)
    lock = _failover_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _failover_locks[key] = lock
    return lock


def _refresh_lock(account_id: str) -> asyncio.Lock:
    lock = _refresh_locks.get(account_id)
    if lock is None:
        lock = asyncio.Lock()
        _refresh_locks[account_id] = lock
    return lock


def reset_locks() -> None:
    """Clear in-process locks, pins, profile bindings and background OAuth jobs (tests only)."""
    global _bindings_hydrated
    _failover_locks.clear()
    _refresh_locks.clear()
    with _session_account_pins_lock:
        _session_account_pins.clear()
        _profile_account_bindings.clear()
        _provider_auth_modes.clear()
        _bindings_dirty_sessions.clear()
        _bindings_dirty_profiles.clear()
        _bindings_dirty_modes.clear()
        _bindings_hydrated = False
    for job in list(_oauth_jobs.values()):
        if job.task is not None and not job.task.done():
            job.task.cancel()
    _oauth_jobs.clear()


def _parse_binding_map(raw: str | None) -> dict[str, str]:
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(parsed, Mapping):
        return {}
    cleaned: dict[str, str] = {}
    for k, v in parsed.items():
        if isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip():
            cleaned[k.strip()] = v.strip()
    return cleaned


async def hydrate_bindings(*, force: bool = False) -> None:
    """Load persisted session pins, profile bindings, and provider auth modes from ``system_settings``.

    Safe to call in pure unit tests without a PostgreSQL pool: when the DB pool is unavailable,
    hydration silently keeps the in-memory caches intact.
    """
    global _bindings_hydrated
    if _bindings_hydrated and not force:
        return
    try:
        rows = await db_system_settings.get_settings([
            PROFILE_BINDINGS_SETTING_KEY,
            SESSION_PINS_SETTING_KEY,
            AUTH_MODES_SETTING_KEY,
        ])
    except Exception:
        logger.debug("system_settings unavailable while hydrating provider_pool bindings", exc_info=True)
        return
    persisted_profiles = _parse_binding_map(rows.get(PROFILE_BINDINGS_SETTING_KEY))
    persisted_sessions = _parse_binding_map(rows.get(SESSION_PINS_SETTING_KEY))
    persisted_modes = {
        k: v
        for k, v in _parse_binding_map(rows.get(AUTH_MODES_SETTING_KEY)).items()
        if v in VALID_PROVIDER_AUTH_MODES
    }
    with _session_account_pins_lock:
        if force:
            _profile_account_bindings.clear()
            _session_account_pins.clear()
            _provider_auth_modes.clear()
            _profile_account_bindings.update(persisted_profiles)
            _session_account_pins.update(persisted_sessions)
            _provider_auth_modes.update(persisted_modes)
            _bindings_dirty_profiles.clear()
            _bindings_dirty_sessions.clear()
            _bindings_dirty_modes.clear()
        else:
            for k, v in persisted_profiles.items():
                if k not in _bindings_dirty_profiles:
                    _profile_account_bindings[k] = v
            for k, v in persisted_sessions.items():
                if k not in _bindings_dirty_sessions:
                    _session_account_pins[k] = v
            for k, v in persisted_modes.items():
                if k not in _bindings_dirty_modes:
                    _provider_auth_modes[k] = v
        _bindings_hydrated = True


async def _persist_binding_map(setting_key: str, snapshot: Mapping[str, str]) -> None:
    payload = json.dumps(dict(sorted(snapshot.items())), ensure_ascii=False, separators=(",", ":")) if snapshot else None
    try:
        await db_system_settings.put_settings({setting_key: payload})
    except Exception:
        logger.debug("system_settings unavailable while persisting %s", setting_key, exc_info=True)


async def bind_profile_account(profile_id: str, account_id: str | None) -> str | None:
    """Persistently bind a preferred pooled account to ``profile_id`` (or clear when ``account_id`` is None/empty)."""
    key = (profile_id or "").strip()
    if not key:
        raise AccountPoolError("profile_id must not be empty")
    cleaned = (account_id or "").strip() or None
    await hydrate_bindings()
    with _session_account_pins_lock:
        _bindings_dirty_profiles.add(key)
        if cleaned is None:
            _profile_account_bindings.pop(key, None)
        else:
            _profile_account_bindings[key] = cleaned
        snapshot = dict(_profile_account_bindings)
    await _persist_binding_map(PROFILE_BINDINGS_SETTING_KEY, snapshot)
    return cleaned


def get_profile_bindings() -> dict[str, str]:
    """Return the cached map of ``profile_id -> account_id`` bindings."""
    with _session_account_pins_lock:
        return dict(_profile_account_bindings)


def get_profile_account(profile_id: str) -> str | None:
    """Return the cached bound pooled account id for ``profile_id``, or ``None``."""
    key = (profile_id or "").strip()
    if not key:
        return None
    with _session_account_pins_lock:
        return _profile_account_bindings.get(key)


async def load_profile_bindings() -> dict[str, str]:
    """Hydrate from ``system_settings`` if needed and return all ``profile_id -> account_id`` bindings."""
    await hydrate_bindings()
    return get_profile_bindings()


async def load_profile_account(profile_id: str) -> str | None:
    """Hydrate from ``system_settings`` if needed and return the bound account for ``profile_id``."""
    await hydrate_bindings()
    return get_profile_account(profile_id)


async def pin_session_account(session_key: str, account_id: str | None) -> str | None:
    """Persistently pin a preferred pooled account for ``session_key`` (or clear when ``account_id`` is None/empty)."""
    key = (session_key or "").strip()
    if not key:
        raise AccountPoolError("session_key must not be empty")
    cleaned = (account_id or "").strip() or None
    await hydrate_bindings()
    with _session_account_pins_lock:
        _bindings_dirty_sessions.add(key)
        if cleaned is None:
            _session_account_pins.pop(key, None)
        else:
            _session_account_pins[key] = cleaned
        snapshot = dict(_session_account_pins)
    await _persist_binding_map(SESSION_PINS_SETTING_KEY, snapshot)
    return cleaned


def get_pinned_account(session_key: str) -> str | None:
    """Return the cached pinned pooled account id for ``session_key``, or ``None`` for automatic rotation."""
    key = (session_key or "").strip()
    if not key:
        return None
    with _session_account_pins_lock:
        return _session_account_pins.get(key)


async def load_pinned_account(session_key: str) -> str | None:
    """Hydrate from ``system_settings`` if needed and return the pinned account id for ``session_key``."""
    await hydrate_bindings()
    return get_pinned_account(session_key)


def get_provider_auth_mode(provider_id: str) -> str:
    """Return cached auth source mode for ``provider_id``: ``'host'`` or ``'pool'`` (default ``'pool'``)."""
    key = (provider_id or "").strip()
    if not key:
        return "pool"
    with _session_account_pins_lock:
        mode = _provider_auth_modes.get(key, "pool")
    return mode if mode in VALID_PROVIDER_AUTH_MODES else "pool"


async def load_provider_auth_modes() -> dict[str, str]:
    """Hydrate from ``system_settings`` if needed and return all persisted ``provider_id -> mode`` entries."""
    await hydrate_bindings()
    with _session_account_pins_lock:
        return dict(_provider_auth_modes)


async def set_provider_auth_mode(provider_id: str, mode: str) -> str:
    """Persist whether ``provider_id`` reuses the host CLI OAuth login (``'host'``) or uses the account pool (``'pool'``)."""
    key = (provider_id or "").strip()
    cleaned_mode = (mode or "").strip().lower()
    if not key:
        raise AccountPoolError("provider_id must not be empty")
    if cleaned_mode not in VALID_PROVIDER_AUTH_MODES:
        raise AccountPoolError(f"mode must be one of {sorted(VALID_PROVIDER_AUTH_MODES)}; got {mode!r}")
    _, runtime_type = await _resolve_oauth_provider(key)
    await hydrate_bindings()
    with _session_account_pins_lock:
        _bindings_dirty_modes.add(key)
        _provider_auth_modes[key] = cleaned_mode
        snapshot = dict(_provider_auth_modes)
    await _persist_binding_map(AUTH_MODES_SETTING_KEY, snapshot)
    if runtime_type == "agy" and cleaned_mode == "host":
        try:
            from .runtimes import agy_login

            agy_login.reset_observed_status()
        except Exception:
            pass
    logger.info("provider_pool auth mode set: provider=%s runtime=%s mode=%s", key, runtime_type, cleaned_mode)
    return cleaned_mode


async def should_use_host_oauth_login(
    provider_id: str,
    runtime_type: str,
    *,
    session_key: str | None = None,
    profile_id: str | None = None,
) -> bool:
    """Decide whether a launch should reuse the host CLI's default OAuth login instead of a pooled account.

    Precedence:
    1. Explicit session pin: ``__host__`` -> host login; specific pooled ``account_id`` -> pool (if pool non-empty).
    2. Explicit profile binding: ``__host__`` -> host login; specific pooled ``account_id`` -> pool (if pool non-empty).
    3. Provider-level auth mode: ``'host'`` -> host login (even when pooled accounts exist).
    4. Default ``'pool'`` mode: use account pool iff ``has_pooled_accounts(provider_id)`` is True.
    """
    if runtime_type not in SUPPORTED_RUNTIMES:
        return True
    await hydrate_bindings()

    session_pin = get_pinned_account(session_key) if session_key else None
    if session_pin == HOST_LOGIN_ACCOUNT_ID:
        return True
    if session_pin:
        return not await has_pooled_accounts(provider_id)

    profile_binding = get_profile_account(profile_id) if profile_id else None
    if profile_binding == HOST_LOGIN_ACCOUNT_ID:
        return True
    if profile_binding:
        return not await has_pooled_accounts(provider_id)

    if get_provider_auth_mode(provider_id) == "host":
        return True
    return not await has_pooled_accounts(provider_id)


async def _prune_bindings_for_account(account_id: str) -> None:
    await hydrate_bindings()
    profiles_changed = False
    sessions_changed = False
    with _session_account_pins_lock:
        for pid in [k for k, v in _profile_account_bindings.items() if v == account_id]:
            _profile_account_bindings.pop(pid, None)
            _bindings_dirty_profiles.add(pid)
            profiles_changed = True
        for sk in [k for k, v in _session_account_pins.items() if v == account_id]:
            _session_account_pins.pop(sk, None)
            _bindings_dirty_sessions.add(sk)
            sessions_changed = True
        profile_snap = dict(_profile_account_bindings)
        session_snap = dict(_session_account_pins)
    if profiles_changed:
        await _persist_binding_map(PROFILE_BINDINGS_SETTING_KEY, profile_snap)
    if sessions_changed:
        await _persist_binding_map(SESSION_PINS_SETTING_KEY, session_snap)


def quota_group_for_model(runtime_type: str, model: str | None) -> str:
    """Map a runtime + model id to its shared quota group (``gemini``, ``3p`` or ``all``)."""
    if runtime_type != "agy":
        return "all"
    cleaned = (model or "").strip()
    if not cleaned:
        return "all"
    if _GEMINI_MODEL_RE.match(cleaned):
        return "gemini"
    if _THIRD_PARTY_MODEL_RE.match(cleaned):
        return "3p"
    return "all"


def agy_token_filename(auth_slot: str) -> str:
    return AGY_UNIFIED_TOKEN_FILE if auth_slot == "unified" else AGY_LEGACY_TOKEN_FILE


_NESTED_LOCAL_SESSION_DIRS: frozenset[str] = frozenset({"manager-sessions", "explorer-homes", "live-workers"})
_NESTED_ROOT_SESSION_DIRS: frozenset[str] = frozenset({"task-managers"})


def normalize_vault_root(runtime_root: Path | None = None) -> Path:
    """Resolve nested session roots back to the top-level Looper ``runtime_root`` where ``.local/accounts`` lives.

    ``SystemPrompt.write_file`` and live worker startup prompts place prompts under nested session
    directories for:
    - non-main Manager sessions (``<runtime_root>/.local/manager-sessions/<digest>``),
    - Explorer subagent runs (``<runtime_root>/.local/explorer-homes/<agent_id>``),
    - Live Worker sessions (``<runtime_root>/.local/live-workers/<task_id>/<seat_key>`` and
      ``<runtime_root>/.local/live-workers/direct/<dispatch_id>``),
    - Task Manager conversations (``<runtime_root>/task-managers/<task_id>``).
    Runtimes that derive ``runtime_root`` from ``_local_dir(prompt_file).parent`` therefore pass
    the nested session root (or ``<runtime_root>/.local/live-workers``) rather than the top-level
    ``runtime_root``.
    """
    root = (runtime_root if runtime_root is not None else instructions.runtime_root()).absolute()
    if root.name == ".local":
        root = root.parent
    for candidate in (root, root.parent, root.parent.parent):
        if candidate.name in _NESTED_LOCAL_SESSION_DIRS and candidate.parent.name == ".local":
            return candidate.parent.parent
    if root.parent.name in _NESTED_ROOT_SESSION_DIRS:
        return root.parent.parent
    return root


def accounts_root(runtime_root: Path | None = None) -> Path:
    return normalize_vault_root(runtime_root) / ACCOUNTS_SUBDIR


def resolve_account_dir(runtime_root: Path, storage_relpath: str) -> Path:
    """Resolve and verify ``storage_relpath`` stays strictly inside ``<runtime_root>/.local/accounts``."""
    if not isinstance(storage_relpath, str) or not storage_relpath.strip():
        raise AccountPoolError("invalid account storage path")
    rel = Path(storage_relpath)
    if rel.is_absolute() or ".." in rel.parts or len(rel.parts) != 2:
        raise AccountPoolError("account storage path must be <runtime>/<account_id>")
    runtime_part, acct_part = rel.parts
    if runtime_part not in SUPPORTED_RUNTIMES or not _ACCOUNT_ID_RE.fullmatch(acct_part):
        raise AccountPoolError("account storage path contains invalid segments")
    base = accounts_root(runtime_root)
    resolved_base = Path(os.path.realpath(base))
    candidate = base / runtime_part / acct_part
    resolved_candidate = Path(os.path.realpath(candidate))
    if resolved_base not in resolved_candidate.parents:
        raise AccountPoolError("account storage path escapes vault root")
    return candidate


def resolve_staging_dir(runtime_root: Path, runtime_type: str, account_id: str, stage_id: str) -> Path:
    """Resolve an isolated per-account staging directory strictly inside ``<runtime_root>/.local``."""
    if runtime_type not in SUPPORTED_RUNTIMES:
        raise AccountPoolError(f"unsupported runtime for staging: {runtime_type!r}")
    if not isinstance(account_id, str) or not _ACCOUNT_ID_RE.fullmatch(account_id):
        raise AccountPoolError("invalid account id for staging")
    if not isinstance(stage_id, str) or not _STAGE_ID_RE.fullmatch(stage_id):
        raise AccountPoolError("invalid stage id for staging")
    local_root = normalize_vault_root(runtime_root) / ".local"
    base = local_root / runtime_type / "pool-staging"
    candidate = base / account_id / stage_id
    resolved_base = Path(os.path.realpath(base))
    resolved_candidate = Path(os.path.realpath(candidate))
    if resolved_base not in resolved_candidate.parents:
        raise AccountPoolError("staging directory escapes runtime root")
    return candidate


def _prune_idle_staging(base_dir: Path, now: float | None = None) -> None:
    """Best-effort cleanup of stale per-run staging directories older than ``STAGING_IDLE_SEC``."""
    if not base_dir.is_dir() or base_dir.is_symlink():
        return
    cutoff = (time.time() if now is None else now) - STAGING_IDLE_SEC
    try:
        for acct_dir in base_dir.iterdir():
            if not acct_dir.is_dir() or acct_dir.is_symlink():
                continue
            for stage_dir in acct_dir.iterdir():
                if not stage_dir.is_dir() or stage_dir.is_symlink():
                    continue
                try:
                    newest = max([stage_dir.stat().st_mtime, *(p.lstat().st_mtime for p in stage_dir.rglob("*"))])
                except OSError:
                    continue
                if newest < cutoff:
                    shutil.rmtree(stage_dir, ignore_errors=True)
    except OSError:
        return


def _ensure_private_dir(path: Path) -> None:
    if path.is_symlink():
        raise AccountPoolError("refusing symlinked credential directory")
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)


def _atomic_write_private(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` (0o600) via an ``O_NOFOLLOW`` temp file + ``os.replace``."""
    _ensure_private_dir(path.parent)
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    tmp = path.parent / f".{path.name}.{os.getpid()}-{uuid.uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(tmp, flags, 0o600)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_bounded_regular(path: Path, max_bytes: int = MAX_CREDENTIAL_BYTES) -> bytes | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not os.path.isfile(path) or st.st_size <= 0 or st.st_size > max_bytes:
            return None
        raw = os.read(fd, max_bytes + 1)
        if not raw or len(raw) > max_bytes:
            return None
        return raw
    finally:
        os.close(fd)


# --- Credential decoding & parsing ---


def decode_keyring_value(raw: str) -> str:
    """Decode Go keyring encodings (``go-keyring-base64:`` / ``go-keyring-encoded:``)."""
    if len(raw.encode("utf-8", errors="ignore")) > MAX_CREDENTIAL_BYTES:
        raise AccountPoolError("credential exceeds maximum allowed size")
    trimmed = raw.strip()
    if trimmed.startswith("go-keyring-base64:"):
        encoded = trimmed[len("go-keyring-base64:"):]
        if not encoded:
            raise AccountPoolError("empty base64 credential")
        try:
            decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
        except Exception as exc:
            raise AccountPoolError("invalid base64 keyring credential") from exc
        return decoded
    if trimmed.startswith("go-keyring-encoded:"):
        encoded = trimmed[len("go-keyring-encoded:"):]
        if not _HEX_RE.fullmatch(encoded):
            raise AccountPoolError("invalid hex keyring credential")
        try:
            return bytes.fromhex(encoded).decode("utf-8")
        except Exception as exc:
            raise AccountPoolError("invalid hex UTF-8 keyring credential") from exc
    return trimmed


def _parse_iso_expiry(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.startswith("0001-01-01"):
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None


def _decode_jwt_claims(token: Any) -> dict[str, Any]:
    if not isinstance(token, str):
        return {}
    parts = token.split(".")
    if len(parts) != 3 or not parts[1]:
        return {}
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        decoded = base64.urlsafe_b64decode(payload.encode("ascii")).decode("utf-8")
        data = json.loads(decoded)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_agy_credential(raw_text: str) -> ParsedAgyCredential:
    """Validate and extract non-secret metadata from an Agy OAuth credential JSON."""
    decoded = decode_keyring_value(raw_text)
    if len(decoded.encode("utf-8")) > MAX_CREDENTIAL_BYTES:
        raise AccountPoolError("agy credential exceeds 64 KiB limit")
    try:
        payload = json.loads(decoded)
    except ValueError as exc:
        raise AccountPoolError("agy credential is not valid JSON") from exc
    if not isinstance(payload, Mapping):
        raise AccountPoolError("agy credential must be a JSON object")

    legacy_flat = (
        "token" not in payload
        and "auth_method" not in payload
        and payload.get("unified") is not True
    )
    token_obj = payload if legacy_flat else payload.get("token")
    if not isinstance(token_obj, Mapping):
        raise AccountPoolError("agy credential is missing token object")
    access_token = token_obj.get("access_token")
    if not isinstance(access_token, str) or not access_token.strip():
        raise AccountPoolError("agy credential is missing access_token")
    refresh_raw = token_obj.get("refresh_token")
    refresh_token = refresh_raw.strip() if isinstance(refresh_raw, str) and refresh_raw.strip() else None
    auth_method = payload.get("auth_method") if isinstance(payload.get("auth_method"), str) else ""
    unified = payload.get("unified") is True
    auth_slot = "unified" if unified else "legacy"
    expiry = _parse_iso_expiry(token_obj.get("expiry"))

    extra_obj = token_obj.get("extra") if isinstance(token_obj.get("extra"), Mapping) else {}
    id_token = payload.get("id_token") or token_obj.get("id_token") or extra_obj.get("id_token")
    claims = _decode_jwt_claims(id_token)
    email = ""
    for candidate in (
        claims.get("email"),
        payload.get("id_token_email"),
        token_obj.get("id_token_email"),
        payload.get("email"),
        token_obj.get("email"),
        payload.get("account_email"),
        token_obj.get("account_email"),
        payload.get("user_email"),
        token_obj.get("user_email"),
    ):
        if isinstance(candidate, str) and "@" in candidate and candidate.strip():
            email = candidate.strip()[:320]
            break
    if not email:
        for name_candidate in (claims.get("name"), payload.get("name"), token_obj.get("name")):
            if isinstance(name_candidate, str) and name_candidate.strip():
                email = name_candidate.strip()[:320]
                break

    sub = claims.get("sub") if isinstance(claims.get("sub"), str) and claims.get("sub").strip() else ""
    if sub:
        subject_hash = _sha256_hex(f"agy:google:{sub}")
    elif refresh_token:
        subject_hash = _sha256_hex(f"agy:refresh:{auth_method}:{refresh_token}")
    else:
        subject_hash = _sha256_hex(f"agy:access:{access_token}")

    return ParsedAgyCredential(
        raw_json=decoded,
        auth_slot=auth_slot,
        auth_method=auth_method,
        access_token=access_token,
        refresh_token=refresh_token,
        expiry=expiry,
        email_hint=email,
        subject_hash=subject_hash,
    )


def _parse_epoch_expiry(value: Any) -> datetime | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        if num <= 0:
            return None
        # Heuristic: > 1e12 is milliseconds (Claude expiresAt uses epoch ms).
        if num > 1e12:
            num /= 1000.0
        try:
            return datetime.fromtimestamp(num, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    return _parse_iso_expiry(value)


def parse_claude_credential(raw_text: str) -> ParsedClaudeCredential:
    """Validate and extract non-secret metadata from a Claude Code ``.credentials.json`` payload."""
    if len(raw_text.encode("utf-8")) > MAX_CREDENTIAL_BYTES:
        raise AccountPoolError("claude credential exceeds 64 KiB limit")
    try:
        payload = json.loads(raw_text)
    except ValueError as exc:
        raise AccountPoolError("claude credential is not valid JSON") from exc
    if not isinstance(payload, Mapping):
        raise AccountPoolError("claude credential must be a JSON object")
    oauth = payload.get("claudeAiOauth")
    if not isinstance(oauth, Mapping) or not isinstance(oauth.get("accessToken"), str) or not oauth["accessToken"].strip():
        raise AccountPoolError("claude credential is missing claudeAiOauth.accessToken")
    access_token = oauth["accessToken"].strip()
    refresh_raw = oauth.get("refreshToken")
    refresh_token = refresh_raw.strip() if isinstance(refresh_raw, str) and refresh_raw.strip() else None
    expires_at = _parse_epoch_expiry(oauth.get("expiresAt"))
    email = ""
    for candidate in (oauth.get("email"), payload.get("email")):
        if isinstance(candidate, str) and "@" in candidate:
            email = candidate.strip()[:320]
            break
    grant = refresh_token or access_token
    subject_hash = _sha256_hex(f"claude:{grant}")
    return ParsedClaudeCredential(
        raw_json=raw_text,
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=expires_at,
        email_hint=email,
        subject_hash=subject_hash,
    )


def _parse_claude_credential(raw_text: str) -> tuple[str, str, str]:
    """Validate Claude ``.credentials.json`` and return ``(canonical_json, email_hint, subject_hash)``."""
    parsed = parse_claude_credential(raw_text)
    return parsed.raw_json, parsed.email_hint, parsed.subject_hash


def _select_grok_auth_entry(payload: Mapping[str, Any]) -> tuple[str, Mapping[str, Any]] | None:
    """Select the preferred credential entry from Grok's issuer-keyed ``auth.json`` payload."""
    entries: list[tuple[str, Mapping[str, Any]]] = []
    for key, val in payload.items():
        if isinstance(key, str) and isinstance(val, Mapping):
            token = val.get("key")
            if isinstance(token, str) and token.strip():
                entries.append((key, val))
    if entries:
        for key, val in entries:
            if key.startswith("https://auth.x.ai"):
                return key, val
        for key, val in entries:
            if key != "cursor::session":
                return key, val
        return entries[0]
    direct_key = payload.get("key")
    if isinstance(direct_key, str) and direct_key.strip():
        return "", payload
    return None


def parse_codex_family_credential(runtime_type: str, raw_text: str) -> ParsedCodexFamilyCredential:
    """Validate and extract non-secret metadata from a Codex/Grok ``auth.json`` payload."""
    if len(raw_text.encode("utf-8")) > MAX_CREDENTIAL_BYTES:
        raise AccountPoolError(f"{runtime_type} credential exceeds 64 KiB limit")
    try:
        payload = json.loads(raw_text)
    except ValueError as exc:
        raise AccountPoolError(f"{runtime_type} credential is not valid JSON") from exc
    if not isinstance(payload, Mapping):
        raise AccountPoolError(f"{runtime_type} credential must be a JSON object")

    if runtime_type == "grok":
        selected = _select_grok_auth_entry(payload)
        if selected is not None:
            _, entry = selected
            access_token = str(entry["key"]).strip()
            id_claims = _decode_jwt_claims(entry.get("id_token"))
            access_claims = _decode_jwt_claims(access_token)
            email = ""
            for cand in (entry.get("email"), id_claims.get("email"), access_claims.get("email")):
                if isinstance(cand, str) and cand.strip():
                    email = cand.strip()
                    break
            sub = ""
            for cand in (
                entry.get("user_id"),
                entry.get("principal_id"),
                entry.get("sub"),
                id_claims.get("sub"),
                access_claims.get("sub"),
            ):
                if isinstance(cand, str) and cand.strip():
                    sub = cand.strip()
                    break
            account_claim = ""
            for cand in (
                entry.get("principal_id"),
                entry.get("user_id"),
                entry.get("account_id"),
                entry.get("team_id"),
            ):
                if isinstance(cand, str) and cand.strip():
                    account_claim = cand.strip()
                    break
            refresh_raw = entry.get("refresh_token")
            refresh_token = refresh_raw.strip() if isinstance(refresh_raw, str) and refresh_raw.strip() else None
            expiry = (
                _parse_epoch_expiry(entry.get("expires_at"))
                or _parse_epoch_expiry(entry.get("expiry"))
                or _parse_epoch_expiry(access_claims.get("exp"))
                or _parse_epoch_expiry(id_claims.get("exp"))
            )
            last_refresh = _parse_iso_expiry(entry.get("last_refresh") or payload.get("last_refresh"))
            key_material = sub or account_claim or email or refresh_token or access_token
            subject_hash = _sha256_hex(f"{runtime_type}:{key_material}")
            return ParsedCodexFamilyCredential(
                runtime_type=runtime_type,
                raw_json=raw_text,
                access_token=access_token,
                refresh_token=refresh_token,
                account_claim=account_claim,
                sub=sub,
                email_hint=email[:320],
                expiry=expiry,
                last_refresh=last_refresh,
                subject_hash=subject_hash,
            )

    tokens = payload.get("tokens")
    token_map = tokens if isinstance(tokens, Mapping) else payload
    access = token_map.get("access_token") or payload.get("OPENAI_API_KEY")
    if not isinstance(access, str) or not access.strip():
        raise AccountPoolError(f"{runtime_type} auth.json is missing access_token")
    access_token = access.strip()
    id_claims = _decode_jwt_claims(token_map.get("id_token"))
    access_claims = _decode_jwt_claims(access_token)
    email = id_claims.get("email", "") if isinstance(id_claims.get("email"), str) else ""
    if not email and isinstance(access_claims.get("email"), str):
        email = access_claims["email"]
    sub = id_claims.get("sub", "") if isinstance(id_claims.get("sub"), str) else ""
    if not sub and isinstance(access_claims.get("sub"), str):
        sub = access_claims["sub"]
    account_claim = token_map.get("account_id") if isinstance(token_map.get("account_id"), str) else ""
    refresh_raw = token_map.get("refresh_token")
    refresh_token = refresh_raw.strip() if isinstance(refresh_raw, str) and refresh_raw.strip() else None
    expiry = (
        _parse_epoch_expiry(token_map.get("expires_at"))
        or _parse_epoch_expiry(token_map.get("expiry"))
        or _parse_epoch_expiry(access_claims.get("exp"))
        or _parse_epoch_expiry(id_claims.get("exp"))
    )
    last_refresh = _parse_iso_expiry(payload.get("last_refresh") or token_map.get("last_refresh"))
    key_material = account_claim or sub or refresh_token or access_token
    subject_hash = _sha256_hex(f"{runtime_type}:{key_material}")
    return ParsedCodexFamilyCredential(
        runtime_type=runtime_type,
        raw_json=raw_text,
        access_token=access_token,
        refresh_token=refresh_token,
        account_claim=account_claim.strip(),
        sub=sub.strip(),
        email_hint=email.strip()[:320],
        expiry=expiry,
        last_refresh=last_refresh,
        subject_hash=subject_hash,
    )


def _parse_codex_family_credential(runtime_type: str, raw_text: str) -> tuple[str, str, str]:
    """Validate Codex/Grok ``auth.json`` and return ``(canonical_json, email_hint, subject_hash)``."""
    parsed = parse_codex_family_credential(runtime_type, raw_text)
    return parsed.raw_json, parsed.email_hint, parsed.subject_hash


# --- Host credential readers (read-only, non-hanging) ---


def _macos_keychain_unlocked() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        proc = subprocess.run(
            ["/usr/bin/osascript", "-l", "JavaScript", "-e", _KEYCHAIN_UNLOCK_JXA],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )
        return proc.returncode == 0 and proc.stdout.strip() == "unlocked"
    except (OSError, subprocess.TimeoutExpired):
        return False


def _read_macos_keychain_password(service: str, account: str | None = None) -> str | None:
    if sys.platform != "darwin":
        return None
    check_cmd = ["/usr/bin/security", "find-generic-password", "-s", service]
    if account:
        check_cmd.extend(["-a", account])
    try:
        probe = subprocess.run(
            check_cmd,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if probe.returncode != 0:
        return None
    if not _macos_keychain_unlocked():
        raise AccountPoolError("macOS Login Keychain is locked; unlock it before importing the host login")
    read_cmd = [*check_cmd, "-w"]
    try:
        secret = subprocess.run(
            read_cmd,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise AccountPoolError("macOS Keychain read timed out; approve Keychain access or import via CLI") from exc
    except OSError as exc:
        raise AccountPoolError("could not access macOS Keychain") from exc
    if secret.returncode != 0 or not secret.stdout.strip():
        return None
    return secret.stdout.strip()


def _read_host_agy_credential(operator_home: Path) -> tuple[ParsedAgyCredential, bytes, str]:
    """Read the host machine's currently active Agy OAuth login without mutating it."""
    gemini_dir = operator_home / ".gemini"
    cli_dir = gemini_dir / "antigravity-cli"
    desktop_unified = (gemini_dir / AGY_DESKTOP_UNIFIED_SESSION_FILE).exists()
    file_unified = (cli_dir / AGY_UNIFIED_SESSION_FILE).exists()
    slot_order = ("unified", "legacy") if (desktop_unified or file_unified) else ("legacy", "unified")

    install_bytes = _read_bounded_regular(cli_dir / AGY_INSTALLATION_ID_FILE, MAX_INSTALLATION_ID_BYTES)
    if not install_bytes:
        install_bytes = (str(uuid.uuid4()) + "\n").encode("utf-8")

    # 1. File-mode token takes precedence when present as a regular file for the active slot.
    for slot in slot_order:
        file_path = cli_dir / agy_token_filename(slot)
        raw_bytes = _read_bounded_regular(file_path, MAX_CREDENTIAL_BYTES)
        if raw_bytes:
            parsed = parse_agy_credential(raw_bytes.decode("utf-8"))
            return parsed, install_bytes, f"file:{slot}"

    # 2. macOS Login Keychain (service="gemini", account="antigravity[-unified]").
    if sys.platform == "darwin":
        for slot in slot_order:
            acct = "antigravity-unified" if slot == "unified" else "antigravity"
            raw = _read_macos_keychain_password("gemini", acct)
            if raw:
                parsed = parse_agy_credential(raw)
                return parsed, install_bytes, f"keychain:{slot}"

    raise AccountPoolError(
        "no host Agy OAuth login found; run `agy login` or `looper provider-pool login --provider prov-agy-login`"
    )


def _read_host_claude_credential(operator_home: Path) -> tuple[str, str, str, str]:
    cred_path = operator_home / ".claude" / CLAUDE_CREDENTIALS_FILE
    raw_bytes = _read_bounded_regular(cred_path, MAX_CREDENTIAL_BYTES)
    if raw_bytes:
        canonical, email, subject_hash = _parse_claude_credential(raw_bytes.decode("utf-8"))
        return canonical, email, subject_hash, "file"
    if sys.platform == "darwin":
        raw = _read_macos_keychain_password("Claude Code-credentials")
        if raw:
            canonical, email, subject_hash = _parse_claude_credential(raw)
            return canonical, email, subject_hash, "keychain"
    raise AccountPoolError("no host Claude Code OAuth credentials found")


def _read_host_codex_family_credential(runtime_type: str) -> tuple[str, str, str, str]:
    if runtime_type == "codex":
        from .runtimes import codex_login

        target = codex_login.login_file()
    else:
        from .runtimes import grok_login

        target = grok_login.login_file()
    raw_bytes = _read_bounded_regular(target, MAX_CREDENTIAL_BYTES)
    if not raw_bytes:
        raise AccountPoolError(f"no host {runtime_type} auth.json found")
    canonical, email, subject_hash = _parse_codex_family_credential(runtime_type, raw_bytes.decode("utf-8"))
    return canonical, email, subject_hash, "file"


# --- Per-run staging & CAS token refresh write-back (Agy) ---


def stage_agy_gemini_dir(gemini_dir: Path, account_dir: Path, auth_slot: str) -> None:
    """Atomically copy (never symlink) the pooled Agy account token into ``<gemini_dir>/antigravity-cli/``."""
    cli_dir = gemini_dir / "antigravity-cli"
    if cli_dir.is_symlink() or (cli_dir.exists() and not cli_dir.is_dir()):
        cli_dir.unlink()
    _ensure_private_dir(cli_dir)

    # Sweep any stale temp or opposite-slot artifacts/symlinks first.
    token_name = agy_token_filename(auth_slot)
    src_token = account_dir / token_name
    token_bytes = _read_bounded_regular(src_token, MAX_CREDENTIAL_BYTES)
    if not token_bytes:
        raise AccountPoolError(f"pooled Agy credential file is missing for slot {auth_slot}")

    for existing in list(cli_dir.iterdir()):
        if existing.name in AGY_LOGIN_ARTIFACTS or AGY_TEMP_RE.match(existing.name):
            if existing.name != token_name:
                if existing.is_dir() and not existing.is_symlink():
                    shutil.rmtree(existing, ignore_errors=True)
                else:
                    existing.unlink(missing_ok=True)
        elif existing.name == token_name and existing.is_symlink():
            existing.unlink(missing_ok=True)

    _atomic_write_private(cli_dir / token_name, token_bytes)

    flag_path = cli_dir / AGY_UNIFIED_SESSION_FILE
    if auth_slot == "unified":
        _atomic_write_private(flag_path, b"")
    elif flag_path.exists() or flag_path.is_symlink():
        flag_path.unlink(missing_ok=True)

    install_bytes = _read_bounded_regular(account_dir / AGY_INSTALLATION_ID_FILE, MAX_INSTALLATION_ID_BYTES)
    if install_bytes:
        _atomic_write_private(cli_dir / AGY_INSTALLATION_ID_FILE, install_bytes)


def _should_accept_refreshed_agy(current: ParsedAgyCredential, candidate: ParsedAgyCredential) -> bool:
    if candidate.raw_json == current.raw_json:
        return False
    if candidate.auth_slot != current.auth_slot or candidate.auth_method != current.auth_method:
        return False
    if current.refresh_token and not candidate.refresh_token:
        return False
    if current.subject_hash and candidate.subject_hash and candidate.subject_hash != current.subject_hash:
        return False
    has_identity_match = bool(
        current.subject_hash and candidate.subject_hash and candidate.subject_hash == current.subject_hash
    )
    if current.refresh_token and candidate.refresh_token != current.refresh_token and not has_identity_match:
        return False
    if current.expiry is not None and candidate.expiry is not None and candidate.expiry < current.expiry:
        return False
    return candidate.access_token != current.access_token or (
        candidate.expiry is not None and (current.expiry is None or candidate.expiry > current.expiry)
    )


def sync_refreshed_agy_token_sync(
    gemini_dir: Path,
    *,
    auth_slot: str,
    storage_relpath: str,
    runtime_root: Path | None = None,
) -> bool:
    """Synchronous CAS write-back for Agy tokens (safe to invoke from resident turn completion hooks)."""
    root = runtime_root if runtime_root is not None else instructions.runtime_root()
    account_dir = resolve_account_dir(root, storage_relpath)
    token_name = agy_token_filename(auth_slot)
    staged_bytes = _read_bounded_regular(gemini_dir / "antigravity-cli" / token_name, MAX_CREDENTIAL_BYTES)
    vault_bytes = _read_bounded_regular(account_dir / token_name, MAX_CREDENTIAL_BYTES)
    if not staged_bytes or not vault_bytes:
        return False
    try:
        current = parse_agy_credential(vault_bytes.decode("utf-8"))
        candidate = parse_agy_credential(staged_bytes.decode("utf-8"))
    except (AccountPoolError, UnicodeDecodeError):
        return False
    if not _should_accept_refreshed_agy(current, candidate):
        return False
    _atomic_write_private(account_dir / token_name, staged_bytes)
    return True


async def sync_refreshed_agy_token(
    gemini_dir: Path,
    account_id: str,
    *,
    auth_slot: str,
    storage_relpath: str,
    runtime_root: Path | None = None,
) -> bool:
    """CAS-write a refreshed Agy OAuth token from a run/probe dir back to the account vault."""
    root = runtime_root if runtime_root is not None else instructions.runtime_root()
    async with _refresh_lock(account_id):
        return await asyncio.to_thread(
            sync_refreshed_agy_token_sync,
            gemini_dir,
            auth_slot=auth_slot,
            storage_relpath=storage_relpath,
            runtime_root=root,
        )


# --- Per-run staging & CAS token refresh write-back (Claude Code, Codex, Grok) ---


def stage_claude_config_dir(
    staging_dir: Path,
    account_dir: Path,
    *,
    allow_missing: bool = False,
) -> Path:
    """Atomically copy (never symlink) the pooled Claude ``.credentials.json`` into an isolated ``CLAUDE_CONFIG_DIR``."""
    if staging_dir.is_symlink() or (staging_dir.exists() and not staging_dir.is_dir()):
        staging_dir.unlink()
    _ensure_private_dir(staging_dir)
    _prune_idle_staging(staging_dir.parent.parent)

    dst = staging_dir / CLAUDE_CREDENTIALS_FILE
    if dst.is_symlink():
        dst.unlink(missing_ok=True)
    src = account_dir / CLAUDE_CREDENTIALS_FILE
    cred_bytes = _read_bounded_regular(src, MAX_CREDENTIAL_BYTES)
    if not cred_bytes:
        if allow_missing:
            return staging_dir
        raise AccountPoolError("pooled Claude Code credential file is missing")
    existing = _read_bounded_regular(dst, MAX_CREDENTIAL_BYTES)
    if existing is None:
        _atomic_write_private(dst, cred_bytes)
    else:
        # Refresh staged copy only if vault holds a newer credential; never overwrite an in-flight newer refresh.
        try:
            cur_staged = parse_claude_credential(existing.decode("utf-8"))
            vault_cred = parse_claude_credential(cred_bytes.decode("utf-8"))
            if _should_accept_refreshed_claude(cur_staged, vault_cred):
                _atomic_write_private(dst, cred_bytes)
        except (AccountPoolError, UnicodeDecodeError):
            _atomic_write_private(dst, cred_bytes)
    return staging_dir


def _should_accept_refreshed_claude(
    current: ParsedClaudeCredential,
    candidate: ParsedClaudeCredential,
) -> bool:
    if candidate.raw_json == current.raw_json:
        return False
    if current.email_hint and candidate.email_hint and candidate.email_hint != current.email_hint:
        return False
    if current.refresh_token and not candidate.refresh_token:
        return False
    if current.expires_at is not None and candidate.expires_at is None:
        return False
    if current.expires_at is not None and candidate.expires_at is not None and candidate.expires_at < current.expires_at:
        return False
    if current.refresh_token and candidate.refresh_token != current.refresh_token:
        # Allow refresh-token rotation only when expiry strictly advances (same account, newer grant).
        return candidate.expires_at is not None and (
            current.expires_at is None or candidate.expires_at > current.expires_at
        )
    return candidate.access_token != current.access_token or (
        candidate.expires_at is not None and (current.expires_at is None or candidate.expires_at > current.expires_at)
    )


async def sync_refreshed_claude_token(
    staging_dir: Path,
    account_id: str,
    *,
    storage_relpath: str,
    runtime_root: Path | None = None,
) -> bool:
    """CAS-write a refreshed Claude Code ``.credentials.json`` from an isolated staging dir back to its vault slot."""
    root = runtime_root if runtime_root is not None else instructions.runtime_root()
    async with _refresh_lock(account_id):
        def _sync() -> bool:
            account_dir = resolve_account_dir(root, storage_relpath)
            staged_bytes = _read_bounded_regular(staging_dir / CLAUDE_CREDENTIALS_FILE, MAX_CREDENTIAL_BYTES)
            vault_bytes = _read_bounded_regular(account_dir / CLAUDE_CREDENTIALS_FILE, MAX_CREDENTIAL_BYTES)
            if not staged_bytes or not vault_bytes:
                return False
            try:
                current = parse_claude_credential(vault_bytes.decode("utf-8"))
                candidate = parse_claude_credential(staged_bytes.decode("utf-8"))
            except (AccountPoolError, UnicodeDecodeError):
                return False
            if not _should_accept_refreshed_claude(current, candidate):
                return False
            _atomic_write_private(account_dir / CLAUDE_CREDENTIALS_FILE, staged_bytes)
            return True

        return await asyncio.to_thread(_sync)


def stage_codex_family_home(
    staging_dir: Path,
    account_dir: Path,
    runtime_type: str,
    *,
    allow_missing: bool = False,
) -> Path:
    """Atomically copy (never symlink) the pooled Codex/Grok ``auth.json`` into an isolated home directory."""
    if runtime_type not in ("codex", "grok"):
        raise AccountPoolError(f"unsupported codex-family runtime: {runtime_type!r}")
    if staging_dir.is_symlink() or (staging_dir.exists() and not staging_dir.is_dir()):
        staging_dir.unlink()
    _ensure_private_dir(staging_dir)

    filename = CODEX_CREDENTIALS_FILE if runtime_type == "codex" else GROK_CREDENTIALS_FILE
    dst = staging_dir / filename
    if dst.is_symlink():
        dst.unlink(missing_ok=True)
    src = account_dir / filename
    cred_bytes = _read_bounded_regular(src, MAX_CREDENTIAL_BYTES)
    if not cred_bytes:
        if allow_missing:
            return staging_dir
        raise AccountPoolError(f"pooled {runtime_type} credential file is missing")
    _atomic_write_private(dst, cred_bytes)
    _atomic_write_private(staging_dir / ".looper-pooled-account", b"pooled\n")
    return staging_dir


def _should_accept_refreshed_codex_family(
    current: ParsedCodexFamilyCredential,
    candidate: ParsedCodexFamilyCredential,
) -> bool:
    if candidate.raw_json == current.raw_json:
        return False
    if current.account_claim and candidate.account_claim and candidate.account_claim != current.account_claim:
        return False
    if current.sub and candidate.sub and candidate.sub != current.sub:
        return False
    if current.email_hint and candidate.email_hint and candidate.email_hint != current.email_hint:
        return False
    if current.refresh_token and not candidate.refresh_token:
        return False
    if current.expiry is not None and candidate.expiry is not None and candidate.expiry < current.expiry:
        return False
    if (
        current.last_refresh is not None
        and candidate.last_refresh is not None
        and candidate.last_refresh < current.last_refresh
    ):
        return False
    has_identity_match = bool(
        (current.account_claim and candidate.account_claim == current.account_claim)
        or (current.sub and candidate.sub == current.sub)
        or (current.email_hint and candidate.email_hint == current.email_hint)
    )
    if current.refresh_token and candidate.refresh_token != current.refresh_token and not has_identity_match:
        return False
    advanced_expiry = candidate.expiry is not None and (current.expiry is None or candidate.expiry > current.expiry)
    advanced_refresh = candidate.last_refresh is not None and (
        current.last_refresh is None or candidate.last_refresh > current.last_refresh
    )
    return candidate.access_token != current.access_token or advanced_expiry or advanced_refresh


async def sync_refreshed_codex_family_token(
    staging_dir: Path,
    account_id: str,
    *,
    runtime_type: str,
    storage_relpath: str,
    runtime_root: Path | None = None,
) -> bool:
    """CAS-write a refreshed Codex/Grok ``auth.json`` from an isolated home back to its own vault slot."""
    if runtime_type not in ("codex", "grok"):
        raise AccountPoolError(f"unsupported codex-family runtime: {runtime_type!r}")
    root = runtime_root if runtime_root is not None else instructions.runtime_root()
    filename = CODEX_CREDENTIALS_FILE if runtime_type == "codex" else GROK_CREDENTIALS_FILE
    async with _refresh_lock(account_id):
        def _sync() -> bool:
            account_dir = resolve_account_dir(root, storage_relpath)
            staged_bytes = _read_bounded_regular(staging_dir / filename, MAX_CREDENTIAL_BYTES)
            vault_bytes = _read_bounded_regular(account_dir / filename, MAX_CREDENTIAL_BYTES)
            if not staged_bytes or not vault_bytes:
                return False
            try:
                current = parse_codex_family_credential(runtime_type, vault_bytes.decode("utf-8"))
                candidate = parse_codex_family_credential(runtime_type, staged_bytes.decode("utf-8"))
            except (AccountPoolError, UnicodeDecodeError):
                return False
            if not _should_accept_refreshed_codex_family(current, candidate):
                return False
            _atomic_write_private(account_dir / filename, staged_bytes)
            return True

        return await asyncio.to_thread(_sync)


# --- Account enrollment & management ---


async def _resolve_oauth_provider(provider_id: str) -> tuple[dict[str, Any], str]:
    provider = await db_registry.get_provider(provider_id)
    if provider is None:
        raise AccountPoolError(f"provider {provider_id!r} not found")
    if provider.get("auth") != "oauth":
        raise AccountPoolError(f"provider {provider_id!r} is not an OAuth provider")
    runtime_type = provider.get("oauth_runtime_type") or ""
    if runtime_type not in SUPPORTED_RUNTIMES:
        raise AccountPoolError(f"runtime {runtime_type!r} does not support login pooling")
    return provider, runtime_type


async def _next_auto_account_label(provider_id: str, runtime_type: str) -> str:
    prefix = "AGY Account" if runtime_type == "agy" else f"{runtime_type} Account"
    try:
        existing_rows = await db_pool.list_accounts(provider_id)
    except Exception:
        existing_rows = []
    existing_labels = {str(r.get("label") or "") for r in existing_rows}
    number = len(existing_rows) + 1
    while f"{prefix} #{number}" in existing_labels:
        number += 1
    return f"{prefix} #{number}"


async def _upsert_account_vault(
    *,
    provider_id: str,
    runtime_type: str,
    label: str,
    priority: int,
    auth_slot: str,
    email_hint: str,
    subject_hash: str,
    files: Mapping[str, bytes],
    runtime_root: Path,
) -> dict[str, Any]:
    explicit_label = label.strip() if isinstance(label, str) else ""
    existing = await db_pool.find_by_subject(provider_id, subject_hash) if subject_hash else None
    if existing is not None:
        account_id = existing["account_id"]
        storage_relpath = existing["storage_relpath"]
        account_dir = resolve_account_dir(runtime_root, storage_relpath)
        for name, data in files.items():
            await asyncio.to_thread(_atomic_write_private, account_dir / name, data)
        updated = await db_pool.update_account(
            account_id,
            label=explicit_label or existing["label"] or email_hint,
            priority=priority,
            status="active",
            email_hint=email_hint or existing["email_hint"],
            auth_slot=auth_slot,
            last_error="",
        )
        assert updated is not None
        return updated

    account_id = f"acct_{uuid.uuid4().hex[:12]}"
    storage_relpath = f"{runtime_type}/{account_id}"
    account_dir = resolve_account_dir(runtime_root, storage_relpath)
    await asyncio.to_thread(_ensure_private_dir, account_dir)
    for name, data in files.items():
        await asyncio.to_thread(_atomic_write_private, account_dir / name, data)

    if explicit_label:
        effective_label = explicit_label
    elif email_hint and email_hint.strip():
        effective_label = email_hint.strip()
    else:
        effective_label = await _next_auto_account_label(provider_id, runtime_type)
    return await db_pool.insert_account(
        account_id=account_id,
        provider_id=provider_id,
        runtime_type=runtime_type,
        label=effective_label[:120],
        storage_relpath=storage_relpath,
        email_hint=email_hint,
        subject_hash=subject_hash,
        auth_slot=auth_slot,
        status="active",
        priority=priority,
    )


async def import_host_credential(
    provider_id: str,
    *,
    label: str | None = None,
    priority: int = 100,
    runtime_root: Path | None = None,
    operator_home: Path | None = None,
) -> tuple[dict[str, Any], str]:
    """Import the host machine's currently signed-in OAuth credential into the pool."""
    root = runtime_root if runtime_root is not None else instructions.runtime_root()
    home = operator_home if operator_home is not None else Path.home()
    _, runtime_type = await _resolve_oauth_provider(provider_id)

    if runtime_type == "agy":
        parsed, install_bytes, source = await asyncio.to_thread(_read_host_agy_credential, home)
        files = {
            agy_token_filename(parsed.auth_slot): parsed.raw_json.encode("utf-8"),
            AGY_INSTALLATION_ID_FILE: install_bytes,
        }
        if parsed.auth_slot == "unified":
            files[AGY_UNIFIED_SESSION_FILE] = b""
        row = await _upsert_account_vault(
            provider_id=provider_id,
            runtime_type=runtime_type,
            label=(label or "").strip(),
            priority=priority,
            auth_slot=parsed.auth_slot,
            email_hint=parsed.email_hint,
            subject_hash=parsed.subject_hash,
            files=files,
            runtime_root=root,
        )
        return row, source

    if runtime_type == "claude-code":
        canonical, email, subject_hash, source = await asyncio.to_thread(_read_host_claude_credential, home)
        row = await _upsert_account_vault(
            provider_id=provider_id,
            runtime_type=runtime_type,
            label=(label or "").strip() or email or "Claude host login",
            priority=priority,
            auth_slot="default",
            email_hint=email,
            subject_hash=subject_hash,
            files={CLAUDE_CREDENTIALS_FILE: canonical.encode("utf-8")},
            runtime_root=root,
        )
        return row, source

    canonical, email, subject_hash, source = await asyncio.to_thread(
        _read_host_codex_family_credential, runtime_type
    )
    filename = CODEX_CREDENTIALS_FILE if runtime_type == "codex" else GROK_CREDENTIALS_FILE
    row = await _upsert_account_vault(
        provider_id=provider_id,
        runtime_type=runtime_type,
        label=(label or "").strip() or email or f"{runtime_type} host login",
        priority=priority,
        auth_slot="default",
        email_hint=email,
        subject_hash=subject_hash,
        files={filename: canonical.encode("utf-8")},
        runtime_root=root,
    )
    return row, source


async def import_raw_credential(
    provider_id: str,
    credential_json: str,
    *,
    label: str = "",
    priority: int = 100,
    runtime_root: Path | None = None,
    operator_home: Path | None = None,
) -> dict[str, Any]:
    """Enroll a pooled account from an explicit ``writeOnly`` credential JSON string."""
    root = runtime_root if runtime_root is not None else instructions.runtime_root()
    home = operator_home if operator_home is not None else Path.home()
    _, runtime_type = await _resolve_oauth_provider(provider_id)

    if runtime_type == "agy":
        parsed = parse_agy_credential(credential_json)
        install_bytes = _read_bounded_regular(
            home / ".gemini" / "antigravity-cli" / AGY_INSTALLATION_ID_FILE, MAX_INSTALLATION_ID_BYTES
        ) or (str(uuid.uuid4()) + "\n").encode("utf-8")
        files = {
            agy_token_filename(parsed.auth_slot): parsed.raw_json.encode("utf-8"),
            AGY_INSTALLATION_ID_FILE: install_bytes,
        }
        if parsed.auth_slot == "unified":
            files[AGY_UNIFIED_SESSION_FILE] = b""
        return await _upsert_account_vault(
            provider_id=provider_id,
            runtime_type=runtime_type,
            label=label,
            priority=priority,
            auth_slot=parsed.auth_slot,
            email_hint=parsed.email_hint,
            subject_hash=parsed.subject_hash,
            files=files,
            runtime_root=root,
        )

    if runtime_type == "claude-code":
        canonical, email, subject_hash = _parse_claude_credential(credential_json)
        return await _upsert_account_vault(
            provider_id=provider_id,
            runtime_type=runtime_type,
            label=label,
            priority=priority,
            auth_slot="default",
            email_hint=email,
            subject_hash=subject_hash,
            files={CLAUDE_CREDENTIALS_FILE: canonical.encode("utf-8")},
            runtime_root=root,
        )

    canonical, email, subject_hash = _parse_codex_family_credential(runtime_type, credential_json)
    filename = CODEX_CREDENTIALS_FILE if runtime_type == "codex" else GROK_CREDENTIALS_FILE
    return await _upsert_account_vault(
        provider_id=provider_id,
        runtime_type=runtime_type,
        label=label,
        priority=priority,
        auth_slot="default",
        email_hint=email,
        subject_hash=subject_hash,
        files={filename: canonical.encode("utf-8")},
        runtime_root=root,
    )


async def remove_account(account_id: str, *, runtime_root: Path | None = None) -> dict[str, Any]:
    """Delete a pooled account row, prune dangling bindings/pins, and wipe its private credential directory."""
    root = runtime_root if runtime_root is not None else instructions.runtime_root()
    deleted = await db_pool.delete_account(account_id)
    if deleted is None:
        raise AccountPoolError(f"pool account {account_id!r} not found")
    await _prune_bindings_for_account(account_id)
    try:
        account_dir = resolve_account_dir(root, deleted["storage_relpath"])
        await asyncio.to_thread(shutil.rmtree, account_dir, True)
    except AccountPoolError:
        pass
    return deleted


def _is_cmux_shim(path: str) -> bool:
    return "/cmux.app/" in path.replace("\\", "/").lower()


def _find_on_path_excluding_cmux(binary: str) -> str | None:
    path_env = os.environ.get("PATH", "")
    for directory in path_env.split(os.pathsep):
        if not directory:
            continue
        candidate = Path(directory) / binary
        try:
            if candidate.is_file() and os.access(candidate, os.X_OK) and not _is_cmux_shim(str(candidate)):
                return str(candidate)
        except OSError:
            continue
    return None


def _fallback_runtime_executable(runtime_type: str) -> str:
    if runtime_type == "agy":
        from .runtimes import agy

        return agy.DEFAULT_EXECUTABLE
    if runtime_type == "claude-code":
        return _find_on_path_excluding_cmux("claude") or "claude"
    found = _find_on_path_excluding_cmux(runtime_type)
    if found:
        return found
    home = Path.home()
    candidates: tuple[Path, ...] = ()
    if runtime_type == "grok":
        candidates = (
            home / ".grok" / "bin" / "grok",
            home / ".local" / "bin" / "grok",
            Path("/opt/homebrew/bin/grok"),
            Path("/usr/local/bin/grok"),
        )
    elif runtime_type == "codex":
        candidates = (
            home / ".local" / "bin" / "codex",
            Path("/opt/homebrew/bin/codex"),
            Path("/usr/local/bin/codex"),
        )
    for cand in candidates:
        try:
            if cand.is_file() and os.access(cand, os.X_OK) and not _is_cmux_shim(str(cand)):
                return str(cand)
        except OSError:
            continue
    return runtime_type


async def _resolve_oauth_executable(runtime_type: str, explicit: str | None = None) -> str:
    cleaned = (explicit or "").strip()
    if cleaned:
        return cleaned
    try:
        runtimes = await db_registry.list_runtimes()
        for rt in runtimes:
            if rt.get("type") == runtime_type and isinstance(rt.get("executable"), str) and rt["executable"].strip():
                exe = rt["executable"].strip()
                if os.path.isabs(exe):
                    if not _is_cmux_shim(exe) and await asyncio.to_thread(os.access, exe, os.X_OK):
                        return exe
                else:
                    found = await asyncio.to_thread(_find_on_path_excluding_cmux, exe)
                    if found:
                        return found
    except Exception:
        pass
    return await asyncio.to_thread(_fallback_runtime_executable, runtime_type)


def _schedule_post_import_poll(account_id: str, runtime_root: Path) -> None:
    try:
        from . import pool_quota

        pool_quota.schedule_poll_account(account_id, runtime_root=runtime_root, force=True)
    except Exception:
        logger.debug("could not schedule post-import quota poll for %s", account_id, exc_info=True)


def run_isolated_cli_login(
    runtime_type: str,
    *,
    executable: str | None = None,
    no_browser: bool = False,
) -> tuple[str, bytes | None]:
    """Run the vendor CLI's login flow in an isolated temp dir without touching host Keychain.

    Returns ``(credential_json, optional_installation_id_bytes)``.
    """
    if runtime_type not in SUPPORTED_RUNTIMES:
        raise AccountPoolError(f"isolated login is unsupported for runtime {runtime_type!r}")
    with tempfile.TemporaryDirectory(prefix=f"looper-pool-login-{runtime_type}-") as td:
        tmp = Path(td)
        os.chmod(tmp, 0o700)
        if runtime_type == "agy":
            from .runtimes import agy

            exe = executable or agy.DEFAULT_EXECUTABLE
            cli_dir = tmp / ".gemini" / "antigravity-cli"
            _ensure_private_dir(cli_dir)
            host_install = _read_bounded_regular(
                Path.home() / ".gemini" / "antigravity-cli" / AGY_INSTALLATION_ID_FILE,
                MAX_INSTALLATION_ID_BYTES,
            ) or (str(uuid.uuid4()) + "\n").encode("utf-8")
            _atomic_write_private(cli_dir / AGY_INSTALLATION_ID_FILE, host_install)
            env = {
                **os.environ,
                "HOME": str(tmp),
                "USERPROFILE": str(tmp),
                "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1",
                "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
            }
            cmd = [exe, "login", *(["--no-browser"] if no_browser else [])]
            proc = subprocess.run(cmd, env=env, cwd=str(tmp), check=False)
            if proc.returncode != 0:
                raise AccountPoolError(f"`agy login` exited with status {proc.returncode}")
            unified_flag = (cli_dir / AGY_UNIFIED_SESSION_FILE).exists()
            order = (AGY_UNIFIED_TOKEN_FILE, AGY_LEGACY_TOKEN_FILE) if unified_flag else (AGY_LEGACY_TOKEN_FILE, AGY_UNIFIED_TOKEN_FILE)
            for fname in order:
                raw = _read_bounded_regular(cli_dir / fname, MAX_CREDENTIAL_BYTES)
                if raw:
                    return raw.decode("utf-8"), host_install
            raise AccountPoolError("agy login finished without creating a token file")

        if runtime_type == "claude-code":
            exe = executable or _fallback_runtime_executable("claude-code")
            env = {**os.environ, "CLAUDE_CONFIG_DIR": str(tmp)}
            proc = subprocess.run([exe, "auth", "login"], env=env, cwd=str(tmp), check=False)
            if proc.returncode != 0:
                raise AccountPoolError(f"`claude auth login` exited with status {proc.returncode}")
            raw = _read_bounded_regular(tmp / CLAUDE_CREDENTIALS_FILE, MAX_CREDENTIAL_BYTES)
            if not raw:
                raise AccountPoolError("claude auth login did not create .credentials.json in isolated dir")
            return raw.decode("utf-8"), None

        if runtime_type == "grok":
            exe = executable or _fallback_runtime_executable("grok")
            env = {k: v for k, v in os.environ.items() if k not in ("XAI_API_KEY", "GROK_CODE_XAI_API_KEY", "GROK_AUTH")}
            env["GROK_HOME"] = str(tmp)
            cmd = [
                exe,
                "login",
                "--device-auth" if no_browser else "--oauth",
                "--leader-socket",
                str(tmp / "leader.sock"),
            ]
            proc = subprocess.run(cmd, env=env, cwd=str(tmp), check=False)
            if proc.returncode != 0:
                raise AccountPoolError(f"`grok login` exited with status {proc.returncode}")
            raw = _read_bounded_regular(tmp / GROK_CREDENTIALS_FILE, MAX_CREDENTIAL_BYTES)
            if not raw:
                raise AccountPoolError("grok login did not create auth.json in isolated home")
            return raw.decode("utf-8"), None

        exe = executable or _fallback_runtime_executable("codex")
        env = {k: v for k, v in os.environ.items() if k not in ("CODEX_API_KEY", "CODEX_ACCESS_TOKEN")}
        env["CODEX_HOME"] = str(tmp)
        cmd = [
            exe,
            "-c",
            'cli_auth_credentials_store="file"',
            "login",
            *(["--device-auth"] if no_browser else []),
        ]
        proc = subprocess.run(cmd, env=env, cwd=str(tmp), check=False)
        if proc.returncode != 0:
            raise AccountPoolError(f"`codex login` exited with status {proc.returncode}")
        raw = _read_bounded_regular(tmp / CODEX_CREDENTIALS_FILE, MAX_CREDENTIAL_BYTES)
        if not raw:
            raise AccountPoolError("codex login did not create auth.json in isolated home")
        return raw.decode("utf-8"), None


# --- Background isolated OAuth login jobs (UI 1-click enrollment) ---


def _strip_ansi(line: str) -> str:
    return _ANSI_ESCAPE_RE.sub("", line)


def _extract_auth_url(line: str) -> str | None:
    cleaned = _strip_ansi(line)
    match = _AUTH_URL_RE.search(cleaned)
    if not match:
        return None
    return match.group(0).rstrip(".,;:!?)]}")


def _extract_loopback_redirect_uri(auth_url: str | None) -> str | None:
    if not auth_url:
        return None
    try:
        parsed = urllib.parse.urlparse(auth_url)
        qs = urllib.parse.parse_qs(parsed.query)
    except ValueError:
        return None
    raw_redirects = qs.get("redirect_uri") or []
    for raw in raw_redirects:
        cand = raw.strip()
        if not cand:
            continue
        try:
            rp = urllib.parse.urlparse(cand)
        except ValueError:
            continue
        host = (rp.hostname or "").lower()
        if rp.scheme == "http" and host in ("127.0.0.1", "localhost") and rp.port is not None and 1024 <= rp.port <= 65535:
            return cand
    return None


def _extract_device_code(line: str, auth_url: str | None = None) -> str | None:
    if auth_url:
        try:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(auth_url).query)
            for val in qs.get("user_code") or ():
                cleaned_val = val.strip().upper()
                if _DEVICE_CODE_RE.fullmatch(cleaned_val):
                    return cleaned_val
        except ValueError:
            pass
    cleaned = _strip_ansi(line).strip()
    if not cleaned or "http://" in cleaned or "https://" in cleaned:
        return None
    if _DEVICE_CODE_RE.fullmatch(cleaned):
        return cleaned
    lowered = cleaned.lower()
    if any(token in lowered for token in ("code", "enter", "device", "one-time")):
        match = _DEVICE_CODE_RE.search(cleaned)
        if match:
            return match.group(1)
    return None


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _build_loopback_replay_url(raw_input: str, expected_redirect_uri: str | None) -> str | None:
    """Validate and normalize a pasted loopback OAuth callback URL (or query string) for local replay.

    Returns ``None`` if ``raw_input`` is not a loopback callback URL/query (so callers may fall back to stdin).
    Raises ``AccountPoolError`` if ``raw_input`` looks like a URL/callback but fails SSRF or port/path checks.
    """
    cleaned = raw_input.strip()
    is_url = cleaned.startswith(("http://", "https://"))
    is_query_only = (
        not is_url
        and expected_redirect_uri is not None
        and (cleaned.startswith("?") or ("code=" in cleaned and "=" in cleaned and " " not in cleaned))
    )
    if not is_url and not is_query_only:
        return None

    if not expected_redirect_uri:
        raise AccountPoolError("oauth login job does not have an active loopback callback listener")
    try:
        expected = urllib.parse.urlparse(expected_redirect_uri)
    except ValueError:
        raise AccountPoolError("oauth login job has an invalid loopback redirect_uri") from None
    expected_host = (expected.hostname or "").lower()
    if (
        expected.scheme != "http"
        or expected_host not in ("127.0.0.1", "localhost")
        or expected.port is None
        or not (1024 <= expected.port <= 65535)
    ):
        raise AccountPoolError("oauth login job redirect_uri is not a valid loopback endpoint")
    expected_path = expected.path or "/"

    if is_query_only:
        query = cleaned.lstrip("?")
        if not query:
            raise AccountPoolError("callback query string must not be empty")
        return urllib.parse.urlunparse(("http", f"127.0.0.1:{expected.port}", expected_path, "", query, ""))

    try:
        parsed = urllib.parse.urlparse(cleaned)
    except ValueError:
        raise AccountPoolError("callback URL is malformed") from None
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "http":
        raise AccountPoolError("callback URL must use http:// on 127.0.0.1 or localhost")
    if parsed.username is not None or parsed.password is not None:
        raise AccountPoolError("callback URL must not contain credentials")
    if host not in ("127.0.0.1", "localhost"):
        raise AccountPoolError("callback URL host must be 127.0.0.1 or localhost")
    if parsed.port is None or not (1024 <= parsed.port <= 65535):
        raise AccountPoolError("callback URL port must be in the unprivileged range 1024-65535")
    parsed_path = parsed.path or "/"
    if parsed.port != expected.port or parsed_path != expected_path:
        raise AccountPoolError(
            f"callback URL does not match active listener port/path (expected :{expected.port}{expected_path})"
        )
    return urllib.parse.urlunparse(("http", f"127.0.0.1:{parsed.port}", parsed_path, "", parsed.query, ""))


def _replay_loopback_callback(replay_url: str) -> int:
    """Deliver a validated loopback OAuth callback directly to 127.0.0.1 bypassing HTTP proxies and redirects."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
    req = urllib.request.Request(replay_url, method="GET")
    try:
        with opener.open(req, timeout=10.0) as resp:
            resp.read(4096)
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        if 200 <= exc.code < 400:
            return int(exc.code)
        raise AccountPoolError(f"local OAuth callback server returned HTTP {exc.code}") from None
    except (urllib.error.URLError, OSError) as exc:
        raise AccountPoolError(f"could not reach local OAuth callback server ({type(exc).__name__})") from None


def _prepare_isolated_oauth_dir(
    runtime_type: str,
    executable: str | None = None,
    *,
    mode: str = "browser",
) -> tuple[Path, list[str], dict[str, str], bytes | None]:
    """Create a mode-0700 isolated temp home and command/env that never touches host Keychain."""
    tmp = Path(tempfile.mkdtemp(prefix=f"looper-pool-oauth-{runtime_type}-"))
    os.chmod(tmp, 0o700)
    if runtime_type == "agy":
        from .runtimes import agy

        exe = executable or agy.DEFAULT_EXECUTABLE
        cli_dir = tmp / ".gemini" / "antigravity-cli"
        _ensure_private_dir(cli_dir)
        host_install = _read_bounded_regular(
            Path.home() / ".gemini" / "antigravity-cli" / AGY_INSTALLATION_ID_FILE,
            MAX_INSTALLATION_ID_BYTES,
        ) or (str(uuid.uuid4()) + "\n").encode("utf-8")
        _atomic_write_private(cli_dir / AGY_INSTALLATION_ID_FILE, host_install)
        env = {
            **os.environ,
            "HOME": str(tmp),
            "USERPROFILE": str(tmp),
            "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1",
            "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
        }
        cmd = [exe, "login", "--no-browser"] if mode == "code" else [exe, "login"]
        return tmp, cmd, env, host_install

    if runtime_type == "claude-code":
        exe = executable or _fallback_runtime_executable("claude-code")
        env = {**os.environ, "CLAUDE_CONFIG_DIR": str(tmp), "BROWSER": "/usr/bin/true"}
        return tmp, [exe, "auth", "login"], env, None

    if runtime_type == "grok":
        exe = executable or _fallback_runtime_executable("grok")
        env = {k: v for k, v in os.environ.items() if k not in ("XAI_API_KEY", "GROK_CODE_XAI_API_KEY", "GROK_AUTH")}
        env["GROK_HOME"] = str(tmp)
        env["BROWSER"] = "/usr/bin/true"
        cmd = [
            exe,
            "login",
            "--device-auth" if mode == "code" else "--oauth",
            "--leader-socket",
            str(tmp / "leader.sock"),
        ]
        return tmp, cmd, env, None

    exe = executable or _fallback_runtime_executable("codex")
    env = {k: v for k, v in os.environ.items() if k not in ("CODEX_API_KEY", "CODEX_ACCESS_TOKEN")}
    env["CODEX_HOME"] = str(tmp)
    env["BROWSER"] = "/usr/bin/true"
    cmd = [
        exe,
        "-c",
        'cli_auth_credentials_store="file"',
        "login",
        *(["--device-auth"] if mode == "code" else []),
    ]
    return tmp, cmd, env, None


def _read_isolated_oauth_result(
    runtime_type: str,
    tmp: Path,
    host_install: bytes | None,
) -> tuple[str, bytes | None]:
    """Read the isolated credential file produced by the background OAuth CLI."""
    if runtime_type == "agy":
        cli_dir = tmp / ".gemini" / "antigravity-cli"
        unified_flag = (cli_dir / AGY_UNIFIED_SESSION_FILE).exists()
        order = (
            (AGY_UNIFIED_TOKEN_FILE, AGY_LEGACY_TOKEN_FILE)
            if unified_flag
            else (AGY_LEGACY_TOKEN_FILE, AGY_UNIFIED_TOKEN_FILE)
        )
        for fname in order:
            raw = _read_bounded_regular(cli_dir / fname, MAX_CREDENTIAL_BYTES)
            if raw:
                return raw.decode("utf-8"), host_install
        raise AccountPoolError("agy login finished without creating a token file")

    if runtime_type == "claude-code":
        raw = _read_bounded_regular(tmp / CLAUDE_CREDENTIALS_FILE, MAX_CREDENTIAL_BYTES)
        if not raw:
            raise AccountPoolError("claude auth login did not create .credentials.json in isolated dir")
        return raw.decode("utf-8"), None

    raw = _read_bounded_regular(tmp / "auth.json", MAX_CREDENTIAL_BYTES)
    if not raw:
        raise AccountPoolError(f"{runtime_type} login did not create auth.json in isolated home")
    return raw.decode("utf-8"), None


def _write_agy_install_file(runtime_root: Path, storage_relpath: str, install_bytes: bytes) -> None:
    acct_dir = resolve_account_dir(runtime_root, storage_relpath)
    _atomic_write_private(acct_dir / AGY_INSTALLATION_ID_FILE, install_bytes)


def _cleanup_isolated_dir(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


def _prune_old_oauth_jobs() -> None:
    now = time.monotonic()
    stale = [
        job_id
        for job_id, job in _oauth_jobs.items()
        if job.finished_at is not None and (now - job.finished_at) > _OAUTH_JOB_TTL_SECONDS
    ]
    for job_id in stale:
        _oauth_jobs.pop(job_id, None)


async def _run_oauth_login_job(
    job: OAuthLoginJob,
    *,
    executable: str | None = None,
    timeout_seconds: float = 300.0,
) -> None:
    tmp: Path | None = None
    proc: asyncio.subprocess.Process | None = None
    terminal_state = "failed"
    try:
        tmp, cmd, env, host_install = await asyncio.to_thread(
            _prepare_isolated_oauth_dir, job.runtime_type, executable, mode=job.mode
        )
        job.temp_dir = tmp
        stdin_mode = asyncio.subprocess.PIPE if job.needs_code else asyncio.subprocess.DEVNULL
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                stdin=stdin_mode,
                env=env,
                cwd=str(tmp),
            )
        except FileNotFoundError:
            terminal_state = "failed"
            job.error = f"CLI executable for {job.runtime_type!r} was not found"
            job.message = "未找到对应的 CLI 可执行文件"
            return
        except OSError as exc:
            terminal_state = "failed"
            job.error = f"failed to start {job.runtime_type} login process: {exc.strerror or type(exc).__name__}"
            job.message = "启动登录进程失败"
            return

        job.process = proc
        try:
            async with asyncio.timeout(timeout_seconds):
                assert proc.stdout is not None
                while True:
                    raw_line = await proc.stdout.readline()
                    if not raw_line:
                        break
                    decoded = _strip_ansi(raw_line.decode("utf-8", errors="replace")).strip()
                    if not job.auth_url:
                        url = _extract_auth_url(decoded)
                        if url:
                            job.auth_url = url
                            job.state = "awaiting_auth"
                            redirect_uri = _extract_loopback_redirect_uri(url)
                            if redirect_uri:
                                job.redirect_uri = redirect_uri
                                job.needs_code = True
                            url_device_code = _extract_device_code("", url)
                            if url_device_code and not job.device_code:
                                job.device_code = url_device_code
                            if job.mode == "code" and job.runtime_type in ("codex", "grok"):
                                job.message = "请打开下方链接并输入设备码完成登录（免回调）"
                            elif job.redirect_uri:
                                job.message = (
                                    "请打开下方授权链接完成登录；若浏览器跳转本机回调页未自动完成，请将回调链接粘贴到下方提交"
                                )
                            elif job.needs_code:
                                job.message = "请打开下方授权链接完成登录，并将授权码粘贴到下方提交"
                            else:
                                job.message = "已在浏览器发起隔离登录（也可点击下方链接完成授权）"
                    if job.mode == "code" and not job.device_code:
                        dc = _extract_device_code(decoded, job.auth_url)
                        if dc:
                            job.device_code = dc
                            if job.state == "pending":
                                job.state = "awaiting_auth"
                returncode = await proc.wait()
        except TimeoutError:
            if proc.returncode is None:
                proc.terminate()
                try:
                    async with asyncio.timeout(5.0):
                        await proc.wait()
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
            terminal_state = "failed"
            job.error = f"{job.runtime_type} login timed out after {int(timeout_seconds)}s"
            job.message = "OAuth 登录超时，请重试"
            return

        if returncode != 0:
            terminal_state = "failed"
            job.error = f"`{job.runtime_type}` login exited with status {returncode}"
            job.message = "隔离登录未成功完成"
            return

        cred_json, install_bytes = await asyncio.to_thread(
            _read_isolated_oauth_result, job.runtime_type, tmp, host_install
        )
        row = await import_raw_credential(
            job.provider_id,
            cred_json,
            label=job.label,
            priority=job.priority,
            runtime_root=job.runtime_root,
        )
        if job.runtime_type == "agy" and install_bytes:
            await asyncio.to_thread(
                _write_agy_install_file, job.runtime_root, row["storage_relpath"], install_bytes
            )
        job.account_id = row["account_id"]
        terminal_state = "completed"
        job.error = None
        job.message = f"已成功导入账号「{row['label']}」"
        _schedule_post_import_poll(row["account_id"], job.runtime_root)
    except asyncio.CancelledError:
        terminal_state = "failed"
        job.error = "oauth login job cancelled"
        job.message = "登录任务已取消"
        raise
    except AccountPoolError as exc:
        terminal_state = "failed"
        job.error = str(exc)
        job.message = "导入凭证失败"
    except Exception as exc:
        logger.debug("background oauth login failed for %s", job.provider_id, exc_info=True)
        terminal_state = "failed"
        job.error = f"isolated oauth login failed ({type(exc).__name__})"
        job.message = "隔离登录过程中发生错误"
    finally:
        job.finished_at = time.monotonic()
        if proc is not None and proc.stdin is not None and not proc.stdin.is_closing():
            try:
                proc.stdin.close()
            except OSError:
                pass
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
        if tmp is not None:
            await asyncio.to_thread(_cleanup_isolated_dir, tmp)
            job.temp_dir = None
        job.state = terminal_state


async def start_oauth_login(
    provider_id: str,
    *,
    label: str | None = None,
    priority: int = 100,
    mode: str = "browser",
    runtime_root: Path | None = None,
    executable: str | None = None,
    timeout_seconds: float = 300.0,
) -> dict[str, Any]:
    """Start an isolated background OAuth login flow for ``provider_id``."""
    normalized_mode = (mode or "browser").strip()
    if normalized_mode not in ("browser", "code"):
        raise AccountPoolError(f"unsupported oauth login mode: {mode!r}")
    _prune_old_oauth_jobs()
    root = runtime_root if runtime_root is not None else instructions.runtime_root()
    _, runtime_type = await _resolve_oauth_provider(provider_id)
    resolved_exe = await _resolve_oauth_executable(runtime_type, executable)
    needs_code = runtime_type == "agy" and normalized_mode == "code"
    if needs_code:
        initial_message = "正在获取隔离授权链接…"
    elif normalized_mode == "code" and runtime_type in ("codex", "grok"):
        initial_message = "正在获取设备码登录链接（免回调）…"
    elif runtime_type == "agy":
        initial_message = "正在启动隔离浏览器登录（不影响当前登录）…"
    else:
        initial_message = "正在启动隔离登录流程…"
    job_id = f"oauth_{uuid.uuid4().hex[:12]}"
    job = OAuthLoginJob(
        job_id=job_id,
        provider_id=provider_id,
        runtime_type=runtime_type,
        label=(label or "").strip(),
        priority=int(priority),
        runtime_root=root,
        mode=normalized_mode,
        needs_code=needs_code,
        message=initial_message,
        created_at=time.monotonic(),
    )
    _oauth_jobs[job_id] = job
    job.task = asyncio.create_task(
        _run_oauth_login_job(job, executable=resolved_exe, timeout_seconds=timeout_seconds),
        name=f"pool-oauth-{job_id}",
    )
    # Give the spawned process a tiny scheduling slice to emit an immediate URL or fast error.
    await asyncio.sleep(0.05)
    return {
        "job_id": job.job_id,
        "provider_id": job.provider_id,
        "runtime_type": job.runtime_type,
        "state": job.state,
        "auth_url": job.auth_url,
        "device_code": job.device_code,
        "message": job.message,
        "needs_code": job.needs_code,
    }


def poll_oauth_login(job_id: str) -> dict[str, Any]:
    """Return latest status of a background isolated OAuth login job."""
    job = _oauth_jobs.get(job_id)
    if job is None:
        raise AccountPoolError(f"oauth login job {job_id!r} not found")
    return {
        "job_id": job.job_id,
        "state": job.state,
        "auth_url": job.auth_url,
        "device_code": job.device_code,
        "account_id": job.account_id,
        "message": job.message,
        "error": job.error,
        "needs_code": job.needs_code,
    }


async def submit_oauth_code(job_id: str, code: str) -> dict[str, Any]:
    """Submit a loopback OAuth callback URL or authorization code to an active isolated login job."""
    job = _oauth_jobs.get(job_id)
    if job is None:
        raise AccountPoolError(f"oauth login job {job_id!r} not found")
    cleaned = (code or "").strip()
    if not cleaned or "\n" in cleaned or "\r" in cleaned:
        raise AccountPoolError("authorization code must be a single non-empty line")
    if job.state in ("completed", "failed"):
        raise AccountPoolError(f"oauth login job {job_id!r} is already {job.state}")

    replay_url = _build_loopback_replay_url(cleaned, job.redirect_uri)
    if replay_url is not None:
        await asyncio.to_thread(_replay_loopback_callback, replay_url)
        job.message = "已提交回调链接，正在完成登录验证…"
        for _ in range(30):
            if job.state in ("completed", "failed"):
                break
            await asyncio.sleep(0.05)
        return poll_oauth_login(job_id)

    if not job.needs_code:
        raise AccountPoolError(f"oauth login job {job_id!r} does not accept an authorization code")
    proc = job.process
    if proc is None or proc.stdin is None or proc.returncode is not None or proc.stdin.is_closing():
        raise AccountPoolError("oauth login process is not accepting authorization code input")
    try:
        proc.stdin.write((cleaned + "\n").encode("utf-8"))
        await proc.stdin.drain()
    except OSError as exc:
        raise AccountPoolError(
            f"failed to send authorization code to login process ({type(exc).__name__})"
        ) from None
    job.message = "已提交授权码，正在完成登录验证…"
    await asyncio.sleep(0.05)
    return poll_oauth_login(job_id)


# --- Selection & two-tier failover ---


def _is_cooling_down(
    cooldowns: list[dict[str, Any]], account_id: str, quota_group: str, now: datetime
) -> bool:
    for row in cooldowns:
        if row["account_id"] != account_id:
            continue
        until = row.get("cooldown_until")
        if until is None or until <= now:
            continue
        group = row.get("quota_group") or "all"
        if group == "all" or quota_group == "all" or group == quota_group:
            return True
    return False


def _window_is_active_for_group(
    row: Mapping[str, Any],
    account_id: str | None,
    quota_group: str,
    now: datetime,
) -> bool:
    """Return True if a stored quota window row applies to ``(account_id, quota_group)`` at ``now``.

    Windows with a known future ``resets_at`` stay valid for the duration of their reset cycle
    (bounded by ``MAX_WINDOW_CYCLE_AGE``) rather than expiring after ``FRESH_WINDOW_MAX_AGE``.
    """
    if account_id is not None and row.get("account_id") != account_id:
        return False
    group = row.get("quota_group") or "all"
    if group != "all" and quota_group != "all" and group != quota_group:
        return False
    observed_at = row.get("observed_at")
    resets_at = row.get("resets_at")
    if resets_at is not None:
        if resets_at <= now:
            return False
        if observed_at is not None and (now - observed_at) > MAX_WINDOW_CYCLE_AGE:
            return False
        return True
    return observed_at is not None and (now - observed_at) <= FRESH_WINDOW_MAX_AGE


def _account_group_utilization_summary(
    windows: Sequence[Mapping[str, Any]],
    account_id: str,
    quota_group: str,
    now: datetime,
) -> tuple[float, bool, str | None, datetime | None]:
    """Summarize active matching quota windows as ``(max_util, has_rejected, top_window, earliest_reset)``."""
    max_util = 0.0
    has_rejected = False
    top_window: str | None = None
    offending_resets: list[datetime] = []
    for row in windows:
        if not _window_is_active_for_group(row, account_id, quota_group, now):
            continue
        raw_util = row.get("utilization")
        util = float(raw_util) if raw_util is not None else 0.0
        rejected = row.get("status") == "rejected"
        if rejected:
            has_rejected = True
        if top_window is None or util > max_util or (rejected and util >= max_util):
            max_util = max(max_util, util)
            top_window = str(row.get("window_name") or "") or top_window
        else:
            max_util = max(max_util, util)
        if (rejected or util > NEW_SESSION_MAX_UTILIZATION) and row.get("resets_at") is not None:
            offending_resets.append(row["resets_at"])
    earliest_reset = min(offending_resets) if offending_resets else None
    return max_util, has_rejected, top_window, earliest_reset


def _window_veto_reason(
    windows: Sequence[Mapping[str, Any]],
    account_id: str,
    quota_group: str,
    now: datetime,
    *,
    new_session: bool = True,
) -> str | None:
    max_util, has_rejected, _, _ = _account_group_utilization_summary(windows, account_id, quota_group, now)
    if has_rejected or max_util >= 1.0:
        return "quota_exhausted"
    if new_session and max_util > NEW_SESSION_MAX_UTILIZATION:
        return "high_utilization"
    return None


def _window_vetoes_group(
    windows: Sequence[Mapping[str, Any]],
    account_id: str,
    quota_group: str,
    now: datetime,
    *,
    new_session: bool = True,
) -> bool:
    return _window_veto_reason(windows, account_id, quota_group, now, new_session=new_session) is not None


async def has_pooled_accounts(provider_id: str) -> bool:
    try:
        return await db_pool.count_accounts(provider_id) > 0
    except Exception:
        return False


def _vault_has_expired_refreshable_token(
    runtime_type: str,
    auth_slot: str,
    storage_relpath: str,
    runtime_root: Path,
    now: datetime,
) -> bool:
    """Return True when the pooled vault holds an expired access token alongside a refresh token.

    A login/auth error in this state commonly reflects a transient network failure during OAuth
    refresh rather than permanent account revocation.
    """
    try:
        account_dir = resolve_account_dir(runtime_root, storage_relpath)
    except AccountPoolError:
        return False
    grace_cutoff = now + timedelta(seconds=30)
    try:
        if runtime_type == "agy":
            raw = _read_bounded_regular(account_dir / agy_token_filename(auth_slot), MAX_CREDENTIAL_BYTES)
            if not raw:
                return False
            parsed = parse_agy_credential(raw.decode("utf-8"))
            return bool(parsed.refresh_token and parsed.expiry is not None and parsed.expiry <= grace_cutoff)
        if runtime_type == "claude-code":
            raw = _read_bounded_regular(account_dir / CLAUDE_CREDENTIALS_FILE, MAX_CREDENTIAL_BYTES)
            if not raw:
                return False
            parsed_claude = parse_claude_credential(raw.decode("utf-8"))
            return bool(
                parsed_claude.refresh_token
                and parsed_claude.expires_at is not None
                and parsed_claude.expires_at <= grace_cutoff
            )
        if runtime_type in ("codex", "grok"):
            fname = CODEX_CREDENTIALS_FILE if runtime_type == "codex" else GROK_CREDENTIALS_FILE
            raw = _read_bounded_regular(account_dir / fname, MAX_CREDENTIAL_BYTES)
            if not raw:
                return False
            parsed_cf = parse_codex_family_credential(runtime_type, raw.decode("utf-8"))
            return bool(parsed_cf.refresh_token and parsed_cf.expiry is not None and parsed_cf.expiry <= grace_cutoff)
    except (AccountPoolError, UnicodeDecodeError, OSError):
        return False
    return False


async def try_resync_provider_from_host(
    provider_id: str,
    runtime_type: str | None = None,
    *,
    force: bool = False,
    runtime_root: Path | None = None,
    operator_home: Path | None = None,
    now: datetime | None = None,
) -> str | None:
    """Best-effort resync of an already-enrolled pooled account from the host's active OAuth login.

    Only updates an existing pooled account whose non-empty ``subject_hash`` matches the host login
    and only when the host holds a valid, unexpired, newer credential. Never auto-enrolls a new
    account and never raises on missing/locked host credentials.

    Returns the restored ``account_id`` when a vault credential was refreshed, else ``None``.
    """
    mono_now = time.monotonic()
    if not force:
        last_try = _host_resync_last_attempt.get(provider_id)
        if last_try is not None and (mono_now - last_try) < HOST_RESYNC_MIN_INTERVAL_SECONDS:
            return None
    _host_resync_last_attempt[provider_id] = mono_now

    try:
        accounts = await db_pool.list_accounts(provider_id)
    except Exception:
        return None
    if not accounts:
        return None
    eff_runtime = (runtime_type or accounts[0].get("runtime_type") or "").strip()
    if eff_runtime not in SUPPORTED_RUNTIMES:
        return None

    root = runtime_root if runtime_root is not None else instructions.runtime_root()
    home = operator_home if operator_home is not None else Path.home()
    current_time = now or datetime.now(timezone.utc)
    min_valid_until = current_time + HOST_RESYNC_MIN_VALIDITY

    try:
        if eff_runtime == "agy":
            host_agy, install_bytes, source = await asyncio.to_thread(_read_host_agy_credential, home)
            host_subject = host_agy.subject_hash
            host_email = host_agy.email_hint
            host_slot = host_agy.auth_slot
            if host_agy.expiry is not None and host_agy.expiry <= min_valid_until:
                return None
        elif eff_runtime == "claude-code":
            canonical, host_email, host_subject, source = await asyncio.to_thread(_read_host_claude_credential, home)
            host_claude = parse_claude_credential(canonical)
            host_slot = "default"
            if host_claude.expires_at is not None and host_claude.expires_at <= min_valid_until:
                return None
        else:
            canonical, host_email, host_subject, source = await asyncio.to_thread(
                _read_host_codex_family_credential, eff_runtime
            )
            host_cf = parse_codex_family_credential(eff_runtime, canonical)
            host_slot = "default"
            if host_cf.expiry is not None and host_cf.expiry <= min_valid_until:
                return None
    except Exception:
        return None

    if not host_subject:
        return None
    matched = next((row for row in accounts if row.get("subject_hash") == host_subject), None)
    if matched is None:
        return None

    account_id = matched["account_id"]
    storage_relpath = matched["storage_relpath"]
    is_signed_out = matched.get("status") == "signed_out"

    async with _refresh_lock(account_id):
        try:
            account_dir = resolve_account_dir(root, storage_relpath)
        except AccountPoolError:
            return None

        def _check_and_write() -> bool:
            _ensure_private_dir(account_dir)
            if eff_runtime == "agy":
                token_name = agy_token_filename(host_slot)
                vault_bytes = _read_bounded_regular(
                    account_dir / agy_token_filename(matched.get("auth_slot") or host_slot),
                    MAX_CREDENTIAL_BYTES,
                )
                should_write = vault_bytes is None
                if vault_bytes is not None:
                    try:
                        vault_parsed = parse_agy_credential(vault_bytes.decode("utf-8"))
                        if _should_accept_refreshed_agy(vault_parsed, host_agy):
                            should_write = True
                        elif is_signed_out and (
                            vault_parsed.auth_slot != host_agy.auth_slot
                            or host_agy.access_token != vault_parsed.access_token
                            or (
                                host_agy.expiry is not None
                                and (vault_parsed.expiry is None or host_agy.expiry > vault_parsed.expiry)
                            )
                        ):
                            should_write = True
                    except (AccountPoolError, UnicodeDecodeError):
                        should_write = True
                if not should_write:
                    return False
                _atomic_write_private(account_dir / token_name, host_agy.raw_json.encode("utf-8"))
                if host_slot == "unified":
                    _atomic_write_private(account_dir / AGY_UNIFIED_SESSION_FILE, b"")
                if install_bytes and not (account_dir / AGY_INSTALLATION_ID_FILE).exists():
                    _atomic_write_private(account_dir / AGY_INSTALLATION_ID_FILE, install_bytes)
                return True

            if eff_runtime == "claude-code":
                vault_bytes = _read_bounded_regular(account_dir / CLAUDE_CREDENTIALS_FILE, MAX_CREDENTIAL_BYTES)
                should_write = vault_bytes is None
                if vault_bytes is not None:
                    try:
                        vault_parsed = parse_claude_credential(vault_bytes.decode("utf-8"))
                        if _should_accept_refreshed_claude(vault_parsed, host_claude):
                            should_write = True
                        elif is_signed_out and host_claude.access_token != vault_parsed.access_token:
                            should_write = True
                    except (AccountPoolError, UnicodeDecodeError):
                        should_write = True
                if not should_write:
                    return False
                _atomic_write_private(account_dir / CLAUDE_CREDENTIALS_FILE, canonical.encode("utf-8"))
                return True

            fname = CODEX_CREDENTIALS_FILE if eff_runtime == "codex" else GROK_CREDENTIALS_FILE
            vault_bytes = _read_bounded_regular(account_dir / fname, MAX_CREDENTIAL_BYTES)
            should_write = vault_bytes is None
            if vault_bytes is not None:
                try:
                    vault_parsed = parse_codex_family_credential(eff_runtime, vault_bytes.decode("utf-8"))
                    if _should_accept_refreshed_codex_family(vault_parsed, host_cf):
                        should_write = True
                    elif is_signed_out and host_cf.access_token != vault_parsed.access_token:
                        should_write = True
                except (AccountPoolError, UnicodeDecodeError):
                    should_write = True
            if not should_write:
                return False
            _atomic_write_private(account_dir / fname, canonical.encode("utf-8"))
            return True

        wrote = await asyncio.to_thread(_check_and_write)
        if not wrote:
            return None

        await db_pool.update_account(
            account_id,
            status="active",
            email_hint=host_email or matched.get("email_hint") or "",
            auth_slot=host_slot,
            last_error="",
        )
        try:
            existing_cd = await db_pool.get_cooldown(account_id, "all")
            if existing_cd is not None and existing_cd.get("reason") == "auth_refresh_retry":
                await db_pool.clear_cooldowns(account_id, "all")
        except Exception:
            logger.debug("could not clear auth_refresh_retry cooldown for %s", account_id, exc_info=True)
        logger.info(
            "provider_pool auto-resynced %s (%s) from host (%s)",
            matched["label"],
            account_id,
            source,
        )
        return account_id


async def pool_launch_problem(provider_id: str) -> str | None:
    """Return a clear error if a provider has pooled accounts and none are active; None otherwise."""
    try:
        accounts = await db_pool.list_accounts(provider_id)
    except Exception:
        return None
    if not accounts:
        return None
    if any(row["status"] == "active" for row in accounts):
        return None
    if any(row["status"] == "signed_out" for row in accounts):
        if await try_resync_provider_from_host(provider_id):
            try:
                accounts = await db_pool.list_accounts(provider_id)
            except Exception:
                return None
            if any(row["status"] == "active" for row in accounts):
                return None
    return (
        f"all {len(accounts)} pooled login account(s) for provider {provider_id!r} are paused or signed out; "
        "resume or re-import an account in Settings → LLM Providers → Accounts"
    )


def _infer_window_quota_group(window_name: str | None) -> str:
    lower = (window_name or "").strip().lower()
    if "gemini" in lower:
        return "gemini"
    if "claude" in lower or "gpt" in lower or "3p" in lower:
        return "3p"
    return "all"


async def pool_exhausted_problem(
    provider_id: str,
    runtime_type: str,
    model: str | None = None,
    *,
    new_session: bool = True,
    now: datetime | None = None,
) -> str:
    """Return a clear operator-facing reason when no pooled account can launch a session."""
    current_time = now or datetime.now(timezone.utc)
    quota_group = quota_group_for_model(runtime_type, model)
    try:
        accounts = await db_pool.list_accounts(provider_id)
        cooldowns = await db_pool.list_cooldowns(provider_id=provider_id)
        windows = await db_pool.list_windows(provider_id=provider_id)
    except Exception:
        return f"no pooled login account is currently available for provider {provider_id!r}"

    active = [row for row in accounts if row["status"] == "active"]
    if not active:
        return (
            f"all {len(accounts)} pooled login account(s) for provider {provider_id!r} are paused or signed out; "
            "resume or re-import an account in Settings → LLM Providers → Accounts"
        )

    high_util_details: list[str] = []
    reset_candidates: list[datetime] = []
    cooling_count = 0
    for row in active:
        acct_id = row["account_id"]
        if _is_cooling_down(cooldowns, acct_id, quota_group, current_time):
            cooling_count += 1
            for cd in cooldowns:
                if cd["account_id"] == acct_id and cd.get("cooldown_until") and cd["cooldown_until"] > current_time:
                    group = cd.get("quota_group") or "all"
                    if group == "all" or quota_group == "all" or group == quota_group:
                        reset_candidates.append(cd["cooldown_until"])
            continue
        max_util, has_rejected, top_win, earliest = _account_group_utilization_summary(
            windows, acct_id, quota_group, current_time
        )
        if has_rejected or max_util >= 1.0 or (new_session and max_util > NEW_SESSION_MAX_UTILIZATION):
            win_label = top_win or quota_group
            high_util_details.append(f"{row['label']} ({win_label}: {max_util:.0%} used)")
            if earliest is not None:
                reset_candidates.append(earliest)

    reset_note = f"; earliest reset at {min(reset_candidates).isoformat()}" if reset_candidates else ""
    if high_util_details:
        summary = ", ".join(high_util_details[:3])
        if new_session:
            return (
                f"all {len(active)} active pooled account(s) for provider {provider_id!r} exceed the "
                f"{NEW_SESSION_MAX_UTILIZATION:.0%} new-session usage limit or are cooling down "
                f"({summary}{reset_note}); refusing to dispatch a new session"
            )
        return (
            f"all {len(active)} active pooled account(s) for provider {provider_id!r} are quota-exhausted "
            f"or cooling down ({summary}{reset_note})"
        )
    if cooling_count:
        return (
            f"all {len(active)} active pooled account(s) for provider {provider_id!r} are cooling down"
            f"{reset_note}"
        )
    return f"no pooled login account is currently available for provider {provider_id!r}"


async def unpooled_new_session_problem(
    provider_id: str,
    runtime_type: str,
    model: str | None = None,
    *,
    background: bool = False,
    now: datetime | None = None,
) -> str | None:
    """Refuse dispatching a new session on an unpooled OAuth provider when active usage exceeds 97%.

    Respects ``engine.limit_signals.enabled`` (window rows are not read when limit signals are off),
    and preserves ``admission`` / ``cost_guard`` (``Mode.ENFORCE``) handling for hard-rejected
    (``>= 100%`` / ``rejected``) windows and scheduled background work.
    """
    try:
        from ..db.connection import PoolNotInitializedError
        from . import limit_signals

        if not await limit_signals.enabled():
            return None
    except PoolNotInitializedError:
        # Pure unit tests without an initialised DB pool mock db_limits.windows directly.
        pass
    except Exception:
        return None

    try:
        from . import cost_guard as cg, cost_guard_settings

        cost_guard_enforcing = cg.current().config.mode is cost_guard_settings.Mode.ENFORCE
    except Exception:
        cost_guard_enforcing = False

    if cost_guard_enforcing and background:
        return None

    current_time = now or datetime.now(timezone.utc)
    quota_group = quota_group_for_model(runtime_type, model)
    try:
        from ..db import provider_limits as db_limits

        rows = await db_limits.windows(provider_id)
    except Exception:
        return None
    if not rows:
        return None

    try:
        from . import admission

        admission_on = admission.enabled()
        if admission_on and admission.probing():
            return None
    except Exception:
        admission_on = False

    offending: list[tuple[float, str, datetime | None, bool]] = []
    for row in rows:
        win_name = str(row.get("window_name") or "")
        inferred_group = _infer_window_quota_group(win_name)
        enriched = {"quota_group": inferred_group, **row}
        if not _window_is_active_for_group(enriched, None, quota_group, current_time):
            continue
        raw_util = row.get("utilization")
        if raw_util is None:
            continue
        util = float(raw_util)
        is_hard = row.get("status") == "rejected" or util >= 1.0
        if util > NEW_SESSION_MAX_UTILIZATION:
            offending.append((util, win_name or quota_group, row.get("resets_at"), is_hard))

    if not offending:
        return None
    top_util, top_name, top_reset, is_hard = max(offending, key=lambda item: item[0])
    if (admission_on or cost_guard_enforcing) and is_hard:
        return None
    reset_note = f", resets at {top_reset.isoformat()}" if isinstance(top_reset, datetime) else ""
    return (
        f"account usage is {top_util:.0%} on {top_name} "
        f"(> {NEW_SESSION_MAX_UTILIZATION:.0%} new-session dispatch limit{reset_note}); "
        "refusing to dispatch a new session"
    )


def _account_unavailability_reason(
    row: Mapping[str, Any],
    *,
    excluded: Collection[str],
    cooldowns: list[dict[str, Any]],
    windows: list[dict[str, Any]],
    quota_group: str,
    now: datetime,
    new_session: bool = True,
) -> str | None:
    acct_id = row["account_id"]
    if acct_id in excluded:
        return "excluded"
    if row["status"] != "active":
        return str(row["status"])
    if _is_cooling_down(cooldowns, acct_id, quota_group, now):
        return "cooling_down"
    return _window_veto_reason(windows, acct_id, quota_group, now, new_session=new_session)


async def select_account_for_launch(
    provider_id: str,
    runtime_type: str,
    model: str | None = None,
    *,
    exclude: Collection[str] = (),
    now: datetime | None = None,
    touch: bool = True,
    preferred_account_id: str | None = None,
    session_key: str | None = None,
    profile_id: str | None = None,
    new_session: bool = True,
    sticky_account_id: str | None = None,
) -> PoolAccountSelection | None:
    """Pick the best healthy active pooled account for ``provider_id``, or ``None`` if unpooled/exhausted.

    Selection precedence is strictly:
    1. ``session_pin`` (``preferred_account_id`` or durable session pin for ``session_key``)
    2. ``sticky_session`` (``sticky_account_id`` for continuing an already-started resident session)
    3. ``profile_binding`` (durable per-Agent-Profile preferred account for ``profile_id``)
    4. ``pool`` (automatic quota-headroom-aware priority + LRU pool selection)

    When ``new_session=True`` (or when failing over to a different account than ``sticky_account_id``),
    any account whose active utilization exceeds ``NEW_SESSION_MAX_UTILIZATION`` (97%) is vetoed.
    """
    if runtime_type not in SUPPORTED_RUNTIMES:
        return None
    await hydrate_bindings()
    try:
        accounts = await db_pool.list_accounts(provider_id)
    except Exception:
        logger.debug("could not list pooled accounts for %s", provider_id, exc_info=True)
        return None
    if not accounts:
        return None
    current_time = now or datetime.now(timezone.utc)
    quota_group = quota_group_for_model(runtime_type, model)
    cooldowns = await db_pool.list_cooldowns(provider_id=provider_id)
    windows = await db_pool.list_windows(provider_id=provider_id)
    excluded = set(exclude)

    session_pin = (preferred_account_id or "").strip() or (
        get_pinned_account(session_key) if session_key else None
    )
    sticky_clean = (sticky_account_id or "").strip() or None
    profile_binding = get_profile_account(profile_id) if profile_id else None
    if session_pin == HOST_LOGIN_ACCOUNT_ID:
        return None
    if not session_pin and profile_binding == HOST_LOGIN_ACCOUNT_ID:
        return None

    for _attempt in range(2):
        accounts_by_id = {row["account_id"]: row for row in accounts}
        candidates: list[tuple[dict[str, Any], str]] = []
        seen_ids: set[str] = set()
        unavailable_notes: list[str] = []

        for tier_name, tier_acct_id in (
            ("session_pin", session_pin),
            ("sticky_session", sticky_clean),
            ("profile_binding", profile_binding),
        ):
            if not tier_acct_id or tier_acct_id in seen_ids:
                continue
            row = accounts_by_id.get(tier_acct_id)
            if row is None:
                unavailable_notes.append(f"{tier_name}:{tier_acct_id}=not_in_provider_pool")
                continue
            seen_ids.add(tier_acct_id)
            candidates.append((row, tier_name))

        pool_rows = [row for row in accounts if row["account_id"] not in seen_ids]
        pool_rows.sort(
            key=lambda row: (
                int(row.get("priority", 100)),
                round(_account_group_utilization_summary(windows, row["account_id"], quota_group, current_time)[0], 4),
                row.get("last_used_at") or _EPOCH_UTC,
                row.get("created_at") or _EPOCH_UTC,
                row["account_id"],
            )
        )
        for row in pool_rows:
            seen_ids.add(row["account_id"])
            candidates.append((row, "pool"))

        for row, source in candidates:
            acct_id = row["account_id"]
            # Continuing an already-started resident session on its own sticky account may finish up to <100%;
            # starting any new session (including failing over to a different account) enforces <= 97%.
            candidate_new_session = True if new_session else (acct_id != sticky_clean)
            reason = _account_unavailability_reason(
                row,
                excluded=excluded,
                cooldowns=cooldowns,
                windows=windows,
                quota_group=quota_group,
                now=current_time,
                new_session=candidate_new_session,
            )
            if reason is not None:
                if source in ("session_pin", "sticky_session", "profile_binding"):
                    unavailable_notes.append(f"{source}:{row['label']}({acct_id})={reason}")
                continue
            if touch:
                try:
                    await db_pool.touch_account_used(acct_id, used_at=current_time)
                except Exception:
                    logger.debug("could not touch last_used_at for %s", acct_id, exc_info=True)
            fallback_note = "; ".join(unavailable_notes) if unavailable_notes else None
            if fallback_note:
                logger.info(
                    "provider_pool selection fell back to %s (%s) via %s: %s",
                    row["label"],
                    acct_id,
                    source,
                    fallback_note,
                )
            return PoolAccountSelection(
                account_id=acct_id,
                provider_id=provider_id,
                runtime_type=row["runtime_type"],
                label=row["label"],
                auth_slot=row["auth_slot"],
                storage_relpath=row["storage_relpath"],
                quota_group=quota_group,
                selection_source=source,
                fallback_note=fallback_note,
            )
        if _attempt == 0 and any(row["status"] == "signed_out" for row in accounts):
            if await try_resync_provider_from_host(provider_id, runtime_type, now=current_time):
                try:
                    accounts = await db_pool.list_accounts(provider_id)
                    cooldowns = await db_pool.list_cooldowns(provider_id=provider_id)
                except Exception:
                    return None
                continue
        break
    return None


async def earliest_pool_reset(provider_id: str, quota_group: str = "all") -> datetime | None:
    """Earliest future cooldown reset across active accounts (for logical admission freeze)."""
    now = datetime.now(timezone.utc)
    cooldowns = await db_pool.list_cooldowns(provider_id=provider_id)
    candidates = [
        row["cooldown_until"]
        for row in cooldowns
        if row.get("cooldown_until") is not None
        and row["cooldown_until"] > now
        and (row.get("quota_group") in ("all", quota_group) or quota_group == "all")
    ]
    return min(candidates) if candidates else None


async def handle_account_failure_and_next(
    selection: PoolAccountSelection,
    failure: Failure | None,
    *,
    model: str | None = None,
    exclude: Collection[str] = (),
    resets_at: datetime | None = None,
    record_id: int | None = None,
    runtime_root: Path | None = None,
    now: datetime | None = None,
) -> PoolAccountSelection | None:
    """Record a rate-limit cooldown or signed-out state under a per-account lock and select the next backup.

    Concurrent failures on the same ``(provider_id, account_id, quota_group)`` serialize
    through a single lock so simultaneous 429s do not cascade across multiple healthy accounts.
    """
    if failure is None or failure.cause not in (FailureCause.RATE_LIMIT, FailureCause.LOGIN):
        return None
    quota_group = selection.quota_group or quota_group_for_model(selection.runtime_type, model)
    current_time = now or datetime.now(timezone.utc)

    root = runtime_root if runtime_root is not None else instructions.runtime_root()
    resynced_self_row: dict[str, Any] | None = None

    async with _failover_lock(selection.provider_id, selection.account_id, quota_group):
        if failure.cause is FailureCause.LOGIN:
            resynced_id = await try_resync_provider_from_host(
                selection.provider_id,
                selection.runtime_type,
                force=True,
                runtime_root=root,
                now=current_time,
            )
            if resynced_id == selection.account_id:
                resynced_self_row = await db_pool.get_account(selection.account_id)
            else:
                expired_refreshable = await asyncio.to_thread(
                    _vault_has_expired_refreshable_token,
                    selection.runtime_type,
                    selection.auth_slot,
                    selection.storage_relpath,
                    root,
                    current_time,
                )
                if expired_refreshable:
                    existing_cd = await db_pool.get_cooldown(selection.account_id, "all")
                    already_retrying = (
                        existing_cd is not None
                        and existing_cd.get("reason") == "auth_refresh_retry"
                        and existing_cd.get("cooldown_until") is not None
                        and existing_cd["cooldown_until"] > current_time
                    )
                    if not already_retrying:
                        prior_step = (
                            int(existing_cd["backoff_step"])
                            if existing_cd is not None and existing_cd.get("reason") == "auth_refresh_retry"
                            else 0
                        )
                        if prior_step < len(AUTH_REFRESH_RETRY_SECONDS):
                            delay = AUTH_REFRESH_RETRY_SECONDS[prior_step]
                            await db_pool.upsert_cooldown(
                                selection.account_id,
                                "all",
                                reason="auth_refresh_retry",
                                cooldown_until=current_time + timedelta(seconds=delay),
                                until_known=False,
                                backoff_step=prior_step + 1,
                                record_id=record_id,
                            )
                            logger.warning(
                                "provider_pool transient auth refresh failure on %s (%s); cooling down %ds (attempt %d/%d)",
                                selection.label,
                                selection.account_id,
                                delay,
                                prior_step + 1,
                                len(AUTH_REFRESH_RETRY_SECONDS),
                            )
                        else:
                            await db_pool.mark_account_status(
                                selection.account_id, "signed_out", last_error="authentication required"
                            )
                else:
                    await db_pool.mark_account_status(
                        selection.account_id, "signed_out", last_error="authentication required"
                    )
        else:
            existing = await db_pool.get_cooldown(selection.account_id, quota_group)
            already_cooled = (
                existing is not None
                and existing.get("cooldown_until") is not None
                and existing["cooldown_until"] > current_time
            )
            if not already_cooled:
                # Prefer explicit reset time, else fresh window reset time, else exponential backoff.
                effective_reset = resets_at
                if effective_reset is None:
                    acct_windows = await db_pool.list_windows(account_id=selection.account_id)
                    future_resets = [
                        w["resets_at"]
                        for w in acct_windows
                        if w.get("resets_at") is not None
                        and w["resets_at"] > current_time
                        and (w.get("quota_group") in ("all", quota_group) or quota_group == "all")
                        and (
                            w.get("observed_at") is None
                            or (current_time - w["observed_at"]) <= MAX_WINDOW_CYCLE_AGE
                        )
                    ]
                    if future_resets:
                        effective_reset = min(future_resets)
                valid_reset = (
                    effective_reset is not None
                    and current_time < effective_reset <= current_time + timedelta(days=8)
                )
                prior_step = int(existing["backoff_step"]) if existing else 0
                if valid_reset:
                    assert effective_reset is not None
                    until = effective_reset + timedelta(seconds=60)
                    next_step = 0
                else:
                    minutes = BACKOFF_MINUTES[min(prior_step, len(BACKOFF_MINUTES) - 1)]
                    until = current_time + timedelta(minutes=minutes)
                    next_step = prior_step + 1
                await db_pool.upsert_cooldown(
                    selection.account_id,
                    quota_group,
                    reason="rate_limit",
                    cooldown_until=until,
                    until_known=valid_reset,
                    backoff_step=next_step,
                    record_id=record_id,
                )
                try:
                    from . import pool_quota

                    pool_quota.schedule_poll_account(
                        selection.account_id,
                        runtime_root=runtime_root,
                        record_id=record_id,
                        force=True,
                    )
                except Exception:
                    logger.debug("could not schedule post-429 quota poll", exc_info=True)

    if resynced_self_row is not None and resynced_self_row.get("status") == "active":
        return PoolAccountSelection(
            account_id=selection.account_id,
            provider_id=selection.provider_id,
            runtime_type=resynced_self_row["runtime_type"],
            label=resynced_self_row["label"],
            auth_slot=resynced_self_row["auth_slot"],
            storage_relpath=resynced_self_row["storage_relpath"],
            quota_group=quota_group,
            selection_source="host_resync",
            fallback_note=f"host_resync:{selection.account_id}",
        )

    return await select_account_for_launch(
        selection.provider_id,
        selection.runtime_type,
        model,
        exclude={*exclude, selection.account_id},
        now=current_time,
    )


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if isinstance(value, datetime) else None


async def build_account_views(
    *, provider_id: str | None = None, account_id: str | None = None, now: datetime | None = None
) -> list[dict[str, Any]]:
    """Build credential-free API views of pooled accounts with windows and active cooldowns."""
    current_time = now or datetime.now(timezone.utc)
    if account_id is not None:
        one = await db_pool.get_account(account_id)
        accounts = [one] if one is not None else []
    else:
        accounts = await db_pool.list_accounts(provider_id)
    if not accounts:
        return []
    cooldowns = await db_pool.list_cooldowns(provider_id=provider_id, account_id=account_id)
    windows = await db_pool.list_windows(provider_id=provider_id, account_id=account_id)

    cooldowns_by_acct: dict[str, list[dict[str, Any]]] = {}
    for row in cooldowns:
        if row["cooldown_until"] > current_time:
            cooldowns_by_acct.setdefault(row["account_id"], []).append({
                "quota_group": row["quota_group"],
                "reason": row["reason"],
                "cooldown_until": _iso(row["cooldown_until"]),
                "until_known": bool(row["until_known"]),
                "backoff_step": int(row["backoff_step"]),
            })

    windows_by_acct: dict[str, list[dict[str, Any]]] = {}
    for row in windows:
        windows_by_acct.setdefault(row["account_id"], []).append({
            "window_name": row["window_name"],
            "quota_group": row["quota_group"],
            "status": row["status"],
            "utilization": row["utilization"],
            "resets_at": _iso(row["resets_at"]),
            "window_minutes": row["window_minutes"],
            "source": row["source"],
            "observed_at": _iso(row["observed_at"]),
        })

    views: list[dict[str, Any]] = []
    for row in accounts:
        acct_id = row["account_id"]
        views.append({
            "account_id": acct_id,
            "provider_id": row["provider_id"],
            "runtime_type": row["runtime_type"],
            "label": row["label"],
            "email_hint": row["email_hint"],
            "auth_slot": row["auth_slot"],
            "status": row["status"],
            "priority": int(row["priority"]),
            "last_used_at": _iso(row["last_used_at"]),
            "last_quota_polled_at": _iso(row["last_quota_polled_at"]),
            "last_error": row["last_error"],
            "created_at": _iso(row["created_at"]),
            "cooldowns": cooldowns_by_acct.get(acct_id, []),
            "windows": windows_by_acct.get(acct_id, []),
        })
    return views


def _read_access_token_from_vault_sync(
    runtime_type: str,
    auth_slot: str,
    storage_relpath: str,
    runtime_root: Path,
) -> str | None:
    """Read only the current OAuth access_token from an isolated host vault slot."""
    vault_dir = resolve_account_dir(runtime_root, storage_relpath)
    if not vault_dir.is_dir():
        return None
    if runtime_type == "claude-code":
        cred_path = vault_dir / CLAUDE_CREDENTIALS_FILE
        if not cred_path.is_file():
            return None
        parsed = _parse_claude_credentials(cred_path.read_text(encoding="utf-8"))
        return parsed.access_token or None
    if runtime_type in ("codex", "grok"):
        filename = CODEX_CREDENTIALS_FILE if runtime_type == "codex" else GROK_CREDENTIALS_FILE
        cred_path = vault_dir / filename
        if not cred_path.is_file():
            return None
        parsed = _parse_codex_family_credentials(runtime_type, cred_path.read_text(encoding="utf-8"))
        return parsed.access_token or None
    if runtime_type == "agy":
        candidates = (
            (AGY_UNIFIED_TOKEN_FILE, AGY_LEGACY_TOKEN_FILE)
            if auth_slot == "unified"
            else (AGY_LEGACY_TOKEN_FILE, AGY_UNIFIED_TOKEN_FILE)
        )
        for fname in candidates:
            cred_path = vault_dir / fname
            if cred_path.is_file():
                parsed = _parse_agy_credentials(cred_path.read_text(encoding="utf-8"), auth_slot=auth_slot)
                if parsed.access_token:
                    return parsed.access_token
    return None


async def read_account_access_token_for_broker(
    account_id: str,
    *,
    runtime_type: str,
    runtime_root: Path | None = None,
) -> str | None:
    """Host-only callback for Credential Broker to read a pooled OAuth access token."""
    row = await db_pool.get_account(account_id)
    if row is None or row.get("status") != "active":
        return None
    root = runtime_root if runtime_root is not None else instructions.runtime_root()
    try:
        return await asyncio.to_thread(
            _read_access_token_from_vault_sync,
            runtime_type or row["runtime_type"],
            row.get("auth_slot") or "default",
            row["storage_relpath"],
            root,
        )
    except Exception:
        logger.debug("credential_broker failed to read vault access token for %s", account_id, exc_info=True)
        return None


async def refresh_account_token_for_broker(
    account_id: str,
    *,
    provider_id: str,
    runtime_type: str,
    runtime_root: Path | None = None,
    now: datetime | None = None,
) -> str | None:
    """Single-flight host-side OAuth refresh callback invoked by Credential Broker on 401."""
    root = runtime_root if runtime_root is not None else instructions.runtime_root()
    current_time = now or datetime.now(timezone.utc)
    async with _refresh_lock(account_id):
        try:
            await try_resync_provider_from_host(
                provider_id,
                runtime_type,
                force=True,
                runtime_root=root,
                now=current_time,
            )
        except Exception:
            logger.debug("credential_broker host resync failed for %s", account_id, exc_info=True)
        return await read_account_access_token_for_broker(
            account_id,
            runtime_type=runtime_type,
            runtime_root=root,
        )


async def rotate_account_on_rate_limit_for_broker(
    provider_id: str,
    *,
    runtime_type: str,
    failed_account_id: str | None = None,
    runtime_root: Path | None = None,
    now: datetime | None = None,
) -> tuple[str, str] | None:
    """Host-side 429 account rotation callback invoked by Credential Broker."""
    root = runtime_root if runtime_root is not None else instructions.runtime_root()
    current_time = now or datetime.now(timezone.utc)
    exclude: set[str] = set()
    if failed_account_id:
        exclude.add(failed_account_id)
        async with _failover_lock(provider_id, failed_account_id, "all"):
            try:
                await db_pool.upsert_cooldown(
                    failed_account_id,
                    "all",
                    reason="broker_rate_limit_429",
                    cooldown_until=current_time + timedelta(minutes=BACKOFF_MINUTES[0]),
                    until_known=False,
                    backoff_step=1,
                )
            except Exception:
                logger.debug("credential_broker failed to record 429 cooldown for %s", failed_account_id, exc_info=True)

    next_sel = await select_account_for_launch(
        provider_id,
        runtime_type,
        None,
        exclude=exclude,
        now=current_time,
    )
    if next_sel is None:
        return None
    token = await read_account_access_token_for_broker(
        next_sel.account_id,
        runtime_type=runtime_type,
        runtime_root=root,
    )
    if not token:
        return None
    return next_sel.account_id, token

