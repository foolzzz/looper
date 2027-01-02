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
* ``check_repository`` refuses a repository (or a checked-out submodule) whose own configuration holds a
  repository format extension (``extensions.*``) that is not on the accepted list (``_EXTENSIONS``) or has a value
  that list does not allow: an extension changes how, or where, git reads the repository, and the checks here are
  written for the ones listed. An extension a later git adds is refused until it is listed.
* ``environment`` builds the child's environment from an allowlist: the server's database credentials, tokens
  and provider keys never reach git or anything it runs.
* ``check_repository`` refuses, with ``RepositoryRefused``, a directory whose ``.git`` points somewhere that does
  not point back (another repository, a ``core.worktree`` elsewhere, a ``gitdir:`` link that is not a linked
  worktree's or a submodule's), so the checks above are made on the repository the directory claims to be.
* Three layouts in the repository's own common directory only warn (``ref_links.Severity``): a linked ref file, a
  linked ``config``, and a ref under ``refs/heads`` naming a ref under ``refs`` outside the branches. git runs, and
  ``check_repository`` returns them as ``Inspection.warnings`` for a turn or step to tell the user.
* Otherwise a repository (or a checked-out submodule) is refused (``ref_links``) when its git directory holds, at one of the
  places listed there, a symbolic link or a hard link, or a symbolic ref Looper does not accept (a ``HEAD`` or a ref
  under ``refs/heads`` that names no branch; any other that points outside ``refs`` and the root refs), or a reftable
  table list with a line that is not a plain file name, or a linked worktree's ``commondir`` that does not name that
  git directory: git would read, write and delete through such a link or ref, and read the tables such a line names
  or the refs of the directory such a file names, outside the repository. This is an early warning for the places
  listed, not confinement: it does not keep a git process inside the repository. This part is
  never remembered, inside ``cached()`` either. Before every command ``run`` and ``spawn`` start, a fixed check
  (``ref_links.check``) looks at the git directory and the common directory; a command that writes refs
  (``_WRITING``) also has the reflogs it writes checked. ``check_repository`` without ``args`` walks everything
  (``ref_links.find`` besides the fixed check): at the start and end of a direct task Manager turn and of a Worker
  step, for a command that reads reflogs or names another worktree's ref (an argument containing ``worktrees/``, in
  any case, that is not an absolute path), and when this process first judges a repository (and again after a walk
  that refused it, until a walk that no refusal overlapped passes).
* ``environment`` points ``GIT_GRAFT_FILE`` at ``/dev/null``: a graft file changes no history Looper reads.

On macOS a command, its probes included, runs under a Seatbelt profile (``git_jail``) when
``git_confinement.required`` says so, decided once as the call starts: the direct session's read deny list, writes
only to the repository's own directories and the write targets derived from the command, no network. A command the
profile kills, a profile that cannot be applied, or an optional filter in the operator's own git configuration is a
``RepositoryRefused`` with no output. Where it is not required, and on other platforms, nothing is added.

