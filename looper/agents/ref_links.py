"""Find, at the places listed below, what would make git leave a git directory while it reads refs or its own
files: a symbolic link, a hard link, or a symbolic ref Looper does not accept. An early warning for those places,
not confinement.

A finding refuses the command, unless it is one of three layouts a repository's owner may have set up on purpose,
where git runs and the finding is only a warning (``Severity``, decided by ``_WARNED`` alone): a ref file below
``refs`` that is a symbolic or a hard link; a ``config`` that is one; and a symbolic ref under ``refs/heads`` that names
a ref under ``refs`` outside the branches. They count only in the repository's own common directory (the caller says
which it is, by passing ``warnings``): never in a submodule's, a linked worktree's entry, or a git directory apart from
the common one. A link below ``refs`` is a ref file's when it leads to a file, or, inside a namespace, nowhere; a
linked directory is refused. A symbolic ref that names a root ref or a ref of a worktree's own git directory
(``refs/worktree``, ``refs/bisect``, ``refs/rewritten``) is refused, and so is a warned ref file that names a place
Looper does not accept (a hard link is read for that; a symbolic link is never read through). A look goes on past a
warning, so what refuses beside one is still found.

git follows a symbolic link placed at the top of a git directory (``HEAD``, ``packed-refs``, ``config``, ``index``,
``shallow``, ...), in ``info``, or anywhere under ``refs`` or ``logs``, and a hard link there is the same file as one
elsewhere. A symbolic ref (``ref: <target>``) makes git open the target as a path in the git directory, wherever the
links on that path lead; so a target must be a valid name under ``refs`` (walked here) or a root ref (an entry at the
top, looked at here). A root ref and some namespaces (``refs/worktree``, ``refs/bisect``, ``refs/rewritten``) are
resolved inside the git directory of the worktree whose ref is being read, also for another worktree's ``HEAD``, whose
directory the check before a command does not walk. So a ``HEAD``, and a symbolic ref under ``refs/heads`` (which a
``HEAD`` can go through), is meant to name a branch (``refs/heads/``): git's own commands write no other symbolic
``HEAD``.

A reftable repository's refs are the tables its ``reftable/tables.list`` names. git appends each line to that
directory's path as it is, so every line must be a plain file name: no ``/``, and not empty, ``.`` or ``..``. Then git
reaches nothing below the directory's top level, whose entries are looked at for links. A list that cannot be read
whole is refused too.

git reads another worktree's refs through ``worktrees/<id>/commondir``: it takes the refs that worktree shares (the
``refs`` tree and ``packed-refs``, or the repository's tables) from the directory the file names. So a file with
content must name the directory holding the entry, through no symbolic link. ``git worktree add`` and ``remove``
leave an entry for a moment without the file, or with an empty one. Without it git takes the shared refs from the
entry itself, so the entry is checked as that directory; from an empty one git reads nothing and fails. The current
worktree's own common directory is ``git_safe``'s to judge.

git rewrites these directories while they are looked at: a name that is gone holds nothing, and what a name is, is
taken from one open or one stat of it.

Two looks at one git directory:

* ``check``, made before every git command (``git_safe``): every entry at the top and in ``info`` (``objects`` and
  ``hooks`` as entries only, not walked), the whole ``refs`` and ``reftable`` trees, for each linked worktree under
  ``worktrees`` the entry itself and its ``HEAD``, ``refs``, ``logs``, ``gitdir`` and ``commondir``, and ``logs``,
  ``logs/HEAD`` and ``logs/refs`` as entries. For a command that writes refs it also walks ``logs``, or looks at
  every component of the reflogs of the refs named. The root refs at the top and every file under ``refs`` are read
  for a symbolic ref's target, and ``reftable``'s table list for the names in it; with ``worktree_heads``, each linked
  worktree's ``commondir`` for the directory it names and its ``HEAD`` too, and (where a reftable repository keeps
  that worktree's real ``HEAD``) its ``reftable`` entry, the files at that directory's top level and the names in its
  table list; for an entry whose ``commondir`` is missing or empty, its ``packed-refs`` and whole ``refs`` tree too.
* ``find``, the full walk: ``HEAD``, the root refs (``ORIG_HEAD``, ``MERGE_HEAD``, ...), ``packed-refs``, the whole
  ``refs``, ``logs`` and ``reftable`` trees, and the same places of each linked worktree under ``worktrees``, with the
  root refs and the files under ``refs`` read for their targets, each ``reftable``'s table list for its names and
  each linked worktree's ``commondir`` for the directory it names.

Every regular file among the places looked at must have no other hard link. ``objects`` is not walked: git itself
hard-links objects (a local clone).

Directories and files are opened from a descriptor of the git directory, one component at a time with ``O_NOFOLLOW``
(``safe_read``'s open), so a directory swapped for a link while it is walked is found, never followed. Nothing is
read through a link, and its target is not looked at; of a file read for a symbolic ref, nothing is reported but its
own path. Every call reads the file system again: nothing is remembered. What cannot be listed or read, or lies
deeper than ``MAX_DEPTH``, is reported too (git could still open a ref there by name).

The cost grows with the number of directories listed and files read, and ``check`` also looks at each linked worktree.
"""
from __future__ import annotations

