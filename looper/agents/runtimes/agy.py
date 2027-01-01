"""The Agy runtime: Google's ``agy`` CLI (Antigravity) over its ACP v1 stdio server.

Serves Worker and Reviewer single-shot runs (``agy_channel.AgyChannel``) and
Manager and Planner multi-turn resident sessions (``acp_resident.AcpResidentSession``).
The ACP channel was verified against agy 1.5.22 and resident session load/resume
against agy 1.5.27. CI uses a stand-in ACP server.

- **A run** is one ``agy acp --gemini-dir <private> --log-file <private>/cli.log --disable-telemetry`` process: ACP v1 on stdio, one session,
  one prompt (``agy_channel.AgyChannel``). The prompt is Looper's system prompt file, then the task, as two text
  parts: agy has no flag for a system prompt and no print-mode permission gate, so print mode is not used.
- **Resident sessions** keep one ``agy acp`` process alive across Manager or Planner turns using a persistent per-owner
  private ``--gemini-dir`` under ``<local>/agy/sessions/<owner>`` (``owner_gemini_dir``), resuming saved sessions via
  ``session/load`` and supporting interruption via ``session/cancel``.
- **Isolation** is ``--gemini-dir``: it points agy at a directory of Looper's own (``write_gemini_dir`` /
  ``owner_gemini_dir``) instead of
  the operator's ``~/.gemini``, which holds the operator's MCP servers (the knowledge vault's among them), rules,
  skills and hooks. Measured: with it the operator's skills, MCP servers and rules do not load. What it does not
  cover is the project's own ``AGENTS.md``, ``.agents/skills`` and ``.agents/hooks.json``: agy loads them from the
  work directory (the hooks run commands, and nothing switches them off), so ``run_command`` and ``resident_command``
  refuse to start a run
  when the work directory, an added directory, their descendants or a parent up to the repository root holds
  ``.agents/hooks.json`` or ``.agents/agents`` (``workspace_hooks_refusal``).
- **Login.** agy keeps its system-logged-in OAuth account in the macOS login keychain (found through ``HOME``)
  and/or ``~/.gemini/antigravity-cli/antigravity-oauth-token``. Every run therefore keeps the operator's real
  ``HOME`` (never a private one), and every private ``--gemini-dir`` symlinks
  ``antigravity-cli/antigravity-oauth-token`` to the operator's system token file when present (never copying it
  and never linking any other file under ``~/.gemini``), so Looper reuses the system-logged-in agy account on
  both macOS and Linux without reading or passing the token. The key variables agy would take instead of that
  login (``CREDENTIAL_VARS``) are removed from the environment, whichever layer set them. The login status and
  sign-in notice come from ``agy_login``.
- **Tools.** When ``launch.no_tools`` is set, agy runs with ``--include-default-customizations=false`` and empty
  ``mcp_config.json``, ``AgyChannel`` denies every ``session/request_permission`` and fails closed on any emitted
  ``tool_call``/``tool_call_update``. When ``launch.platform_tools_only`` is set (routed/restricted Manager resident
  sessions), agy runs with ``--include-default-customizations=false``, no ``additionalDirectories``, a strict
  ``antigravity-cli/settings.json`` denying built-in file/command/URL tools and requiring approval for MCP calls, and
  ``AcpResidentSession`` enforces a strict allowlist permitting only the session's MCP servers (plus lazy MCP schema
  reads inside ``<gemini-dir>/antigravity-cli/mcp/<server>/``) while failing closed on any unapproved completed tool
  call. Read-only runs (Explorer, Consult, Planner, orchestrated Task Manager) run with
  ``ReadOnly.PERMISSIONS``: ``workspace_hooks_refusal`` rejects workspace hooks pre-spawn, and ACP ``READ_ONLY_KINDS``
  gates every ``session/request_permission`` and reports refusals in ``permission_denials``. Every tool call that
  needs permission asks the client first: a full run is allowed ``FULL_KINDS``; anything else is refused and reported.
- **MCP servers** of the run go to ``session/new`` / ``session/load`` (never to a file); the operator's own never load.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar

from ... import child_env
from ..chat_scopes import LaunchMode
from . import agy_login, instructions
from . import (ApiProtocol, AuthKind, Capability, CostSource, Launcher, Probe, PromptBlock, ProviderBinding,
               ReadOnly, ReadOnlyNotEnforced, ResidentTransport, RunCost, RuntimeAdapter, RuntimeUnsupported)
from .instructions import InstructionFile
from .per_turn import session_dir_name
from .warm_pool import WarmProcessKey

if TYPE_CHECKING:
    from ..agent_settings import Launch
    from ..failures import Evidence, Failure
    from ..profile_registry import LegacyProviderSpec as ProviderSpec
    from ..run_usage import Usage
    from .acp_resident import AcpResidentSession, AcpResidentSpec
    from .channel import RunChannel

HOME_LAYOUT_ID = "agy-home-v1"
DEFAULT_CLOUD_CODE_ENDPOINT = "https://daily-cloudcode-pa.googleapis.com"
# Not found through PATH: another tool's wrapper of the same name can sit first there and brings its own hooks.
DEFAULT_EXECUTABLE = str(Path.home() / ".local" / "bin" / "agy")
# What would make agy authenticate or bill another way than the operator's login, or move its home.
CREDENTIAL_VARS = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_USE_GCA",
                   "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION",
                   "GEMINI_CLI_HOME", "GEMINI_CLI_SYSTEM_SETTINGS_PATH")
# The flags every run gets, spelled out here so that a test can pin them. Never added: the remote-agent,
# remote-control, skip-permissions and IDE flags.
ARGV_TAIL = ("--disable-telemetry",)
NO_TOOLS_FLAGS = ("--include-default-customizations=false",)
CONSULT_META_FILE = ".looper-consult.json"
OAUTH_TOKEN_REL = Path("antigravity-cli") / "antigravity-oauth-token"
OAUTH_HOST_LINK_RELS: tuple[Path, ...] = (
    Path("antigravity-unified-session"),
    Path("antigravity-cli") / "antigravity-oauth-token",
    Path("antigravity-cli") / "antigravity-oauth-token-unified",
    Path("antigravity-cli") / "antigravity-oauth-token-unified-session",
    Path("antigravity-cli") / "installation_id",
)
_OAUTH_TOKEN_ONLY_RELS: frozenset[Path] = frozenset({
    Path("antigravity-cli") / "antigravity-oauth-token",
    Path("antigravity-cli") / "antigravity-oauth-token-unified",
    Path("antigravity-cli") / "antigravity-oauth-token-unified-session",
})
SETTINGS_REL = Path("antigravity-cli") / "settings.json"
# Verified on agy 1.5.29: with --include-default-customizations=false and this settings.json in --gemini-dir,
# workspace read_file, write_file, run_command, and URL/web tools either fail immediately or send
# session/request_permission so AcpResidentSession can strictly allow only the session's MCP servers.
PLATFORM_TOOLS_SETTINGS: dict[str, Any] = {
    "agentMode": "",
    "toolPermission": "strict",
    "allowNonWorkspaceAccess": False,
    "permissions": {
        "deny": [
            "read_file(*)",
            "write_file(*)",
            "command(*)",
            "read_url(*)",
            "execute_url(*)",
            "download_url(*)",
        ],
        "ask": ["mcp(*)"],
    },
}
RUN_HOME_IDLE_SEC = 24 * 3600
_PROBE_TIMEOUT_SEC = 15
# What agy runs or loads from a workspace without being asked, and with no way to switch it off (measured with
# --sandbox and --disable-slash-commands: both leave workspace hooks running): hook commands and agent definitions.
WORKSPACE_HOOK_PATHS = (".agents/hooks.json", ".agents/agents")
_HOOKS_CACHE_TTL_SEC = 5.0
_HOOKS_CACHE_MAX = 256
_HOOKS_CACHE_STAT_LIMIT = 500
_RUN_HOME = re.compile(r"[0-9a-f]{32}")
_SESSION_ID = re.compile(r"^[A-Za-z0-9._:-]{1,200}$")
_VERSION = re.compile(r"\d+\.\d+\.\d+\S*")


def _base_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """What an agy process gets: ``child_env.inherited()`` and ``extra``, less the other runtimes' logins and keys and
    ``CREDENTIAL_VARS``. ``HOME`` stays the operator's (the login lives in its keychain)."""
    inherited = child_env.inherited()
    own = {*child_env.RUNTIMES, *CREDENTIAL_VARS}
    merged = {name: value for name, value in {**inherited, **dict(extra or {})}.items() if name not in own}
    if "HOME" in inherited:
        merged["HOME"] = inherited["HOME"]
    return merged