**Known race limits.** A check and the command it precedes are not atomic: a process writing the repository at the same
time can put a link or such a symbolic ref in place after the check, and git follows it. A direct task Manager
session checks again before and after each turn, while it holds the directory's lock. In orchestrated mode this risk remains: the Worker is not
sandboxed and can already read and write such files itself, but what a git command that succeeds then prints could
still reach Looper's records (a failed command's output does not, ``GitFailure``).
The check before a command is not the full walk: what is placed deeper under ``logs``, or among another worktree's own
refs and root pseudo-refs, between two full walks is found at the next full walk, or at the next command that writes
that reflog; another worktree's ``HEAD`` is read for its target, and its ``reftable`` entry, top-level files and
table list checked, only before a command that reads other worktrees (``_reads_worktree_heads``). Reading commands in
between do not go through these (a command given a reflog or another worktree's ref walks everything; revisions passed
on standard input are not looked at for that), and no command Looper runs reads another worktree's root pseudo-refs
(``ORIG_HEAD``, ...).
The drivers and the extensions are found before the command runs, so an agent that writes a definition or an
extension in between is not stopped (the fixed overrides, which do not depend on the repository, are). ``cached``
reuses one check for a directory inside a block, for an operation that runs many commands and has no agent running
meanwhile.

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
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from . import git_confinement, git_jail, ref_links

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
    # Printed for any graft file git opens, the empty one ``environment`` names too.
    "advice.graftFileDeprecated=false",
)
PREFLIGHT_TIMEOUT_SEC = 10
EXTENSION_REASON = "repository_extension"
# The ``RepositoryRefused`` reasons that refuse a task Manager turn or a Worker step at its boundaries and carry a
# ``path``: those about the git directory's refs and files (``path`` names the place inside the repository), and a
# repository format extension (``path`` is the configuration key).
REF_REASONS = (*(kind.value for kind in ref_links.Kind), EXTENSION_REASON)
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
# Fixed: no prompt, no pager, an editor that edits nothing, no askpass, no external diff, no replacement refs, no
# grafts, and no lazy fetch (for a missing object git would read a promisor remote the repository names, through a
# transport program its configuration chooses).
_FIXED_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "cat", "GIT_EDITOR": "true", "GIT_ASKPASS": "true",
              "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1", "GIT_GRAFT_FILE": os.devnull}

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
    reports), ``object_alternates`` (``objects/info/alternates`` or ``http-alternates`` is not empty),
    ``ref_symlink`` or ``ref_hardlink`` (the git directory holds a symbolic or a hard link at a place
    ``ref_links`` checks), ``ref_symref_target`` (a ``HEAD`` or a ref under ``refs/heads`` there names something else
    than a branch, or another symbolic ref points outside ``refs`` and the root refs), ``ref_unchecked`` (such a
    place could not be looked at, or a reftable table list or a linked worktree's ``commondir`` is not accepted;
    ``cause`` says which, a ``ref_links.Cause``) or
    ``repository_extension`` (the repository's configuration sets an extension, or a
    value of one, that is not on the accepted list),
    ``sandbox_denied`` (the macOS jail killed git, or a path may not be part of its profile),
    ``sandbox_unavailable`` (the jail could not be applied) or ``optional_filter`` (a confined command, and the
    operator's git configuration has a filter that is not ``required``: git would keep content unfiltered if the jail
    stopped it).
    For the ``ref_`` reasons, ``path`` names the place (``.git/refs/heads/x``), never what a link or a symbolic ref
    points at; for ``repository_extension`` it is the key (``extensions.refstorage``), never its value.
    """

    def __init__(self, reason: str, directory: str | Path, detail: str, *, path: str | None = None,
                 cause: ref_links.Cause | None = None):
        super().__init__(f"git is not run in {directory}: {detail}")
        self.reason = reason
        self.directory = str(directory)
        self.path = path
        self.cause = cause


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


# What the config probe asks for: every driver definition, where attributes are read from, and every repository
# format extension.
_CONFIG_KEYS = r"^(filter|diff|merge|extensions)\.|^core\.attributesfile$"

# git's spellings of a boolean (case does not matter; a key written without a value is true).
_BOOLEAN = re.compile(r"(?i:true|false|yes|no|on|off|1|0)?")
# The repository format extensions a repository may set, and the whole value each may have. Anything else is refused.
_EXTENSIONS = {
    # The two ref formats ``ref_links`` checks, by name only: they keep the refs in the git directory it looks at.
    "extensions.refstorage": re.compile(r"files|reftable"),
    # The hash of object ids, which Looper reads at either length.
    "extensions.objectformat": re.compile(r"sha1|sha256"),
    # Adds ``config.worktree``, which the config probe, the memo's signature and the link check already cover.
    "extensions.worktreeconfig": _BOOLEAN,
    # Forbids deleting objects; changes nothing git reads.
    "extensions.preciousobjects": _BOOLEAN,
    # How ``git worktree`` writes the links between a worktree and its entry.
    "extensions.relativeworktrees": _BOOLEAN,
    # The name of the promisor remote (a plain name, no path or URL); lazy fetches are off (``_FIXED_ENV``).
    "extensions.partialclone": re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*"),
    # Not listed, among those git knows: ``noop`` and ``noop-v1`` (for testing git; nothing writes them),
    # ``compatObjectFormat`` (unfinished in git; a second kind of object id nothing here reads) and
    # ``submodulePathConfig`` (submodules' git directories come from configuration instead of their usual place).
}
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


def _refuse_extensions(directory: str | Path, output: str) -> None:
    """Refuse when the config probe's ``output`` holds, outside the operator's own configuration, an extension that
    is not in ``_EXTENSIONS`` or a value it does not allow. git (2.50, 2.56) takes extensions from the repository's
    ``config`` alone; every entry of the repository is judged here, those of ``config.worktree`` and included files
    too. The refusal names the key, never its value."""
    fields = output.split("\0")
    for scope, _origin, entry in zip(fields[0::3], fields[1::3], fields[2::3]):
        key, newline, value = entry.partition("\n")
        if not key.startswith("extensions.") or scope in _TRUSTED_SCOPES or scope == "command":
            continue
        allowed = _EXTENSIONS.get(key)
        # Without a newline the key was written without a value.
        if allowed is not None and (allowed.fullmatch(value) if newline else allowed is _BOOLEAN):
            continue
        name = ref_links.printable(key)
        raise RepositoryRefused(EXTENSION_REASON, directory,
                                f"its configuration sets {name}, a repository format extension or value that is not "
                                f"accepted (accepted: {', '.join(_EXTENSIONS)}; remove the setting, or give it an "
                                "accepted value)", path=name)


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
# The common directories this process has walked in full and found no link in, oldest first.
_walked: dict[str, None] = {}
# How many times ``_refuse_ref_links`` has refused: a walk that a refusal overlapped marks nothing in ``_walked``.
# Both are read and changed under ``_memo_lock``.
_refusals = 0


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
    """What ``check_repository`` found: the ``-c`` settings that replace the repository's own driver definitions, and
    where the git directories it looks for links in on every call are."""

    overrides: tuple[str, ...] = ()
    top: str | None = field(default=None, compare=False)
    git_dir: str = field(default="", compare=False)
    common: str = field(default="", compare=False)  # its protected parts stay unwritable in a jail
    modules: tuple[Path, ...] = field(default=(), compare=False)  # every gitlink, checked out or not
    # What the last look for links only warns about; filled by ``check_repository``, never remembered.
    warnings: tuple[ref_links.Finding, ...] = field(default=(), compare=False)
    roots: tuple[str, ...] = ()  # what the jail lets a command write (``_roots``); empty without a jail
    confined: bool = False  # whether the call runs under the jail, as decided when it started


def _ref_directories(directory: str | Path, found: Inspection) -> Iterator[tuple[str, str]]:
    """Each git directory whose ref storage git may use for ``found``, with the name its places are reported under:
    the repository's own, and those of its checked-out submodules. A linked worktree's entry is walked as part of the
    repository that holds it."""
    def places(git_dir: str, common: str) -> tuple[str, ...]:
        covered = os.path.dirname(git_dir) == os.path.join(common, "worktrees")
        return (common,) if covered or git_dir == common else (common, git_dir)

    for place in places(found.git_dir, found.common):
        yield place, ".git"
    for module in found.modules:
        if not module.joinpath(".git").exists():
            continue
        git_dir = _real(_git_dir_of(module))
        for place in places(git_dir, str(_common_dir_of(Path(git_dir)))):
            if place.startswith(found.common + os.sep):
                yield place, f".git/{os.path.relpath(place, found.common)}"
            else:
                yield place, f"{os.path.relpath(module, found.top or directory)}/.git"


# The subcommands that can write a ref, and with it a reflog. ``worktree`` only with one of ``_WORKTREE_WRITES``.
_WRITING = frozenset({"am", "branch", "checkout", "cherry-pick", "commit", "fetch", "merge", "pull", "rebase",
                      "remote", "reset", "revert", "switch", "tag", "update-ref", "worktree"})
_WORKTREE_WRITES = frozenset({"add", "move", "prune", "remove", "repair"})
# Writing subcommands whose arguments do not name the refs written: every reflog is walked.
_UNNAMED_WRITES = frozenset({"fetch", "pull", "remote"})
# git's own options that take the next argument as their value.
_VALUE_OPTIONS = frozenset({"-c", "-C", "--git-dir", "--work-tree", "--namespace", "--config-env"})


def _ref_subcommand(args: Sequence[str]) -> tuple[str, Sequence[str]]:
    """The subcommand of ``git *args`` and what follows it (``""`` without one)."""
    index = 0
    while index < len(args) and args[index].startswith("-"):
        index += 2 if args[index] in _VALUE_OPTIONS else 1
    return (args[index], args[index + 1:]) if index < len(args) else ("", ())


def _reads_reflogs(args: Sequence[str]) -> bool:
    """Whether the command can read any reflog: everything is walked before it."""
    return (_ref_subcommand(args)[0] in ("reflog", "stash")
            or any("@{" in arg or arg in ("-g", "--reflog", "--walk-reflogs") for arg in args))


def _written_reflogs(found: Inspection, args: Sequence[str]) -> tuple[bool, tuple[str, ...]] | None:
    """For a command that can write refs: whether every reflog is to be walked, and else the reflogs (below ``logs``)
    of the refs it may write: ``HEAD``'s branch and every ref an argument may name. None for any other command."""
    command, rest = _ref_subcommand(args)
    if command not in _WRITING or (command == "worktree" and not _WORKTREE_WRITES & set(rest[:1])):
        return None
    if command in _UNNAMED_WRITES or "--stdin" in rest:
        return True, ()
    words = []
    for arg in rest:
        if arg.startswith("--"):
            arg = arg.partition("=")[2]
        elif arg.startswith("-"):
            arg = arg[2:]  # a value joined to a short option
        words += arg.removeprefix("+").split(":")
    names = [f"{prefix}{word}" for word in words if word
             for prefix in ("", "refs/", "refs/tags/", "refs/heads/", "refs/remotes/")]
    if (target := ref_links.head_target(found.git_dir)) is not None:
        names.append(target)
    return False, tuple(dict.fromkeys(names))


