"""Find the calls that start a model and compare them with the checked-in baseline.

A model starts through a small set of seams, each owned by the model-use registry
(``looper/agents/model_uses.py``):

- ``agent_settings.load_agent_settings`` resolves the Agent Profile a role launches with;
- ``agent_settings.fallback_settings`` resolves the profile a launch falls back to, which can be another runtime;
- ``processor.run`` runs a processor or leads-check batch;
- ``spawn.spawn`` and ``spawn.run_child`` run a one-shot child (advisor, explorer, memory, outbound);
- ``model_call.call`` is the typed call those tool-less roles now go through;
- ``single_run.run_once`` launches the one process of a consult, a child or a processor run.

The baseline names every existing call by file, enclosing function and the call's
index for its entry in that function, mapped to one or more registry use ids. It
does not use line numbers, so an edit that neither adds nor removes a call leaves
the list alone. A new call fails until it is mapped to a registered use (or the
use itself is added to the registry first).

Import names are resolved like the asyncio wait_for ratchet: a plain import, a
dotted import, ``import ... as`` and ``from ... import`` aliases, including
function-local imports and simple rebinding assignments. ``proc_tree.spawn`` and
the other subprocess helpers do not match: only a name bound to
``looper.agents.spawn`` is the model spawn entry.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

from looper.agents.model_uses import REGISTRY

ENTRIES = (
    "load_agent_settings",
    "processor.run",
    "spawn",
    "run_child",
    "model_call.call",
    "single_run.run_once",
    "fallback_settings",
)

# module full name -> (attribute name, entry id)
_MODULE_ENTRIES: dict[str, tuple[tuple[str, str], ...]] = {
    "looper.agents.agent_settings": (
        ("load_agent_settings", "load_agent_settings"),
        ("fallback_settings", "fallback_settings"),
    ),
    "looper.agents.processor": (("run", "processor.run"),),
    "looper.agents.spawn": (
        ("spawn", "spawn"),
        ("run_child", "run_child"),
    ),
    "looper.agents.model_call": (("call", "model_call.call"),),
    "looper.agents.single_run": (("run_once", "single_run.run_once"),),
}

# imported name -> entry id, for ``from <module> import <name>``
_FUNCTION_ENTRIES: dict[str, dict[str, str]] = {
    module: {name: entry for name, entry in pairs}
    for module, pairs in _MODULE_ENTRIES.items()
}

REGISTRY_IDS = frozenset(use.id for use in REGISTRY)
BASELINE_PATH = "tests/fixtures/model_launch_baseline.txt"


@dataclass(frozen=True)
class CallSite:
    path: str
    function: str
    index: int
    entry: str

    @property
    def key(self) -> tuple[str, str, int, str]:
        return (self.path, self.function, self.index, self.entry)


@dataclass(frozen=True)
class BaselineEntry:
    path: str
    function: str
    index: int
    entry: str
    uses: tuple[str, ...]

    @property
    def key(self) -> tuple[str, str, int, str]:
        return (self.path, self.function, self.index, self.entry)


# One walk per package for the process. The ratchet tests share it.
_SCAN_CACHE: dict[tuple[str, str], tuple[CallSite, ...]] = {}


def scan_package(package: Path, *, root: Path) -> list[CallSite]:
    """Every tracked model-launch call under ``package``, in source order."""
    key = (str(package.resolve()), str(root.resolve()))
    cached = _SCAN_CACHE.get(key)
    if cached is not None:
        return list(cached)
    found: list[CallSite] = []
    for path in sorted(package.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(root).as_posix()
        text = path.read_text(encoding="utf-8")
        try:
            tree = ast.parse(text)
        except SyntaxError as exc:
            raise SyntaxError(f"{rel} cannot be parsed: {exc.msg}") from exc
        package_name = _package_name(rel)
        collector = _Collector(package_name)
        collector.visit(tree)
        found.extend(
            CallSite(rel, qual, index, entry) for qual, index, entry in collector.calls
        )
    cached = tuple(found)
    _SCAN_CACHE[key] = cached
    return list(cached)


def _package_name(rel_path: str) -> str:
    """The import package of ``rel_path`` (a .py file under the root)."""
    parts = rel_path.split("/")
    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    else:
        parts = parts[:-1]
    return ".".join(parts)


def load_baseline(path: Path) -> list[BaselineEntry]:
    entries: list[BaselineEntry] = []
    seen: set[tuple[str, str, int, str]] = set()
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = raw.split("\t")
        if len(parts) != 5:
            raise ValueError(
                f"{path.name}:{lineno}: expected path, function, index, entry and model uses"
            )
        rel, function, index_text, entry, uses_text = parts
        if not rel or not function:
            raise ValueError(f"{path.name}:{lineno}: bad path or function")
        if entry not in ENTRIES:
            raise ValueError(f"{path.name}:{lineno}: unknown entry {entry!r}")
        uses = tuple(item.strip() for item in uses_text.split(",") if item.strip())
        if not uses:
            raise ValueError(
                f"{path.name}:{lineno}: at least one model use id is required"
            )
        unknown = sorted(set(uses) - REGISTRY_IDS)
        if unknown:
            raise ValueError(
                f"{path.name}:{lineno}: unknown model use id: {', '.join(unknown)}"
            )
        try:
            index = int(index_text)
        except ValueError as exc:
            raise ValueError(f"{path.name}:{lineno}: index must be an integer") from exc
        if index < 0:
            raise ValueError(f"{path.name}:{lineno}: index must be >= 0")
        key = (rel, function, index, entry)
        if key in seen:
            raise ValueError(
                f"{path.name}:{lineno}: duplicate {rel}:{function}:{index}:{entry}"
            )
        seen.add(key)
        entries.append(BaselineEntry(rel, function, index, entry, uses))
    return entries


def violations(sites: list[CallSite], entries: list[BaselineEntry]) -> list[str]:
    """New calls, and baseline rows whose call is gone. Empty when they match."""
    present = {site.key for site in sites}
    allowed = {entry.key for entry in entries}
    problems: list[str] = []
    for site in sites:
        if site.key not in allowed:
            problems.append(
                f"{site.path}:{site.function}:{site.index}: new {site.entry} call; map it to a model use "
                f"in {BASELINE_PATH} (register the use in looper/agents/model_uses.py first if it is new)"
            )
    for entry in entries:
        if entry.key not in present:
            problems.append(
                f"{entry.path}:{entry.function}:{entry.index}: baseline {entry.entry} call "
                f"({', '.join(entry.uses)}) is gone"
            )
    return problems


class _Collector(ast.NodeVisitor):
    """Resolve the launch entries through import aliases and simple name bindings."""

    def __init__(self, package: str) -> None:
        self._package = package
        self._scopes: list[dict[str, tuple[str, str]]] = [{}]
        self._functions: list[str] = []
        # (qualified function, per-entry index, entry id)
        self._counts: dict[tuple[str, str], int] = {}
        self.calls: list[tuple[str, int, str]] = []

    def _bind(self, name: str, binding: tuple[str, str]) -> None:
        self._scopes[-1][name] = binding

    def _lookup(self, name: str) -> tuple[str, str] | None:
        for scope in reversed(self._scopes):
            if name in scope:
                return scope[name]
        return None

    def _star_entry(self, name: str) -> str | None:
        """The entry a star-imported name denotes, when no explicit binding shadows it."""
        for scope in reversed(self._scopes):
            for binding in scope.values():
                if binding[0] == "star":
                    entry = _FUNCTION_ENTRIES.get(binding[1], {}).get(name)
                    if entry is not None:
                        return entry
        return None

    def _qual(self) -> str:
        return ".".join(self._functions) if self._functions else "<module>"

    def _resolve_module(self, module: str | None, level: int) -> str | None:
        if level == 0:
            return module
        if not module:
            base_parts = self._package.split(".")
        else:
            base_parts = self._package.split(".")
            module_parts = module.split(".")
            # A leading dot addresses the current package; each extra dot goes one level up.
            base_parts = base_parts[: len(base_parts) - (level - 1)]
            base_parts.extend(module_parts)
        return ".".join(item for item in base_parts if item)

    def _entry(self, node: ast.AST) -> str | None:
        if isinstance(node, ast.Name):
            binding = self._lookup(node.id)
            if binding is not None and binding[0] == "func":
                return binding[1]
            return self._star_entry(node.id)
        if isinstance(node, ast.Attribute):
            binding = self._kind(node.value)
            if binding is None or binding[0] != "mod":
                return None
            for name, entry in _MODULE_ENTRIES.get(
                binding[1], ()
            ):  # pragma: no branch - tuple pairs
                if node.attr == name:
                    return entry
            return None
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)
        ):
            binding = self._kind(node.args[0])
            if binding is None or binding[0] != "mod":
                return None
            for name, entry in _MODULE_ENTRIES.get(
                binding[1], ()
            ):  # pragma: no branch - tuple pairs
                if node.args[1].value == name:
                    return entry
        return None

    def _kind(self, node: ast.AST) -> tuple[str, str] | None:
        """The binding an expression denotes: ``("mod", module)`` or ``("func", entry)``."""
        if isinstance(node, ast.Name):
            return self._lookup(node.id)
        if isinstance(node, ast.Attribute):
            # Only the tracked modules expose tracked attributes; an untracked chain is "other".
            entry = self._entry(node)
            return ("func", entry) if entry is not None else None
        return None

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            name = alias.asname or alias.name.split(".")[0]
            if alias.name in _MODULE_ENTRIES:
                self._bind(name, ("mod", alias.name))
            else:
                self._bind(name, ("other", ""))

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = self._resolve_module(node.module, node.level or 0)
        if module is None:
            return
        functions = _FUNCTION_ENTRIES.get(module, {})
        for alias in node.names:
            bound = alias.asname or alias.name
            if alias.name == "*":
                # ``from .processor import *`` cannot hide a tracked name from the ratchet.
                if functions:
                    self._bind("*", ("star", module))
                continue
            if alias.name in functions:
                # ``from .processor import run`` binds the entry function.
                self._bind(bound, ("func", functions[alias.name]))
            elif f"{module}.{alias.name}" in _MODULE_ENTRIES:
                # ``from . import processor`` binds the tracked submodule.
                self._bind(bound, ("mod", f"{module}.{alias.name}"))
            else:
                self._bind(bound, ("other", ""))

    def visit_Assign(self, node: ast.Assign) -> None:
        self._assign(node.targets, node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._assign([node.target], node.value)
        self.generic_visit(node)

    def _assign(self, targets: list[ast.expr], value: ast.AST | None) -> None:
        if len(targets) != 1 or not isinstance(targets[0], ast.Name) or value is None:
            return
        binding = self._kind(value)
        self._bind(targets[0].id, binding if binding is not None else ("other", ""))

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
        self._bind(node.name, ("other", ""))
        for decorator in node.decorator_list:
            self.visit(decorator)
        self._functions.append(node.name)
        self._scopes.append({})
        for stmt in node.body:
            self.visit(stmt)
        self._scopes.pop()
        self._functions.pop()

    def visit_Call(self, node: ast.Call) -> None:
        entry = self._entry(node.func)
        if entry is not None:
            qual = self._qual()
            index = self._counts.get((qual, entry), 0)
            self._counts[(qual, entry)] = index + 1
            self.calls.append((qual, index, entry))
        self.generic_visit(node)

    def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self.visit(default)
        for decorator in node.decorator_list:
            self.visit(decorator)
        self._bind(node.name, ("other", ""))
        self._scopes.append(_arguments(node.args))
        self._functions.append(node.name)
        for stmt in node.body:
            self.visit(stmt)
        self._functions.pop()
        self._scopes.pop()


def _arguments(args: ast.arguments) -> dict[str, tuple[str, str]]:
    names = [arg.arg for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)]
    if args.vararg is not None:
        names.append(args.vararg.arg)
    if args.kwarg is not None:
        names.append(args.kwarg.arg)
    return {name: ("other", "") for name in names}