import contextlib
import errno
import os
import re
import stat
import unicodedata
from collections.abc import Collection, Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from . import safe_read

MAX_DEPTH = 64  # directories below a ``refs``, ``logs`` or ``reftable``: also the descriptors held at once
PATH_MAX_CHARS = 200
_TREES = ("refs", "logs", "reftable")
_NAMED = ("HEAD", "packed-refs", *_TREES, "worktrees")
# What ``check`` looks at in each linked worktree's entry.
_WORKTREE_ENTRIES = ("HEAD", "refs", "logs", "gitdir", "commondir")
_REF_LIMIT = 4096  # the most read of a file for a symbolic ref's target
# The longest reftable table list read: over a thousand names, where git's compaction keeps a few.
_TABLE_LIST_LIMIT = 64 * 1024
# Names at the top of a git directory that git reads as refs, matched without case: on a case-insensitive file system
# git opens ``orig_head`` as ``ORIG_HEAD``. (The fixed names above are looked up by name, which has the same effect.)
_ROOT_REF = re.compile(r"[a-z0-9_-]*head|auto_merge|bisect_expected_rev|notes_merge_(partial|ref)|merge_autostash")
# A root ref a symbolic ref may name, by git's ``is_root_ref`` (refs.c; gitglossary(7), "root ref"): capitals and
# ``_``, being ``HEAD``, ending in ``_HEAD``, or one of its irregular root refs.
_ROOT_TARGET = re.compile(r"HEAD|[A-Z_]*_HEAD|AUTO_MERGE|BISECT_EXPECTED_REV|NOTES_MERGE_PARTIAL|NOTES_MERGE_REF|"
                          r"MERGE_AUTOSTASH")
