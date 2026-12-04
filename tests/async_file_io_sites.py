"""Find synchronous file IO written directly in the body of an ``async def``.

A blocking call inside a coroutine stalls the whole event loop: every request,
timer and channel waits for the disk. New code under ``looper/`` hops to a
thread (``await asyncio.to_thread(...)``) or uses the async file-IO helper.

What counts as a site: a call, lexically inside an ``async def``, to one of the forms
below. A nested synchronous ``def`` or ``lambda`` is exempt only when it is handed to a
thread hop (see "Thread hops"); one that is called inline, or merely defined and used
some other way, is checked as part of the async function.

* ``open(...)``, ``io.open``, ``os.open`` and ``Path`` style ``.open()``
* ``.read_text`` ``.write_text`` ``.read_bytes`` ``.write_bytes``
* ``json.load`` / ``json.dump`` (they read or write a file object)
* ``os.replace`` ``rename`` ``unlink`` ``remove`` and the other ``os`` file calls
  listed in ``OS_CALLS``
* ``shutil.*`` except ``which`` and ``get_terminal_size``
* ``os.path.*`` calls that touch the disk (``OS_PATH_CALLS``: ``exists``, ``isfile``,
  ``getsize`` ...); pure string helpers (``join``, ``dirname``) are not sites
* ``os.system`` / ``os.popen`` and ``subprocess.run`` ``Popen`` ``check_output``
  ``check_call`` ``call`` ``getoutput`` (a blocking spawn or wait)
* ``glob.glob`` / ``glob.iglob`` and archive/compressed opens (``tarfile.open``,
  ``zipfile.ZipFile``, ``gzip.open`` ...)
* directory and metadata methods listed in ``PATH_METHODS`` (``.unlink``, ``.mkdir``,
  ``.iterdir``, ``.glob``, ``.exists``, ``.is_file``, ``.stat``, ``.resolve`` ...), and
  ``.rename(x)`` / ``.replace(x)`` with exactly one argument (``str.replace`` takes two or
  more, so it is not a site)
* ``tempfile`` calls that touch the disk (``TEMPFILE_CALLS``)

``asyncio.create_subprocess_exec`` is not a site: it does not block the loop
for the child's run (its fork/exec is a separate concern).

A site is named by file, enclosing function qualname, call name and the call's
occurrence index among the same call in that function. Line numbers are not
used, so an edit that does not add or remove a call leaves the allowlist alone.
Module names are resolved through imports (``import os as o``,
``from os import replace``).

Thread hops: a nested sync ``def`` or ``lambda`` is exempt when it is an argument of
``asyncio.to_thread``, ``loop.run_in_executor``, ``anyio.to_thread.run_sync`` (or a
``functools.partial`` of it inside such a call). The body of a nested ``async def``
belongs to that function, not to its parent.

Out of scope, by design: a synchronous helper defined elsewhere and called from async
code (indirect IO); a name-only swap inside one function (delete one call, add another of
the same name: the index is unchanged, so the allowlist cannot tell).
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

REPLACEMENT = "await asyncio.to_thread(...) or the async file-IO helper"

OS_CALLS = frozenset({
    "open", "replace", "rename", "unlink", "remove", "mkdir", "makedirs", "rmdir", "removedirs",
    "chmod", "symlink", "readlink", "fsync", "listdir", "scandir", "stat", "lstat", "truncate",
    "link", "utime", "walk", "access", "chown", "lchown", "mkfifo", "statvfs", "renames",
    "system", "popen",
})
# os.path calls that stat or resolve against the disk. join/dirname/basename/split... are string-only.
OS_PATH_CALLS = frozenset({
    "exists", "lexists", "isfile", "isdir", "islink", "ismount", "getsize", "getmtime", "getatime",
    "getctime", "samefile", "sameopenfile", "realpath",
})
SUBPROCESS_CALLS = frozenset({
    "run", "Popen", "check_output", "check_call", "call", "getoutput", "getstatusoutput",
})
GLOB_CALLS = frozenset({"glob", "iglob"})
ARCHIVE_CALLS = frozenset({
    "tarfile.open", "zipfile.ZipFile", "gzip.open", "bz2.open", "lzma.open",
})
TEMPFILE_CALLS = frozenset({
    "mkdtemp", "mkstemp", "TemporaryDirectory", "NamedTemporaryFile", "TemporaryFile",
    "SpooledTemporaryFile",
})
SHUTIL_NOT_IO = frozenset({"which", "get_terminal_size"})
PATH_READ_WRITE = frozenset({"read_text", "write_text", "read_bytes", "write_bytes"})
PATH_METHODS = frozenset({
    "open", "unlink", "mkdir", "rmdir", "iterdir", "glob", "rglob", "touch", "readlink",
    "symlink_to", "hardlink_to", "exists", "is_file", "is_dir", "is_symlink", "is_mount",
    "stat", "lstat", "chmod", "lchmod", "resolve", "samefile",
})
# Methods that are a Path call only with exactly one positional argument.
PATH_ONE_ARG_METHODS = frozenset({"rename", "replace"})
# Calls that run their callable arguments on another thread.
HOP_NAMES = frozenset({"to_thread", "run_in_executor", "run_sync"})
# Receivers whose ``.open`` / ``.glob`` ... is not a filesystem call.
NOT_FILESYSTEM_RECEIVERS = frozenset({"asyncio", "anyio", "aiofiles", "webbrowser", "re", "fnmatch"})


@dataclass(frozen=True)
class IoSite:
    path: str
    function: str
    call: str
    index: int

    @property
    def key(self) -> tuple[str, str, str, int]:
        return (self.path, self.function, self.call, self.index)

    def label(self) -> str:
        return f"{self.path}:{self.function}:{self.call}:{self.index}"


@dataclass(frozen=True)
class AllowEntry:
    path: str
    function: str
    call: str
    index: int
    reason: str

    @property
    def key(self) -> tuple[str, str, str, int]:
        return (self.path, self.function, self.call, self.index)

    def label(self) -> str:
        return f"{self.path}:{self.function}:{self.call}:{self.index}"


_SCAN_CACHE: dict[tuple[str, str], tuple[IoSite, ...]] = {}


def scan_package(package: Path, *, root: Path) -> list[IoSite]:
    """Every direct synchronous file-IO call in an ``async def`` under ``package``."""
    key = (str(package.resolve()), str(root.resolve()))
    cached = _SCAN_CACHE.get(key)
    if cached is None:
        cached = tuple(_scan(package, root))
        _SCAN_CACHE[key] = cached
    return list(cached)


def _scan(package: Path, root: Path) -> list[IoSite]:
    sites: list[IoSite] = []
    for path in sorted(package.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(root).as_posix()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError as exc:
            raise SyntaxError(f"{rel} cannot be parsed: {exc.msg}") from exc
        collector = _Collector()
        collector.visit_module(tree)
        counts: dict[tuple[str, str], int] = {}
        for function, call in collector.found:
            index = counts.get((function, call), 0)
            counts[(function, call)] = index + 1
            sites.append(IoSite(rel, function, call, index))
    return sites


def load_allowlist(path: Path) -> list[AllowEntry]:
    entries: list[AllowEntry] = []
    seen: set[tuple[str, str, str, int]] = set()
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        parts = raw.split("\t")
        if len(parts) != 5:
            raise ValueError(f"{path.name}:{lineno}: expected path, function, call, index and reason")
        rel, function, call, index_text, reason = parts
        if not rel or not function or not call or not reason.strip():
            raise ValueError(f"{path.name}:{lineno}: path, function, call and reason must not be empty")
        try:
            index = int(index_text)
        except ValueError as exc:
            raise ValueError(f"{path.name}:{lineno}: index must be an integer") from exc
        if index < 0:
            raise ValueError(f"{path.name}:{lineno}: index must be >= 0")
        key = (rel, function, call, index)
        if key in seen:
            raise ValueError(f"{path.name}:{lineno}: duplicate {rel}:{function}:{call}:{index}")
        seen.add(key)
        entries.append(AllowEntry(rel, function, call, index, reason))
    return entries


def violations(sites: list[IoSite], entries: list[AllowEntry]) -> list[str]:
    """New sites, and allowlist rows whose call is gone. Empty when they match."""
    present = {site.key for site in sites}
    allowed = {entry.key for entry in entries}
    problems = [
        f"{site.label()}: new synchronous IO in async code; use {REPLACEMENT}"
        for site in sites
        if site.key not in allowed
    ]
    problems.extend(
        f"{entry.label()}: allowlisted call is gone; remove it from the allowlist"
        for entry in entries
        if entry.key not in present
    )
    return problems


class _Collector:
    def __init__(self) -> None:
        self.found: list[tuple[str, str]] = []
        self._modules: dict[str, str] = {}  # local name -> module (os, shutil, ...)
        self._names: dict[str, str] = {}  # local name -> "module.attr"
        self._functions: list[str] = []
        # Per enclosing async def: names of nested sync defs and ids of lambdas handed to a thread.
        self._handed: list[tuple[set[str], set[int]]] = []

    def visit_module(self, tree: ast.Module) -> None:
        # Imports anywhere in the file bind names; a pre-pass keeps the walk simple.
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if alias.asname:
                        self._modules[alias.asname] = alias.name
                    else:
                        self._modules[top] = top
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                for alias in node.names:
                    if alias.name != "*":
                        self._names[alias.asname or alias.name] = f"{node.module}.{alias.name}"
        for stmt in tree.body:
            self._visit(stmt, in_async=False)

    def _qual(self, name: str) -> str:
        return ".".join([*self._functions, name])

    def _visit(self, node: ast.AST, *, in_async: bool) -> None:
        if isinstance(node, ast.AsyncFunctionDef):
            self._function(node, in_async=True)
        elif isinstance(node, ast.FunctionDef):
            # Inside an async def a sync def is exempt only when it is handed to a thread hop;
            # called inline it blocks the loop like any other statement of the coroutine.
            handed = bool(self._handed) and in_async and node.name in self._handed[-1][0]
            self._function(node, in_async=in_async and not handed, nested_sync=True)
        elif isinstance(node, ast.Lambda):
            for default in (*node.args.defaults, *node.args.kw_defaults):
                if default is not None:
                    self._visit(default, in_async=in_async)
            handed = bool(self._handed) and id(node) in self._handed[-1][1]
            self._visit(node.body, in_async=in_async and not handed)
        elif isinstance(node, ast.ClassDef):
            for decorator in node.decorator_list:
                self._visit(decorator, in_async=in_async)
            for base in node.bases:
                self._visit(base, in_async=in_async)
            self._functions.append(node.name)
            for stmt in node.body:
                self._visit(stmt, in_async=in_async)
            self._functions.pop()
        elif isinstance(node, ast.Await) and isinstance(node.value, ast.Call):
            # An awaited call returns a coroutine (FileIO.read_bytes, a thread hop), so it does not block
            # the loop itself; its callee expression and arguments still run on the loop and are checked.
            for child in ast.iter_child_nodes(node.value):
                self._visit(child, in_async=in_async)
        else:
            if isinstance(node, ast.Call) and in_async:
                name = self._io_call(node)
                if name is not None:
                    self.found.append((".".join(self._functions), name))
            for child in ast.iter_child_nodes(node):
                self._visit(child, in_async=in_async)

    def _function(
        self, node: ast.AsyncFunctionDef | ast.FunctionDef, *, in_async: bool, nested_sync: bool = False
    ) -> None:
        # Decorators and defaults run in the enclosing scope.
        for decorator in node.decorator_list:
            self._visit(decorator, in_async=in_async)
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self._visit(default, in_async=in_async)
        self._functions.append(node.name)
        if isinstance(node, ast.AsyncFunctionDef):
            self._handed.append(_handed_to_threads(node))
            body_async = True
        else:
            body_async = nested_sync and in_async
        for stmt in node.body:
            self._visit(stmt, in_async=body_async)
        if isinstance(node, ast.AsyncFunctionDef):
            self._handed.pop()
        self._functions.pop()

    def _module_of(self, node: ast.expr) -> str | None:
        if isinstance(node, ast.Name):
            module = self._modules.get(node.id)
            if module is None and self._names.get(node.id) == "os.path":
                return "os.path"  # from os import path
            return module
        if isinstance(node, ast.Attribute):
            parent = self._module_of(node.value)
            if parent == "os" and node.attr == "path":
                return "os.path"
        return None

    def _io_call(self, node: ast.Call) -> str | None:
        func = node.func
        if isinstance(func, ast.Name):
            if func.id == "open" and func.id not in self._names:
                return "open"
            target = self._names.get(func.id)
            if target is None:
                return None
            module, _, attr = target.rpartition(".")
            return self._module_call(module, attr)
        if not isinstance(func, ast.Attribute):
            return None
        module = self._module_of(func.value)
        if module is not None:
            return self._module_call(module, func.attr)
        receiver = func.value
        if isinstance(receiver, ast.Name) and receiver.id in NOT_FILESYSTEM_RECEIVERS:
            return None
        if func.attr in PATH_READ_WRITE or func.attr in PATH_METHODS:
            return f".{func.attr}"
        if func.attr in PATH_ONE_ARG_METHODS and len(node.args) == 1 and not node.keywords:
            return f".{func.attr}"
        return None

    @staticmethod
    def _module_call(module: str, attr: str) -> str | None:
        if module == "os" and attr in OS_CALLS:
            return f"os.{attr}"
        if module == "os.path" and attr in OS_PATH_CALLS:
            return f"os.path.{attr}"
        if module == "glob" and attr in GLOB_CALLS:
            return f"glob.{attr}"
        if f"{module}.{attr}" in ARCHIVE_CALLS:
            return f"{module}.{attr}"
        if module == "io" and attr == "open":
            return "io.open"
        if module == "json" and attr in {"load", "dump"}:
            return f"json.{attr}"
        if module == "shutil" and attr not in SHUTIL_NOT_IO:
            return f"shutil.{attr}"
        if module == "subprocess" and attr in SUBPROCESS_CALLS:
            return f"subprocess.{attr}"
        if module == "tempfile" and attr in TEMPFILE_CALLS:
            return f"tempfile.{attr}"
        return None


def _handed_to_threads(func: ast.AsyncFunctionDef) -> tuple[set[str], set[int]]:
    """Names and lambdas that this async def passes to a thread hop.

    A hop is ``asyncio.to_thread(f, ...)``, ``loop.run_in_executor(pool, f, ...)`` or
    ``anyio.to_thread.run_sync(f, ...)``; ``functools.partial(f, ...)`` inside the call counts
    as ``f``.
    """
    names: set[str] = set()
    lambdas: set[int] = set()

    def take(arg: ast.expr) -> None:
        if isinstance(arg, ast.Name):
            names.add(arg.id)
        elif isinstance(arg, ast.Lambda):
            lambdas.add(id(arg))
        elif isinstance(arg, ast.Call) and _callee_name(arg.func) == "partial" and arg.args:
            take(arg.args[0])

    for node in ast.walk(func):
        if isinstance(node, ast.Call) and _callee_name(node.func) in HOP_NAMES:
            for arg in (*node.args, *(kw.value for kw in node.keywords)):
                take(arg)
    return names, lambdas


def _callee_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None
