"""Run git in a directory whose content Looper does not own, without running the repository's own code.

An agent can write everything in its task directory, including ``.git/config``, ``.git/hooks`` and
``.git/info/attributes`` (a linked worktree shares the main repository's). Git runs code those files name:
hooks, ``core.hooksPath``, ``core.fsmonitor``, filter, merge and diff drivers, textconv, the signing program,
``core.sshCommand``, the pager, the editor, askpass and credential helpers. When ``looper serve`` runs git there,
that code would run as the service, after the agent's run (and its time budget and process-tree kill) is over.

Every git command Looper runs in a task, step or worktree directory goes through this module:

* ``argv`` puts fixed overrides in front of the command: ``-c`` for each setting that names a program. A filter,
  merge or diff driver is named by the repository's own ``.gitattributes`` and defined in a configuration file,
  so ``.gitattributes`` stays in effect (``eol=``, ``text`` and a user's LFS filter keep working) and the
  *definitions* that come from the repository (its ``config`` and ``config.worktree``, and what they include) are
  overridden: a driver defined only there runs nothing, and one the user's or the system's configuration also
  defines gets that definition back. ``check_repository`` finds them, with ``git config --show-scope``. The
  repository's ``info/attributes`` can assign a driver without a definition of its own that we can see, so
  ``check_repository`` refuses a repository whose file assigns a filter, diff or merge driver.
* An object id means the object the repository itself holds: ``argv`` and ``environment`` turn replacement refs
  (``refs/replace``) off, and ``check_repository`` refuses a repository (or a checked-out submodule) that borrows
  another object store (a non-empty ``objects/info/alternates`` or ``http-alternates``). ``environment`` also
  turns lazy fetches off: in a partial clone, objects not yet fetched are reported missing by Looper's git calls
  instead of being fetched.
* ``environment`` builds the child's environment from an allowlist: the server's database credentials, tokens
  and provider keys never reach git or anything it runs.
* ``check_repository`` refuses, with ``RepositoryRefused``, a directory whose ``.git`` points somewhere that does
  not point back (another repository, a ``core.worktree`` elsewhere, a ``gitdir:`` link that is not a linked
  worktree's or a submodule's), so the checks above are made on the repository the directory claims to be.

On macOS a command, its probes included, runs under a Seatbelt profile (``git_jail``) when
``git_confinement.required`` says so, decided once as the call starts: the direct session's read deny list, writes
only to the repository's own directories and the write targets derived from the command, no network. A command the
profile kills, a profile that cannot be applied, or an optional filter in the operator's own git configuration is a
``RepositoryRefused`` with no output. Where it is not required, and on other platforms, nothing is added.

The drivers are found before the command runs, so an agent that writes a definition in between is not stopped
(the fixed overrides, which do not depend on the repository, are). ``cached`` reuses one check for a directory
inside a block, for an operation that runs many commands and has no agent running meanwhile.

``tests/test_git_safe.py`` fails when a direct ``git`` call appears elsewhere in ``looper/`` without a reason
listed there.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import inspect
import logging
import os
import re
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import git_confinement, git_jail

# Each setting names a program or a place one is read from; the command line beats every configuration file,
# so the repository's value never applies.
OVERRIDES = (
    "core.hooksPath=/dev/null", "core.fsmonitor=false",
    "core.sshCommand=false", "core.pager=cat", "core.editor=true", "core.askPass=true",
    "credential.helper=", "commit.gpgsign=false", "tag.gpgsign=false", "push.gpgSign=false",
    "gpg.program=false", "gpg.ssh.program=false", "gpg.x509.program=false",
    "diff.external=", "protocol.ext.allow=never", "submodule.recurse=false",
    "gc.auto=0", "maintenance.auto=false",
    # Not a program: a replacement ref would make git answer with another object than the one asked for.
    "core.useReplaceRefs=false",
)
PREFLIGHT_TIMEOUT_SEC = 10
logger = logging.getLogger(__name__)

# What reaches git. Where programs and the user's files are (PATH, HOME, USER, LOGNAME), temporary files (TMPDIR),
# the locale (LANG, LANGUAGE, LC_*), where git looks for the operator's own configuration (XDG_CONFIG_HOME, and
# the GIT_CONFIG_* variables the operator, not the repository, sets). Nothing else: no LOOPER_*, database URL,
# PG*, token or key, no proxy and no ssh agent (these commands do not reach a remote).
_PASSTHROUGH = frozenset({"PATH", "HOME", "USER", "LOGNAME", "TMPDIR", "LANG", "LANGUAGE", "XDG_CONFIG_HOME",
                          "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM"})
# What a caller may add, because a call needs it: who commits, a private index, no optional lock, how reflog
# entries and merge messages read, and pathspec and discovery behavior.
CALLER_VARIABLES = frozenset({
    "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "GIT_INDEX_FILE",
    "GIT_OPTIONAL_LOCKS", "GIT_MERGE_AUTOEDIT", "GIT_REFLOG_ACTION", "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    "GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS",
})
# Fixed: no prompt, no pager, an editor that edits nothing, no askpass, no external diff, no replacement refs, and
# no lazy fetch (for a missing object git would read a promisor remote the repository names, through a transport
# program its configuration chooses).
_FIXED_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "cat", "GIT_EDITOR": "true", "GIT_ASKPASS": "true",
              "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1"}

# An attribute line that assigns a filter, diff or merge driver (``-diff`` and ``diff`` assign none).
_DRIVER = re.compile(r"(?:^|\s)(filter|diff|merge)=")
# The files under ``objects/info`` that point a repository at other object stores.
_ALTERNATES = ("alternates", "http-alternates")


class RepositoryRefused(subprocess.SubprocessError):
    """Looper will not run git here: the repository's layout or its ``info/attributes`` could run its own code, or
    it borrows another repository's objects.

    ``reason`` is ``attributes_driver`` (``info/attributes`` assigns a driver), ``git_dir_mismatch`` (the ``.git``
    does not belong to this directory), ``outside_worktree`` (the directory is not inside the work tree git
    reports), ``object_alternates`` (``objects/info/alternates`` or ``http-alternates`` is not empty),
    ``sandbox_denied`` (the macOS jail killed git, or a path may not be part of its profile),
    ``sandbox_unavailable`` (the jail could not be applied) or ``optional_filter`` (a confined command, and the
    operator's git configuration has a filter that is not ``required``: git would keep content unfiltered if the jail
    stopped it).
    """

    def __init__(self, reason: str, directory: str | Path, detail: str):
        super().__init__(f"git is not run in {directory}: {detail}")
        self.reason = reason
        self.directory = str(directory)


@dataclass(frozen=True)
class GitFailure:
    """A git command that failed, as it may be said outside git: its subcommand and exit code, never what it
    printed. Git's messages can quote file content that Looper does not control, so a failed command's output must
    not reach an exception, a returned value, an event, a prompt, the database or the log."""

    subcommand: str
    exit_code: int

    @classmethod
    def of(cls, args: Sequence[str], exit_code: int) -> GitFailure:
        """The failure of ``git args``, which are Looper's own."""
        return cls(_subcommand(args)[0] or "command", exit_code)

    def __str__(self) -> str:
        return f"git_failed:{self.subcommand} (exit {self.exit_code})"


