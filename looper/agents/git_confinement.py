"""Whether a ``git_safe`` command runs under the macOS jail (``git_jail``). It does when

* ``tasks.conversations.manager_answers`` is on; or
* something was recorded and the command's directory is a recorded one: inside it or around it, a linked worktree or
  submodule of its repository, or a checkout Looper made in a workspace place; or
* inside ``looper serve`` only, the answer is unknown: the record has not been read, or something was recorded and
  which repository the command's directory belongs to cannot be told (no directory, no repository there, unreadable
  pointers).

Otherwise git runs as without the jail. A command other than ``looper serve`` whose git may reach a project reads the
switch and the record first (``load_for_command``); the eval runners, which run git only in a directory they have just
made, read neither.

The record is the ``task_manager_direct_roots`` table: ``looper serve`` writes a direct session's repository there
before the session's process starts, and nothing removes it. Only Looper writes it; a direct session has no database
access. A recorded directory is known by its path and by its device and inode, so a renamed one is still known; a
project move records it at its new path too. Directories registered for a recorded project count too, as read at
start and at each record. The reads each session was denied are stored with its record and stay denied.

The knowledge vault's git and Looper's own checkout are not confined. A record that overlaps them is reported at start,
and the vault cannot be pointed at a recorded directory.
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .. import child_env
from ..db import git_confinement as store, system_settings
from . import git_jail, task_conversations_settings

logger = logging.getLogger(__name__)

Root = tuple[str, int | None, int | None]  # path, device, inode

_lock = threading.Lock()
_roots: tuple[Root, ...] | None = None  # None: not read
_serving = False  # this process is ``looper serve``
_moving: list[tuple[Root, ...]] = []  # recorded by project moves that have not ended: no read may drop them


def serving() -> None:
    """This process is ``looper serve``: from here on an unknown answer confines."""
    global _serving
    _serving = True


def set_roots(roots: Iterable[Root] | None) -> None:
    """Replace what this process knows of the record; None forgets it."""
    global _roots
    with _lock:
        _roots = None if roots is None else (
            *((os.path.realpath(path), device, inode) for path, device, inode in roots),
            *(root for added in _moving for root in added))


async def load(pool: Any = None) -> None:
    """Read the record and deny Looper's git what recorded sessions were denied."""
    set_roots(await store.roots(pool=pool))
    await asyncio.to_thread(git_jail.add_session_denies, await store.denied(pool=pool))


async def load_for_command(ops: Any, db: Any) -> None:
    """For a command other than ``looper serve``, before it runs git on what may be a project: the switch and the
    record, read from its database (``db``) as serve reads them, and the same denied paths. A failed read is raised,
    so the caller runs no git without the answer."""
    git_jail.configure(ops.runtime_root, ops.path, ops.projects_root)
    key = task_conversations_settings.MANAGER_ANSWERS_KEY
    stored = await system_settings.get_settings([key], pool=db) if await store.has_table("system_settings", db) else {}
    task_conversations_settings.set_manager_answers(stored.get(key) == "true")
    await load(db)
    if task_conversations_settings.manager_answers() or _roots:
        await load_profile_denies(ops.runtime_root, ops.path, pool=db)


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


async def record_denies(work_dir: str | Path, project_id: str, denied: Iterable[str]) -> None:
    """Before a direct session's process starts: add the reads it is denied to its record, for good. A failure is
    raised, so no session starts without them."""
    real = await asyncio.to_thread(os.path.realpath, work_dir)
    await store.add_denied(real, project_id, sorted(denied))


async def record_move(source: str, new: str, conn: Any) -> tuple[Root, ...]:
    """Inside a project move's transaction, before it renames ``source`` (resolved) to ``new``: record what is
    recorded at, under or around ``source`` at its new place too, with the identity the rename keeps, and know it from
    now on. The earlier rows stay. Returns what ``move_ended`` takes once the move's transaction is over."""
    if not await store.has_table("task_manager_direct_roots", conn):
        return ()
    target_root = await asyncio.to_thread(os.path.realpath, new)
    added: list[Root] = []
    for row in await store.records(pool=conn):
        old = await asyncio.to_thread(os.path.realpath, row["work_dir"])
        if _under(old, source):
            target, subject = target_root + old[len(source):], old
        elif _under(source, old):
            target, subject = target_root, source
        else:
            continue
        found = await asyncio.to_thread(_identity, subject) or (None, None)
        await store.record(target, row["project_id"], row["task_id"], *found, pool=conn)
        added.append((target, *found))
    # A directory confined only as a recorded project's registered one has no row under it.
    if _roots and await asyncio.to_thread(_recorded, source, _roots):
        added.append((target_root, *(await asyncio.to_thread(_identity, source) or (None, None))))
    return _hold(tuple(added))


def move_ended(held: tuple[Root, ...]) -> None:
    """The move committed or rolled back: from the next read on the record alone says what is recorded."""
    with _lock:
        if held in _moving:
            _moving.remove(held)


async def reload() -> None:
    """After a change to registered directories: read the record again, when there is one. A failed read keeps what
    this process already knows."""
    if not _roots:
        return
    try:
        await load()
    except Exception:
        logger.warning("cannot read the record of direct sessions again", exc_info=True)