# The ``HEAD`` git itself writes in a reftable repository (setup.c, git's "invalid HEAD" stub), whose refs are not files:
# an invalid name, under ``refs``.
_REFTABLE_HEAD = "refs/heads/.invalid"
# What no ref name holds (git-check-ref-format(1)).
_BAD_IN_REF = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{")
_SPACE = b" \t\r\n"  # git's ``isspace``


class Kind(StrEnum):
    """Why a place is refused; the values are ``git_safe.RepositoryRefused``'s reasons."""

    SYMLINK = "ref_symlink"
    HARD_LINK = "ref_hardlink"
    SYMREF_TARGET = "ref_symref_target"  # a symbolic ref Looper does not accept (see the module)
    UNCHECKED = "ref_unchecked"


class Cause(StrEnum):
    """Why a place is ``Kind.UNCHECKED``."""

    UNREADABLE = "unreadable"  # it cannot be listed, opened or read
    TOO_DEEP = "too_deep"  # more than ``MAX_DEPTH`` directories down
    TABLE_LIST = "table_list"  # a reftable table list that is not one git writes
    COMMONDIR = "commondir"  # a linked worktree's ``commondir`` that does not name the repository holding it


class Severity(StrEnum):
    REFUSE = "refuse"  # git is not run
    WARN = "warn"  # git is run, and the user is told


class Place(StrEnum):
    """Where in the repository's own common directory a finding that may only warn lies."""

    REF_FILE = "ref_file"  # a file below ``refs``
    BRANCH = "branch"  # a symbolic ref below ``refs/heads`` that names a ref under ``refs`` outside the branches
    CONFIG = "config"


# The one list of what only warns.
_WARNED = frozenset({(Place.REF_FILE, Kind.SYMLINK), (Place.REF_FILE, Kind.HARD_LINK),
                     (Place.CONFIG, Kind.SYMLINK), (Place.CONFIG, Kind.HARD_LINK),
                     (Place.BRANCH, Kind.SYMREF_TARGET)})
WARN_LIMIT = 20  # the most warnings one list keeps
# The namespaces git resolves inside the git directory of the worktree whose ref is read, compared without case.
_PER_WORKTREE = frozenset({"worktree", "bisect", "rewritten"})


@dataclass(frozen=True)
class Finding:
    """``path`` names the place inside the repository (``.git/refs/heads/x``), escaped and bounded; ``cause`` is set
    for ``Kind.UNCHECKED``."""

    path: str
    kind: Kind
    cause: Cause | None = field(default=None, compare=False)
    severity: Severity = Severity.REFUSE


class _Found(Exception):
    def __init__(self, path: str, kind: Kind = Kind.SYMLINK, cause: Cause | None = None) -> None:
        super().__init__(path)
        if kind is Kind.UNCHECKED and cause is None:
            cause = Cause.UNREADABLE
        self.path, self.kind, self.cause = path, kind, cause


def _judge(warnings: list[Finding] | None, place: Place | None, path: str, kind: Kind) -> None:
    """Refuse, or add a warning to ``warnings``: only for what ``_WARNED`` lists, and only where a list is passed
    (the repository's own common directory)."""
    if warnings is None or (place, kind) not in _WARNED:
        raise _Found(path, kind)
    found = Finding(printable(path), kind, severity=Severity.WARN)
    if found not in warnings and len(warnings) < WARN_LIMIT:
        warnings.append(found)


def printable(path: str) -> str:
    """``path`` as one bounded line: control, format, separator and undecodable characters as ``\\uXXXX``."""
    text = "".join(f"\\u{ord(ch):04x}" if unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Zl", "Zp") else ch
                   for ch in path)
    return text if len(text) <= PATH_MAX_CHARS else text[:PATH_MAX_CHARS - 1] + "…"


def _open_directory(name: str, parent: int | None) -> int:
    """Open ``name``, to be entered if it turns out to be a directory: never through a link, never waiting for a
    FIFO's writer."""
    return safe_read._open(name, os.O_NONBLOCK, parent)


def _mode(name: str, parent: int, path: str) -> int | None:
    """The type of ``name`` itself (a link is not followed), None when there is nothing."""
    try:
        return os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return None
    except OSError:
        raise _Found(path, Kind.UNCHECKED) from None


def _enter(name: str, parent: int | None, path: str) -> int | None:
    """A descriptor of the directory ``name``; None when it is gone or is no directory. One open decides both: git
    replaces a ref's file with a directory, and back, while this runs."""
    try:
        descriptor = _open_directory(name, parent)
    except safe_read._LeftTheBoundary:
        raise _Found(path) from None
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        raise _Found(path, Kind.UNCHECKED) from None
    try:
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            return descriptor
    except OSError:
        os.close(descriptor)
        raise _Found(path, Kind.UNCHECKED) from None
    os.close(descriptor)
    return None


def _entries(directory: int, path: str) -> tuple[list[str], list[str], list[os.DirEntry]]:
    """The names of the links and of the directories in ``directory``, and the entries of its regular files."""
    links, directories, files = [], [], []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.is_symlink():
                    links.append(entry.name)
                elif entry.is_dir(follow_symlinks=False):
                    directories.append(entry.name)
                elif entry.is_file(follow_symlinks=False):
                    files.append(entry)
    except FileNotFoundError:  # removed since it was opened: git finds nothing in it either
        pass
    except OSError:
        raise _Found(path, Kind.UNCHECKED) from None
    return links, directories, files


def _leads_to_file(name: str, parent: int, *, or_nowhere: bool) -> bool:
    """Whether the link ``name`` leads to a regular file, or with ``or_nowhere`` to nothing: its target's type is all
    that is looked at."""
    try:
        return stat.S_ISREG(os.stat(name, dir_fd=parent).st_mode)
    except FileNotFoundError:
        return or_nowhere
    except OSError:
        return False


def _refuse_hard_link(name: str, parent: int, path: str, warnings: list[Finding] | None = None,
                      place: Place | None = None) -> None:
    """Refuse ``name`` when it is a regular file with another hard link, or a symbolic link (``_judge``)."""
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError):  # nothing has that name
        return
    except OSError:
        raise _Found(path, Kind.UNCHECKED) from None
    if stat.S_ISLNK(info.st_mode):
        raise _Found(path)
    if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
        _judge(warnings, place, path, Kind.HARD_LINK)


