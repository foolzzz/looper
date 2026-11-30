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
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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
# A full object id is only the length of this repository's object format (``rev-parse --show-object-format``):
# 40 hex in SHA-1, 64 hex in SHA-256. Any other length is a name or, when it is shorter hex, a prefix.
# A name of any length can be a file in the git directory, which git then prefers to a branch.
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_OBJECT_ID_LENGTH = {"sha1": 40, "sha256": 64}
_QUALIFIED_REF = ("refs/tags/", "refs/heads/")
# The files under ``objects/info`` that point a repository at other object stores.
_ALTERNATES = ("alternates", "http-alternates")


class ObjectFormatUnread(Exception):
    """A revision was not checked, so the caller must not treat the name as absent.

    Raised when the object format cannot be read, and when any git call inside ``unambiguous_revision`` times
    out after that format was read. ``format_read`` is true only in the second case. Callers leave the question
    open instead of refusing the name, and they do not assume a full object id is 40 hex digits.
    """

    def __init__(self, directory: str | Path, *, format_read: bool = False) -> None:
        self.directory = str(directory)
        self.format_read = format_read
        if format_read:
            detail = f"could not finish checking a name in {directory}"
        else:
            detail = f"could not read the object format of {directory}"
        super().__init__(detail)


class RepositoryRefused(subprocess.SubprocessError):
    """Looper will not run git here: the repository's layout or its ``info/attributes`` could run its own code, or
    it borrows another repository's objects.

    ``reason`` is ``attributes_driver`` (``info/attributes`` assigns a driver), ``git_dir_mismatch`` (the ``.git``
    does not belong to this directory), ``outside_worktree`` (the directory is not inside the work tree git
    reports) or ``object_alternates`` (``objects/info/alternates`` or ``http-alternates`` is not empty).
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
        """The failure of ``git args``, which are Looper's own: the subcommand is the first that is no option."""
        return cls(next((arg for arg in args if not arg.startswith("-")), "command"), exit_code)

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


def _run_probe(command: list[str]) -> str:
    return subprocess.run(command, capture_output=True, text=True, timeout=PREFLIGHT_TIMEOUT_SEC,
                          env=_probe_environment(), stdin=subprocess.DEVNULL).stdout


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
_memo: dict[tuple[str, bool], tuple[float, tuple, Inspection, tuple]] = {}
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


def _remembered(key: tuple[str, bool], directory: str | Path) -> Any:
    with _memo_lock:
        entry = _memo.get(key)
    if entry is None or time.monotonic() - entry[0] > MEMO_SECONDS:
        return _MISS
    _, signature, inspection, args = entry
    return inspection if _signature(directory, *args) == signature else _MISS


def _remember(key: tuple[str, bool], signature: tuple, inspection: Inspection, args: tuple) -> None:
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


def _cache_key(directory: str | Path, layout: bool) -> tuple[str, bool]:
    return _real(directory), layout


def check_repository(directory: str | Path, *, layout: bool = True) -> Inspection | None:
    """What git_safe found in the repository ``directory`` is in, or None outside one.
    Raises ``RepositoryRefused``. Blocking: from async code use ``check_repository_async``.

    An answer is remembered (up to ``MEMO_SECONDS``) while the files it read are unchanged (``_signature``): a
    configuration that includes other files is never remembered, and any change to a ``.git``, a configuration,
    ``info/attributes``, the index, an alternates file or a submodule's, gives a fresh check."""
    store = _cache.get()
    key = _cache_key(directory, layout)
    if store is not None and key in store:
        return store[key]
    found = _remembered(key, directory)
    if found is _MISS:
        found = None
        output = _run_probe(_probe(directory))
        top, inside, git_dir, common = _judge(directory, output, layout)
        if inside:
            before = _signature(directory, top, git_dir, common, None)
            text, links = _drivers(top if top is not None else directory)
            found = Inspection(_overrides(text))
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
    try:
        appeared = sorted({entry.partition("=")[0] for entry in _overrides(_run_probe(_config_probe(directory)))}
                          - {entry.partition("=")[0] for entry in before.overrides})
    except (OSError, subprocess.SubprocessError):
        return
    if appeared:
        task_id, step_id = _attribution.get()
        logger.warning("git_safe: a repository-defined driver appeared while git ran in %s (task %s, step %s): %s",
                       directory, task_id, step_id, ", ".join(appeared))