def _own_directories(directory: str | Path, found: Inspection) -> Iterator[tuple[str, str]]:
    """The common directory and the git directory of the repository and of each checked-out submodule, with the name
    their places are reported under."""
    repositories = [(found.common, found.git_dir, None)]
    for module in found.modules:
        if module.joinpath(".git").exists():
            git_dir = _real(_git_dir_of(module))
            repositories.append((str(_common_dir_of(Path(git_dir))), git_dir, module))
    for common, git_dir, module in repositories:
        for place in dict.fromkeys((common, git_dir)):
            if place == found.common:
                yield place, ".git"
            elif place.startswith(found.common + os.sep):
                yield place, f".git/{os.path.relpath(place, found.common)}"
            elif module is None:
                yield place, ".git"
            else:
                yield place, f"{os.path.relpath(module, found.top or directory)}/.git"


_REF_DETAILS = {
    ref_links.Kind.SYMLINK: "is a symbolic link, which git would follow out of the repository (replace it with a real "
                            "file or directory)",
    ref_links.Kind.HARD_LINK: "has another hard link: it is also a file elsewhere (replace it with a copy of its own)",
    ref_links.Kind.SYMREF_TARGET: "is a symbolic ref Looper does not accept: HEAD and the refs under refs/heads/ may "
                                  "only name a branch (refs/heads/), any other only a name under refs/ or a root ref "
                                  "(point it at a branch, or remove it)",
}