def _read(name: str, parent: int | None, path: str, limit: int = _REF_LIMIT, *,
          must_be_file: Cause | None = None, warnings: list[Finding] | None = None) -> bytes | None:
    """Up to ``limit + 1`` bytes of the regular file ``name``, refused when it is a link or has another hard
    link (with ``warnings``, a ref file's hard link is a warning and the file is read); None when there is no such
    regular file. With ``must_be_file``, anything else at that name is refused for
    that cause, and None says there is nothing."""
    try:
        descriptor = safe_read._open(name, os.O_NONBLOCK, parent)
    except safe_read._LeftTheBoundary:
        raise _Found(path) from None
    except FileNotFoundError:
        return None
    except OSError:
        raise _Found(path, Kind.UNCHECKED) from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            if must_be_file is not None:
                raise _Found(path, Kind.UNCHECKED, must_be_file)
            return None
        if info.st_nlink > 1:
            _judge(warnings, Place.REF_FILE, path, Kind.HARD_LINK)
        return safe_read._read_bytes(descriptor, limit + 1)
    except OSError:
        raise _Found(path, Kind.UNCHECKED) from None
    finally:
        os.close(descriptor)


def _target(data: bytes) -> str | None:
    """What a symbolic ref's content names, read as git's ``parse_loose_ref_contents`` does; None for any other
    content."""
    if not data.startswith(b"ref:"):
        return None
    return os.fsdecode(data[len(b"ref:"):].strip(_SPACE))


def _allowed_target(target: str) -> bool:
    if target == _REFTABLE_HEAD or _ROOT_TARGET.fullmatch(target):
        return True
    if not target.startswith("refs/") or target.endswith(".") or _BAD_IN_REF.search(target):
        return False
    return all(part and not part.startswith(".") and not part.endswith(".lock") for part in target.split("/"))


def _shared_namespace(target: str) -> bool:
    """Whether the allowed ``target`` is a ref under ``refs`` that git reads from the common directory."""
    parts = target.split("/")
    return parts[0] == "refs" and parts[1].casefold() not in _PER_WORKTREE


def _ref_file(name: str, parent: int, path: str, *, branch_only: bool = False,
              warnings: list[Finding] | None = None) -> None:
    """Refuse the file git may read as a ref when it is linked, or is a symbolic ref git must not follow: one whose
    target is not allowed, or too long to be read whole. A ``HEAD`` at the top of a git directory, and with
    ``branch_only`` any file, may only name a branch. ``warnings`` is passed for a file below ``refs`` of the
    repository's own common directory (``_judge``)."""
    data = _read(name, parent, path, warnings=warnings)
    if data is None or (target := _target(data)) is None:
        return
    if len(data) > _REF_LIMIT or not _allowed_target(target):
        raise _Found(path, Kind.SYMREF_TARGET)
    if branch_only and not target.startswith("refs/heads/"):
        _judge(warnings, Place.BRANCH if _shared_namespace(target) else None, path, Kind.SYMREF_TARGET)


def _top_ref_file(name: str, parent: int, path: str) -> None:
    """``_ref_file`` for a root ref at the top of a git directory (``HEAD`` in any case: git may open it as that)."""
    _ref_file(name, parent, path, branch_only=name.casefold() == "head")


def _table_list(tables: int, path: str) -> None:
    """Refuse the table list of the reftable directory ``tables`` (named ``path``) unless it is read whole and every
    line is a plain file name (see the module); a directory without one passes."""
    path = f"{path}/tables.list"
    data = _read("tables.list", tables, path, _TABLE_LIST_LIMIT, must_be_file=Cause.TABLE_LIST)
    if data is None:
        return
    lines = data.split(b"\n")
    if lines[-1] == b"":  # after the last line's end, or an empty list
        lines.pop()
    # A NUL ends the name git sees, so a line holding one is not the name checked here.
    if len(data) > _TABLE_LIST_LIMIT or any(
            line in (b"", b".", b"..") or b"/" in line or b"\0" in line for line in lines):
        raise _Found(path, Kind.UNCHECKED, Cause.TABLE_LIST)