def record_overlap(place: str | Path) -> str | None:
    """The recorded directory that is, holds or lies in ``place``; None. Blocking."""
    here = os.path.realpath(place)
    around = (here, *map(str, Path(here).parents))
    for path, device, inode in _roots or ():
        if _under(path, here) or _under(here, path) or (
                inode is not None and (device, inode) in map(_identity, around)):
            return path
    return None


def report_overlaps(places: Iterable[tuple[Any, str | Path]]) -> None:
    """Warn for each place Looper runs unconfined git in (``task_manager_dirs.unconfined_places``) that overlaps
    the record. Blocking."""
    for kind, place in places:
        if (found := record_overlap(place)) is not None:
            logger.warning("%s (%s) overlaps %s, which a direct session may have written; Looper's git there is not "
                           "confined. Check its .git directory (config, hooks, attributes)", kind.value, place, found)


async def report_unconfined() -> None:
    """At server start: ``report_overlaps`` for the vault and Looper's checkout. With nothing recorded nothing is
    read, and a failed read is only logged. An obs-srv vault is not compared: it has no directory here."""
    if not _roots:
        return
    from . import task_manager_dirs

    try:
        await asyncio.to_thread(report_overlaps, await task_manager_dirs.unconfined_places())
    except Exception:
        logger.warning("cannot compare the record of direct sessions with the vault and Looper's checkout",
                       exc_info=True)


async def load_profile_denies(runtime_root: Path, config_file: Path | None = None, *, pool: Any = None) -> None:
    """Deny Looper's git what a direct session would be denied under any Agent Profile's or settings layer's
    environment, before this process runs git for a project."""
    from . import task_manager_sandbox

    for entries in await store.environments(pool=pool):
        added = {entry["key"]: entry["value"] for entry in entries if isinstance(entry.get("value"), str)}
        if not added:
            continue
        try:
            git_jail.add_session_denies(await asyncio.to_thread(
                task_manager_sandbox.read_deny_paths, {**child_env.inherited(), **added}, runtime_root, config_file))
        except (OSError, ValueError, RuntimeError):
            logger.warning("cannot read the denied paths of an agent environment (%s)", ", ".join(sorted(added)),
                           exc_info=True)


def _hold(added: tuple[Root, ...]) -> tuple[Root, ...]:
    """Know ``added`` besides what is read, until ``move_ended``; an unread record stays unread."""
    global _roots
    with _lock:
        if added:
            _moving.append(added)
            if _roots is not None:
                _roots = (*_roots, *added)
    return added


def _under(path: str, parent: str) -> bool:
    return path == parent or path.startswith(parent.rstrip("/") + "/")


def _repository(here: str) -> tuple[str, list[str], bool] | None:
    """The work tree around ``here``, the places its ``.git`` names (as written and resolved) and whether all of them
    could be read; None when there is no repository. The pointers may be an agent's: they can only add places to
    compare, never remove one, so a pointer that cannot be read keeps those already named."""
    for top in (here, *map(str, Path(here).parents)):
        dot_git = os.path.join(top, ".git")
        if not os.path.lexists(dot_git):
            continue
        places = [os.path.realpath(dot_git)]
        if os.path.isdir(dot_git):
            return top, places, True
        try:
            line = Path(dot_git).read_text().splitlines()[0]
            if not line.startswith("gitdir:"):
                return top, places, False
            named = os.path.join(top, line.removeprefix("gitdir:").strip())
            git_dir = os.path.realpath(named)
            places += [os.path.normpath(named), git_dir]
            try:
                common = Path(git_dir, "commondir").read_text().splitlines()[0]
            except FileNotFoundError:
                if not os.path.isdir(git_dir):
                    return top, places, False
            else:
                places.append(os.path.realpath(os.path.join(git_dir, common)))
        except (OSError, UnicodeError, IndexError, ValueError):
            return top, places, False
        return top, places, True
    return None


def _recorded(directory: str | Path, roots: tuple[Root, ...]) -> bool:
    here = os.path.realpath(directory)
    if any(_under(here, area) for area in git_jail.workspace_areas()):
        return True
    paths = {path for path, *_ in roots}
    identities = {(device, inode) for _, device, inode in roots if inode is not None}
    identities.update(filter(None, map(_identity, paths)))

    def around(inner: str) -> bool:
        """A recorded directory inside ``inner`` (a nested repository or submodule)."""
        return any(_under(path, inner) for path in paths)

    def within(*places: str) -> bool:
        return any(candidate in paths or _identity(candidate) in identities
                   for place in places for candidate in (place, *map(str, Path(place).parents)))

    # By its path first: what is inside or around a recorded directory needs no readable layout to be known.
    if around(here) or within(here):
        return True
    found = _repository(here)
    if found is None:
        return _serving
    top, places, complete = found
    return around(top) or within(top, *places) or (not complete and _serving)


def required(directory: str | Path | None) -> bool:
    """Whether a command in ``directory`` (None: a clone, which names none) must run confined. Blocking."""
    if task_conversations_settings.manager_answers():
        return True
    roots = _roots
    if roots is None:
        return _serving
    if not roots:
        return False
    if directory is None:
        return _serving
    try:
        return _recorded(directory, roots)
    except (OSError, ValueError):
        return _serving
