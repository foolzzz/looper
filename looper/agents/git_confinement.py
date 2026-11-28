"""Whether a ``git_safe`` command runs under the macOS jail (``git_jail``). It does when

* ``tasks.conversations.manager_answers`` is on; or
* the record of direct sessions has not been read in this process (the answer is unknown); or
* something was recorded and the command's directory is, or cannot be told apart from, a recorded one: inside it
  or around it, a linked worktree or submodule of its repository, a checkout Looper made in a workspace place, or no
  repository at all.

Otherwise (nothing recorded, the switch off) git runs as without the jail.

The record is the ``task_manager_direct_roots`` table: ``looper serve`` writes a direct session's repository there
before the session's process starts, and nothing removes it. Only Looper writes it; a direct session has no database
access. A recorded directory is known by its path and by its device and inode, so a renamed one is still known.
Directories registered for a recorded project count too, as read at start and at each record.
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
from collections.abc import Iterable
from pathlib import Path

from .. import child_env
from ..db import git_confinement as store
from . import git_jail, task_conversations_settings

logger = logging.getLogger(__name__)

Root = tuple[str, int | None, int | None]  # path, device, inode

_lock = threading.Lock()
_roots: tuple[Root, ...] | None = None  # None: not read


def set_roots(roots: Iterable[Root] | None) -> None:
    """Replace what this process knows; None forgets it (every command is confined again)."""
    global _roots
    with _lock:
        _roots = None if roots is None else tuple((os.path.realpath(path), device, inode)
                                                  for path, device, inode in roots)


async def load() -> None:
    set_roots(await store.roots())


def _identity(path: str) -> tuple[int, int] | None:
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_dev, info.st_ino


async def record_direct(work_dir: str | Path, project_id: str, task_id: str) -> None:
    """Before a direct session may start in ``work_dir``: store it, and confine Looper's git there from now on. A
    failure is raised, so no session starts without its record."""
    real = await asyncio.to_thread(os.path.realpath, work_dir)
    found = await asyncio.to_thread(_identity, real)
    await store.record(real, project_id, task_id, *(found or (None, None)))
    await load()


async def load_profile_denies(runtime_root: Path, config_file: Path | None = None) -> None:
    """Deny Looper's git what a direct session would be denied under any Agent Profile's or settings layer's
    environment, before the first session of this process."""
    from . import task_manager_sandbox

    for entries in await store.environments():
        added = {entry["key"]: entry["value"] for entry in entries if isinstance(entry.get("value"), str)}
        if not added:
            continue
        try:
            git_jail.add_session_denies(await asyncio.to_thread(
                task_manager_sandbox.read_deny_paths, {**child_env.inherited(), **added}, runtime_root, config_file))
        except (OSError, ValueError, RuntimeError):
            logger.warning("cannot read the denied paths of an agent environment (%s)", ", ".join(sorted(added)),
                           exc_info=True)


def _under(path: str, parent: str) -> bool:
    return path == parent or path.startswith(parent.rstrip("/") + "/")


def _repository(here: str) -> tuple[str, list[str]] | None:
    """The work tree around ``here`` and the places its ``.git`` names (as written and resolved); None when that
    cannot be told. The pointers may be an agent's: they can only add places to compare, never remove one."""
    for top in (here, *map(str, Path(here).parents)):
        dot_git = os.path.join(top, ".git")
        if not os.path.lexists(dot_git):
            continue
        places = [os.path.realpath(dot_git)]
        if os.path.isdir(dot_git):
            return top, places
        try:
            line = Path(dot_git).read_text().splitlines()[0]
            if not line.startswith("gitdir:"):
                return None
            named = os.path.join(top, line.removeprefix("gitdir:").strip())
            git_dir = os.path.realpath(named)
            places += [os.path.normpath(named), git_dir]
            try:
                common = Path(git_dir, "commondir").read_text().splitlines()[0]
            except FileNotFoundError:
                if not os.path.isdir(git_dir):
                    return None
            else:
                places.append(os.path.realpath(os.path.join(git_dir, common)))
        except (OSError, UnicodeError, IndexError):
            return None
        return top, places
    return None


def _recorded(directory: str | Path, roots: tuple[Root, ...]) -> bool:
    here = os.path.realpath(directory)
    if any(_under(here, area) for area in git_jail.workspace_areas()):
        return True
    found = _repository(here)
    if found is None:
        return True
    top, places = found
    paths = {path for path, *_ in roots}
    # A recorded directory inside this work tree (a nested repository or submodule).
    if any(_under(path, inner) for path in paths for inner in (here, top)):
        return True
    identities = {(device, inode) for _, device, inode in roots if inode is not None}
    identities.update(filter(None, map(_identity, paths)))
    return any(candidate in paths or _identity(candidate) in identities
               for place in (here, top, *places) for candidate in (place, *map(str, Path(place).parents)))


def required(directory: str | Path | None) -> bool:
    """Whether a command in ``directory`` (None: a clone, which names none) must run confined. Blocking."""
    if task_conversations_settings.manager_answers():
        return True
    roots = _roots
    if roots is None:
        return True
    if not roots:
        return False
    try:
        return directory is None or _recorded(directory, roots)
    except (OSError, ValueError):
        return True
