"""Find synchronous file IO written directly in the body of an ``async def``.

A blocking call inside a coroutine stalls the whole event loop: every request,
timer and channel waits for the disk. New code under ``looper/`` hops to a
thread (``await asyncio.to_thread(...)``) or uses the async file-IO helper.

What counts as a site: a call, lexically inside an ``async def`` and outside any
nested synchronous ``def`` or ``lambda`` (those are what gets handed to
``asyncio.to_thread`` / ``run_in_executor``), to one of:

* ``open(...)``, ``io.open``, ``os.open`` and ``Path`` style ``.open()``
* ``.read_text`` ``.write_text`` ``.read_bytes`` ``.write_bytes``
* ``json.load`` / ``json.dump`` (they read or write a file object)
* ``os.replace`` ``rename`` ``unlink`` ``remove`` and the other ``os`` file calls
  listed in ``OS_CALLS``
* ``shutil.*`` except ``which`` and ``get_terminal_size``
* ``subprocess.run`` ``check_output`` ``check_call`` ``call``
* directory and metadata methods listed in ``PATH_METHODS`` (``.unlink``,
  ``.mkdir``, ``.iterdir``, ``.glob`` ...)
* ``tempfile`` calls that touch the disk (``TEMPFILE_CALLS``)

``asyncio.create_subprocess_exec`` is not a site: it does not block the loop
for the child's run (its fork/exec is a separate concern).

A site is named by file, enclosing function qualname, call name and the call's
occurrence index among the same call in that function. Line numbers are not
used, so an edit that does not add or remove a call leaves the allowlist alone.
Module names are resolved through imports (``import os as o``,
``from os import replace``).

Not a site: calls in a nested sync ``def``/``lambda``; the body of a nested
``async def`` belongs to that function, not to its parent.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

REPLACEMENT = "await asyncio.to_thread(...) or the async file-IO helper"

OS_CALLS = frozenset({
    "open", "replace", "rename", "unlink", "remove", "mkdir", "makedirs", "rmdir", "removedirs",
    "chmod", "symlink", "readlink", "fsync", "listdir", "scandir", "stat", "lstat", "truncate",
    "link", "utime", "walk",
})
SUBPROCESS_CALLS = frozenset({"run", "check_output", "check_call", "call"})
TEMPFILE_CALLS = frozenset({
    "mkdtemp", "mkstemp", "TemporaryDirectory", "NamedTemporaryFile", "TemporaryFile",
    "SpooledTemporaryFile",
})
SHUTIL_NOT_IO = frozenset({"which", "get_terminal_size"})
PATH_READ_WRITE = frozenset({"read_text", "write_text", "read_bytes", "write_bytes"})
PATH_METHODS = frozenset({
    "open", "unlink", "mkdir", "rmdir", "iterdir", "glob", "rglob", "touch", "readlink",
    "symlink_to",
})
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
            self._function(node, in_async=False)
        elif isinstance(node, ast.Lambda):
            for default in (*node.args.defaults, *node.args.kw_defaults):
                if default is not None:
                    self._visit(default, in_async=in_async)
            self._visit(node.body, in_async=False)
        elif isinstance(node, ast.ClassDef):
            for decorator in node.decorator_list:
                self._visit(decorator, in_async=in_async)
            for base in node.bases:
                self._visit(base, in_async=in_async)
            self._functions.append(node.name)
            for stmt in node.body:
                self._visit(stmt, in_async=in_async)
            self._functions.pop()
        else:
            if isinstance(node, ast.Call) and in_async:
                name = self._io_call(node)
                if name is not None:
                    self.found.append((".".join(self._functions), name))
            for child in ast.iter_child_nodes(node):
                self._visit(child, in_async=in_async)

    def _function(self, node: ast.AsyncFunctionDef | ast.FunctionDef, *, in_async: bool) -> None:
        # Decorators and defaults run in the enclosing scope.
        for decorator in node.decorator_list:
            self._visit(decorator, in_async=in_async)
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self._visit(default, in_async=in_async)
        self._functions.append(node.name)
        is_async = isinstance(node, ast.AsyncFunctionDef)
        for stmt in node.body:
            self._visit(stmt, in_async=is_async)
        self._functions.pop()

    def _module_of(self, node: ast.expr) -> str | None:
        if isinstance(node, ast.Name):
            return self._modules.get(node.id)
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
        return None

    @staticmethod
    def _module_call(module: str, attr: str) -> str | None:
        if module == "os" and attr in OS_CALLS:
            return f"os.{attr}"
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