def environment(extra: Mapping[str, str] | None = None, *, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment git starts with: the allowlisted variables of ``environ`` (the server's), the fixed ones, and
    ``extra`` (only names in ``CALLER_VARIABLES``; anything else is a programming error)."""
    source = os.environ if environ is None else environ
    env = {name: value for name, value in source.items() if name in _PASSTHROUGH or name.startswith("LC_")}
    env.update(_FIXED_ENV)
    for name, value in (extra or {}).items():
        if name not in CALLER_VARIABLES:
            raise ValueError(f"git_safe: {name} is not a variable a git call may set")
        env[name] = value
    return env


def argv(*args: str, directory: str | Path | None = None, overrides: Sequence[str] = ()) -> list[str]:
    """``git`` with the fixed overrides, then ``overrides`` (``Inspection.overrides``), ``-C directory`` when given,
    then ``args``."""
    command = ["git"]
    for setting in (*OVERRIDES, *overrides):
        command += ["-c", setting]
    if directory is not None:
        command += ["-C", str(directory)]
    return [*command, *args]


def _probe(directory: str | Path) -> list[str]:
    return argv("rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir", "--show-toplevel",
                directory=directory)


# What the config probe asks for: every driver definition, and where attributes are read from.
_CONFIG_KEYS = r"^(filter|diff|merge)\.|^core\.attributesfile$"
# The settings of a driver that name a program (git runs them), by section.
_PROGRAMS = {"filter": ("clean", "smudge", "process"), "diff": ("textconv", "command"), "merge": ("driver",)}
# Configuration the operator owns; everything else (the repository's config, its worktree config, what they include)
# is the agent's.
_TRUSTED_SCOPES = frozenset({"system", "global"})


def _config_probe(directory: str | Path) -> list[str]:
    return argv("config", "--show-scope", "--show-origin", "-z", "--get-regexp", _CONFIG_KEYS, directory=directory)


MAX_SUBMODULE_DEPTH = 8


# --- The macOS jail ---


# The decision of the check in progress, for its probes.
_confining: contextvars.ContextVar[bool] = contextvars.ContextVar("git_safe_confining", default=True)


def _decide(directory: str | Path | None) -> bool:
    """Whether this call runs under the jail. Asked once, as the call starts."""
    return git_jail.ENABLED and git_confinement.required(directory)


def _jailed(command: list[str], directory: str | Path | None, **profile: Any) -> list[str]:
    """``command`` under the jail's profile (``git_jail.profile``'s arguments)."""
    try:
        return git_jail.wrap(command, git_jail.profile(**profile))
    except git_jail.JailRefused as error:
        raise RepositoryRefused(error.reason, directory or ".", str(error)) from None


def _refuse_jailed(directory: str | Path | None, exit_code: int | None, stderr: Any = None) -> None:
    """For a confined command: raise when the jail ended it, because it killed git (the caller knows Looper did not)
    or could not be applied. Nothing the command printed is carried."""
    if exit_code is None or exit_code == 0:
        return
    if exit_code == git_jail.KILLED:
        raise RepositoryRefused("sandbox_denied", directory or ".",
                                "git was killed for reaching outside what it may read or write")
    marker = "sandbox-exec:" if isinstance(stderr, str) else b"sandbox-exec:"
    if exit_code in git_jail.UNAVAILABLE_EXIT_CODES or (isinstance(stderr, (str, bytes)) and stderr.startswith(marker)):
        raise RepositoryRefused("sandbox_unavailable", directory or ".", "the macOS sandbox could not be applied")


def _subcommand(args: Sequence[str]) -> tuple[str, list[str]]:
    index = 0
    while index < len(args) and args[index].startswith("-"):
        index += 2 if args[index] in ("-c", "-C") else 1
    return (args[index], list(args[index + 1:])) if index < len(args) else ("", [])


def _positionals(args: Sequence[str], valued: tuple[str, ...] = ()) -> list[str]:
    found, index = [], 0
    while index < len(args):
        if args[index] == "--":
            return found + list(args[index + 1:])
        if not args[index].startswith("-"):
            found.append(args[index])
        index += 2 if args[index] in valued else 1
    return found


def _write_targets(directory: str | Path | None, args: Sequence[str], extra_env: Mapping[str, str] | None,
                   common: str | None) -> list[git_jail.WriteTarget]:
    """What this command writes outside the repository's own directories, as the jail's typed targets. Derived here,
    from the commands Looper uses; any other write is killed."""
    def path(value: str) -> str:
        return os.path.join(os.path.abspath(directory) if directory is not None else os.getcwd(), value)

    targets: list[git_jail.WriteTarget] = []
    command, rest = _subcommand(args)
    if command == "worktree" and rest:
        places = _positionals(rest[1:], ("-b", "-B", "--reason"))
        if rest[0] == "add" and places:
            targets.append(git_jail.WorktreeTarget(path(places[0])))
        elif rest[0] == "remove" and places and os.path.lexists(path(places[0])):
            # A checkout that is gone leaves only the repository's record to write.
            targets.append(git_jail.RemoveTarget(path(places[0])))
        elif rest[0] == "repair":
            targets += [git_jail.RepairTarget(path(place)) for place in places]
    elif command == "checkout-index":
        targets += [git_jail.CheckoutPrefix(path(arg.removeprefix("--prefix=")))
                    for arg in rest if arg.startswith("--prefix=")]
    elif command == "clone" and len(places := _positionals(rest)) == 2:
        targets.append(git_jail.CloneDestination(path(places[1])))
    elif command == "remote" and rest[:1] == ["remove"] and directory is not None:
        # Only a clone of Looper's own may have its configuration edited; anywhere else the write is killed.
        if any(os.path.realpath(directory).startswith(area + os.sep) for area in git_jail.workspace_areas()):
            targets.append(git_jail.OwnClone(os.path.realpath(directory)))
    elif command == "branch" and rest[:1] in (["-d"], ["-D"]) and common is not None:
        targets.append(git_jail.BranchSections(common))
    if index := (extra_env or {}).get("GIT_INDEX_FILE"):
        targets.append(git_jail.PrivateIndex(index))
    return targets


def _confined(directory: str | Path | None, args: Sequence[str], extra_env: Mapping[str, str] | None,
              inspection: Inspection | None) -> list[str]:
    command = argv(*args, directory=directory, overrides=inspection.overrides if inspection else ())
    if inspection is None and directory is not None:
        confined = _decide(directory)  # no repository there: the command itself will say so
    else:
        confined = inspection.confined if inspection else _decide(None)
    if not confined:
        return command
    # A clone reads its source, which the caller has checked.
    subcommand, rest = _subcommand(args)
    reads = _positionals(rest)[:-1] if subcommand == "clone" else [str(directory)] if directory is not None else []
    return _jailed(command, directory, roots=inspection.roots if inspection else (),
                   repository=[place for read in reads for place in _repository_places(read)],
                   common=inspection.common if inspection else None,
                   targets=_write_targets(directory, args, extra_env, inspection.common if inspection else None),
                   reads=reads)


def _roots(directory: str | Path, top: str | None, git_dir: str, common: str,
           layout: bool) -> tuple[str, ...]:
    """The repository directories a command in ``directory`` may write. The repository's own pointers are the
    agent's, so a directory outside the work tree counts only when something the agent cannot write vouches for it:
    a linked worktree's entry that points back (``_judge``), or a submodule's directory inside an enclosing
    checkout's repository."""
    here = _real(directory)

    def within(path: str, parent: str) -> bool:
        return os.path.commonpath([path, parent]) == parent

    if not layout:  # a directory being relocated: its pointers are stale, so little outside it
        roots = (here, *(path for path in (git_dir, common) if within(path, here)))
        if not within(git_dir, here) and _moved_worktree(Path(git_dir), common, here):
            roots += (git_dir,)  # the entry ``git worktree repair`` rewrites, nothing else of that repository
        return roots
    if top is None:  # a bare repository, or a directory inside a git directory
        if not within(here, git_dir) and not within(here, common):
            raise RepositoryRefused("git_dir_mismatch", directory, "the repository is not around this directory")
        return (git_dir, common) if within(here, common) else (git_dir,)
    submodule = git_dir == common and Path(git_dir).parent.name == "modules" and not within(common, top)
    if submodule:
        enclosing = []
        for ancestor in Path(top).parents:
            if (ancestor / ".git").exists():
                found = _git_dir_of(ancestor)
                enclosing += [_real(found), str(_common_dir_of(found))]
        if not any(within(common, parent) for parent in enclosing):
            raise RepositoryRefused("git_dir_mismatch", directory,
                                    "the submodule's repository is not inside an enclosing checkout's")
    return (top, git_dir, common)


def _moved_worktree(entry: Path, common: str, here: str) -> bool:
    """Whether ``entry`` is the linked worktree entry of the repository ``common`` for a checkout now at ``here``: it
    records this directory, or a place that is gone (where the checkout was before the move)."""
    if entry.parent.name != "worktrees" or str(entry.parent.parent) != common:
        return False
    try:
        recorded = Path(entry / "gitdir").read_text().strip()
    except (OSError, UnicodeError):
        return False
    return not os.path.exists(recorded) or _real(recorded) == _real(Path(here, ".git"))


def _run_probe(command: list[str]) -> str:
    directory = command[command.index("-C") + 1]
    confined = _confining.get()
    jailed = (_jailed(command, directory, reads=[directory], repository=_repository_places(directory))
              if confined else command)
    try:
        done = subprocess.run(jailed, capture_output=True, text=True, timeout=PREFLIGHT_TIMEOUT_SEC,
                              env=_probe_environment(), stdin=subprocess.DEVNULL, errors="surrogateescape")
    except FileNotFoundError:
        if jailed[0] != git_jail.SANDBOX_EXEC:
            raise
        raise RepositoryRefused("sandbox_unavailable", directory, "the macOS sandbox is missing") from None
    if confined:
        _refuse_jailed(directory, done.returncode, done.stderr)
    return done.stdout


def _drivers(checkout: str | Path, depth: int = 0) -> tuple[str, list[Path]]:
    """The driver-definition answers (``git config --show-scope`` output) for the checkout and the submodules
    under it, nested ones too, with every gitlink path seen; and a refusal when a submodule's ``info/attributes``
    assigns a driver or the submodule borrows another object store: git runs a submodule's own filters and drivers,
    and reads its objects, when a command in the superproject recurses into it. Cached per checkout inside
    ``cached()``, so a submodule seen from its superproject and on its own is asked about once."""
    store = _cache.get()
    key = ("drivers", _real(checkout))
    if store is not None and key in store:
        return store[key]
    answer, links = _run_probe(_config_probe(checkout)), []
    if depth < MAX_SUBMODULE_DEPTH:
        for entry in _run_probe(argv("ls-files", "--stage", "-z", directory=checkout)).split("\0"):
            mode, _, rest = entry.partition(" ")
            module = Path(checkout, rest.partition("\t")[2])
            if mode != "160000":
                continue
            links.append(module)
            if module.joinpath(".git").exists():
                _refuse_alternates(checkout, _common_dir_of(_git_dir_of(module)))
                text, nested = _drivers(module, depth + 1)
                answer, links = answer + text, links + nested
                try:
                    attributes = (_git_dir_of(module) / "info" / "attributes").read_text(errors="replace")
                except OSError:
                    continue
                _refuse_attributes(checkout, attributes)
    if store is not None:
        store[key] = (answer, links)
    return answer, links


# --- Remembering a check while the files it read are unchanged ---

MEMO_SECONDS = 120
MEMO_LIMIT = 256
_memo: dict[tuple[str, bool, bool], tuple[float, tuple, Inspection, tuple]] = {}
_memo_lock = threading.Lock()
_INCLUDE = re.compile(rb"^\s*\[\s*include", re.IGNORECASE | re.MULTILINE)


def _stat(path: Path) -> tuple[int, int, int, int] | None:
    """Modification time, change time, size and inode: ``os.utime`` can set the first, never the change time."""
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_mtime_ns, info.st_ctime_ns, info.st_size, info.st_ino


def _repository_files(git_dir: Path, common: Path) -> list[Path]:
    return [git_dir / "config", common / "config", git_dir / "config.worktree", common / "info" / "attributes",
            git_dir / "info" / "attributes", git_dir / "index", git_dir / "gitdir", git_dir / "commondir",
            *_alternates_files(common)]


def _files_state(sources: Sequence[tuple[Path, Path]]) -> list[Any] | None:
    parts: list[Any] = []
    for repository, shared in sources:
        for path in _repository_files(repository, shared):
            parts.append(_stat(path))
            if path.name in ("config", "config.worktree"):
                try:
                    if _INCLUDE.search(path.read_bytes()):
                        return None  # an included file is not tracked
                except OSError:
                    pass
    return parts


def _signature(directory: str | Path, top: str | None, git_dir: str, common: str,
               links: Sequence[Path] | None) -> tuple | None:
    """What a check depends on, as the state of the files it read: every ancestor's ``.git`` from the directory
    to the top and the repository's configuration, attributes, index, link and alternates files; with ``links``,
    the same for each gitlink (checked out or not). None when a configuration includes other files, which are not
    tracked."""
    parts: list[Any] = []
    here = Path(_real(directory))
    for ancestor in (here, *here.parents):
        parts.append(_stat(ancestor / ".git"))
        if top is None or str(ancestor) == top:
            break
    sources = [(Path(git_dir), Path(common))]
    for module in links or ():
        parts.append(_stat(module / ".git"))
        if module.joinpath(".git").exists():
            dir_of = _git_dir_of(module)
            sources.append((dir_of, _common_dir_of(dir_of)))
    state = _files_state(sources)
    return None if state is None else tuple(parts + state)


_MISS = object()


def _remembered(key: tuple[str, bool, bool], directory: str | Path) -> Any:
    with _memo_lock:
        entry = _memo.get(key)
    if entry is None or time.monotonic() - entry[0] > MEMO_SECONDS:
        return _MISS
    _, signature, inspection, args = entry
    return inspection if _signature(directory, *args) == signature else _MISS


def _remember(key: tuple[str, bool, bool], signature: tuple, inspection: Inspection, args: tuple) -> None:
    with _memo_lock:
        _memo[key] = (time.monotonic(), signature, inspection, args)
        while len(_memo) > MEMO_LIMIT:
            _memo.pop(next(iter(_memo)))


def _git_dir_of(checkout: Path) -> Path:
    dot_git = checkout / ".git"
    if dot_git.is_dir():
        return dot_git
    link = _gitdir_link(dot_git)
    return Path(link) if link else dot_git


def _common_dir_of(git_dir: Path) -> Path:
    """The repository that holds ``git_dir``'s objects: what its ``commondir`` file names, else itself."""
    try:
        line = (git_dir / "commondir").read_text().splitlines()[0]
    except (OSError, UnicodeError, IndexError):
        return git_dir
    return Path(_real(git_dir / line))


def _regular(path: Path) -> bool:
    """A file itself, not a link to one (nor a pipe, which a read would wait on)."""
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _repository_places(directory: str | Path) -> tuple[str, ...]:
    """The checkout around ``directory`` and the git directory it uses, for the jail to keep readable inside Looper's
    own locations. Read before git runs, from pointers an agent may have written, so a git directory outside the
    checkout counts only as ``_judge`` accepts it: a linked worktree's, whose entry points back at this ``.git``, or
    a submodule's, inside an enclosing checkout's git directory. () when there is none or its pointers do not agree;
    no pointer that is a symbolic link is followed."""
    here = Path(_real(directory))
    for top in (here, *here.parents):
        dot_git = top / ".git"
        if os.path.lexists(dot_git):
            break
    else:
        return ()
    if not dot_git.is_symlink() and dot_git.is_dir():
        return (str(top),)
    if not _regular(dot_git) or (named := _gitdir_link(dot_git)) is None:
        return ()
    entry = Path(named)
    if os.path.lexists(entry / "commondir") and not _regular(entry / "commondir"):
        return ()
    common = _common_dir_of(entry)
    if entry.parent.name == "worktrees" and entry.parent.parent == common:
        back = entry / "gitdir"
        try:
            points_back = _regular(back) and _real(back.read_text().strip()) == str(dot_git)
        except (OSError, UnicodeError):
            return ()
        return (str(top), str(common)) if points_back else ()
    if entry.parent.name == "modules" and common == entry:
        if enclosing := _repository_places(top.parent):
            git_dir = Path(enclosing[1]) if len(enclosing) > 1 else Path(enclosing[0], ".git")
            if entry.is_relative_to(git_dir):
                return (str(top), str(entry))
    return ()


def _alternates_files(common: Path) -> list[Path]:
    return [common / "objects" / "info" / name for name in _ALTERNATES]


def _refuse_alternates(directory: str | Path, common: str | Path) -> None:
    """Refuse unless each alternates file of the repository ``common`` is missing or an empty file."""
    for path in _alternates_files(Path(common)):
        try:
            info = os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            pass  # there, and unreadable: refused
        else:
            if stat.S_ISREG(info.st_mode) and not info.st_size:
                continue
        raise RepositoryRefused("object_alternates", directory,
                                f"objects/info/{path.name} is not empty: the repository borrows another object store "
                                "(`git repack -a -d`, then removing the file, makes it self-contained)")


def _refuse_attributes(directory: str | Path, text: str) -> None:
    for line in text.splitlines():
        if not line.lstrip().startswith("#") and _DRIVER.search(line):
            raise RepositoryRefused("attributes_driver", directory,
                                    "info/attributes assigns a filter, diff or merge driver")


@dataclass(frozen=True)
class Inspection:
    """What ``check_repository`` found: the ``-c`` settings that replace the repository's own driver definitions."""

    overrides: tuple[str, ...] = ()
    roots: tuple[str, ...] = ()  # what the jail lets a command write (``_roots``); empty without a jail
    common: str | None = None  # the common git directory, whose protected parts stay unwritable
    confined: bool = False  # whether the call runs under the jail, as decided when it started


def _overrides(output: str) -> tuple[str, ...]:
    """``-c`` settings for the program-naming driver settings the repository defines: the value the user's or the
    system's configuration gives the same setting, else empty (``required`` false). Where the repository sets
    ``core.attributesFile``, the operator's value or ``/dev/null``."""
    fields = output.split("\0")
    values: dict[str, list[tuple[str, str]]] = {}
    for scope, _origin, entry in zip(fields[0::3], fields[1::3], fields[2::3]):
        key, _, value = entry.partition("\n")
        values.setdefault(key, []).append((scope, value))
    settings = []
    for key, entries in values.items():
        section, _, rest = key.partition(".")
        name, _, variable = rest.rpartition(".")
        if key == "core.attributesfile":
            is_program, empty = True, "/dev/null"
        elif section in _PROGRAMS and name and (variable in _PROGRAMS[section] or
                                                 (section == "filter" and variable == "required")):
            is_program, empty = True, "false" if variable == "required" else ""
        else:
            is_program, empty = False, ""
        if not is_program or all(scope in _TRUSTED_SCOPES or scope == "command" for scope, _ in entries):
            continue
        trusted = [value for scope, value in entries if scope in _TRUSTED_SCOPES]
        settings.append(f"{key}={trusted[-1] if trusted else empty}")
    return tuple(sorted(settings))


def _optional_filters(output: str) -> list[str]:
    """The filters the operator's or the system's configuration (a config probe's ``output``) defines a program for
    without ``required``."""
    fields = output.split("\0")
    programs: dict[str, dict[str, str]] = {}
    required: dict[str, bool] = {}
    for scope, _origin, entry in zip(fields[0::3], fields[1::3], fields[2::3]):
        if scope not in _TRUSTED_SCOPES:
            continue
        key, newline, value = entry.partition("\n")
        section, _, rest = key.partition(".")
        name, _, variable = rest.rpartition(".")
        if section != "filter" or not name:
            continue
        if variable == "required":  # a key without a value is true
            required[name] = not newline or value.strip().lower() in ("true", "yes", "on", "1")
        elif variable in _PROGRAMS["filter"]:
            programs.setdefault(name, {})[variable] = value
    return sorted(name for name, found in programs.items() if any(found.values()) and not required.get(name))


_OPTIONAL_FILTER = ("your git configuration defines a filter that is not required{names}, which the sandbox could "
                    "stop and git would then skip (set filter.<name>.required to true, or remove the filter)")


def _refuse_optional_filters(directory: str | Path, output: str) -> None:
    """Refuse a confined command when there is such a filter: one the jail stops would leave git to carry on with
    unfiltered content."""
    if _optional_filters(output):
        raise RepositoryRefused("optional_filter", directory, _OPTIONAL_FILTER.format(names=""))


def operator_filter_problem() -> str | None:
    """Why every confined command would be refused on this machine, whatever the repository, or None: for the platform
    self-check. Reads the operator's and the system's configuration outside any repository, unconfined. Blocking."""
    try:
        with tempfile.TemporaryDirectory(prefix="looper-filter-check-") as directory:
            done = subprocess.run(_config_probe(directory), capture_output=True, text=True, errors="surrogateescape",
                                  timeout=PREFLIGHT_TIMEOUT_SEC, env=_probe_environment(), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as error:
        return f"your git configuration could not be read ({type(error).__name__})"
    if done.returncode not in (0, 1):  # 1: nothing matched
        return f"your git configuration could not be read (git config exit {done.returncode})"
    if names := _optional_filters(done.stdout):
        return _OPTIONAL_FILTER.format(names=f" ({', '.join(names)})")
    return None


def _probe_environment() -> dict[str, str]:
    """The probe finds a repository wherever the command itself would, including across a file system boundary."""
    return environment({"GIT_DISCOVERY_ACROSS_FILESYSTEM": "1"})


def _real(path: str | Path) -> str:
    return os.path.realpath(path)


def _gitdir_link(dot_git: Path) -> str | None:
    """Where the ``gitdir:`` file ``dot_git`` points, resolved; None when it is not a readable link."""
    try:
        line = dot_git.read_text().splitlines()[0]
    except (OSError, UnicodeError, IndexError):
        return None
    target = line.removeprefix("gitdir:").strip() if line.startswith("gitdir:") else None
    return _real(dot_git.parent / target) if target else None


def _judge(directory: str | Path, stdout: str, layout: bool = True) -> tuple[str | None, bool, str, str]:
    """Check what the probe printed: the work tree's top (None without one) and whether ``directory`` is in a
    repository at all.

    ``layout`` False skips the checks of where the ``.git`` points (for a directory being relocated, which the
    caller owns); ``info/attributes`` and the alternates files are still checked. Raises ``RepositoryRefused``."""
    lines = stdout.splitlines()
    if len(lines) < 2:
        return None, False, "", ""  # no repository: the command itself will say so
    git_dir, common = _real(lines[0]), _real(lines[1])
    top = _real(lines[2]) if len(lines) > 2 else None
    if top is not None and layout:
        dot_git = Path(top, ".git")
        if dot_git.is_symlink() or not dot_git.exists():
            raise RepositoryRefused("git_dir_mismatch", directory, "the work tree has no .git of its own")
        if dot_git.is_dir():
            if not (_real(dot_git) == git_dir == common):
                raise RepositoryRefused("git_dir_mismatch", directory, "its .git is not the repository git uses")
        else:
            # A gitdir link to the repository git uses, and one of two shapes: a linked worktree, whose entry in the
            # main repository points back at this link, or a submodule's own repository under ``modules``.
            entry = Path(git_dir)
            try:
                points_back = _real(Path(entry / "gitdir").read_text().strip()) == _real(dot_git)
            except OSError:
                points_back = False
            linked = entry.parent.name == "worktrees" and _real(entry.parent.parent) == common and points_back
            submodule = git_dir == common and entry.parent.name == "modules"
            if _gitdir_link(dot_git) != git_dir or not (linked or submodule):
                raise RepositoryRefused("git_dir_mismatch", directory,
                                        "its .git file points at a repository that does not belong to this directory")
        here = _real(directory)
        if os.path.commonpath([here, top]) != top:
            raise RepositoryRefused("outside_worktree", directory, "the directory is outside the work tree git reports")
    _refuse_alternates(directory, common)
    for place in dict.fromkeys((common, git_dir)):
        try:
            text = Path(place, "info", "attributes").read_text(errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            if not line.lstrip().startswith("#") and _DRIVER.search(line):
                raise RepositoryRefused("attributes_driver", directory,
                                        "info/attributes assigns a filter, diff or merge driver")
    return top, True, git_dir, common


_cache: contextvars.ContextVar[dict | None] = contextvars.ContextVar("git_safe_cache", default=None)


@contextlib.contextmanager
def cached() -> Iterator[None]:
    """Within the block, a directory is checked once: for an operation that runs many commands in one directory
    while no agent writes there. The commands in a block are not re-checked afterwards (``recheck``), so a driver
    that appears during one logs no warning; the worker's verification snapshot, baseline, restore and checkout
    run in blocks. A block inside a block shares the outer one's results."""
    if _cache.get() is not None:
        yield
        return
    token = _cache.set({})
    try:
        yield
    finally:
        _cache.reset(token)


def cached_operation(function):
    """``function`` runs inside ``cached()``."""
    @functools.wraps(function)
    def wrapper(*args, **kwargs):
        with cached():
            return function(*args, **kwargs)
    return wrapper


def _cache_key(directory: str | Path, layout: bool, confined: bool) -> tuple[str, bool, bool]:
    return _real(directory), layout, confined


def check_repository(directory: str | Path, *, layout: bool = True) -> Inspection | None:
    """What git_safe found in the repository ``directory`` is in, or None outside one.
    Raises ``RepositoryRefused``. Blocking: from async code use ``check_repository_async``.

    An answer is remembered (up to ``MEMO_SECONDS``) while the files it read are unchanged (``_signature``): a
    configuration that includes other files is never remembered, and any change to a ``.git``, a configuration,
    ``info/attributes``, the index, an alternates file or a submodule's, gives a fresh check."""
    return _check(directory, layout, _decide(directory))


def _check(directory: str | Path, layout: bool, confined: bool) -> Inspection | None:
    token = _confining.set(confined)
    try:
        return _inspect(directory, layout, confined)
    finally:
        _confining.reset(token)


def _inspect(directory: str | Path, layout: bool, confined: bool) -> Inspection | None:
    store = _cache.get()
    key = _cache_key(directory, layout, confined)
    if store is not None and key in store:
        return store[key]
    found = _remembered(key, directory)
    if found is _MISS:
        found = None
        output = _run_probe(_probe(directory))
        top, inside, git_dir, common = _judge(directory, output, layout)
        if inside:
            roots = _roots(directory, top, git_dir, common, layout) if confined else ()
            before = _signature(directory, top, git_dir, common, None)
            text, links = _drivers(top if top is not None else directory)
            if confined:
                _refuse_optional_filters(directory, text)
            found = Inspection(_overrides(text), roots, common if confined else None, confined)
            args = (top, git_dir, common, tuple(links))
            # Only what was read unchanged since before the probes is remembered.
            if before is not None and _signature(directory, top, git_dir, common, None) == before:
                signature = _signature(directory, *args)
                if signature is not None:
                    _remember(key, signature, found, args)
    if store is not None:
        store[key] = found
    return found


async def check_repository_async(directory: str | Path, *, layout: bool = True) -> Inspection | None:
    return await asyncio.wait_for(asyncio.to_thread(check_repository, directory, layout=layout),
                                  PREFLIGHT_TIMEOUT_SEC * 4)


_attribution: contextvars.ContextVar[tuple[str, str]] = contextvars.ContextVar("git_safe_attribution",
                                                                              default=("unknown", "unknown"))


@contextlib.contextmanager
def running_for(task_id: object = None, step_id: object = None) -> Iterator[None]:
    """Name the task and step the git commands inside the block are run for (``"unknown"`` where not given), for
    the warning ``recheck`` logs."""
    token = _attribution.set((str(task_id) if task_id else "unknown", str(step_id) if step_id else "unknown"))
    try:
        yield
    finally:
        _attribution.reset(token)


def attributed(function):
    """``function`` (sync or async) runs inside ``running_for`` with the ids found in its arguments: ``task_id``,
    ``step_id`` or ``step_key``, a mapping ``task`` with an ``id``, or an object (a workspace) with ``task_id``
    and ``step_id``."""
    signature = inspect.signature(function)

    def ids(args, kwargs) -> tuple[object, object]:
        bound = signature.bind_partial(*args, **kwargs).arguments
        task = bound.get("task_id") or (bound["task"].get("id") if isinstance(bound.get("task"), Mapping) else None)
        step = bound.get("step_id") or bound.get("step_key")
        for value in bound.values():
            task = task or getattr(value, "task_id", None)
            step = step or getattr(value, "step_id", None)
        return task, step

    if inspect.iscoroutinefunction(function):
        @functools.wraps(function)
        async def awrapper(*args, **kwargs):
            with running_for(*ids(args, kwargs)):
                return await function(*args, **kwargs)
        return awrapper

    @functools.wraps(function)
    def wrapper(*args, **kwargs):
        with running_for(*ids(args, kwargs)):
            return function(*args, **kwargs)
    return wrapper


def recheck(directory: str | Path, before: Inspection | None) -> None:
    """After a command: ask for the driver definitions again (the repository's own configuration only, one git
    process) and log one WARNING when a repository-defined driver appeared that ``before`` did not find: someone
    wrote it while the command ran, which the check before the command cannot stop. Skipped inside ``cached()``,
    whose blocks run where no agent writes. Never raises."""
    if before is None or _cache.get() is not None:
        return
    token = _confining.set(before.confined)
    try:
        appeared = sorted({entry.partition("=")[0] for entry in _overrides(_run_probe(_config_probe(directory)))}
                          - {entry.partition("=")[0] for entry in before.overrides})
    except (OSError, subprocess.SubprocessError):
        return
    finally:
        _confining.reset(token)
    if appeared:
        task_id, step_id = _attribution.get()
        logger.warning("git_safe: a repository-defined driver appeared while git ran in %s (task %s, step %s): %s",
                       directory, task_id, step_id, ", ".join(appeared))


def _record_kills(process: asyncio.subprocess.Process) -> None:
    """Remember that Looper itself killed ``process`` (a time limit), so that is not read as the jail's SIGKILL."""
    kill = process.kill

    def recorded() -> None:
        process.looper_killed = True
        kill()

    process.looper_killed, process.kill = False, recorded


async def recheck_async(process: asyncio.subprocess.Process) -> None:
    """``recheck`` for a process ``spawn`` started, once it has finished. Raises ``RepositoryRefused`` when the
    jail ended it; the caller drops its output."""
    target = getattr(process, "git_safe", None)
    if target is not None:
        if target[1] is not None and target[1].confined and not process.looper_killed:
            _refuse_jailed(target[0], process.returncode)
        await asyncio.to_thread(recheck, *target)


def run(directory: str | Path | None, *args: str, extra_env: Mapping[str, str] | None = None,
        **kwargs: Any) -> subprocess.CompletedProcess:
    """``subprocess.run`` of ``git -C directory args`` with the fixed overrides and the allowlisted environment;
    ``kwargs`` are ``subprocess.run``'s (not ``env``, ``cwd`` or ``shell``). ``directory`` None runs where the
    process is, without a repository check (for a ``clone`` into a new directory: check its source first).

    Raises ``RepositoryRefused`` (a ``subprocess.SubprocessError``) before running anything."""
    if {"env", "cwd", "shell"} & kwargs.keys():
        raise ValueError("git_safe.run: env, cwd and shell are not accepted")
    inspection = check_repository(directory) if directory is not None else None
    command = _confined(directory, args, extra_env, inspection)
    if command[0] != git_jail.SANDBOX_EXEC:
        done = subprocess.run(command, env=environment(extra_env), **kwargs)
        if directory is not None:
            recheck(directory, inspection)
        return done
    check = kwargs.pop("check", False)
    try:
        done = subprocess.run(command, env=environment(extra_env), **kwargs)
    except FileNotFoundError:
        raise RepositoryRefused("sandbox_unavailable", directory or ".", "the macOS sandbox is missing") from None
    # ``subprocess.run``'s own timeout raises, so a SIGKILL seen here is not Looper's.
    _refuse_jailed(directory, done.returncode, done.stderr)
    if check:
        done.check_returncode()
    if directory is not None:
        recheck(directory, inspection)
    return done


async def spawn(directory: str | Path, *args: str, extra_env: Mapping[str, str] | None = None,
                layout: bool = True, **kwargs: Any) -> asyncio.subprocess.Process:
    """``asyncio.create_subprocess_exec`` of ``git -C directory args``, as ``run`` does; ``layout`` False for a
    directory Looper is relocating (see ``check_repository``)."""
    if {"env", "cwd", "shell"} & kwargs.keys():
        raise ValueError("git_safe.spawn: env, cwd and shell are not accepted")
    inspection = await check_repository_async(directory, layout=layout)
    command = _confined(directory, args, extra_env, inspection)
    try:
        process = await asyncio.create_subprocess_exec(*command, env=environment(extra_env), **kwargs)
    except FileNotFoundError:
        if command[0] != git_jail.SANDBOX_EXEC:
            raise
        raise RepositoryRefused("sandbox_unavailable", directory, "the macOS sandbox is missing") from None
    if command[0] == git_jail.SANDBOX_EXEC:
        _record_kills(process)
    process.git_safe = (directory, inspection)  # for recheck_async, once the caller has the command's result
    return process
