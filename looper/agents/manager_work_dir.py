"""Where each Manager's main session works when the ops file sets ``[manager] work_dir``.

Without the key every Manager works in the server process's current directory (``ManagerConfig.work_dir``). With it,
that directory is a base and each Manager gets its own subdirectory ``<base>/<manager id>`` (mode 0700): a Manager no
longer starts inside the service's checkout, and no two Managers share a directory whose instruction files
(CLAUDE.md, AGENTS.md) Claude Code loads as project memory, so one Manager cannot write instructions another one reads.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

from . import manager_shell_sandbox

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
DIR_MODE = 0o700


class ManagerWorkDirError(RuntimeError):
    """``manager.work_dir`` cannot be used; the message says why. Raised at start, before anything is served."""


def source_dir() -> Path:
    """The checkout (or installed tree) the running service's code comes from."""
    return Path(manager_shell_sandbox.service_roots()[0])


def _home_areas() -> tuple[str, ...]:
    home = Path.home()
    return (os.path.realpath(home / ".looper"), os.path.realpath(home / ".config" / "looper"))


def validate(base: Path, runtime_root: Path) -> Path:
    """The base directory, created (0700) when missing, after the checks: it is not inside or holding the service's
    own tree, not inside or holding the runtime root, ``~/.looper`` or ``~/.config/looper``, and has no ``.git`` or
    ``.venv`` of its own. Raises ``ManagerWorkDirError`` otherwise; nothing is created for a refused path."""
    if not base.is_absolute():
        raise ManagerWorkDirError("manager.work_dir must be an absolute path")
    real = os.path.realpath(base)
    if os.path.lexists(real) and not os.path.isdir(real):
        raise ManagerWorkDirError(f"manager.work_dir {base} exists and is not a directory")
    problem = manager_shell_sandbox.isolation_problem(Path(real), runtime_root)
    if problem is not None:
        raise ManagerWorkDirError(f"manager.work_dir {base} is not usable: {problem[1]}")
    for area in _home_areas():
        if manager_shell_sandbox._related(real, area):
            raise ManagerWorkDirError(f"manager.work_dir {base} overlaps the client settings directory {area}")
    try:
        Path(real).mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
    except OSError as exc:
        raise ManagerWorkDirError(f"manager.work_dir {base} cannot be created: {exc}") from None
    return Path(real)


def manager_dir(base: Path, manager_id: str, runtime_root: Path) -> Path:
    """``<base>/<manager id>``, created 0700 when missing. An existing child is looked at without following links: a
    symlink or a non-directory is refused, its real path must stay inside the base, and it passes the same isolation
    checks as the base. A refused path is never returned, so no session starts in it."""
    if not _ID.fullmatch(manager_id):
        raise ManagerWorkDirError(f"Manager id {manager_id!r} cannot name a work directory")
    path = base / manager_id
    try:
        path.mkdir(mode=DIR_MODE, exist_ok=True)
        info = os.lstat(path)
    except OSError as exc:
        raise ManagerWorkDirError(f"the work directory of Manager {manager_id} cannot be created: {exc}") from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ManagerWorkDirError(f"the work directory of Manager {manager_id} is a link or not a directory: {path}")
    real = os.path.realpath(path)
    if os.path.dirname(real) != os.path.realpath(base):
        raise ManagerWorkDirError(f"the work directory of Manager {manager_id} resolves outside {base}")
    problem = manager_shell_sandbox.isolation_problem(Path(real), runtime_root)
    if problem is not None:
        raise ManagerWorkDirError(f"the work directory of Manager {manager_id} is not usable: {problem[1]}")
    for area in _home_areas():
        if manager_shell_sandbox._related(real, area):
            raise ManagerWorkDirError(f"the work directory of Manager {manager_id} overlaps the client settings "
                                      f"directory {area}")
    return path


def source_note(source: Path) -> str:
    """The prompt sentence for a Manager that no longer starts in the Looper source: where it is, read-only."""
    return (f"Your working directory is a private scratch directory, not the Looper source. The Looper source and its "
            f"development rules (AGENTS.md, docs/) are at {source}: read them by absolute path (for example "
            f"`git -C {source} ...` or `rg <pattern> {source}/docs`), and never write there.")