def _names_directory(base: str, name: str, directory: int) -> bool:
    """Whether ``name``, taken from the directory ``base``, is the directory open as ``directory`` (by device and
    inode) without a symbolic link at any part of it: where a link leads can depend on the process that follows it."""
    here = os.sep if os.path.isabs(name) else base
    try:
        for part in name.split(os.sep):
            if part in ("", "."):
                continue
            here = os.path.join(here, part)
            if stat.S_ISLNK(os.lstat(here).st_mode):
                return False
        return os.path.samestat(os.stat(here), os.fstat(directory))
    except OSError:
        return False


def _commondir(entry: int, entry_dir: str, common: int, path: str) -> bool:
    """Judge the ``commondir`` of the linked worktree entry open as ``entry`` (the directory ``entry_dir``), named
    ``path``; True when it is missing or empty, so that no directory is named (see the module). With content it must
    be a regular file, read whole, that names the directory open as ``common``, the one holding the entry. Read as
    git reads it: line ends at the end dropped, a relative name from the entry. ``../..``, what git writes, names
    that directory by where the entry was opened, also once the entry is being removed."""
    data = _read("commondir", entry, path, must_be_file=Cause.COMMONDIR)
    if not data:
        return True
    name = data.rstrip(b"\r\n")
    # A NUL ends the name git sees.
    if len(data) <= _REF_LIMIT and b"\0" not in data:
        if not name.startswith(b"/") and [part for part in name.split(b"/") if part not in (b"", b".")] == [b"..", b".."]:
            return False
        if _names_directory(entry_dir, os.fsdecode(name), common):
            return False
    raise _Found(path, Kind.UNCHECKED, Cause.COMMONDIR)


def _tree(directory: int, path: str, depth: int, *, refs: bool, branches: bool = False,
          warnings: list[Finding] | None = None) -> None:
    """Refuse a link anywhere below ``directory``; with ``refs`` every file is read as a ref, and with ``branches``
    (below ``refs/heads``) as one that may only name a branch. ``warnings`` is passed for the ``refs`` of the
    repository's own common directory (``_judge``)."""
    links, directories, files = _entries(directory, path)
    for name in sorted(links):
        # Directly in ``refs`` a link to nothing may stand for a namespace (``refs/heads``): refused.
        a_file = warnings is not None and _leads_to_file(name, directory, or_nowhere=depth > 1)
        _judge(warnings, Place.REF_FILE if a_file else None, f"{path}/{name}", Kind.SYMLINK)
    for entry in files:
        if refs:
            _ref_file(entry.name, directory, f"{path}/{entry.name}", branch_only=branches, warnings=warnings)
        else:
            _refuse_hard_link(entry.name, directory, f"{path}/{entry.name}")
    for name in directories:
        below = f"{path}/{name}"
        if depth >= MAX_DEPTH:
            raise _Found(below, Kind.UNCHECKED, Cause.TOO_DEEP)
        child = _enter(name, directory, below)
        if child is None:
            continue
        try:
            heads = branches or (refs and depth == 1 and name.casefold() == "heads")
            _tree(child, below, depth + 1, refs=refs, branches=heads, warnings=warnings)
        finally:
            os.close(child)


