"""The operator's knowledge vault: its setting, bounded reads and confined, single-note writes.

Projects opt in. Files stay in the operator's directory; Looper commits only
the note it wrote, under a lock for that vault, after checking its sha256.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import ntpath
import os
import re
import signal
import stat
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from .. import child_env
from ..db import projects as db_projects, system_settings, tasks as db_tasks
from . import vault_obs_srv
from .ops import ErrorCode, OpError
from .project_execution import ProjectExecution

SETTING_KEY = "knowledge_vault"
FILES = "files"
OBS_SRV = "obs-srv"
WHOLE_VAULT = "whole_vault"
DEFAULT_PROFILE_SOURCE = "关于我.md"
READ_MAX_BYTES = WRITE_MAX_BYTES = 64 * 1024
RUN_WRITE_MAX_BYTES = 256 * 1024
SEARCH_FILE_MAX_BYTES = 512 * 1024
SEARCH_MAX_FILES = 10_000
SEARCH_MAX_BYTES = 32 * 1024 * 1024
SEARCH_MAX_SECONDS = 5.0
SEARCH_DEFAULT_LIMIT = 10
SEARCH_MAX_LIMIT = 30
SNIPPET_MAX_CHARS = REASON_MAX_CHARS = 200
RULES_MAX_CHARS = 16_000
GIT_TIMEOUT_SECONDS = 30

_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_LOCK = threading.Lock()


@dataclass(frozen=True)
class VaultConfig:
    path: Path | None  # None for the obs-srv backend: there is no local directory
    writable: tuple[str, ...]
    rules_file: str | None
    # The default Manager may search and read it in the user's own turns (``ops.manager_vault``); off by default.
    manager_read: bool = False
    # Non-default Domain Bots may also search and read it in operator-only turns (``ops.manager_vault``); off by default.
    domain_bot_read: bool = False
    profile_source: str = DEFAULT_PROFILE_SOURCE
    worktree_root: Path | None = None
    backend: str = FILES
    obs_url: str | None = None
    token_file: Path | None = None
    # The obs-srv token stored in the setting (write-only: no view returns it); at most one of it and token_file.
    token: str | None = field(default=None, repr=False)
    vault_name: str | None = None  # the obs-srv vault the requests name; None: the key's only vault
    # The obs-srv admin address, when the setting names one: Looper never calls it; the Manager's shell sandbox denies it.
    admin_url: str | None = None
    # The registry of folders Looper's own runs (a Planner, a Worker, a room seat: no operator in the turn) may
    # write. Each lies inside a writable folder; empty by default, so an unattended run writes nowhere. A write
    # outside it is refused; only an operator-confirmed write keeps the writable-folder rule alone.
    generated: tuple[str, ...] = ()
    # obs-srv only: a vault-relative folder the backend is confined to. Searches stay inside it, reads and writes are
    # joined to it, every path the model sees is relative to it. None: the whole vault, as before.
    root: str | None = None
    # obs-srv only: the explicit choice to read the whole vault (no root). A setting with neither a root nor this is
    # "scope not configured" and is refused for use, never read as the whole vault.
    whole_vault: bool = False

    def folders(self) -> str:
        return ", ".join(f"{w}/" for w in self.writable)

    def generated_text(self) -> str:
        """The folders a role's looper_vault_write may write: what it is told and what a refusal names."""
        return ", ".join(f"{w}/" for w in self.generated)


def _check_generated(raw: Mapping, writable: Sequence[str], root: str | None = None) -> tuple[str, ...]:
    """The ``generated_folders`` setting: relative folders, each equal to or inside a writable folder. Under an
    obs-srv ``root`` they are root-relative like every other path and are joined to the root on each write, so a
    folder that could climb or fold out of it (an encoded dot or separator, a Unicode fold) is refused here."""
    value = raw.get("generated_folders")
    if value is None:
        return ()
    if not isinstance(value, list) or any(not isinstance(w, str) for w in value):
        raise ValueError("generated_folders must be a list of strings")
    folders: list[str] = []
    for item in value:
        name = item.strip().rstrip("/")
        if problem := _path_problem(name) or (vault_obs_srv.unsafe_problem(name) if root else None):
            raise ValueError(f"generated folder {item!r} {problem}")
        name = PurePosixPath(name).as_posix()
        if name in folders:
            raise ValueError(f"duplicate generated folder {name}")
        if not any(_within(name, w) for w in writable):
            raise ValueError(f"generated folder {name} must be inside a writable folder")
        folders.append(name)
    return tuple(folders)


def _within(rel: str, folder: str) -> bool:
    parts, base = PurePosixPath(rel).parts, PurePosixPath(folder).parts
    return parts[:len(base)] == base