# For ``ref_unchecked``, by cause: what is wrong with the place, and what makes it conform.
UNCHECKED_DETAILS = {
    ref_links.Cause.UNREADABLE: ("it cannot be listed, opened or read", "make it readable, or remove it"),
    ref_links.Cause.TOO_DEEP: (f"it lies more than {ref_links.MAX_DEPTH} directories deep", "remove it"),
    ref_links.Cause.TABLE_LIST: ("it is not a reftable table list as git writes one: a file of at most 64 KiB whose "
                                 "every line names a file in the same directory", "restore the list"),
    ref_links.Cause.COMMONDIR: ("it does not name the git directory that holds this linked worktree's entry, through "
                                "no symbolic link", "write ../.. in it, as git does"),
}


def _raise_for(directory: str | Path, finding: ref_links.Finding | None) -> None:
    if finding is not None:
        if finding.cause is None:
            detail = _REF_DETAILS[finding.kind]
        else:
            why, fix = UNCHECKED_DETAILS[finding.cause]
            detail = f"could not be accepted: {why} ({fix})"
        raise RepositoryRefused(finding.kind.value, directory, f"{finding.path} {detail}", path=finding.path,
                                cause=finding.cause)


def _reads_worktree_heads(args: Sequence[str]) -> bool:
    """Whether the command can read other worktrees' ``HEAD``: one that writes refs (git asks which branches are
    checked out), any ``worktree`` command, or ``--all``."""
    command = _ref_subcommand(args)[0]
    return command in _WRITING or command == "worktree" or "--all" in args


def _names_worktree_ref(args: Sequence[str]) -> bool:
    """Whether an argument can name another worktree's own ref (``worktrees/<name>/<ref>``, in any case: a file
    system may ignore it): everything is walked before the command. An absolute path is no ref name."""
    return any("worktrees/" in arg.casefold() and not arg.startswith("/") for arg in args)