def _git_directory(directory: int, path: str, *, worktrees_of: str | None,
                   warnings: list[Finding] | None = None) -> None:
    """The full walk of the git directory open as ``directory``; ``worktrees_of`` is its own path when the entries
    under its ``worktrees`` are to be walked too, and ``warnings`` is passed when it is the repository's own common
    directory (a ``config`` is left to the fixed check)."""
    modes = {name: _mode(name, directory, f"{path}/{name}") for name in _NAMED}
    for name, mode in modes.items():
        if mode is not None and stat.S_ISLNK(mode):
            raise _Found(f"{path}/{name}")
    links, _, files = _entries(directory, path)
    for name in sorted(links):
        if _ROOT_REF.fullmatch(name.casefold()):
            raise _Found(f"{path}/{name}")
    for entry in files:
        if _ROOT_REF.fullmatch(entry.name.casefold()):
            _top_ref_file(entry.name, directory, f"{path}/{entry.name}")
    for name in ("packed-refs", "gitdir", "commondir"):
        _refuse_hard_link(name, directory, f"{path}/{name}")
    for name in (*_TREES, "worktrees") if worktrees_of is not None else _TREES:
        if modes[name] is None:
            continue
        below = f"{path}/{name}"
        child = _enter(name, directory, below)
        if child is None:
            continue
        try:
            if name != "worktrees":
                _tree(child, below, 1, refs=name == "refs", warnings=warnings if name == "refs" else None)
                if name == "reftable":
                    _table_list(child, below)
                continue
            links, entries, _ = _entries(child, below)
            if links:
                raise _Found(f"{below}/{min(links)}")
            for entry in entries:
                linked = _enter(entry, child, f"{below}/{entry}")
                if linked is None:
                    continue
                try:
                    _git_directory(linked, f"{below}/{entry}", worktrees_of=None)
                    _commondir(linked, os.path.join(worktrees_of, "worktrees", entry), directory,
                               f"{below}/{entry}/commondir")
                finally:
                    os.close(linked)
        finally:
            os.close(child)


def find(git_dir: str | Path, label: str, *, warnings: list[Finding] | None = None) -> Finding | None:
    """The first link (or place that cannot be accepted) in the ref storage of the resolved git directory ``git_dir``,
    named below ``label``, that refuses; None when there is none, also when there is no such directory. Pass
    ``warnings`` when ``git_dir`` is the repository's own common directory: what only warns is added to it."""
    try:
        directory = _enter(str(git_dir), None, label)
        if directory is None:
            return None
        try:
            _git_directory(directory, label, worktrees_of=str(git_dir), warnings=warnings)
        finally:
            os.close(directory)
    except _Found as found:
        return Finding(printable(found.path), found.kind, found.cause)
    return None


@contextlib.contextmanager
def _below(name: str, parent: int | None, path: str) -> Iterator[int | None]:
    """``_enter``, closed on the way out."""
    directory = _enter(name, parent, path)
    try:
        yield directory
    finally:
        if directory is not None:
            os.close(directory)


def _refuse_links(directory: int, path: str,
                  warnings: list[Finding] | None = None) -> tuple[list[str], list[os.DirEntry]]:
    """Refuse a symbolic or hard link among ``directory``'s entries; the names of the directories among them and the
    entries of the files. ``warnings`` is passed for the top of the repository's own common directory, whose
    ``config`` (in any case: git may open it as that) only warns."""
    def place(name: str) -> Place | None:
        return Place.CONFIG if name.casefold() == "config" else None

    links, directories, files = _entries(directory, path)
    for name in sorted(links):
        kept = place(name) if warnings is not None and _leads_to_file(name, directory, or_nowhere=True) else None
        _judge(warnings, kept, f"{path}/{name}", Kind.SYMLINK)
    for entry in files:
        _refuse_hard_link(entry.name, directory, f"{path}/{entry.name}", warnings, place(entry.name))
    return directories, files


def _reflog(logs: int, name: str, path: str) -> None:
    """Refuse a link at any component of the reflog ``name`` below ``logs``. A ``name`` that no file can have (it
    leaves ``logs``, or is too long: an argument that is not a ref) names nothing."""
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return
    for end in range(1, len(parts) + 1):
        below = "/".join(parts[:end])
        try:
            mode = os.stat(below, dir_fd=logs, follow_symlinks=False).st_mode
        except (FileNotFoundError, NotADirectoryError):  # a directory on the way is gone, or a file by now
            return
        except OSError as exc:
            if exc.errno == errno.ENAMETOOLONG:
                return
            raise _Found(f"{path}/{below}", Kind.UNCHECKED) from None
        if stat.S_ISLNK(mode):
            raise _Found(f"{path}/{below}")
        if not stat.S_ISDIR(mode):
            _refuse_hard_link(below, logs, f"{path}/{below}")
            return