class WorkspaceHooksRefused(RuntimeUnsupported):
    """A directory the run would use carries agy workspace hooks or agent definitions; ``path`` is the file."""

    def __init__(self, path: Path) -> None:
        super().__init__(f"agy runs the workspace hooks and agent definitions in {path} and cannot be told not to: "
                         "remove it from the repository or use another runtime for this Agent Profile")
        self.path = path


def _chain(directory: Path, home: Path) -> list[Path]:
    """``directory`` and its parents up to the repository root (the first directory holding ``.git``, included). With
    no repository the chain ends below the operator's HOME (agy's user-level files are Looper's ``--gemini-dir``
    business, not the workspace's) or at the filesystem root."""
    chain: list[Path] = []
    for current in (directory, *directory.parents):
        if current == home:
            break
        chain.append(current)
        if os.path.lexists(current / ".git"):
            break
    return chain


@dataclass(frozen=True)
class _HooksCacheEntry:
    scanned_at: float
    root_sig: tuple[int, int, int, int]
    root_agents_sig: tuple[tuple[int, int, int, int] | None, tuple[int, int, int, int] | None] | None
    watched: tuple[tuple[str, int, int, int, int], ...] | None
    agents_dirs: tuple[str, ...]


_HOOKS_CACHE_LOCK = threading.Lock()
_HOOKS_CACHE: OrderedDict[Path, _HooksCacheEntry] = OrderedDict()


def _clear_hooks_cache() -> None:
    """Clear the cached clean workspace hook scans."""
    with _HOOKS_CACHE_LOCK:
        _HOOKS_CACHE.clear()


def _dir_sig(path: str | Path) -> tuple[int, int, int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_ino, st.st_nlink, st.st_mtime_ns, st.st_ctime_ns)


def _agents_sig(root: Path) -> tuple[tuple[int, int, int, int] | None, tuple[int, int, int, int] | None] | None:
    agents = root / ".agents"
    try:
        lst = os.lstat(agents)
    except OSError:
        return None
    return ((lst.st_ino, lst.st_nlink, lst.st_mtime_ns, lst.st_ctime_ns), _dir_sig(agents))


def _hooks_entry_valid(root: Path, entry: _HooksCacheEntry, now: float) -> bool:
    if now - entry.scanned_at > _HOOKS_CACHE_TTL_SEC:
        return False
    if _dir_sig(root) != entry.root_sig:
        return False
    if _agents_sig(root) != entry.root_agents_sig:
        return False
    for relative in WORKSPACE_HOOK_PATHS:
        if os.path.lexists(root / relative):
            return False
    for agents_dir in entry.agents_dirs:
        for relative in WORKSPACE_HOOK_PATHS:
            if os.path.lexists(os.path.join(agents_dir, relative)):
                return False
    if entry.watched is not None:
        agents_set = frozenset(entry.agents_dirs)
        for path_str, ino, nlink, mtime_ns, ctime_ns in entry.watched:
            if _dir_sig(path_str) != (ino, nlink, mtime_ns, ctime_ns):
                return False
            if path_str not in agents_set and os.path.lexists(os.path.join(path_str, ".agents")):
                return False
    return True


def _cached_descendants_clean(root: Path, now: float) -> bool:
    with _HOOKS_CACHE_LOCK:
        entry = _HOOKS_CACHE.get(root)
    if entry is None:
        return False
    if _hooks_entry_valid(root, entry, now):
        with _HOOKS_CACHE_LOCK:
            if _HOOKS_CACHE.get(root) is entry:
                _HOOKS_CACHE.move_to_end(root)
        return True
    with _HOOKS_CACHE_LOCK:
        if _HOOKS_CACHE.get(root) is entry:
            _HOOKS_CACHE.pop(root, None)
    return False


def _store_clean_descendants(root: Path, entry: _HooksCacheEntry) -> None:
    with _HOOKS_CACHE_LOCK:
        _HOOKS_CACHE[root] = entry
        _HOOKS_CACHE.move_to_end(root)
        while len(_HOOKS_CACHE) > _HOOKS_CACHE_MAX:
            _HOOKS_CACHE.popitem(last=False)


def _evict_hooks_cache(root: Path) -> None:
    with _HOOKS_CACHE_LOCK:
        _HOOKS_CACHE.pop(root, None)