async def recheck_async(process: asyncio.subprocess.Process) -> None:
    """``recheck`` for a process ``spawn`` started, once it has finished."""
    target = getattr(process, "git_safe", None)
    if target is not None:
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
    done = subprocess.run(argv(*args, directory=directory, overrides=inspection.overrides if inspection else ()),
                          env=environment(extra_env), **kwargs)
    if directory is not None:
        recheck(directory, inspection)
    return done


def _git_text(done: subprocess.CompletedProcess) -> str | None:
    """stdout as one line, or None when git failed or printed more than a name."""
    if done.returncode != 0:
        return None
    text = done.stdout.decode("utf-8", "surrogateescape")
    if text.endswith("\n"):
        text = text[:-1]
    if not text or text.startswith("-") or "\n" in text or "\r" in text or "\0" in text:
        return None
    return text


def _branch_name(directory: str | Path, name: str) -> str | None:
    """``name`` as ``git check-ref-format --branch`` prints it, or None. A leading ``-`` is refused here so it is
    never an option to that command (``--branch`` has no ``--end-of-options``)."""
    if not name or name.startswith("-") or "\n" in name or "\r" in name or "\0" in name:
        return None
    done = run(directory, "check-ref-format", "--branch", name, capture_output=True, check=False,
               timeout=PREFLIGHT_TIMEOUT_SEC, stdin=subprocess.DEVNULL)
    return _git_text(done)


def _hex_digits(name: str, low: int, high: int) -> bool:
    return low <= len(name) <= high and all(character in _HEX_DIGITS for character in name)