def _path_problem(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return "must be a string"
    if not raw:
        return "must not be empty"
    if raw.startswith("/") or ntpath.splitdrive(raw)[0]:
        return "must be relative to the vault"
    if "\\" in raw:
        return "must use /, not backslashes"
    if any(not part or part in (".", "..") or part.startswith(".") for part in raw.split("/")):
        return "must have no empty, . or .. parts, or parts starting with ."
    if "\0" in raw:
        return "must not contain NUL"
    return None


# Opening a folder only to pass through it: search permission is enough where the system has a flag for it
# (O_SEARCH on macOS, O_PATH on Linux); elsewhere it must be readable.
_PASS = (getattr(os, "O_SEARCH", 0) or getattr(os, "O_PATH", 0) or os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW


_UNREACHABLE = ("every folder above the vault must be readable by the server user (searchable at least), "
                "and the vault itself readable and searchable")


def _open_real_path(path: Path) -> list[int]:
    """Descriptors of ``path``'s folders, from / down to it, each opened without following a link; the caller
    closes them. ``OSError``: ``ELOOP``/``ENOTDIR`` for a link or a file on the way, ``EACCES`` for a folder the
    server cannot pass."""
    fds = [os.open("/", _PASS)]
    try:
        for part in path.parts[1:]:
            fds.append(os.open(part, _PASS, dir_fd=fds[-1]))
    except BaseException:
        for fd in reversed(fds):
            os.close(fd)
        raise
    return fds


def profile_path(root: Path, source: str) -> Path:
    """One Markdown profile file, confined to the vault after resolving symbolic links."""
    if problem := _path_problem(source):
        raise ValueError(f"profile_source {problem}")
    if Path(source).suffix.lower() != ".md":
        raise ValueError("profile_source must name one Markdown (.md) file")
    try:
        target = (root / source).resolve()
        if not target.is_relative_to(root):
            raise ValueError("profile_source resolves outside the knowledge vault")
        if not stat.S_ISREG(target.stat().st_mode):
            raise ValueError("profile_source must exist and be a regular file")
    except (OSError, RuntimeError) as exc:
        raise ValueError("profile_source must exist and be a readable regular file") from exc
    return target


def check_config(raw: Mapping, *, validate_profile: bool = True) -> VaultConfig:
    """The stored setting checked against the directory as it is now; raises ``ValueError`` on a problem."""
    if not isinstance(raw, Mapping):
        raise ValueError("the knowledge vault setting must be an object")
    backend = raw.get("backend", FILES)
    if backend not in (FILES, OBS_SRV):
        raise ValueError(f"backend must be {FILES!r} or {OBS_SRV!r}")
    keys = ("path", "worktree_root") if backend == FILES else ("obs_srv_url", "obs_srv_token_file", "obs_srv_token", "obs_srv_vault",
                                                    "obs_srv_root", "obs_srv_scope", "obs_srv_admin_url")
    for key in raw:
        if key not in ("backend", "writable", "generated_folders", "rules_file", "manager_read", "domain_bot_read", "profile_source", *keys):
            raise ValueError(f"unknown knowledge vault key {key!r}")
    manager_read = raw.get("manager_read", False)
    if not isinstance(manager_read, bool):
        raise ValueError("manager_read must be true or false")
    domain_bot_read = raw.get("domain_bot_read", False)
    if not isinstance(domain_bot_read, bool):
        raise ValueError("domain_bot_read must be true or false")
    if backend == OBS_SRV:
        return _check_obs_srv(raw, manager_read, domain_bot_read=domain_bot_read)
    path = raw.get("path")
    if not isinstance(path, str):
        raise ValueError("path must be a string")
    if not os.path.isabs(path):
        raise ValueError("path must be absolute")
    if "\0" in path:
        raise ValueError("path must not contain NUL")
    root = Path(path).resolve()
    try:
        for fd in reversed(_open_real_path(root)):
            os.close(fd)
        # O_PATH (Linux) opens the vault itself without checking that it may be searched; reads and searches need
        # it listed too.
        reachable = not root.is_dir() or os.access(root, os.R_OK | os.X_OK)
    except PermissionError:
        reachable = False
    except OSError:
        reachable = True  # a path that is missing or not a directory is named below
    if not reachable:
        raise ValueError(f"the server cannot reach the vault path {path}: {_UNREACHABLE}")
    if not root.exists():
        raise ValueError(f"the vault path {path} does not exist")
    if not root.is_dir():
        raise ValueError(f"the vault path {path} is not a directory")
    writable = raw.get("writable")
    if writable is None:
        writable = []
    if not isinstance(writable, list) or any(not isinstance(w, str) for w in writable):
        raise ValueError("writable must be a list of strings")
    folders: list[str] = []
    for item in writable:
        name = item.strip().rstrip("/")
        if problem := _path_problem(name):
            raise ValueError(f"writable folder {item!r} {problem}")
        if name in folders:
            raise ValueError(f"duplicate writable folder {name}")
        folder = root / name
        parts = PurePosixPath(name).parts
        if any(root.joinpath(*parts[:depth]).is_symlink() for depth in range(1, len(parts) + 1)):
            raise ValueError(f"writable folder {name} is or passes through a symbolic link; Looper writes only "
                             "to real folders")
        if not folder.resolve().is_relative_to(root):
            raise ValueError(f"writable folder {name} leaves the vault (a symbolic link?)")
        if not folder.is_dir():
            raise ValueError(f"writable folder {name} must exist and be a directory")
        folders.append(PurePosixPath(name).as_posix())
    rules = raw.get("rules_file")
    if rules is None or rules == "":
        rules = None
    else:
        if isinstance(rules, str):
            rules = rules.strip().rstrip("/")
        if problem := _path_problem(rules):
            raise ValueError(f"rules_file {rules!r} {problem}")
        target = root / rules
        if not target.resolve().is_relative_to(root):
            raise ValueError(f"rules file {rules} leaves the vault (a symbolic link?)")
        if not target.is_file():
            raise ValueError(f"rules file {rules} must exist and be a regular file")
    source = raw.get("profile_source", DEFAULT_PROFILE_SOURCE)
    if not isinstance(source, str):
        raise ValueError("profile_source must be a path relative to the knowledge vault")
    # Old settings need no profile file. Explicit saves validate it; readers recheck only when compiling,
    # so removing a profile cannot disable unrelated vault tools.
    if validate_profile and ("profile_source" in raw or (root / source).exists() or (root / source).is_symlink()):
        profile_path(root, source)
    worktree_root = raw.get("worktree_root")
    if worktree_root is not None:
        if not isinstance(worktree_root, str) or "\0" in worktree_root:
            raise ValueError("worktree_root must be an absolute path")
        from . import vault_commit
        worktree_root = vault_commit.check_worktree_root(Path(worktree_root), root)
    return VaultConfig(root, tuple(folders), rules, manager_read, domain_bot_read, source, worktree_root,
                       generated=_check_generated(raw, folders))


def _check_obs_srv(raw: Mapping, manager_read: bool, *, domain_bot_read: bool = False) -> VaultConfig:
    """The obs-srv setting: its URL, its token (stored, or in a file), the vault to name, and the folders Looper
    may write in. Nothing about the vault is checked locally; obs-srv enforces its own spaces."""
    url = vault_obs_srv.check_url(raw.get("obs_srv_url"))
    has_token = raw.get("obs_srv_token") not in (None, "")
    has_file = raw.get("obs_srv_token_file") not in (None, "")
    if has_token and has_file:
        raise ValueError("set either obs_srv_token or obs_srv_token_file, not both")
    if not has_token and not has_file:
        raise ValueError("set obs_srv_token or obs_srv_token_file: obs-srv needs a token")
    token = vault_obs_srv.check_token(raw["obs_srv_token"]) if has_token else None
    token_file = vault_obs_srv.check_token_file(raw["obs_srv_token_file"]) if has_file else None
    vault_name = vault_obs_srv.check_vault_name(raw.get("obs_srv_vault"))
    admin = raw.get("obs_srv_admin_url")
    admin_url = None if admin in (None, "") else vault_obs_srv.check_url(admin, "obs_srv_admin_url")
    root = raw.get("obs_srv_root")
    if root is None or root == "":
        root = None
    else:
        if isinstance(root, str):
            root = root.strip().rstrip("/")
        if problem := _path_problem(root) or vault_obs_srv.unsafe_problem(root):
            raise ValueError(f"obs_srv_root {root!r} {problem}")
    scope = raw.get("obs_srv_scope")
    if scope not in (None, "root", WHOLE_VAULT):
        raise ValueError(f"obs_srv_scope must be {WHOLE_VAULT!r} (or omitted when a root is set)")
    if root is not None and scope == WHOLE_VAULT:
        raise ValueError("obs_srv_scope whole_vault and obs_srv_root exclude each other")
    if root is None and scope != WHOLE_VAULT:
        raise ValueError("the obs-srv scope is not configured: set obs_srv_root (a vault-relative folder), or choose "
                         f"obs_srv_scope {WHOLE_VAULT!r} to read the whole vault, including personal areas")
    writable = raw.get("writable") or []
    if not isinstance(writable, list) or any(not isinstance(w, str) for w in writable):
        raise ValueError("writable must be a list of strings")
    folders: list[str] = []
    for item in writable:
        name = item.strip().rstrip("/")
        if problem := _path_problem(name):
            raise ValueError(f"writable folder {item!r} {problem}")
        if name in folders:
            raise ValueError(f"duplicate writable folder {name}")
        folders.append(PurePosixPath(name).as_posix())
    rules = raw.get("rules_file")
    if rules is None or rules == "":
        rules = None
    else:
        if isinstance(rules, str):
            rules = rules.strip().rstrip("/")
        if problem := _path_problem(rules):
            raise ValueError(f"rules_file {rules!r} {problem}")
    source = raw.get("profile_source", DEFAULT_PROFILE_SOURCE)
    if not isinstance(source, str):
        raise ValueError("profile_source must be a path relative to the knowledge vault")
    return VaultConfig(None, tuple(folders), rules, manager_read, domain_bot_read, source, None, OBS_SRV, url, token_file, token,
                       vault_name, admin_url, _check_generated(raw, folders, root), root, root is None)


def _scope_word(root: str | None, whole_vault: bool) -> str | None:
    """The scope a read-back shows: the root folder's mode, the explicit whole vault, or None (not configured)."""
    return "root" if root else WHOLE_VAULT if whole_vault else None


async def _stored_raw() -> Mapping:
    stored = await system_settings.get_settings([SETTING_KEY])
    try:
        value = json.loads(stored.get(SETTING_KEY) or "null")
    except ValueError:
        return {}
    return value if isinstance(value, Mapping) else {}


async def stored_connection() -> dict[str, str | None] | None:
    """The stored obs-srv connection (url, vault, token file, root; empty text is None), or None while another
    backend, or none, is stored."""
    stored = await _stored_raw()
    if stored.get("backend") != OBS_SRV:
        return None
    out: dict[str, str | None] = {}
    for key in ("obs_srv_url", "obs_srv_vault", "obs_srv_token_file", "obs_srv_root"):
        value = stored.get(key)
        out[key] = (value.strip().rstrip("/") or None) if isinstance(value, str) else (None if value is None else str(value))
    return out


async def with_stored_token(body: Mapping) -> Mapping:
    """An obs-srv update keeps what the stored setting has for a field the body leaves out: the token (write-only, so
    a client never has it to send back; naming a token or a token file replaces whichever was stored) and the admin
    address (a client that does not know the field must not drop it by omission; naming it as null or empty clears it)."""
    if body.get("backend") != OBS_SRV:
        return body
    keep_token = all(body.get(key) in (None, "") for key in ("obs_srv_token", "obs_srv_token_file"))
    keep_admin = "obs_srv_admin_url" not in body
    stored = await _stored_raw()
    if stored.get("backend") != OBS_SRV:
        return body
    # An update that does not name the root keeps the stored one too (null or "" clears it): a client that does
    # not know the field must not widen the vault by saving.
    kept = {"obs_srv_root": stored["obs_srv_root"]} if "obs_srv_root" not in body and stored.get("obs_srv_root") else {}
    if "obs_srv_scope" not in body and "obs_srv_root" not in body and stored.get("obs_srv_scope") == WHOLE_VAULT:
        kept["obs_srv_scope"] = WHOLE_VAULT
    if keep_token:
        kept.update({key: stored[key] for key in ("obs_srv_token", "obs_srv_token_file") if stored.get(key)})
    if keep_admin and stored.get("obs_srv_admin_url"):
        kept["obs_srv_admin_url"] = stored["obs_srv_admin_url"]
    return {**body, **kept}


async def with_stored_generated(body: Mapping) -> Mapping:
    """An update that does not name ``generated_folders`` keeps the stored ones that still lie inside a writable
    folder: the settings page does not carry the registry, and saving it must not widen or silently empty it."""
    if "generated_folders" in body:
        return body
    stored = await _stored_raw()
    kept = stored.get("generated_folders")
    if not isinstance(kept, list) or stored.get("backend", FILES) != body.get("backend", FILES):
        return body
    writable = [w.strip().rstrip("/") for w in body.get("writable") or [] if isinstance(w, str)]
    return {**body, "generated_folders": [g for g in kept if isinstance(g, str)
                                          and any(_within(g.strip().rstrip("/"), w) for w in writable)]}


async def read_text(config: VaultConfig, path: str) -> str:
    """One note's text through the backend's read, for the callers that compile from text; ``OpError`` on failure."""
    found = await read(config, path)
    if found["truncated"]:
        raise OpError(ErrorCode.INVALID, f"{path} is larger than {READ_MAX_BYTES} bytes")
    return found["content"]


NO_LOCAL_DIRECTORY = ("the obs-srv knowledge vault has no directory on this machine: the sandbox, the git "
                      "confinement and the reviewer's write policy have no vault path to protect")


def local_protection_note(config: VaultConfig | None) -> dict[str, str]:
    """What the directory-based vault protections say about ``config``: nothing for the files backend or no vault,
    and, for obs-srv, that there is no local directory for them to protect (the service's own token and vault
    binding are the only boundary). Added to records so an empty protected set is never read as "protected"."""
    return {"vault_protection": NO_LOCAL_DIRECTORY} if config is not None and config.backend == OBS_SRV else {}


async def configured_paths() -> tuple[Path, ...]:
    """The directories the stored setting names (the vault and its worktrees), unchecked. Empty for the obs-srv
    backend, which has no directory on this machine (``NO_LOCAL_DIRECTORY``): a direct session cannot have written it
    and Looper runs no git there, so the confinement record has nothing to compare."""
    stored = await system_settings.get_settings([SETTING_KEY])
    try:
        raw = json.loads(stored.get(SETTING_KEY) or "{}")
        if raw.get("backend") == OBS_SRV:
            return ()
        return tuple(Path(value) for value in (raw.get("path"), raw.get("worktree_root"))
                     if isinstance(value, str) and os.path.isabs(value))
    except (ValueError, AttributeError):
        return ()


async def load() -> tuple[VaultConfig | None, str | None]:
    """The setting for the callers that need a local directory (memory, the operator profile, project export):
    an obs-srv vault is a problem for them, never an active vault."""
    config, problem = await load_any()
    if config is not None and config.backend != FILES:
        return None, f"this feature needs the {FILES} knowledge vault backend; the vault uses {config.backend}"
    return config, problem


async def load_any() -> tuple[VaultConfig | None, str | None]:
    """The setting, rechecked now; a stale setting is a problem, never an active vault."""
    stored = await system_settings.get_settings([SETTING_KEY])
    if SETTING_KEY not in stored:
        return None, None
    try:
        raw = json.loads(stored[SETTING_KEY])
        config = check_config(raw, validate_profile=False)
        if config.backend == FILES and str(config.path) != raw.get("path"):
            # It was saved resolved: a link somewhere on the path now leads elsewhere.
            raise ValueError(f"the vault path {raw.get('path')} now leads to {config.path} (a symbolic link?)")
        return config, None
    except (ValueError, OSError, RuntimeError) as exc:
        return None, f"the knowledge vault setting no longer holds: {exc}"


@dataclass(frozen=True)
class SandboxDenials:
    """What the Manager's shell sandbox must not reach because the knowledge vault is on obs-srv."""

    url: str | None = None  # the server's address
    admin_url: str | None = None  # its admin address, when the setting names one (none is guessed)
    token_file: str | None = None


async def sandbox_denials() -> SandboxDenials:
    """The obs-srv addresses and token file the stored setting names, read from the raw stored value so that a setting
    that fails its checks (a token file briefly unreadable, say) is still denied. Nothing for no setting or the files
    backend. ``ValueError``/``OSError`` when the stored setting cannot be read or names an unusable address: the caller
    refuses the turn rather than start a shell without the denial."""
    stored = await system_settings.get_settings([SETTING_KEY])
    if not stored.get(SETTING_KEY):
        return SandboxDenials()
    raw = json.loads(stored[SETTING_KEY])
    if not isinstance(raw, Mapping):
        raise ValueError("the knowledge vault setting is not an object")
    if raw.get("backend", FILES) != OBS_SRV:
        return SandboxDenials()
    url, admin_url = (None if raw.get(key) in (None, "") else vault_obs_srv.check_url(raw[key], key)
                      for key in ("obs_srv_url", "obs_srv_admin_url"))
    token_file = raw.get("obs_srv_token_file")
    if token_file in (None, ""):
        token_file = None
    elif not isinstance(token_file, str) or "\0" in token_file:
        raise ValueError("obs_srv_token_file is not a path")
    if url is None:
        raise ValueError("the obs-srv knowledge vault setting has no address")
    return SandboxDenials(url, admin_url, token_file)


async def active() -> VaultConfig | None:
    return (await load_any())[0]


async def for_project(project: Mapping | None) -> VaultConfig | None:
    if not ProjectExecution.from_row(project).vault_on:
        return None
    return await active()


async def for_task(task_id: str) -> tuple[VaultConfig | None, str]:
    task = await db_tasks.get_task(task_id)
    project = await db_projects.get_project(task["project_id"]) if task and task.get("project_id") else None
    if not ProjectExecution.for_task(project, task).vault_on:
        return None, "this task's project has the knowledge vault off"
    config, problem = await load_any()
    return config, "" if config else problem or "the knowledge vault is not configured"


def unattended_state(config: VaultConfig | None, problem: str | None) -> dict[str, Any]:
    """Whether a run may write the vault with no operator in the turn, and the typed reason.

    Enabled only while the setting holds and names a generated folder. A holding setting that names a
    writable folder and no generated folder is ``no_generated_folders``: that is when unattended writes stop.
    ``not_configured`` is no stored setting; ``setting_invalid`` is a stored setting that no longer holds;
    ``no_writable_folder`` is a holding vault with nothing writable. ``knowledge_vault.get`` returns this.
    """
    if config is None:
        return {"enabled": False, "reason": "setting_invalid" if problem else "not_configured"}
    if config.generated:
        return {"enabled": True, "reason": "registered"}
    if config.writable:
        return {"enabled": False, "reason": "no_generated_folders"}
    return {"enabled": False, "reason": "no_writable_folder"}


def _redact_probe_problem(text: str, config: VaultConfig) -> str:
    """Strip the configured obs-srv token if a server error echoed it back."""
    secret = config.token
    if not secret and config.token_file is not None:
        try:
            secret = vault_obs_srv.read_token(None, config.token_file)
        except OpError:
            secret = None
    if secret and secret in text:
        text = " ".join(text.replace(secret, "[redacted]").split())
    return text[:300]


async def _probe(config: VaultConfig) -> dict:
    """One small search through the obs-srv backend: does its URL answer and does the token (and vault name) work."""
    try:
        await vault_obs_srv.call(config, "/v1/search", {"query": "looper", "limit": 1}, "probe")
    except OpError as exc:
        return {"ok": False, "problem": _redact_probe_problem(str(exc), config)}
    return {"ok": True, "problem": None}


async def settings_view(*, probe: bool = False) -> dict:
    """The setting for the operator. ``probe`` also asks an obs-srv backend one question (``probe: {ok, problem}``);
    the files backend has nothing to ask, and its directory problems are already in ``problem``.
    ``unattended_writes`` is always present: enabled only when a generated folder is registered."""
    config, problem = await load_any()
    raw: Mapping = {}
    if config and config.backend == OBS_SRV:
        # The token itself is never shown: only that one is configured (and the token file's path, if that is how).
        return {**({"probe": await _probe(config)} if probe else {}), "configured": True, "backend": OBS_SRV, "obs_srv_url": config.obs_url, "token_configured": True,
                "obs_srv_token_file": str(config.token_file) if config.token_file else None,
                "obs_srv_vault": config.vault_name, "obs_srv_admin_url": config.admin_url,
                "obs_srv_root": config.root, "obs_srv_scope": _scope_word(config.root, config.whole_vault),
                "path": None, "writable": list(config.writable), "rules_file": config.rules_file,
                "manager_read": config.manager_read,
                **({"domain_bot_read": True} if config.domain_bot_read else {}),
                "profile_source": config.profile_source, "git": False,
                **({"generated_folders": list(config.generated)} if config.generated else {}),
                "unattended_writes": unattended_state(config, problem), "problem": None}
    if config:
        raw = {"path": str(config.path), "writable": list(config.writable), "rules_file": config.rules_file,
               "manager_read": config.manager_read,
               **({"domain_bot_read": True} if config.domain_bot_read else {}),
               "profile_source": config.profile_source,
               **({"generated_folders": list(config.generated)} if config.generated else {}),
               **({"worktree_root": str(config.worktree_root)} if config.worktree_root else {})}
    elif problem:
        stored = await system_settings.get_settings([SETTING_KEY])
        try:
            value = json.loads(stored.get(SETTING_KEY, "null"))
            if isinstance(value, Mapping):
                raw = value
        except ValueError:
            pass
    if raw.get("backend") == OBS_SRV:
        return {"configured": False, "backend": OBS_SRV, "obs_srv_url": raw.get("obs_srv_url"),
                "token_configured": bool(raw.get("obs_srv_token") or raw.get("obs_srv_token_file")),
                "obs_srv_token_file": raw.get("obs_srv_token_file") or None,
                "obs_srv_vault": raw.get("obs_srv_vault") or None, "obs_srv_root": raw.get("obs_srv_root") or None,
                "obs_srv_admin_url": raw.get("obs_srv_admin_url") or None,
                "obs_srv_scope": _scope_word(raw.get("obs_srv_root") or None, raw.get("obs_srv_scope") == WHOLE_VAULT),
                "path": None,
                "writable": raw.get("writable") or [], "rules_file": raw.get("rules_file"),
                "manager_read": raw.get("manager_read") is True,
                "profile_source": raw.get("profile_source", DEFAULT_PROFILE_SOURCE), "git": False,
                **_generated_view(raw), "unattended_writes": unattended_state(config, problem), "problem": problem}
    path = raw.get("path")
    is_git = await _git_root(Path(path)) is not None if isinstance(path, str) and os.path.isabs(path) else False
    return {"configured": config is not None, "path": path, "writable": raw.get("writable") or [],
            "rules_file": raw.get("rules_file"), "manager_read": raw.get("manager_read") is True,
            **({"domain_bot_read": True} if raw.get("domain_bot_read") is True else {}),
            "profile_source": raw.get("profile_source", DEFAULT_PROFILE_SOURCE), "git": is_git,
            "problem": problem, "unattended_writes": unattended_state(config, problem),
            **({"worktree_root": raw["worktree_root"]} if raw.get("worktree_root") else {}),
            **_generated_view(raw)}


def _generated_view(raw: Mapping) -> dict:
    return {"generated_folders": raw["generated_folders"]} if raw.get("generated_folders") else {}


async def _refuse_recorded(config: VaultConfig) -> None:
    """The vault's git is not confined, so it cannot be newly pointed where a direct session has run."""
    from . import git_confinement

    for place in (config.path, config.worktree_root):
        if place is None or (found := await asyncio.to_thread(git_confinement.record_overlap, place)) is None:
            continue
        if place not in await configured_paths():
            raise ValueError(f"{place} overlaps {found}, which a task Manager's direct session may have written; "
                             "Looper runs the vault's git outside the sandbox, so choose another directory")


async def update_settings(body: Mapping) -> dict:
    from . import projects

    try:
        if ("path" in body and body["path"] is None and set(body) <= {"path", "writable", "rules_file", "manager_read", "domain_bot_read", "worktree_root"}
                and body.get("writable") in (None, []) and body.get("rules_file") in (None, "")
                and not body.get("manager_read") and not body.get("domain_bot_read") and body.get("worktree_root") is None):
            await system_settings.put_settings({SETTING_KEY: None})
        else:
            body = await with_stored_token(body)
            config = check_config(body)  # an invalid body is refused before the stored registry is read
            if "generated_folders" not in body:
                config = check_config(await with_stored_generated(body))
            if config.backend == OBS_SRV:
                try:
                    await vault_obs_srv.probe(config)  # once, here: a setting that cannot work is not saved
                except OpError as exc:
                    raise ValueError(f"obs-srv cannot be used with these settings, nothing saved: {exc}") from None
                await system_settings.put_settings({SETTING_KEY: json.dumps({
                    "backend": OBS_SRV, "obs_srv_url": config.obs_url,
                    **({"obs_srv_token": config.token} if config.token else
                       {"obs_srv_token_file": str(config.token_file)}),
                    **({"obs_srv_vault": config.vault_name} if config.vault_name else {}),
                    **({"obs_srv_admin_url": config.admin_url} if config.admin_url else {}),
                    **({"obs_srv_root": config.root} if config.root else {"obs_srv_scope": WHOLE_VAULT}),
                    "writable": list(config.writable), "rules_file": config.rules_file,
                    **({"generated_folders": list(config.generated)} if config.generated else {}),
                    **({"profile_source": config.profile_source}
                       if config.profile_source != DEFAULT_PROFILE_SOURCE else {}),
                    **({"manager_read": True} if config.manager_read else {}),
                    **({"domain_bot_read": True} if config.domain_bot_read else {})})})
                return await settings_view()
            await _refuse_recorded(config)
            await system_settings.put_settings({SETTING_KEY: json.dumps({
                "path": str(config.path), "writable": list(config.writable), "rules_file": config.rules_file,
                **({"generated_folders": list(config.generated)} if config.generated else {}),
                **({"profile_source": config.profile_source} if config.profile_source != DEFAULT_PROFILE_SOURCE else {}),
                **({"manager_read": True} if config.manager_read else {}),
                **({"domain_bot_read": True} if config.domain_bot_read else {}),
                **({"worktree_root": str(config.worktree_root)} if config.worktree_root else {})})})
    except ValueError as exc:
        raise projects.RequestError(projects.HTTP_400, str(exc)) from None
    except PermissionError as exc:
        # A folder inside the vault the server cannot pass (a writable folder's, the rules file's).
        raise projects.RequestError(projects.HTTP_400, f"the server user cannot read {exc.filename}: "
                                                       f"{_UNREACHABLE}") from None
    return await settings_view()


def _relative(config: VaultConfig, raw: str, *, what: str, resolve: bool = True) -> PurePosixPath:
    if not isinstance(raw, str):
        raise OpError(ErrorCode.INVALID, f"{what} must be a string")
    while raw.startswith("./"):
        raw = raw[2:]
    if problem := _path_problem(raw) or (vault_obs_srv.unsafe_problem(raw) if config.root else None):
        raise OpError(ErrorCode.INVALID, f"{what} {raw!r} {problem}")
    rel = PurePosixPath(raw)
    if resolve:
        resolved = (config.path / rel).resolve()
        if not resolved.is_relative_to(config.path):
            raise OpError(ErrorCode.FORBIDDEN, f"{rel} leaves the vault")
        if any(part.startswith(".") for part in resolved.relative_to(config.path).parts):
            raise OpError(ErrorCode.FORBIDDEN, f"{rel} points into a hidden path of the vault")
    return rel


def _validate_under_folders(config: VaultConfig, under: Sequence[str]) -> tuple[PurePosixPath, ...]:
    checked = []
    for raw in under:
        rel = _relative(config, raw, what="under folder")
        if any((config.path.joinpath(*rel.parts[:n])).is_symlink() for n in range(1, len(rel.parts) + 1)):
            raise OpError(ErrorCode.FORBIDDEN, "an under folder passes through a symbolic link")
        if not (config.path / rel).is_dir():
            raise OpError(ErrorCode.INVALID, "an under folder must exist")
        checked.append(rel)
    return tuple(checked)


async def search(config: VaultConfig, query: str, limit: int | None = None, *,
                 under: Sequence[str] | None = None) -> dict:
    """Search Markdown paths and text in a thread, within the scan and snippet limits."""
    if not isinstance(query, str) or not (words := query.lower().split()):
        raise OpError(ErrorCode.INVALID, "query must contain at least one word")
    if limit is None:
        limit = SEARCH_DEFAULT_LIMIT
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= SEARCH_MAX_LIMIT:
        raise OpError(ErrorCode.INVALID, f"limit must be from 1 to {SEARCH_MAX_LIMIT}")
    if config.backend == OBS_SRV:
        folders_under = None
        if under is not None:
            if not isinstance(under, Sequence) or isinstance(under, (str, bytes)):
                raise OpError(ErrorCode.INVALID, "under must be a list of vault-relative folders")
            folders_under = tuple(_relative(config, raw, what="under folder", resolve=False).as_posix()
                                  for raw in under)
        return await vault_obs_srv.search(config, words, query, limit, snippet_chars=SNIPPET_MAX_CHARS,
                                          under=folders_under)
    folders: tuple[PurePosixPath, ...] | None = None
    if under is not None:
        if not isinstance(under, Sequence) or isinstance(under, (str, bytes)):
            raise OpError(ErrorCode.INVALID, "under must be a list of vault-relative folders")
        folders = await asyncio.to_thread(_validate_under_folders, config, under)

    def scan() -> dict:
        results: list[dict] = []
        scanned, total_bytes, truncated = 0, 0, False
        started = time.monotonic()
        for directory, dirs, files in os.walk(config.path, followlinks=False):
            if time.monotonic() - started >= SEARCH_MAX_SECONDS:
                truncated = True
                break
            dirs[:] = sorted(d for d in dirs if not d.startswith(".") and not (Path(directory) / d).is_symlink())
            if folders is not None:
                relative = PurePosixPath(Path(directory).relative_to(config.path).as_posix())
                dirs[:] = [d for d in dirs if any((relative / d).is_relative_to(folder)
                                                or folder.is_relative_to(relative / d) for folder in folders)]
                if not any(relative.is_relative_to(folder) for folder in folders):
                    continue
            for filename in sorted(files):
                if (time.monotonic() - started >= SEARCH_MAX_SECONDS
                        or total_bytes >= SEARCH_MAX_BYTES or scanned >= SEARCH_MAX_FILES):
                    truncated = True
                    break
                target = Path(directory) / filename
                if filename.startswith(".") or not filename.endswith(".md") or target.is_symlink():
                    continue
                try:
                    if not target.is_file() or target.stat().st_size > SEARCH_FILE_MAX_BYTES:
                        continue
                    scanned += 1
                    with target.open("rb") as stream:
                        data = stream.read(min(SEARCH_FILE_MAX_BYTES, SEARCH_MAX_BYTES - total_bytes))
                    total_bytes += len(data)
                    text = data.decode("utf-8", errors="replace")
                except OSError:
                    continue
                path = target.relative_to(config.path).as_posix()
                lower = text.lower()
                # A note matches on any word: a query's other words (\"server\") need not be in the note's text.
                found = sum(1 for word in words if word in path.lower() or word in lower)
                if not found:
                    continue
                first = min((lower.find(word) for word in words if word in lower), default=0)
                snippet = re.sub(r"\s+", " ", text[max(0, first - 60):]).strip()[:SNIPPET_MAX_CHARS]
                results.append({"path": path, "words": found, "hits": sum(lower.count(word) for word in words),
                                "snippet": snippet})
            if (total_bytes >= SEARCH_MAX_BYTES or scanned >= SEARCH_MAX_FILES
                    or time.monotonic() - started >= SEARCH_MAX_SECONDS):
                truncated = True
            if truncated:
                break
        results.sort(key=lambda r: (-r["words"], -r["hits"], r["path"]))
        return {"results": results[:limit], "matches": len(results), "scanned": scanned, "truncated": truncated}

    return await asyncio.to_thread(scan)


async def read(config: VaultConfig, path: str) -> dict:
    if config.backend == OBS_SRV:
        return await vault_obs_srv.read(config, _relative(config, path, what="path", resolve=False),
                                        max_bytes=READ_MAX_BYTES)

    def read_file() -> dict:
        rel = _relative(config, path, what="path")
        target = config.path / rel
        if not target.exists():
            raise OpError(ErrorCode.NOT_FOUND, f"{rel} does not exist")
        if not target.is_file():
            raise OpError(ErrorCode.INVALID, f"{rel} is not a regular file")
        data = target.read_bytes()
        if b"\0" in data[:8192]:
            raise OpError(ErrorCode.INVALID, f"{rel} is not a text file (NUL in the first 8 KiB)")
        try:
            data.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            raise OpError(ErrorCode.INVALID, f"{rel} is not a UTF-8 text file") from None
        return {"path": rel.as_posix(), "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data),
                "content": data[:READ_MAX_BYTES].decode("utf-8", errors="ignore"),
                "truncated": len(data) > READ_MAX_BYTES}

    return await asyncio.to_thread(read_file)


def _fence_result(config: VaultConfig, result: dict[str, Any], untrusted: Any) -> dict[str, Any]:
    fenced = False

    def note(item: dict[str, Any], field: str) -> dict[str, Any]:
        nonlocal fenced
        if config.backend == OBS_SRV:
            # obs-srv resolves links and marks its untrusted zones itself.
            item = dict(item)
            untrusted_zone = item.pop("untrusted", False)
            relative = PurePosixPath(item["path"])
            if not (untrusted_zone or relative.parts[0].casefold() == "inbox"):
                return item
        else:
            relative = _relative(config, item["path"], what="path")
            resolved = (config.path / relative).resolve().relative_to(config.path)
            # A trusted-looking alias can point into inbox; inbox aliases pointing out remain untrusted too.
            if not any(path.parts[0].casefold() == "inbox" for path in (relative, resolved)):
                return item
        fenced = True
        return {**item, "path": untrusted.fence(item["path"], source=untrusted.Source.INBOX),
                field: untrusted.fence(item[field], source=untrusted.Source.INBOX,
                                       provenance={"path": item["path"]})}

    if "results" in result:
        result = {**result, "results": [note(item, "snippet") for item in result["results"]]}
    else:
        result = note(result, "content")
    if fenced:
        result = {**result, "notice": f"{result['notice']} {untrusted.LEAD_LINE}" if result.get("notice")
                  else untrusted.LEAD_LINE}
    return result


async def model_result(config: VaultConfig, result: dict[str, Any]) -> dict[str, Any]:
    """Fence imported inbox/ material only at model boundaries; filesystem reads and callers' backstops keep
    the original text. Both task and Manager vault tools use this boundary."""
    from . import untrusted

    if not await untrusted.enabled():
        # obs-srv's own untrusted marks matter only to the fence.
        if "results" in result:
            return {**result, "results": [{k: v for k, v in item.items() if k != "untrusted"}
                                          for item in result["results"]]}
        return {k: v for k, v in result.items() if k != "untrusted"}
    if config.backend == OBS_SRV:
        return _fence_result(config, result, untrusted)
    return await asyncio.to_thread(_fence_result, config, result, untrusted)


async def rules_text(config: VaultConfig) -> tuple[str | None, str | None]:
    if not config.rules_file:
        return None, None
    try:
        content = (await read(config, config.rules_file))["content"]
        if len(content) > RULES_MAX_CHARS:
            content = content[:RULES_MAX_CHARS] + "\n[… clipped]"
        return content, None
    except Exception as exc:
        return None, f"the vault's rules file {config.rules_file} could not be read: {exc}"


def _run_git(command: list[str], *, env: Mapping[str, str]) -> subprocess.CompletedProcess:
    """One git command in a process group of its own, so a timeout ends the hooks it started too; its output is
    decoded with replacement, whatever a hook prints."""
    proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            env=env, start_new_session=True)
    try:
        out, err = proc.communicate(timeout=GIT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.communicate()
        raise
    return subprocess.CompletedProcess(command, proc.returncode, out.decode("utf-8", errors="replace"),
                                       err.decode("utf-8", errors="replace"))


def _git(root: Path, *args: str) -> str:
    env = {**child_env.inherited(), "GIT_TERMINAL_PROMPT": "0"}
    command = ["git", "--literal-pathspecs", "-C", str(root), *args]
    for attempt in range(3):
        proc = _run_git(command, env=env)
        if not proc.returncode:
            return proc.stdout.strip()
        if "index.lock" not in proc.stderr or not ({"add", "commit"} & set(args)) or attempt == 2:
            lines = proc.stderr.splitlines()
            raise subprocess.CalledProcessError(proc.returncode, command, output=proc.stdout,
                                                stderr=lines[0][:200] if lines else "")
        time.sleep(0.25 * (attempt + 1))
    raise AssertionError("unreachable")


def _git_root_sync(root: Path) -> Path | None:
    try:
        return Path(_git(root, "rev-parse", "--show-toplevel"))
    except (OSError, subprocess.CalledProcessError, ValueError):
        return None


async def _git_root(root: Path) -> Path | None:
    try:
        return await asyncio.to_thread(_git_root_sync, root)
    except subprocess.TimeoutExpired:
        return None


async def write(config: VaultConfig, path: str, content: str, expected_sha256: str | None, reason: str, *,
                task_id: str, who: str, attended: bool) -> dict:
    """Replace one note after a sha256 check, then commit that path only, keeping other staged changes.

    ``attended`` is required, never defaulted: True only for a write the operator confirmed in the turn that makes
    it, which keeps the writable-folder rule alone. A role's own call (a Planner's, a Worker's, a room seat's: Looper
    sends its turns, the operator is not in them) passes False and may write only inside the registered
    ``generated`` folders; anything else is refused with FORBIDDEN, nothing written."""
    rel = _relative(config, path, what="path", resolve=False)
    if rel.suffix != ".md":
        raise OpError(ErrorCode.INVALID, "only Markdown notes (.md) can be written")
    folder = next((PurePosixPath(w) for w in config.writable
                   if rel.parts[:len(PurePosixPath(w).parts)] == PurePosixPath(w).parts), None)
    if folder is None:
        raise OpError(ErrorCode.FORBIDDEN,
                      f"{path} is not in a writable folder of the vault; the writable folders are {config.folders()}"
                      if config.writable else "the vault is read only: no folder is writable")
    if not attended and not any(_within(rel.as_posix(), g) for g in config.generated):
        raise OpError(ErrorCode.FORBIDDEN,
                      f"{path} is outside the folders a run may write without the operator "
                      f"({config.generated_text() or 'none are registered'}); nothing was written. Put what should be "
                      "kept in your report for the operator instead")
    if not isinstance(content, str) or "\0" in content:
        raise OpError(ErrorCode.INVALID, "content must be a string with no NUL characters")
    try:
        data = content.encode("utf-8")
    except UnicodeEncodeError:
        raise OpError(ErrorCode.INVALID, "content must be valid UTF-8 text") from None
    if len(data) > WRITE_MAX_BYTES:
        raise OpError(ErrorCode.INVALID, f"content has {len(data)} bytes; at most {WRITE_MAX_BYTES} bytes (64 KiB) "
                                         "can be written")
    if not isinstance(reason, str) or "\n" in reason or "\r" in reason or not 1 <= len(reason.strip()) <= REASON_MAX_CHARS:
        raise OpError(ErrorCode.INVALID, f"reason must be one line, from 1 to {REASON_MAX_CHARS} characters")
    reason = reason.strip()
    if config.backend == OBS_SRV:
        # obs-srv checks the sha256 under its own lock and makes the commit; Looper keeps its policies above.
        written = await vault_obs_srv.write(config, rel, content, expected_sha256, f"looper: {task_id} {who}: {reason}")
        result = {"path": rel.as_posix(), "sha256": written["sha256"], "bytes": len(data), "commit": written["commit"]}
        if expected_sha256 == written["sha256"] and not written["commit"]:
            return {**result, "unchanged": True, "note": "the note already has this text: nothing written"}
        return result

    from . import vault_commit

    def validate(root: Path) -> bytes | None:
        try:
            if root == config.path:
                # Empty directories are absent from a worktree, but the configured writable boundary
                # must still exist in the live vault, just as it did before worktree commits.
                for fd in reversed(_open_real_path(root / folder)):
                    os.close(fd)
            old = vault_commit._read(root, rel.as_posix())
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise OpError(ErrorCode.FORBIDDEN, "the vault folder changed or the target passes through "
                              "a symbolic link") from None
            raise
        except ValueError as exc:
            raise OpError(ErrorCode.FORBIDDEN, str(exc)) from None
        if old is not None and len(old) > READ_MAX_BYTES:
            raise OpError(ErrorCode.FORBIDDEN, f"{rel} is larger than 64 KiB; it cannot be rewritten through this tool")
        current = hashlib.sha256(old).hexdigest() if old is not None else None
        if expected_sha256 is None and old is not None:
            raise OpError(ErrorCode.CONFLICT, f"{rel} exists (sha256 {current}): read it and pass its sha256")
        if expected_sha256 is not None and old is None:
            raise OpError(ErrorCode.CONFLICT, f"{rel} does not exist: pass null for a new note")
        if expected_sha256 != current:
            raise OpError(ErrorCode.CONFLICT, f"{rel} changed since you read it (now sha256 {current}): read it again")
        return old

    # Preserve input/refusal semantics even before Git checks a dirty target.
    await asyncio.to_thread(validate, config.path)
    result = {"path": rel.as_posix(), "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data), "commit": None}

    def prepare(work_config):
        validate(config.path)
        before = validate(work_config.path)
        return {rel.as_posix(): data}, {rel.as_posix(): before}

    async def run():
        try:
            repo = await asyncio.to_thread(_git_root_sync, config.path)
        except subprocess.TimeoutExpired:
            return {**result, "bytes": 0, "state": "blocked", "git_status": "blocked", "reason": "git_timeout",
                    "note": "the vault commit is blocked; operator attention is required"}
        if repo is None:
            # Non-git vaults retain their existing confined, locked file-write behavior.
            def plain():
                with vault_commit.thread_lock(config):
                    old = validate(config.path)
                    if old == data:
                        return {**result, "unchanged": True, "note": "the note already has this text: nothing written"}
                    vault_commit._replace(config.path, rel.as_posix(), data)
                    return {**result, "git_status": "not_repository",
                            "note": "the vault is not a git repository: written without a commit"}
            return await asyncio.to_thread(plain)
        written = await asyncio.to_thread(vault_commit.transaction, config, [rel.as_posix()],
                                          f"looper: {task_id} {who}: {reason}", prepare=prepare)
        if written.state is vault_commit.CommitState.BLOCKED:
            if written.branch:
                from . import vault_commit_attention
                await vault_commit_attention.record(written, repo=repo)
            return {**result, "bytes": 0, "state": written.state.value, "git_status": "blocked",
                    "reason": written.reason, "branch": written.branch,
                    "note": "the vault commit is blocked; operator attention is required"}
        if written.state is vault_commit.CommitState.UNCHANGED:
            return {**result, "unchanged": True, "note": "the note already has this text: nothing written"}
        return {**result, "commit": written.commit}

    return await vault_commit.finish(run())