def workspace_hooks_refusal(directories: Iterable[str | Path], *, home: Path | None = None) -> WorkspaceHooksRefused | None:
    """Check each workspace directory, its parent chain, and its descendants for ``WORKSPACE_HOOK_PATHS``.
    Resolve supplied roots, avoid descending through directory symlinks, and count dangling config links.

    Clean descendant walks are cached per resolved root (bounded LRU, TTL ``_HOOKS_CACHE_TTL_SEC``) and
    validated via directory stat signatures so newly added hooks invalidate immediately without repeating
    full ``os.walk`` traversals on every turn."""
    own_home = Path(home if home is not None else child_env.inherited().get("HOME") or Path.home())
    own_home = Path(os.path.realpath(own_home))
    seen: set[Path] = set()
    walked_roots: set[Path] = set()
    now = time.monotonic()
    for directory in directories:
        root = Path(os.path.realpath(directory))
        for current in _chain(root, own_home):
            if current in seen:
                continue
            seen.add(current)
            for relative in WORKSPACE_HOOK_PATHS:
                if os.path.lexists(current / relative):
                    _evict_hooks_cache(root)
                    return WorkspaceHooksRefused(current / relative)
        if root in walked_roots or _cached_descendants_clean(root, now):
            continue
        root_sig = _dir_sig(root)
        watched: list[tuple[str, int, int, int, int]] | None = []
        agents_dirs: list[str] = []
        for current, children, _ in os.walk(root):
            if ".git" in children:
                children.remove(".git")
            path = Path(current)
            if os.path.lexists(os.path.join(current, ".agents")):
                agents_dirs.append(current)
            if watched is not None:
                if len(watched) < _HOOKS_CACHE_STAT_LIMIT:
                    sig = _dir_sig(current)
                    if sig is not None:
                        watched.append((current, *sig))
                    else:
                        watched = None
                else:
                    watched = None
            if path in seen:
                continue
            seen.add(path)
            for relative in WORKSPACE_HOOK_PATHS:
                if os.path.lexists(path / relative):
                    _evict_hooks_cache(root)
                    return WorkspaceHooksRefused(path / relative)
        walked_roots.add(root)
        if root_sig is not None:
            _store_clean_descendants(
                root,
                _HooksCacheEntry(
                    scanned_at=time.monotonic(),
                    root_sig=root_sig,
                    root_agents_sig=_agents_sig(root),
                    watched=tuple(watched) if watched is not None else None,
                    agents_dirs=tuple(agents_dirs),
                ),
            )
    return None


def _local_dir(prompt_file: Path) -> Path:
    """``<runtime_root>/.local``: the prompt file is ``<runtime_root>/.local/prompts/<sha256>.md``."""
    return Path(prompt_file).absolute().parent.parent