def _refuse_ref_links(directory: str | Path, found: Inspection,
                      args: Sequence[str] | None) -> tuple[ref_links.Finding, ...]:
    """Refuse when a git directory holds a link or a symbolic ref ``ref_links`` refuses, or such a place cannot be
    checked, and return what it only warns about: the fixed check for the command ``args``, and the full walk without ``args``, for a command that reads
    reflogs or names another worktree's ref, and for a repository this process has not walked in full. Reads the file
    system every time."""
    global _refusals
    with _memo_lock:
        refusals, walked = _refusals, found.common in _walked
    full = args is None or not walked or _reads_reflogs(args) or _names_worktree_ref(args)
    writes = None if full or args is None else _written_reflogs(found, args)
    heads = not full and args is not None and _reads_worktree_heads(args)  # the full walk reads them itself
    warnings: list[ref_links.Finding] = []

    def warned(place: str) -> list[ref_links.Finding] | None:
        return warnings if place == found.common else None  # only the repository's own common directory may warn

    try:
        for place, label in _own_directories(directory, found):
            log_tree, reflogs = False, ()
            if writes is not None:
                every, named = writes
                # This worktree's own reflogs are all walked; the shared ones, those of the refs named.
                log_tree = every or place == found.git_dir
                reflogs = named if place == found.common else ()
            _raise_for(directory, ref_links.check(place, label, log_tree=log_tree, reflogs=reflogs,
                                                  worktree_heads=heads, warnings=warned(place)))
        if full:
            for place, label in _ref_directories(directory, found):
                _raise_for(directory, ref_links.find(place, label, warnings=warned(place)))
    except RepositoryRefused:
        with _memo_lock:
            _refusals += 1
            _walked.pop(found.common, None)  # walked in full again, until a walk passes
        raise
    if full:
        with _memo_lock:
            if _refusals == refusals:  # else what this walk passed may have changed: the next command walks again
                _walked[found.common] = None
                while len(_walked) > MEMO_LIMIT:
                    _walked.pop(next(iter(_walked)))
    return tuple(warnings)


def _refuse_links_without_a_repository(directory: str | Path) -> None:
    """git found no repository (a link may be why, and the command would still read through it): the fixed check of
    the git directory the nearest ``.git`` above ``directory`` names, and of its common directory."""
    here = Path(_real(directory))
    for ancestor in (here, *here.parents):
        if not os.path.lexists(ancestor / ".git"):
            continue
        git_dir = _real(_git_dir_of(ancestor))
        _raise_for(directory, ref_links.check(git_dir, ".git"))  # before its ``commondir`` is read
        common = str(_common_dir_of(Path(git_dir)))
        if common != git_dir:
            _raise_for(directory, ref_links.check(common, ".git"))
        return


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


def check_repository(directory: str | Path, *, layout: bool = True,
                     args: Sequence[str] | None = None) -> Inspection | None:
    """What git_safe found in the repository ``directory`` is in, or None outside one.
    Raises ``RepositoryRefused``. Blocking: from async code use ``check_repository_async``.

    Links are looked for on every call, whatever else is reused: without ``args`` the full walk, with the arguments
    of the git command about to run the check that command needs (``_refuse_ref_links``). What that look only warns
    about is in the answer's ``warnings``."""
    found = _check(directory, layout, _decide(directory))
    if found is not None:
        if warnings := _refuse_ref_links(directory, found, args):
            return replace(found, warnings=warnings)
    else:
        _refuse_links_without_a_repository(directory)
    return found


def _check(directory: str | Path, layout: bool, confined: bool) -> Inspection | None:
    """The part of ``check_repository`` that may be reused.

    An answer is remembered (up to ``MEMO_SECONDS``) while the files it read are unchanged (``_signature``): a
    configuration that includes other files is never remembered, and any change to a ``.git``, a configuration,
    ``info/attributes``, the index, an alternates file or a submodule's, gives a fresh check."""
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
            _refuse_extensions(directory, text)  # the answers cover the checked-out submodules too
            if confined:
                _refuse_optional_filters(directory, text)
            found = Inspection(_overrides(text), top=top, git_dir=git_dir, common=common, modules=tuple(links),
                               roots=roots, confined=confined)
            args = (top, git_dir, common, tuple(links))
            # Only what was read unchanged since before the probes is remembered.
            if before is not None and _signature(directory, top, git_dir, common, None) == before:
                signature = _signature(directory, *args)
                if signature is not None:
                    _remember(key, signature, found, args)
    if store is not None:
        store[key] = found
    return found