def _shared_refs(entry: int, path: str) -> None:
    """The refs git takes from a linked worktree's entry that names no common directory: its ``packed-refs`` and its
    ``refs`` tree. (The caller looks at its ``reftable``.)"""
    _refuse_hard_link("packed-refs", entry, f"{path}/packed-refs")
    with _below("refs", entry, f"{path}/refs") as tree:
        if tree is not None:
            _tree(tree, f"{path}/refs", 1, refs=True)


def _fixed(directory: int, git_dir: str, path: str, log_tree: bool, reflogs: Collection[str],
           worktree_heads: bool, warnings: list[Finding] | None) -> None:
    for entry in _refuse_links(directory, path, warnings)[1]:
        if _ROOT_REF.fullmatch(entry.name.casefold()):
            _top_ref_file(entry.name, directory, f"{path}/{entry.name}")
    with _below("info", directory, f"{path}/info") as info:
        if info is not None:
            _refuse_links(info, f"{path}/info")
    for name in ("refs", "reftable"):
        with _below(name, directory, f"{path}/{name}") as tree:
            if tree is not None:
                _tree(tree, f"{path}/{name}", 1, refs=name == "refs", warnings=warnings if name == "refs" else None)
                if name == "reftable":
                    _table_list(tree, f"{path}/{name}")
    with _below("worktrees", directory, f"{path}/worktrees") as worktrees:
        if worktrees is not None:
            for entry in _refuse_links(worktrees, f"{path}/worktrees")[0]:
                for name in _WORKTREE_ENTRIES:
                    below = f"{entry}/{name}"
                    _refuse_hard_link(below, worktrees, f"{path}/worktrees/{below}")
                if not worktree_heads:
                    continue
                with _below(entry, worktrees, f"{path}/worktrees/{entry}") as linked:
                    if linked is None:
                        continue
                    if _commondir(linked, os.path.join(git_dir, "worktrees", entry), directory,
                                  f"{path}/worktrees/{entry}/commondir"):
                        _shared_refs(linked, f"{path}/worktrees/{entry}")
                    _top_ref_file("HEAD", linked, f"{path}/worktrees/{entry}/HEAD")
                    # In a reftable repository the file is a stub: the HEAD git reads is in the tables this
                    # directory's list names.
                    below = f"{path}/worktrees/{entry}/reftable"
                    _refuse_hard_link("reftable", linked, below)
                    with _below("reftable", linked, below) as tables:
                        if tables is not None:
                            _refuse_links(tables, below)
                            _table_list(tables, below)
    with _below("logs", directory, f"{path}/logs") as logs:
        if logs is None:
            return
        for name in ("HEAD", "refs"):
            _refuse_hard_link(name, logs, f"{path}/logs/{name}")
        if log_tree:
            _tree(logs, f"{path}/logs", 1, refs=False)
        else:
            for name in reflogs:
                _reflog(logs, name, f"{path}/logs")


def check(git_dir: str | Path, label: str, *, log_tree: bool = False, reflogs: Collection[str] = (),
          worktree_heads: bool = False, warnings: list[Finding] | None = None) -> Finding | None:
    """The fixed check of the resolved git directory ``git_dir`` (see the module), named below ``label``; with
    ``log_tree`` the whole ``logs`` tree too, else every component of each of ``reflogs`` (paths below ``logs``);
    with ``worktree_heads``, each linked worktree's ``commondir`` is read for the directory it names, its ``HEAD`` as
    a ref, and its ``reftable`` entry, the files at that directory's top level and the names in its table list are
    checked. Pass ``warnings`` when ``git_dir`` is the repository's own common directory: what only warns is added
    to it.
    None when nothing refuses, also when there is no such directory."""
    try:
        with _below(str(git_dir), None, label) as directory:
            if directory is not None:
                _fixed(directory, str(git_dir), label, log_tree, reflogs, worktree_heads, warnings)
    except _Found as found:
        return Finding(printable(found.path), found.kind, found.cause)
    return None


def head_target(git_dir: str | Path) -> str | None:
    """The ref ``git_dir``'s ``HEAD`` names (``refs/heads/main``), None when it is detached, linked or unreadable."""
    try:
        data = _read(os.path.join(git_dir, "HEAD"), None, "HEAD")
    except _Found:
        return None
    return None if data is None else _target(data.partition(b"\n")[0])