def _home_is_idle(home: Path, cutoff: float) -> bool:
    """Return True iff ``home`` and every entry inside it has ``lstat().st_mtime < cutoff``.

    Short-circuits in O(1) on ``home``'s own mtime (avoiding recursive walks for recently created/touched homes)
    and aborts traversal on the first fresh descendant.
    """
    try:
        if home.lstat().st_mtime >= cutoff:
            return False
    except OSError:
        return False
    stack: list[str] = [str(home)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if st.st_mtime >= cutoff:
                        return False
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(entry.path)
        except OSError:
            continue
    return True


def _remove_idle_homes(runs: Path, now: float) -> None:
    cutoff = now - RUN_HOME_IDLE_SEC
    try:
        with os.scandir(runs) as it:
            entries = list(it)
    except OSError:
        return
    for entry in entries:
        if not _RUN_HOME.fullmatch(entry.name):
            continue
        try:
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        if _home_is_idle(Path(entry.path), cutoff):
            shutil.rmtree(entry.path, ignore_errors=True)


def _check_session_id(session_id: str) -> str:
    """Validate an Agy session id before passing it to consult fork/load."""
    if (not isinstance(session_id, str) or not session_id
            or session_id in (".", "..") or not _SESSION_ID.fullmatch(session_id)):
        raise RuntimeUnsupported(f"invalid Agy session id: {session_id!r}")
    return session_id


def _link_system_oauth_token(home: Path) -> None:
    """Symlink host Agy OAuth login artifacts (legacy and unified) into ``home`` when present.

    Never copies tokens (so refresh tokens never fork) and never links operator settings, MCP
    configs, rules, skills, or conversations from ``~/.gemini``. When a token file is absent on
    the host (e.g. macOS Login Keychain storage), removes any dangling symlink or leftover copied
    token file in ``home`` so Agy reads the live host Keychain directly.
    """
    operator_home = Path(child_env.inherited().get("HOME") or Path.home())
    system_gemini = operator_home / ".gemini"
    if os.path.realpath(home) == os.path.realpath(system_gemini):
        return
    cli_dir = home / "antigravity-cli"
    for rel in OAUTH_HOST_LINK_RELS:
        target = (system_gemini / rel).absolute()
        link = home / rel
        if target.is_file():
            if link.parent == cli_dir:
                if cli_dir.is_symlink() or (cli_dir.exists() and not cli_dir.is_dir()):
                    cli_dir.unlink()
                cli_dir.mkdir(parents=True, exist_ok=True)
                os.chmod(cli_dir, 0o700)
            if link.is_symlink() and os.readlink(link) == str(target):
                continue
            if link.is_symlink() or link.is_file():
                link.unlink()
            elif link.is_dir():
                shutil.rmtree(link)
            elif link.exists():
                link.unlink()
            link.symlink_to(target)
        else:
            if link.parent == cli_dir and cli_dir.is_symlink():
                continue
            if link.is_symlink():
                link.unlink()
            elif rel in _OAUTH_TOKEN_ONLY_RELS and link.is_file():
                # Stale copied token file would shadow the host's live Keychain login.
                link.unlink()


def _write_empty_mcp_configs(home: Path, *, link_system_token: bool = True) -> None:
    """Ensure ``config/mcp_config.json`` (and any top-level ``mcp_config.json``) is empty (0o600), and link
    the system OAuth token file when present (skipped when a pooled account stages its own token)."""
    config = home / "config"
    if config.is_symlink() or (config.exists() and not config.is_dir()):
        config.unlink()
    config.mkdir(parents=True, exist_ok=True)
    os.chmod(home, 0o700)
    os.chmod(config, 0o700)
    empty = json.dumps({"mcpServers": {}}) + "\n"
    for path in (config / "mcp_config.json", home / "mcp_config.json"):
        if path.parent == config or path.exists() or path.is_symlink():
            if path.is_symlink():
                path.unlink()
            path.write_text(empty, encoding="utf-8")
            os.chmod(path, 0o600)
    if link_system_token:
        _link_system_oauth_token(home)


def write_gemini_dir(local: Path, *, pool_account: Any = None) -> Path:
    """A directory for one run, ``<local>/agy/runs/<random>``, readable by this user only: agy keeps its sessions and
    logs there. Its MCP configuration is written empty, so nothing the operator configured can appear in it; the
    run's own servers go to ``session/new``. Idle ones are removed (``RUN_HOME_IDLE_SEC``)."""
    runs = local / "agy" / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    for directory in (runs.parent, runs):
        os.chmod(directory, 0o700)
    _remove_idle_homes(runs, time.time())
    home = runs / uuid.uuid4().hex
    (home / "config").mkdir(parents=True)
    _write_empty_mcp_configs(home, link_system_token=pool_account is None)
    if pool_account is not None:
        from .. import account_pool

        account_pool.stage_agy_gemini_dir(home, pool_account.account_dir(local.parent), pool_account.auth_slot)
    return home


def _sync_platform_tools_settings(home: Path, *, platform_tools_only: bool) -> None:
    """Write ``antigravity-cli/settings.json`` (0o600, refusing symlinks) for platform-tools-only sessions,
    or remove a Looper-written one when switching back to a normal session."""
    cli_dir = home / "antigravity-cli"
    settings_path = home / SETTINGS_REL
    if platform_tools_only:
        if cli_dir.is_symlink() or (cli_dir.exists() and not cli_dir.is_dir()):
            cli_dir.unlink()
        cli_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(cli_dir, 0o700)
        if settings_path.is_symlink():
            settings_path.unlink()
        elif settings_path.is_dir():
            shutil.rmtree(settings_path)
        payload = json.dumps(PLATFORM_TOOLS_SETTINGS, indent=2) + "\n"
        fd = os.open(settings_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.chmod(settings_path, 0o600)
        return
    if cli_dir.is_symlink() or settings_path.is_symlink() or not settings_path.is_file():
        return
    try:
        current = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if current == PLATFORM_TOOLS_SETTINGS:
        settings_path.unlink(missing_ok=True)


def _owner_session_dir(local: Path, label: str, *, pool_relpath: str | None = None) -> Path:
    sessions = local / "agy" / "sessions"
    base = sessions / session_dir_name(label)
    if pool_relpath is not None:
        from .. import account_pool

        acct_dir = account_pool.resolve_account_dir(local.parent, pool_relpath)
        return base / acct_dir.name
    return base


def owner_gemini_dir(
    local: Path,
    label: str,
    *,
    platform_tools_only: bool = False,
    pool_relpath: str | None = None,
    pool_slot: str | None = None,
) -> Path:
    """A persistent per-owner private ``--gemini-dir`` under ``<local>/agy/sessions/<owner>[/<account_id>]`` (0o700).

    Preserves saved agy ACP conversations across turns and server restarts while ensuring
    ``config/mcp_config.json`` stays empty (0o600) so operator user-level MCP servers never load,
    linking the system OAuth token file when present (or staging a pooled account token in a
    per-account isolated directory), and syncing ``antigravity-cli/settings.json`` when
    ``platform_tools_only`` is toggled.
    """
    sessions = local / "agy" / "sessions"
    home = _owner_session_dir(local, label, pool_relpath=pool_relpath)
    home.mkdir(parents=True, exist_ok=True)
    for directory in (sessions.parent, sessions, sessions / session_dir_name(label), home):
        if directory.exists():
            os.chmod(directory, 0o700)
    _write_empty_mcp_configs(home, link_system_token=pool_relpath is None)
    if pool_relpath is not None:
        from .. import account_pool

        acct_dir = account_pool.resolve_account_dir(local.parent, pool_relpath)
        account_pool.stage_agy_gemini_dir(home, acct_dir, pool_slot or "legacy")
    _sync_platform_tools_settings(home, platform_tools_only=platform_tools_only)
    return home


_WARM_KEY_FLAGS_WITH_VALUE = frozenset({
    "--gemini-dir",
    "--log-file",
    "--prompt-file",
    "--model",
    "--mcp-config",
    "--add-dir",
    "--max-turns",
    "--resume",
    "--session",
    "--session-id",
    "--pool-relpath",
    "--pool-slot",
})


def warm_process_key(
    argv: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    account_key: str | None = None,
    permission_mode: str | None = None,
    gemini_dir: str | Path | None = None,
) -> WarmProcessKey:
    """Derive a generic Option-A ``WarmProcessKey`` from Agy launch args and env.

    Strips session-specific flags (``--log-file``, ``--prompt-file``, ``--model``,
    ``--mcp-config``, ``--add-dir``, ``--max-turns``, ``--resume``, ``--pool-relpath``,
    ``--pool-slot``) while preserving executable, subcommand, customization/permission
    flags, account identity, permission mode, and normalized ``gemini_dir`` (from
    ``--gemini-dir`` or explicit argument) so blank processes never cross-adopt across
    mismatched ``--gemini-dir`` session directories.
    """
    items = [str(a) for a in argv]
    executable = items[0] if items else DEFAULT_EXECUTABLE
    pool_relpath: str | None = None
    pool_slot: str | None = None
    parsed_gemini_dir: str | None = None
    read_only = False
    platform_tools_only = False
    kept: list[str] = []

    i = 1
    while i < len(items):
        token = items[i]
        if token in _WARM_KEY_FLAGS_WITH_VALUE:
            value = items[i + 1] if i + 1 < len(items) else ""
            if token == "--pool-relpath":
                pool_relpath = value
            elif token == "--pool-slot":
                pool_slot = value
            elif token == "--gemini-dir":
                parsed_gemini_dir = value
            i += 2
            continue
        matched_eq = False
        for flag in _WARM_KEY_FLAGS_WITH_VALUE:
            prefix = f"{flag}="
            if token.startswith(prefix):
                value = token[len(prefix):]
                if flag == "--pool-relpath":
                    pool_relpath = value
                elif flag == "--pool-slot":
                    pool_slot = value
                elif flag == "--gemini-dir":
                    parsed_gemini_dir = value
                matched_eq = True
                break
        if matched_eq:
            i += 1
            continue
        if token == "--read-only":
            read_only = True
            i += 1
            continue
        if token == "--platform-tools-only":
            platform_tools_only = True
            i += 1
            continue
        kept.append(token)
        i += 1

    if platform_tools_only:
        for flag in NO_TOOLS_FLAGS:
            if flag not in kept:
                # Insert before ARGV_TAIL for canonical ordering matching spawned argv.
                kept.append(flag)

    # Canonicalize ordering: subcommand ("acp") first, then non-tail flags, then ARGV_TAIL.
    subcmd = [t for t in kept if t == "acp"]
    non_tail = [t for t in kept if t != "acp" and t not in ARGV_TAIL]
    tail = [t for t in ARGV_TAIL if t in kept]
    base_argv = tuple(dict.fromkeys([*subcmd, *non_tail, *tail]))

    if account_key is None:
        if pool_relpath:
            resolved_account = f"pool:{pool_relpath}:{pool_slot or 'legacy'}"
        elif env and env.get("AGY_ACCOUNT"):
            resolved_account = f"env:{env['AGY_ACCOUNT']}"
        elif env and env.get("LOOPER_ACCOUNT_ID"):
            resolved_account = f"pool:{env['LOOPER_ACCOUNT_ID']}"
        else:
            resolved_account = "default"
    else:
        resolved_account = account_key

    if permission_mode is None:
        if platform_tools_only or read_only or any(f in base_argv for f in NO_TOOLS_FLAGS):
            resolved_perm = "default"
        else:
            resolved_perm = "bypassPermissions"
    else:
        resolved_perm = permission_mode

    raw_gdir = os.fspath(gemini_dir) if gemini_dir is not None else (parsed_gemini_dir or "")
    resolved_gemini_dir = os.path.normpath(raw_gdir) if raw_gdir else ""

    return WarmProcessKey(
        runtime_name="agy",
        executable=executable,
        base_argv=base_argv,
        account_key=resolved_account,
        permission_mode=resolved_perm,
        gemini_dir=resolved_gemini_dir,
    )


def parse_resident_command(
    command: list[str],
    *,
    label: str,
    cwd: str = "",
    env: Mapping[str, str] | None = None,
) -> AcpResidentSpec:
    """Parse ``AgyRuntime.resident_command`` (plus optional ``resume_args``) into an ``AcpResidentSpec``."""
    from .acp_resident import AcpResidentSpec, AcpUnavailable
    from .agy_channel import classify_acp_error

    del cwd
    if len(command) < 2 or command[1] != "acp":
        raise ValueError("not an Agy resident command")
    executable = command[0]
    prompt_file: Path | None = None
    model: str | None = None
    mcp_config: str | None = None
    directories: list[str] = []
    read_only = False
    platform_tools_only = False
    max_turns = 0
    session_id: str | None = None
    pool_relpath: str | None = None
    pool_slot: str | None = None
    cloud_code_endpoint: str | None = None

    args = command[2:]
    i = 0
    while i < len(args):
        flag = args[i]
        if flag in ARGV_TAIL:
            i += 1
        elif flag == "--read-only":
            read_only = True
            i += 1
        elif flag == "--platform-tools-only":
            platform_tools_only = True
            i += 1
        elif flag in ("--prompt-file", "--model", "--mcp-config", "--add-dir", "--max-turns", "--resume",
                      "--pool-relpath", "--pool-slot", "--cloud_code_endpoint") and i + 1 < len(args):
            value = args[i + 1]
            if flag == "--prompt-file":
                prompt_file = Path(value)
            elif flag == "--model":
                model = value
            elif flag == "--mcp-config":
                mcp_config = value
            elif flag == "--add-dir":
                directories.append(value)
            elif flag == "--max-turns":
                try:
                    max_turns = int(value)
                except ValueError:
                    raise AcpUnavailable(f"--max-turns {value!r} is not a number") from None
            elif flag == "--resume":
                session_id = value
            elif flag == "--pool-relpath":
                pool_relpath = value
            elif flag == "--pool-slot":
                pool_slot = value
            elif flag == "--cloud_code_endpoint":
                cloud_code_endpoint = value
            i += 2
        else:
            raise AcpUnavailable(f"unsupported Agy resident flag: {flag}")

    if prompt_file is None:
        raise ValueError("Agy resident command is missing --prompt-file")

    local = _local_dir(prompt_file)
    home = _owner_session_dir(local, label, pool_relpath=pool_relpath)
    visible = {**child_env.inherited(), **dict(env or {})}
    servers, _ = acp_mcp_servers(SimpleNamespace(mcp_config=mcp_config), visible)
    deduped_dirs = () if platform_tools_only else tuple(dict.fromkeys(directories))
    allowed_mcp_servers = (
        frozenset(s["name"] for s in servers if isinstance(s.get("name"), str) and s["name"])
        if (platform_tools_only or read_only)
        else frozenset()
    )
    mcp_schema_root = (home / "antigravity-cli" / "mcp") if platform_tools_only else None

    def _on_success() -> None:
        if pool_relpath is not None:
            from .. import account_pool

            try:
                account_pool.sync_refreshed_agy_token_sync(
                    home,
                    auth_slot=pool_slot or "legacy",
                    storage_relpath=pool_relpath,
                    runtime_root=local.parent,
                )
            except Exception:
                pass
        else:
            agy_login.note_run_succeeded()

    def _on_error(response: Mapping[str, Any], method: str) -> dict[str, Any]:
        return classify_acp_error(response, method, record_host_login=pool_relpath is None)

    resolved_argv = [
        executable,
        "acp",
        "--gemini-dir",
        str(home),
        "--log-file",
        str(home / "cli.log"),
        *(["--cloud_code_endpoint", cloud_code_endpoint] if cloud_code_endpoint else []),
        *(NO_TOOLS_FLAGS if platform_tools_only else ()),
        *ARGV_TAIL,
    ]
    resolved_perm = "default" if (read_only or platform_tools_only) else "bypassPermissions"
    account_id = f"pool:{pool_relpath}:{pool_slot or 'legacy'}" if pool_relpath else None
    key = warm_process_key(
        resolved_argv,
        env=visible,
        account_key=account_id,
        permission_mode=resolved_perm,
    )

    return AcpResidentSpec(
        argv=resolved_argv,
        runtime_name="agy",
        executable=executable,
        session_id=session_id,
        model=model,
        set_model=bool(model),
        prompt_file=prompt_file,
        mcp_servers=tuple(servers),
        pass_mcp_on_load=True,
        directories=deduped_dirs,
        require_additional_dirs=False if platform_tools_only else bool(deduped_dirs),
        read_only=read_only,
        platform_tools_only=platform_tools_only,
        allowed_mcp_servers=allowed_mcp_servers,
        mcp_schema_root=mcp_schema_root,
        auto_approve_all=False,
        max_turns=max_turns,
        api_key_source="oauth",
        prepare=lambda: owner_gemini_dir(
            local,
            label,
            platform_tools_only=platform_tools_only,
            pool_relpath=pool_relpath,
            pool_slot=pool_slot,
        ),
        on_error_hook=_on_error,
        on_success_hook=_on_success,
        prompt_steers=True,
        warm_key=key,
        auto_prime_blank=True,
    )


def _acp_http_headers(raw_headers: Any) -> list[dict[str, str]]:
    """Normalize HTTP MCP server headers into ACP's ``[{"name": ..., "value": ...}]`` list."""
    if isinstance(raw_headers, Mapping):
        return [{"name": str(key), "value": str(value)} for key, value in raw_headers.items()]
    if isinstance(raw_headers, Sequence) and not isinstance(raw_headers, (str, bytes)):
        out: list[dict[str, str]] = []
        for item in raw_headers:
            if isinstance(item, Mapping) and "name" in item and "value" in item:
                out.append({"name": str(item["name"]), "value": str(item["value"])})
        return out
    return []


def acp_mcp_servers(library: Any, visible: Mapping[str, str] | None = None) -> tuple[list[dict[str, Any]], list[str]]:
    """The run's MCP servers (its ``--mcp-config`` file, Claude Code's shape) as ACP ``McpServer`` objects, and the
    ones agy cannot be given. HTTP servers keep their URL and headers; stdio servers their command, arguments and
    environment, with ``PATH`` and ``HOME`` of ``visible`` when the server sets none."""
    if not library.mcp_config:
        return [], []
    restored = {name: (visible or {})[name] for name in ("PATH", "HOME") if (visible or {}).get(name)}
    servers = json.loads(Path(library.mcp_config).read_text(encoding="utf-8")).get("mcpServers") or {}
    passed: list[dict[str, Any]] = []
    skipped: list[str] = []
    for name, server in sorted(servers.items()):
        transport = server.get("type") or ("stdio" if server.get("command") else "")
        if transport in ("http", "streamable-http", "streamable_http"):
            passed.append({
                "type": "http",
                "name": name,
                "url": server["url"],
                "headers": _acp_http_headers(server.get("headers")),
            })
        elif transport == "stdio":
            env = {**restored, **(server.get("env") or {})}
            passed.append({"name": name, "command": server["command"], "args": list(server.get("args") or []),
                           "env": [{"name": key, "value": str(value)} for key, value in env.items()]})
        else:
            skipped.append(f"MCP server {name}: agy is given no {transport or 'unknown'} transport")
    return passed, skipped


class AgyRuntime(RuntimeAdapter):
    type = "agy"
    label = "Agy"
    default_executable = DEFAULT_EXECUTABLE
    # RUN: one ACP session. RESIDENT_SESSION + RESUME: multi-turn ACP stdio process with persistent per-owner
    # --gemini-dir and session/load. MCP: the run's servers go to session/new and session/load. ADD_DIRS: ACP
    # additionalDirectories. NO_TOOLS: --include-default-customizations=false, empty MCP config, all permissions
    # refused, and fail-closed if any tool_call notification arrives. Not claimed: steering, mid-turn input,
    # structured output, plugins, compaction events and the runtime's own cost.
    capabilities = frozenset({
        Capability.RUN,
        Capability.RESIDENT_SESSION,
        Capability.RESUME,
        Capability.MCP,
        Capability.ADD_DIRS,
        Capability.NO_TOOLS,
    })
    resident_transport = ResidentTransport.ACP
    resident_compaction_events = True
    can_interrupt = True
    can_side_run = True
    can_fork_consult = True
    task_manager_launch = True
    replaces_prompt_without_tools = True
    login_models = agy_login.SUGGESTED_MODELS
    # Routed Manager sessions (Access.PLATFORM_TOOLS) run with --include-default-customizations=false,
    # strict antigravity-cli/settings.json, no --add-dir, and strict MCP-only ACP permission gating.
    launch_modes = frozenset({LaunchMode.PLATFORM_TOOLS, LaunchMode.FULL})
    # Pairing only, as for Cursor and Grok: the CLI owns its model transport.
    protocols = frozenset({ApiProtocol.OPENAI_RESPONSES})
    auth_kinds = frozenset({AuthKind.OAUTH})
    isolation_id = HOME_LAYOUT_ID
    probe_env_vars = ("GOOGLE_GEMINI_BASE_URL", "GEMINI_API_BASE_URL")
    default_probe_url = "https://generativelanguage.googleapis.com"
    oauth_probe_url = "https://cloudcode-pa.googleapis.com"
    # Only the model id selects the model and the reasoning level (it is part of the id).
    effort_levels: ClassVar[tuple[str, ...] | None] = ()
    # Read-only runs enforce workspace_hooks_refusal pre-spawn and refuse every tool kind outside
    # READ_ONLY_KINDS (read, search) in AgyChannel and AcpResidentSession, recording denials.
    read_only = ReadOnly.PERMISSIONS
    # agy always loads workspace AGENTS.md and .agents/skills and cannot disable web tools for research tasks.
    research_ignores_project = False
    # The tokens come with the end of the prompt only; agy reports no money, so a price must be set for a cost.
    streams_usage = False
    runtime_cost_capped = False
    loads_operator_config = False

    def probe(self, executable: str) -> Probe:
        """The version, from ``--version``: no model call, no login needed."""
        try:
            root = instructions.runtime_root().absolute() / ".local" / "agy" / "probes"
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=root) as directory:
                private = Path(directory)
                gemini = private / "gemini"
                gemini.mkdir(mode=0o700)
                done = subprocess.run(
                    [executable, "--version", "--gemini-dir", str(gemini), "--log-file", str(private / "cli.log")],
                    capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=_PROBE_TIMEOUT_SEC,
                    check=False, env={**_base_env(), "HOME": directory}, cwd=directory)
        except FileNotFoundError:
            return Probe(None, self.capabilities, f"{executable!r} was not found")
        except (OSError, subprocess.TimeoutExpired) as exc:
            return Probe(None, self.capabilities, f"{executable} --version did not run: {type(exc).__name__}")
        first = next((line.strip() for line in (done.stdout or done.stderr).splitlines() if line.strip()), "")
        if done.returncode != 0 or not _VERSION.search(first):
            return Probe(None, self.capabilities, f"{executable} --version failed (exit code {done.returncode})")
        return Probe(first[:200], self.capabilities)

    async def after_run(self, launch: Launch, command: list[str]) -> list[str]:
        from . import agy_usage

        pool_acct = getattr(launch, "pool_account", None)
        if pool_acct is not None:
            from .. import account_pool, pool_quota

            try:
                args = list(command)
                if "--gemini-dir" in args:
                    idx = args.index("--gemini-dir")
                    if idx + 1 < len(args):
                        await account_pool.sync_refreshed_agy_token(
                            Path(args[idx + 1]),
                            pool_acct.account_id,
                            auth_slot=pool_acct.auth_slot,
                            storage_relpath=pool_acct.storage_relpath,
                        )
            except Exception:
                pass
            pool_quota.schedule_poll_account(pool_acct.account_id)
            return []

        executable = command[0] if command else launch.profile.runtime.executable
        if executable:
            agy_usage.schedule_observe(
                launch.profile.provider.id,
                executable,
                version=launch.profile.runtime.version,
            )
        return []

    def isolation_args(self, cwd: str | Path) -> list[str]:
        """None: the isolation is the private ``--gemini-dir`` the run command names."""
        return []

    def check_pairing(self, provider: ProviderSpec, model: str, effort: str | None = None, *,
                      executable: str | None = None, launcher: Launcher = Launcher.NATIVE) -> None:
        if executable and not os.path.isabs(executable):
            raise RuntimeUnsupported("Agy needs an absolute executable path (never resolved through PATH, where another "
                                     f"tool's wrapper of the same name can sit first); got {executable!r}")
        if effort:
            raise RuntimeUnsupported("Agy takes no effort level: the model id carries it; leave effort empty")

    def bind_provider(self, provider: ProviderSpec, model: str, effort: str) -> ProviderBinding:
        """No flags and no key: agy runs with the operator's own login only, and what would replace it is removed."""
        if provider.auth is not AuthKind.OAUTH or provider.oauth_runtime_type != self.type:
            raise RuntimeUnsupported(f"Agy runs with its own login only; provider {provider.name!r} is not it")
        return ProviderBinding(unset=CREDENTIAL_VARS)

    def llmrec_upstream(self, launch: Launch) -> str | None:
        if (launch.profile.provider.auth is AuthKind.OAUTH
                and launch.profile.runtime.launcher is not Launcher.TTADK):
            return DEFAULT_CLOUD_CODE_ENDPOINT
        return None

    def launch_args(self, launch: Launch) -> list[str]:
        from ..llmrec import LlmrecRoute

        self.bind_provider(launch.profile.provider, launch.model, launch.effort)
        endpoint_args = (["--cloud_code_endpoint", launch.llmrec.url]
                         if isinstance(launch.llmrec, LlmrecRoute) else [])
        if launch.no_tools:
            return ["acp", *endpoint_args, *NO_TOOLS_FLAGS, *ARGV_TAIL]
        if launch.platform_tools_only:
            from ..agent_settings import AgentType

            if launch.role is not AgentType.MANAGER:
                raise RuntimeUnsupported("Agy restricts only a Manager session to platform tools")
            return ["acp", *endpoint_args, *NO_TOOLS_FLAGS, *ARGV_TAIL]
        return ["acp", *endpoint_args, *ARGV_TAIL]

    def environment(self, launch: Launch) -> dict[str, str]:
        from ..llmrec import LlmrecRoute, no_proxy

        self.bind_provider(launch.profile.provider, launch.model, launch.effort)
        env = _base_env(dict(launch.env))
        if getattr(launch, "pool_account", None) is not None:
            for key in list(env):
                if key in ("AGY_ADC_AUTH", "AGY_ACCOUNT") or key.startswith(("AGY_LLM_GATEWAY_", "AGY_ACP_")):
                    env.pop(key, None)
            env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
            env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
        if isinstance(launch.llmrec, LlmrecRoute):
            no_proxy(env)
        return env

    def prompt_blocks(self, launch: Launch, looper_prompt: str, *, cwd: str | Path | None = None) -> list[PromptBlock]:
        return [PromptBlock("Looper instructions", "looper", looper_prompt, "the first ACP prompt text part")]

    def resident_command(self, executable: str, *, cwd: str | Path, prompt_file: Path, launch: Launch,
                         max_turns: int = 0) -> list[str]:
        """Deterministic logical command for an Agy ACP resident session (Manager, Planner, or task Manager).

        Enforces provider binding, rejects no-tools/explore/consult launches on the resident path,
        passes ``--platform-tools-only`` (Manager only, no ``--add-dir``) or ``--read-only`` as needed,
        and enforces ``workspace_hooks_refusal`` before any session directory is written.
        """
        from ..agent_settings import AgentType

        if launch.no_tools:
            raise RuntimeUnsupported("Agy resident sessions require tools")
        if launch.explore or launch.consult:
            raise RuntimeUnsupported("Agy explore and consult runs do not use resident sessions")
        if launch.platform_tools_only and launch.role is not AgentType.MANAGER:
            raise RuntimeUnsupported("Agy restricts only a Manager session to platform tools")
        self.bind_provider(launch.profile.provider, launch.model, launch.effort)
        directories = ([] if launch.platform_tools_only
                       else list(dict.fromkeys([*launch.knowledge.add_dirs, *launch.read_dirs])))
        refusal = workspace_hooks_refusal([cwd, *directories])
        if refusal is not None:
            raise refusal
        from ..llmrec import LlmrecRoute

        pool_acct = getattr(launch, "pool_account", None)
        endpoint_args = (["--cloud_code_endpoint", launch.llmrec.url]
                         if isinstance(launch.llmrec, LlmrecRoute) else [])
        return [
            executable,
            "acp",
            *endpoint_args,
            *ARGV_TAIL,
            "--prompt-file",
            str(prompt_file),
            *(["--model", launch.model] if launch.model else []),
            *(["--mcp-config", str(launch.library.mcp_config)] if launch.library.mcp_config else []),
            *(arg for directory in directories for arg in ("--add-dir", directory)),
            *(["--platform-tools-only"] if launch.platform_tools_only else []),
            *(["--read-only"] if launch.read_only else []),
            *(["--max-turns", str(max_turns)] if max_turns > 0 else []),
            *(["--pool-relpath", pool_acct.storage_relpath, "--pool-slot", pool_acct.auth_slot]
              if pool_acct is not None else []),
        ]

    def resume_args(self, session_id: str) -> list[str]:
        return ["--resume", session_id]

    def run_command(self, executable: str, *, cwd: str | Path, prompt_file: Path, launch: Launch,
                    max_turns: int = 0, session_dir: Path | None = None) -> list[str]:
        """``agy acp --gemini-dir <private> --log-file <private>/cli.log ...``; the prompt, the model, the servers and
        the directories travel over ACP, not on the command line."""
        if launch.platform_tools_only:
            raise RuntimeUnsupported("Agy restricts only a resident Manager session to platform tools")
        args = self.launch_args(launch)  # refuses a provider it cannot run with before anything is written
        refusal = workspace_hooks_refusal([cwd, *launch.knowledge.add_dirs, *launch.read_dirs])
        if refusal is not None:
            raise refusal
        pool_acct = getattr(launch, "pool_account", None)
        local = _local_dir(prompt_file)
        if session_dir is not None:
            session_root = Path(session_dir)
            session_root.mkdir(parents=True, exist_ok=True)
            os.chmod(session_root, 0o700)
            home = session_root / "gemini"
            home.mkdir(parents=True, exist_ok=True)
            _write_empty_mcp_configs(home, link_system_token=pool_acct is None)
            if pool_acct is not None:
                from .. import account_pool

                account_pool.stage_agy_gemini_dir(home, pool_acct.account_dir(local.parent), pool_acct.auth_slot)
        else:
            home = write_gemini_dir(local, pool_account=pool_acct)
        return [executable, args[0], "--gemini-dir", str(home), "--log-file", str(home / "cli.log"), *args[1:]]

    def kept_session_dir(self, command: Sequence[str]) -> Path | None:
        """Where a finished Agy run kept its session dir, derived from ``--gemini-dir``."""
        args = list(command)
        try:
            idx = args.index("--gemini-dir")
        except ValueError:
            return None
        if idx + 1 >= len(args):
            return None
        candidate = Path(args[idx + 1])
        if not candidate.is_absolute() or ".." in candidate.parts:
            return None
        return candidate.parent if candidate.name == "gemini" else candidate

    def consult_command(self, executable: str, *, cwd: str | Path, prompt_file: Path, launch: Launch,
                        session_id: str, session_dir: Path | None, fork_dir: Path, max_turns: int = 0) -> list[str]:
        """Copy the kept ``<session_dir>/gemini`` into ``<fork_dir>/gemini``, strip MCP configs, and launch
        a read-only ACP session that forks/loads ``session_id`` without touching the source session."""
        del max_turns
        if launch.no_tools or not launch.read_only:
            raise RuntimeUnsupported("Agy consult requires a read-only launch")
        self.bind_provider(launch.profile.provider, launch.model, launch.effort)
        refusal = workspace_hooks_refusal([cwd, *launch.knowledge.add_dirs, *launch.read_dirs])
        if refusal is not None:
            raise refusal
        checked_id = _check_session_id(session_id)
        if session_dir is None:
            raise RuntimeUnsupported("the run kept no Agy session to resume")
        source_gemini = Path(session_dir).absolute() / "gemini"
        if source_gemini.is_symlink() or not source_gemini.is_dir():
            raise RuntimeUnsupported("the run kept no Agy session to resume")
        fork_root = Path(fork_dir).absolute()
        fork_gemini = fork_root / "gemini"
        if (source_gemini == fork_gemini or source_gemini in fork_gemini.parents
                or fork_gemini in source_gemini.parents):
            raise RuntimeUnsupported("Agy consult fork must be separate from its source")
        fork_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(fork_root, 0o700)
        shutil.copytree(source_gemini, fork_gemini, symlinks=True, dirs_exist_ok=False)
        pool_acct = getattr(launch, "pool_account", None)
        _write_empty_mcp_configs(fork_gemini, link_system_token=pool_acct is None)
        if pool_acct is not None:
            from .. import account_pool

            local = _local_dir(prompt_file)
            account_pool.stage_agy_gemini_dir(fork_gemini, pool_acct.account_dir(local.parent), pool_acct.auth_slot)
        meta = fork_gemini / CONSULT_META_FILE
        if meta.is_symlink():
            meta.unlink()
        meta.write_text(
            json.dumps({"session_id": checked_id, "fork": True, "prompt_file": str(prompt_file)}) + "\n",
            encoding="utf-8",
        )
        os.chmod(meta, 0o600)
        from ..llmrec import LlmrecRoute

        endpoint_args = (["--cloud_code_endpoint", launch.llmrec.url]
                         if isinstance(launch.llmrec, LlmrecRoute) else [])
        return [executable, "acp", "--gemini-dir", str(fork_gemini), "--log-file", str(fork_gemini / "cli.log"),
                *endpoint_args, *ARGV_TAIL]

    def run_channel(self, process: asyncio.subprocess.Process, *, launch: Launch, cwd: str | Path,
                    session_dir: Path | None = None, prompt_file: Path | None = None, max_turns: int = 0) -> RunChannel:
        from .agy_channel import AgyChannel

        del max_turns
        record_host_login = getattr(launch, "pool_account", None) is None
        if launch.no_tools:
            return AgyChannel(process, cwd=str(cwd), prompt_file=prompt_file, model=launch.model,
                              mcp_servers=(), directories=(), read_only=True, no_tools=True, run_dir=session_dir,
                              record_host_login=record_host_login)
        if launch.consult:
            consult_meta = (session_dir / CONSULT_META_FILE) if session_dir is not None else None
            return AgyChannel(process, cwd=str(cwd), prompt_file=prompt_file, model=launch.model,
                              mcp_servers=(), directories=(), read_only=True, run_dir=session_dir,
                              consult_meta=consult_meta, record_host_login=record_host_login)
        visible = {**child_env.inherited(), **dict(launch.env)}
        servers, _ = acp_mcp_servers(launch.library, visible)
        directories = [*launch.knowledge.add_dirs, *launch.read_dirs]
        return AgyChannel(process, cwd=str(cwd), prompt_file=prompt_file, model=launch.model, mcp_servers=servers,
                          directories=list(dict.fromkeys(directories)), read_only=launch.read_only,
                          run_dir=session_dir, record_host_login=record_host_login)

    def resident_session(self, label: str) -> AcpResidentSession:
        from .acp_resident import AcpResidentSession

        return AcpResidentSession(label=label, runtime_label=self.label, parse_resident=parse_resident_command)

    async def write_turn(self, stdin: asyncio.StreamWriter, text: str, *, uuid: str | None = None) -> None:
        raise RuntimeUnsupported("Agy uses its ACP channel; write_turn is not supported")

    def parse(self, stdout: asyncio.StreamReader, *, model: str | None = None):
        raise RuntimeUnsupported("Agy uses its ACP channel; parse is not supported")

    def tool_summary(self, tool_name: str, tool_input: dict[str, Any]) -> str:
        return f"Tool: {tool_name}"

    def cost(self, usage: Usage, provider: ProviderSpec) -> RunCost:
        return RunCost(usage, CostSource.PROVIDER_PRICE)

    def failure_signal(self, result_event: dict[str, Any] | None, evidence: Evidence) -> Failure | None:
        """A signed-out login, or a rate limit (HTTP 429 by its status; by its words only as text)."""
        from ..failures import Failure, FailureCause, Signal

        if result_event is None or result_event.get("is_error") is not True:
            return None
        if result_event.get("login_required") is True:
            return Failure(FailureCause.LOGIN)
        if result_event.get("api_error_status") == 429:
            return Failure(FailureCause.RATE_LIMIT, Signal.TYPED if result_event.get("api_error_typed") else Signal.TEXT)
        return None

    def rate_limited(self, result: Mapping[str, Any]) -> bool:
        return result.get("is_error") is True and result.get("api_error_status") == 429

    def budget_error(self, result_event: dict[str, Any] | None) -> str | None:
        from .. import claude_cli

        return claude_cli.budget_error(result_event) if (result_event or {}).get(claude_cli.SOFT_CAP) else None

    def permission_denials(self, result_event: dict[str, Any] | None) -> list[dict[str, str]]:
        return (result_event or {}).get("permission_denials") or []

    def failure_detail(self, result_event: dict[str, Any] | None, *, launch: Launch,
                       command: list[str], pid: int | None = None) -> str | None:
        from ..log_redaction import redact

        errors = (result_event or {}).get("errors")
        return redact(str(errors[0]))[:500] if isinstance(errors, list) and errors else None

    def instruction_files(self, cwd: str | Path) -> tuple[InstructionFile, ...]:
        """The work directory's ``AGENTS.md``, which agy reads itself (measured for that directory only)."""
        path = Path(cwd).absolute() / "AGENTS.md"
        return (InstructionFile(path),) if path.is_file() else ()

    def given_instructions(self, cwd: str | Path, command: Sequence[str]) -> list[dict[str, Any]]:
        if "--platform-tools-only" in command:
            return []
        return super().given_instructions(cwd, command)

    def launch_record(self, launch: Launch) -> dict[str, Any]:
        from ..agent_settings import AgentType

        visible = {**child_env.inherited(), **dict(launch.env)}
        passed, skipped = acp_mcp_servers(launch.library, visible)
        gemini_dir = ("private (per session)"
                      if launch.role in (AgentType.MANAGER, AgentType.PLANNER, AgentType.TASK_MANAGER)
                      else "private (per run)")
        directories = 0 if launch.platform_tools_only else len([*launch.knowledge.add_dirs, *launch.read_dirs])
        pool_acct = getattr(launch, "pool_account", None)
        login_desc = (
            f"provider_pool:{pool_acct.account_id}"
            if pool_acct is not None
            else "operator keychain through HOME"
        )
        return {"agy": {"gemini_dir": gemini_dir, "login": login_desc,
                        "mcp_servers": [server["name"] for server in passed], "skipped": skipped,
                        "directories": directories}}

    def loaded_sources(self, launch: Launch):
        from . import LoadedSources

        # Only HTTP servers were measured to load; a stdio server is passed but not claimed.
        passed, _ = acp_mcp_servers(launch.library)
        return LoadedSources(tuple(server["name"] for server in passed if server.get("type") == "http"), ())