async def check_repository_async(directory: str | Path, *, layout: bool = True,
                                 args: Sequence[str] | None = None) -> Inspection | None:
    return await asyncio.wait_for(asyncio.to_thread(check_repository, directory, layout=layout, args=args),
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
    inspection = check_repository(directory, args=args) if directory is not None else None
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
    inspection = await check_repository_async(directory, layout=layout, args=args)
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


async def terminate_process(
    proc: asyncio.subprocess.Process,
    *,
    kill_wait_seconds: float = 2.0,
) -> None:
    """Terminate and reap a single child process (without killing a shared process group)."""
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()
    wait_fn = getattr(proc, "wait", None)
    if callable(wait_fn):
        try:
            async with asyncio.timeout(max(0.1, float(kill_wait_seconds))):
                await wait_fn()
        except (TimeoutError, Exception):
            pass


async def communicate_bounded(
    proc: asyncio.subprocess.Process,
    *,
    timeout: float,
    max_stdout_bytes: int | None = None,
    max_stderr_bytes: int | None = None,
    stop_on_limit: bool = True,
    chunk_size: int = 65536,
) -> tuple[int, bytes, bytes, int, bool]:
    """Read stdout/stderr from ``proc`` with timeout, cancellation cleanup, and optional byte caps.

    Returns ``(returncode, stdout_bytes, stderr_bytes, total_stdout_bytes, stdout_truncated)``.
    On ``TimeoutError`` or ``asyncio.CancelledError``, terminates and reaps ``proc`` before re-raising.
    """
    stdout_stream = getattr(proc, "stdout", None)
    stderr_stream = getattr(proc, "stderr", None)
    can_stream = (
        (stdout_stream is None or callable(getattr(stdout_stream, "read", None)))
        and (stderr_stream is None or callable(getattr(stderr_stream, "read", None)))
        and (stdout_stream is not None or stderr_stream is not None)
    )

    if not can_stream or (max_stdout_bytes is None and max_stderr_bytes is None):
        try:
            async with asyncio.timeout(timeout):
                out_raw, err_raw = await proc.communicate()
        except BaseException:
            await terminate_process(proc)
            if proc.returncode is None:
                with contextlib.suppress(Exception):
                    async with asyncio.timeout(1.0):
                        await proc.communicate()
            raise
        out_bytes = out_raw or b""
        err_bytes = err_raw or b""
        total_stdout = len(out_bytes)
        truncated = False
        if max_stdout_bytes is not None and total_stdout > max_stdout_bytes:
            out_bytes = out_bytes[:max_stdout_bytes]
            truncated = True
        if max_stderr_bytes is not None and len(err_bytes) > max_stderr_bytes:
            err_bytes = err_bytes[:max_stderr_bytes]
        return int(proc.returncode or 0), out_bytes, err_bytes, total_stdout, truncated

    stdout_buf = bytearray()
    stderr_buf = bytearray()
    total_stdout = 0
    stdout_truncated = False

    async def _drain_stdout() -> None:
        nonlocal total_stdout, stdout_truncated
        if stdout_stream is None:
            return
        while True:
            chunk = await stdout_stream.read(chunk_size)
            if not chunk:
                break
            total_stdout += len(chunk)
            if max_stdout_bytes is None:
                stdout_buf.extend(chunk)
            else:
                remaining = max_stdout_bytes - len(stdout_buf)
                if remaining > 0:
                    stdout_buf.extend(chunk[:remaining])
                if total_stdout > max_stdout_bytes:
                    stdout_truncated = True
                    if stop_on_limit:
                        with contextlib.suppress(ProcessLookupError, OSError):
                            proc.kill()
                        break

    async def _drain_stderr() -> None:
        if stderr_stream is None:
            return
        while True:
            chunk = await stderr_stream.read(chunk_size)
            if not chunk:
                break
            if max_stderr_bytes is None:
                stderr_buf.extend(chunk)
            else:
                remaining = max_stderr_bytes - len(stderr_buf)
                if remaining > 0:
                    stderr_buf.extend(chunk[:remaining])

    out_task = asyncio.create_task(_drain_stdout())
    err_task = asyncio.create_task(_drain_stderr())
    try:
        async with asyncio.timeout(timeout):
            await asyncio.gather(out_task, err_task)
            wait_fn = getattr(proc, "wait", None)
            if callable(wait_fn):
                await wait_fn()
    except BaseException:
        for task in (out_task, err_task):
            if not task.done():
                task.cancel()
        with contextlib.suppress(BaseException):
            await asyncio.gather(out_task, err_task, return_exceptions=True)
        await terminate_process(proc)
        raise

    return int(proc.returncode or 0), bytes(stdout_buf), bytes(stderr_buf), total_stdout, stdout_truncated