def object_id_length(directory: str | Path) -> int | None:
    """40 in a SHA-1 repository, 64 in a SHA-256 repository, None when git cannot say.

    One ``rev-parse --show-object-format`` per call. A full object id is only that many hex digits.
    """
    try:
        done = run(directory, "rev-parse", "--show-object-format", capture_output=True, check=False,
                   timeout=PREFLIGHT_TIMEOUT_SEC, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    return _OBJECT_ID_LENGTH.get(_git_text(done) or "")


def _ref_object(directory: str | Path, ref: str, length: int) -> str | None:
    """The object id of exactly ``ref``, or None.

    ``show-ref --verify`` does not dwim a missing ref into another prefix, and it does not parse a describe
    form. ``rev-parse --verify`` does both, so a branch named ``fix-1-g<hex>`` would resolve to that hex.
    A timeout is not None: ``unambiguous_revision`` maps it, because git did not say the ref is absent.
    """
    done = run(directory, "show-ref", "--verify", "--hash", "--", ref, capture_output=True, check=False,
               timeout=PREFLIGHT_TIMEOUT_SEC, stdin=subprocess.DEVNULL)
    text = _git_text(done)
    if text is not None and _hex_digits(text, length, length):
        return text
    return None


def _head_revision(directory: str | Path, length: int) -> str | None:
    """``HEAD`` as the branch it names (``refs/heads/<name>``), or the full id of the detached commit.

    The same two reads repository inspection uses: ``symbolic-ref -q HEAD`` (exit 1 and no output means
    detached), otherwise ``HEAD^{commit}``. The short name is not returned, so the caller never passes it on.
    """
    done = run(directory, "symbolic-ref", "-q", "HEAD", capture_output=True, check=False,
               timeout=PREFLIGHT_TIMEOUT_SEC, stdin=subprocess.DEVNULL)
    if done.returncode == 0:
        text = _git_text(done)
        if text is not None and text.startswith("refs/heads/"):
            suffix = _branch_name(directory, text.removeprefix("refs/heads/"))
            if suffix is not None:
                return "refs/heads/" + suffix
    elif not (done.returncode == 1 and not done.stdout and not done.stderr):
        return None
    commit = run(directory, "rev-parse", "--verify", "-q", "--end-of-options", "HEAD^{commit}",
                 capture_output=True, check=False, timeout=PREFLIGHT_TIMEOUT_SEC, stdin=subprocess.DEVNULL)
    text = _git_text(commit)
    if text is not None and _hex_digits(text, length, length):
        return text
    return None


def _unique_object_id(directory: str | Path, prefix: str, length: int) -> str | None:
    """The one object whose name starts with ``prefix``, as its full id. ``--disambiguate`` reads the object
    store, not a file in the git directory. Two matches (a commit and a blob) are not one object. A timeout
    is not None: ``unambiguous_revision`` maps it, because git did not say how many objects match."""
    done = run(directory, "rev-parse", f"--disambiguate={prefix}", capture_output=True, check=False,
               timeout=PREFLIGHT_TIMEOUT_SEC, stdin=subprocess.DEVNULL)
    if done.returncode != 0:
        return None
    lines = [line for line in done.stdout.decode("utf-8", "surrogateescape").splitlines() if line]
    if len(lines) != 1 or not _hex_digits(lines[0], length, length):
        return None
    return lines[0]


@cached_operation
def unambiguous_revision(directory: str | Path, name: str) -> str | None:
    """A form of ``name`` that git cannot read as a file in the git directory.

    Git takes ``$GIT_DIR/<name>`` for a short revision before it takes a branch of that name, so a branch whose
    name matches a file there resolves to the file. A full object id is returned unchanged only when it has this
    repository's length (40 hex in SHA-1, 64 in SHA-256). ``HEAD`` is the branch it names or the full id of the
    detached commit. A name ``git check-ref-format --branch`` accepts is the object id of ``refs/tags/<name>``
    when that tag exists and otherwise of ``refs/heads/<name>`` when that branch exists (git's order). A
    qualified ``refs/tags/`` or ``refs/heads/`` input is that same lookup and does not fall through. A shorter
    hex prefix that names one object is that object's full id. The object id is what the caller passes on, not
    the name. None when ``name`` is none of those: the caller refuses it and does not pass the text through.
    Raises ``ObjectFormatUnread`` when the format cannot be read (git timed out, the repository was refused, or
    git did not say ``sha1`` or ``sha256``). Any later git call in this function that times out — naming the
    branch, reading ``HEAD``, ``show-ref`` or ``--disambiguate`` — raises the same error with ``format_read``
    set, including a call added later. That is not None, and a full id is not assumed to be 40 hex digits.
    The caller puts ``--end-of-options`` before the result.
    """
    try:
        return _unambiguous_revision(directory, name)
    except subprocess.TimeoutExpired:
        raise ObjectFormatUnread(directory, format_read=True) from None


def _unambiguous_revision(directory: str | Path, name: str) -> str | None:
    length = object_id_length(directory)
    if length is None:
        raise ObjectFormatUnread(directory)
    if _hex_digits(name, length, length):
        return name
    if name == "HEAD":
        return _head_revision(directory, length)
    for prefix in _QUALIFIED_REF:
        if name.startswith(prefix):
            suffix = _branch_name(directory, name[len(prefix):])
            if suffix is None:
                return None
            return _ref_object(directory, prefix + suffix, length)
    branch = _branch_name(directory, name)
    if branch is not None:
        for prefix in _QUALIFIED_REF:
            found = _ref_object(directory, prefix + branch, length)
            if found is not None:
                return found
    if _hex_digits(name, 4, length - 1):
        return _unique_object_id(directory, name, length)
    return None


async def spawn(directory: str | Path, *args: str, extra_env: Mapping[str, str] | None = None,
                layout: bool = True, **kwargs: Any) -> asyncio.subprocess.Process:
    """``asyncio.create_subprocess_exec`` of ``git -C directory args``, as ``run`` does; ``layout`` False for a
    directory Looper is relocating (see ``check_repository``)."""
    if {"env", "cwd", "shell"} & kwargs.keys():
        raise ValueError("git_safe.spawn: env, cwd and shell are not accepted")
    inspection = await check_repository_async(directory, layout=layout)
    process = await asyncio.create_subprocess_exec(
        *argv(*args, directory=directory, overrides=inspection.overrides if inspection else ()),
        env=environment(extra_env), **kwargs)
    process.git_safe = (directory, inspection)  # for recheck_async, once the caller has the command's result
    return process
