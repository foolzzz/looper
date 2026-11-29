"""Find ``asyncio.wait_for`` calls and compare them with the checked-in baseline.

Python 3.11 can return the result of ``asyncio.wait_for`` and drop a cancellation
that arrives as the awaited operation completes, so a stop continues as if it
had not been cancelled. New code under ``looper/`` waits with
``asyncio.timeout(...)`` or cancels a task with ``supervisor.cancel_and_wait``.

The baseline names each existing call by file, enclosing function and the
call's index in that function. It does not use line numbers, so an edit that
does not add or remove a call leaves the list alone.

A name bound to ``asyncio`` or ``asyncio.tasks`` is that module: a plain
import, a dotted import (``import asyncio.<submodule>`` binds ``asyncio``),
``import ... as``, ``from asyncio import tasks``, or a simple assignment.
An attribute chain such as ``asyncio.tasks.wait_for`` is a call of ``wait_for``.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

CLASSES = ("plain-timeout", "stop-or-cancel-path")
REPLACEMENT = "asyncio.timeout(...) or supervisor.cancel_and_wait"
_MODULE_KINDS = ("wait_for", "asyncio_mod", "asyncio_tasks")


@dataclass(frozen=True)
class CallSite:
    path: str
    function: str
    index: int

    @property
    def key(self) -> tuple[str, str, int]:
        return (self.path, self.function, self.index)


@dataclass(frozen=True)
class BaselineEntry:
    path: str
    function: str
    index: int
    kind: str

    @property
    def key(self) -> tuple[str, str, int]:
        return (self.path, self.function, self.index)


@dataclass(frozen=True)
class _CachedScan:
    sites: tuple[CallSite, ...]
    direct: int


# One walk per package for the process. The ratchet tests share it.
_SCAN_CACHE: dict[tuple[str, str], _CachedScan] = {}


def scan_package(package: Path, *, root: Path) -> list[CallSite]:
    """Every ``asyncio.wait_for`` call under ``package``, in source order."""
    return list(_cached_scan(package, root=root).sites)


def direct_wait_for_calls(package: Path, *, root: Path) -> int:
    """Calls written ``asyncio.wait_for(...)``, ignoring aliases. Same walk as ``scan_package``."""
    return _cached_scan(package, root=root).direct


def _cached_scan(package: Path, *, root: Path) -> _CachedScan:
    key = (str(package.resolve()), str(root.resolve()))
    cached = _SCAN_CACHE.get(key)
    if cached is not None:
        return cached
    found: list[tuple[str, str]] = []
    direct = 0
    for path in sorted(package.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        try:
            tree = ast.parse(text)
        except SyntaxError as exc:
            rel = path.relative_to(root).as_posix()
            raise SyntaxError(f"{rel} cannot be parsed: {exc.msg}") from exc
        direct += _syntactic_asyncio_wait_for(tree)
        found.extend((path.relative_to(root).as_posix(), qual) for qual in _calls(tree))
    counts: dict[tuple[str, str], int] = {}
    sites: list[CallSite] = []
    for rel_path, qual in found:
        index = counts.get((rel_path, qual), 0)
        counts[(rel_path, qual)] = index + 1
        sites.append(CallSite(rel_path, qual, index))
    cached = _CachedScan(tuple(sites), direct)
    _SCAN_CACHE[key] = cached
    return cached


def _syntactic_asyncio_wait_for(tree: ast.AST) -> int:
    """Calls whose function is the name ``asyncio`` and the attribute ``wait_for``."""
    found = 0
    for node in ast.walk(tree):
        func = getattr(node, "func", None)
        if (isinstance(node, ast.Call) and isinstance(func, ast.Attribute) and func.attr == "wait_for"
                and isinstance(func.value, ast.Name) and func.value.id == "asyncio"):
            found += 1
    return found


def load_baseline(path: Path) -> list[BaselineEntry]:
    entries: list[BaselineEntry] = []
    seen: set[tuple[str, str, int]] = set()
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = raw.split("\t")
        if len(parts) != 4:
            raise ValueError(f"{path.name}:{lineno}: expected path, function, index and class")
        rel, function, index_text, kind = parts
        if not rel or not function or kind not in CLASSES:
            raise ValueError(f"{path.name}:{lineno}: bad path, function or class")
        try:
            index = int(index_text)
        except ValueError as exc:
            raise ValueError(f"{path.name}:{lineno}: index must be an integer") from exc
        if index < 0:
            raise ValueError(f"{path.name}:{lineno}: index must be >= 0")
        key = (rel, function, index)
        if key in seen:
            raise ValueError(f"{path.name}:{lineno}: duplicate {rel}:{function}:{index}")
        seen.add(key)
        entries.append(BaselineEntry(rel, function, index, kind))
    return entries


def violations(sites: list[CallSite], entries: list[BaselineEntry]) -> list[str]:
    """New calls, and baseline rows whose call is gone. Empty when they match."""
    present = {site.key for site in sites}
    allowed = {entry.key for entry in entries}
    problems: list[str] = []
    for site in sites:
        if site.key not in allowed:
            problems.append(
                f"{site.path}:{site.function}:{site.index}: new asyncio.wait_for call; "
                f"use {REPLACEMENT}"
            )
    for entry in entries:
        if entry.key not in present:
            problems.append(
                f"{entry.path}:{entry.function}:{entry.index}: baseline {entry.kind} call is gone"
            )
    return problems


def _calls(tree: ast.AST) -> list[str]:
    collector = _Collector()
    collector.visit(tree)
    return collector.calls


class _Collector(ast.NodeVisitor):
    """Resolve ``wait_for`` through import aliases and simple name bindings."""

    def __init__(self) -> None:
        self._scopes: list[dict[str, str]] = [{}]
        self._functions: list[str] = []
        self.calls: list[str] = []

    def _bind(self, name: str, kind: str) -> None:
        self._scopes[-1][name] = kind

    def _lookup(self, name: str) -> str | None:
        for scope in reversed(self._scopes):
            if name in scope:
                return scope[name]
        return None

    def _qual(self) -> str:
        return ".".join(self._functions) if self._functions else "<module>"

    def _kind(self, node: ast.AST) -> str | None:
        if isinstance(node, ast.Name):
            return self._lookup(node.id)
        if isinstance(node, ast.Attribute):
            base = self._kind(node.value)
            if node.attr == "wait_for" and base in {"asyncio_mod", "asyncio_tasks"}:
                return "wait_for"
            if node.attr == "tasks" and base == "asyncio_mod":
                return "asyncio_tasks"
            return None
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr"
                and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant)):
            base = self._kind(node.args[0])
            key = node.args[1].value
            if key == "wait_for" and base in {"asyncio_mod", "asyncio_tasks"}:
                return "wait_for"
            if key == "tasks" and base == "asyncio_mod":
                return "asyncio_tasks"
        return None

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            name = alias.name
            if name != "asyncio" and not name.startswith("asyncio."):
                continue
            if alias.asname:
                if name == "asyncio":
                    kind = "asyncio_mod"
                elif name == "asyncio.tasks":
                    kind = "asyncio_tasks"
                else:
                    kind = "other"
                self._bind(alias.asname, kind)
            else:
                # `import asyncio.<submodule>` binds the name asyncio.
                self._bind("asyncio", "asyncio_mod")

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = node.module or ""
        if module != "asyncio" and not module.startswith("asyncio."):
            for alias in node.names:
                if alias.name != "*":
                    self._bind(alias.asname or alias.name, "other")
            return
        for alias in node.names:
            if alias.name == "*":
                self._bind("*", "star_asyncio")
                continue
            if alias.name == "wait_for":
                kind = "wait_for"
            elif module == "asyncio" and alias.name == "tasks":
                kind = "asyncio_tasks"
            else:
                kind = "other"
            self._bind(alias.asname or alias.name, kind)

    def visit_Assign(self, node: ast.Assign) -> None:
        self._assign(node.targets, node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._assign([node.target], node.value)
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        if isinstance(node.target, ast.Name):
            self._bind(node.target.id, "other")
        self.generic_visit(node)

    def _assign(self, targets: list[ast.expr], value: ast.AST | None) -> None:
        if len(targets) != 1 or not isinstance(targets[0], ast.Name) or value is None:
            return
        kind = self._kind(value)
        self._bind(targets[0].id, kind if kind in _MODULE_KINDS else "other")

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._function(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self.visit(default)
        self._scopes.append(_arguments(node.args))
        self._functions.append("<lambda>")
        self.visit(node.body)
        self._functions.pop()
        self._scopes.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._bind(node.name, "other")
        for decorator in node.decorator_list:
            self.visit(decorator)
        self._functions.append(node.name)
        self._scopes.append({})
        for stmt in node.body:
            self.visit(stmt)
        self._scopes.pop()
        self._functions.pop()

    def visit_Call(self, node: ast.Call) -> None:
        kind = self._kind(node.func)
        starred = (
            isinstance(node.func, ast.Name)
            and node.func.id == "wait_for"
            and self._lookup("wait_for") is None
            and self._lookup("*") == "star_asyncio"
        )
        if kind == "wait_for" or starred:
            self.calls.append(self._qual())
        self.generic_visit(node)

    def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self.visit(default)
        for decorator in node.decorator_list:
            self.visit(decorator)
        self._bind(node.name, "other")
        self._scopes.append(_arguments(node.args))
        self._functions.append(node.name)
        for stmt in node.body:
            self.visit(stmt)
        self._functions.pop()
        self._scopes.pop()


def _arguments(args: ast.arguments) -> dict[str, str]:
    names = [arg.arg for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)]
    if args.vararg is not None:
        names.append(args.vararg.arg)
    if args.kwarg is not None:
        names.append(args.kwarg.arg)
    return {name: "other" for name in names}
