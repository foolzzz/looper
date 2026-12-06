"""RFC 0001 static check: every model launch, runtime command, and LLM SDK import under looper/
maps to a registered model use in ``looper.agents.model_uses.REGISTRY`` or carries a reasoned
exemption in ``EXEMPTIONS``.

Complements ``tests/test_model_launch_ratchet.py`` (high-level seams) by guarding lower-level AST
call/import boundaries directly without substring heuristics:
1. Every ``Launch(...)`` call under ``looper/`` maps to ``REGISTRY`` use id(s) with a valid role.
2. Every ``RuntimeAdapter`` command-builder reference outside ``looper/agents/runtimes/`` maps to
   ``REGISTRY`` use id(s).
3. Every direct ``anthropic`` / ``openai`` SDK import under ``looper/`` is explicitly exempted
   (in-process API runtime adapters only).
"""

from __future__ import annotations

import ast
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

from looper.agents.agent_settings import AgentType
from looper.agents.model_uses import REGISTRY

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "looper"

REGISTRY_BY_ID = {use.id: use for use in REGISTRY}
REGISTRY_IDS = frozenset(REGISTRY_BY_ID)
ALL_REGISTRY_IDS = tuple(use.id for use in REGISTRY)
PROCESSOR_AND_LEADS_IDS = (
    "leads_check",
    "processor.extraction",
    "processor.intent_recognition",
    "processor.leads_backfill",
    "processor.subscription",
)
SPAWN_AND_EXPLORER_IDS = (
    "advice_check",
    "advisor",
    "explorer",
    "memory_draft",
    "memory_retro",
    "outbound_check",
)
MANAGER_IDS = ("manager", "manager.background", "manager.handoff")
WORKER_REVIEWER_IDS = ("reviewer", "worker")

COMMAND_METHODS = frozenset({
    "consult_command",
    "operator_resident_command",
    "resident_command",
    "run_command",
    "steer_command",
})
DIRECT_SDK_PACKAGES = frozenset({"anthropic", "openai"})

SiteKey = tuple[str, str, str, int, str]  # (kind, path, enclosing_function, index, target)


@dataclass(frozen=True)
class Site:
    kind: str  # "launch" | "command" | "sdk"
    path: str
    function: str
    index: int
    target: str
    role_kind: str = ""  # "static" | "dynamic" | "none" | "missing" (launches only)
    static_roles: tuple[str, ...] = ()

    @property
    def key(self) -> SiteKey:
        return (self.kind, self.path, self.function, self.index, self.target)


@dataclass(frozen=True)
class Violation:
    code: str
    key: SiteKey
    detail: str


# Mapped lower-level Launch(...) calls and RuntimeAdapter command references -> REGISTRY use ids.
MAPPED_SITES: dict[SiteKey, tuple[str, ...]] = {
    ("launch", "looper/agents/consult.py", "ConsultService._consult", 0, "Launch"): ("consult",),
    ("launch", "looper/agents/cost_guard.py", "_schedule_launch", 0, "Launch"): ("planner", "processor.subscription"),
    ("launch", "looper/agents/model_uses.py", "_launch_stop", 0, "Launch"): PROCESSOR_AND_LEADS_IDS,
    ("launch", "looper/agents/model_uses.py", "_launch_stop", 1, "Launch"): SPAWN_AND_EXPLORER_IDS,
    ("launch", "looper/agents/outbound_hook.py", "managers_without_hook", 0, "Launch"): ("manager",),
    ("launch", "looper/agents/processor.py", "_launch", 0, "Launch"): PROCESSOR_AND_LEADS_IDS,
    ("launch", "looper/agents/prompt_preview.py", "preview", 0, "Launch"): ALL_REGISTRY_IDS,
    ("launch", "looper/agents/spawn.py", "run_child", 0, "Launch"): SPAWN_AND_EXPLORER_IDS,
    ("launch", "looper/agents/subagents.py", "SpawnService._admit", 0, "Launch"): ("explorer",),
    ("launch", "looper/agents/subagents.py", "SpawnService._run", 0, "Launch"): ("explorer",),
    ("launch", "looper/agents/subagents.py", "SpawnService._resume_kept", 0, "Launch"): ("explorer",),
    ("launch", "looper/agents/tiers/manager.py", "ManagerAgent._prepare_turn", 0, "Launch"): MANAGER_IDS,
    ("launch", "looper/agents/tiers/manager.py", "ManagerAgent._record_new_session", 0, "Launch"): ("manager",),
    ("launch", "looper/agents/tiers/manager.py", "ManagerAgent._record_profile_choice", 0, "Launch"): ("manager",),
    ("launch", "looper/agents/tiers/planner.py", "PlannerAgent._run_turn", 0, "Launch"): ("gate", "planner"),
    ("launch", "looper/agents/tiers/planner_budget.py", "_launch", 0, "Launch"): ("planner", "reviewer", "worker"),
    ("launch", "looper/agents/tiers/task_manager.py", "TaskManagerAgent._configure_hosted", 0, "Launch"): ("task_manager",),
    ("launch", "looper/agents/tiers/worker.py", "WorkerPool.adopt_dir", 0, "Launch"): WORKER_REVIEWER_IDS,
    ("launch", "looper/agents/tiers/worker.py", "WorkerPool._prepare", 0, "Launch"): WORKER_REVIEWER_IDS,
    ("launch", "looper/agents/tiers/worker.py", "WorkerPool._prepare", 1, "Launch"): WORKER_REVIEWER_IDS,
    ("command", "looper/agents/consult.py", "ConsultService._consult", 0, "consult_command"): ("consult",),
    ("command", "looper/agents/processor.py", "_run_once", 0, "run_command"): PROCESSOR_AND_LEADS_IDS,
    ("command", "looper/agents/spawn.py", "run_child", 0, "run_command"): SPAWN_AND_EXPLORER_IDS,
    ("command", "looper/agents/tiers/manager.py", "ManagerAgent._claude_command", 0, "resident_command"): MANAGER_IDS,
    ("command", "looper/agents/tiers/manager.py", "ManagerAgent._claude_command", 1, "resident_command"): MANAGER_IDS,
    ("command", "looper/agents/tiers/planner.py", "PlannerAgent._claude_command", 0, "resident_command"): ("gate", "planner"),
    ("command", "looper/agents/tiers/task_manager.py", "TaskManagerAgent._prepare.command_for", 0, "resident_command"): ("task_manager",),
    ("command", "looper/agents/tiers/task_manager.py", "TaskManagerAgent._prepare.command_for", 0, "operator_resident_command"): ("task_manager",),
    ("command", "looper/agents/tiers/task_manager.py", "TaskManagerAgent._prepare.command_for", 1, "resident_command"): ("task_manager",),
    ("command", "looper/agents/tiers/worker.py", "WorkerPool._prepare", 0, "steer_command"): WORKER_REVIEWER_IDS,
    ("command", "looper/agents/tiers/worker.py", "WorkerPool._prepare", 0, "run_command"): WORKER_REVIEWER_IDS,
}

# Short explicit exemption table. Every entry must carry a concrete, non-empty reason.
EXEMPTIONS: dict[SiteKey, str] = {
    ("launch", "looper/agents/agent_settings.py", "_check_profile_settings", 0, "Launch"): (
        "Read-only cost_source probe during profile validation; does not launch a model run."
    ),
    ("launch", "looper/agents/tiers/task_manager.py", "TaskManagerAgent._prepare.configure", 0, "Launch"): (
        "Claude Code non-hosted task_manager launch uses load_task_manager_settings (AgentType.TASK_MANAGER) "
        "with role=None to preserve APPEND system_prompt_mode (tracked as a Known Gap in RFC 0001)."
    ),
    ("sdk", "looper/agents/runtimes/api/messages.py", "MessagesCodec._get_client", 0, "anthropic"): (
        "In-process Anthropic Messages API runtime adapter invoked behind AgentProfile resolution and Launch."
    ),
    ("sdk", "looper/agents/runtimes/api/messages.py", "_Stream.__anext__", 0, "anthropic"): (
        "Anthropic SDK exception types inside the in-process Messages API runtime stream adapter."
    ),
    ("sdk", "looper/agents/runtimes/api/responses.py", "ResponsesCodec._get_client", 0, "openai"): (
        "In-process OpenAI Responses API runtime adapter invoked behind AgentProfile resolution and Launch."
    ),
    ("sdk", "looper/agents/runtimes/api/responses.py", "_Stream.__anext__", 0, "openai"): (
        "OpenAI SDK exception types inside the in-process Responses API runtime stream adapter."
    ),
}

_ATTR_BINDINGS = {
    (("pkg", "looper"), "agents"): ("pkg", "looper.agents"),
    (("pkg", "looper.agents"), "agent_settings"): ("mod", "looper.agents.agent_settings"),
    (("mod", "looper.agents.agent_settings"), "Launch"): ("launch", "looper.agents.agent_settings"),
    (("mod", "looper.agents.agent_settings"), "AgentType"): ("agent_type", "looper.agents.agent_settings"),
}
_FROM_BINDINGS = {
    ("looper.agents.agent_settings", "Launch"): ("launch", "looper.agents.agent_settings"),
    ("looper.agents.agent_settings", "AgentType"): ("agent_type", "looper.agents.agent_settings"),
    ("looper.agents", "agent_settings"): ("mod", "looper.agents.agent_settings"),
    ("importlib", "import_module"): ("import_module", "importlib"),
}


Binding = tuple[str, str]
Env = dict[str, set[Binding]]


@dataclass
class _Scope:
    is_class: bool
    is_func: bool
    current: Env
    deferred: Env


def _clone_env(env: Env) -> Env:
    return {name: set(bindings) for name, bindings in env.items()}


def _merge_envs(*envs: Env) -> Env:
    merged: Env = {}
    for env in envs:
        for name, bindings in env.items():
            merged.setdefault(name, set()).update(bindings)
    return merged


def _target_names(node: ast.AST) -> Iterator[str]:
    if isinstance(node, ast.Name):
        yield node.id
    elif isinstance(node, (ast.Tuple, ast.List)):
        for elt in node.elts:
            yield from _target_names(elt)
    elif isinstance(node, ast.Starred):
        yield from _target_names(node.value)


def _param_env(args: ast.arguments) -> Env:
    params = [a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)]
    for extra in (args.vararg, args.kwarg):
        if extra is not None:
            params.append(extra.arg)
    return {name: {("other", "")} for name in params}


def _iter_scope_stmts(stmts: Sequence[ast.stmt]) -> Iterator[ast.stmt]:
    """Yield statements that execute directly in one lexical scope, without descending into nested defs/classes."""
    for stmt in stmts:
        yield stmt
        if isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While)):
            yield from _iter_scope_stmts(stmt.body)
            yield from _iter_scope_stmts(stmt.orelse)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            yield from _iter_scope_stmts(stmt.body)
        elif isinstance(stmt, (ast.Try, ast.TryStar)):
            yield from _iter_scope_stmts(stmt.body)
            for handler in stmt.handlers:
                yield from _iter_scope_stmts(handler.body)
            yield from _iter_scope_stmts(stmt.orelse)
            yield from _iter_scope_stmts(stmt.finalbody)
        elif isinstance(stmt, ast.Match):
            for case in stmt.cases:
                yield from _iter_scope_stmts(case.body)


class _SiteScanner(ast.NodeVisitor):
    """AST visitor collecting Launch(...) calls, runtime command refs, and direct LLM SDK imports."""

    def __init__(self, rel_path: str) -> None:
        parts = Path(rel_path).parts
        self._rel_path = rel_path
        self._package = ".".join(parts[:-1])
        self._is_agent_settings = parts == ("looper", "agents", "agent_settings.py")
        self._is_runtimes = parts[:3] == ("looper", "agents", "runtimes")
        root_env: Env = {}
        if self._is_agent_settings:
            root_env["Launch"] = {("launch", "looper.agents.agent_settings")}
            root_env["AgentType"] = {("agent_type", "looper.agents.agent_settings")}
        self._scopes: list[_Scope] = [
            _Scope(is_class=False, is_func=False, current=root_env, deferred=_clone_env(root_env))
        ]
        self._functions: list[str] = []
        self._counts: dict[tuple[str, str, str], int] = {}
        self.sites: list[Site] = []

    def _record(
        self, kind: str, target: str, *, role_kind: str = "", static_roles: tuple[str, ...] = ()
    ) -> None:
        qual = ".".join(self._functions) if self._functions else "<module>"
        index = self._counts.get((kind, qual, target), 0)
        self._counts[(kind, qual, target)] = index + 1
        self.sites.append(Site(kind, self._rel_path, qual, index, target, role_kind, static_roles))

    @staticmethod
    def _set_binding(env: Env, name: str, bindings: set[Binding], *, accumulate: bool) -> None:
        if accumulate:
            env.setdefault(name, set()).update(bindings)
        else:
            env[name] = set(bindings)

    def _bind_stmt(self, stmt: ast.stmt, *, env: Env, accumulate: bool, use_deferred: bool) -> None:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                top = alias.name.split(".", 1)[0]
                bound = alias.asname or top
                if alias.name == "looper.agents.agent_settings" and alias.asname:
                    binding = ("mod", "looper.agents.agent_settings")
                elif alias.name == "looper.agents" and alias.asname:
                    binding = ("pkg", "looper.agents")
                elif top == "looper" and not alias.asname:
                    bound, binding = "looper", ("pkg", "looper")
                elif alias.name == "importlib":
                    binding = ("importlib", "importlib")
                else:
                    binding = ("other", "")
                self._set_binding(env, bound, {binding}, accumulate=accumulate)
        elif isinstance(stmt, ast.ImportFrom):
            module = self._resolve_module(stmt.module, stmt.level or 0)
            if module is None:
                return
            for alias in stmt.names:
                if alias.name == "*":
                    if module == "looper.agents.agent_settings":
                        for exported in ("Launch", "AgentType"):
                            self._set_binding(
                                env,
                                exported,
                                {_FROM_BINDINGS[("looper.agents.agent_settings", exported)]},
                                accumulate=accumulate,
                            )
                    continue
                binding = _FROM_BINDINGS.get((module, alias.name), ("other", ""))
                self._set_binding(env, alias.asname or alias.name, {binding}, accumulate=accumulate)
        elif isinstance(stmt, ast.Assign):
            rhs = self._expr_bindings(stmt.value, use_deferred=use_deferred) or {("other", "")}
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    self._set_binding(env, target.id, rhs, accumulate=accumulate)
        elif isinstance(stmt, ast.AnnAssign):
            if isinstance(stmt.target, ast.Name) and stmt.value is not None:
                rhs = self._expr_bindings(stmt.value, use_deferred=use_deferred) or {("other", "")}
                self._set_binding(env, stmt.target.id, rhs, accumulate=accumulate)
        elif isinstance(stmt, ast.ClassDef):
            if not (self._is_agent_settings and stmt.name in ("Launch", "AgentType")):
                self._set_binding(env, stmt.name, {("other", "")}, accumulate=accumulate)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self._set_binding(env, stmt.name, {("other", "")}, accumulate=accumulate)

    def _collect_deferred_bindings(self, stmts: Sequence[ast.stmt]) -> None:
        """Collect whole-scope bindings visible to deferred nested function bodies."""
        flat = list(_iter_scope_stmts(stmts))
        deferred = self._scopes[-1].deferred
        for _ in range(len(flat) + 1):
            before = _clone_env(deferred)
            for stmt in flat:
                self._bind_stmt(stmt, env=deferred, accumulate=True, use_deferred=True)
            if deferred == before:
                break

    def _lookup(self, name: str, *, use_deferred: bool = False) -> set[Binding]:
        crossed_func = use_deferred
        for i in range(len(self._scopes) - 1, -1, -1):
            scope = self._scopes[i]
            is_innermost = i == len(self._scopes) - 1
            if not is_innermost and scope.is_class:
                continue
            env = scope.deferred if crossed_func else scope.current
            if name in env:
                return env[name]
            if scope.is_func:
                crossed_func = True
        return set()

    def _expr_bindings(self, node: ast.AST, *, use_deferred: bool = False) -> set[Binding]:
        if isinstance(node, ast.Name):
            return set(self._lookup(node.id, use_deferred=use_deferred))
        if isinstance(node, ast.NamedExpr):
            return self._expr_bindings(node.value, use_deferred=use_deferred)
        if isinstance(node, ast.Attribute):
            bases = self._expr_bindings(node.value, use_deferred=use_deferred)
            return {
                resolved
                for base in bases
                if (resolved := _ATTR_BINDINGS.get((base, node.attr))) is not None
            }
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)
        ):
            bases = self._expr_bindings(node.args[0], use_deferred=use_deferred)
            return {
                resolved
                for base in bases
                if (resolved := _ATTR_BINDINGS.get((base, node.args[1].value))) is not None
            }
        return set()

    def _agent_type_member(self, node: ast.AST) -> str | None:
        if isinstance(node, ast.Attribute) and (
            ("agent_type", "looper.agents.agent_settings") in self._expr_bindings(node.value)
        ):
            return node.attr
        return None

    def _classify_role(self, node: ast.AST | None) -> tuple[str, tuple[str, ...]]:
        if node is None:
            return ("missing", ())
        if isinstance(node, ast.Constant) and node.value is None:
            return ("none", ())
        if (member := self._agent_type_member(node)) is not None:
            return ("static", (member,))
        if isinstance(node, ast.IfExp):
            left = self._agent_type_member(node.body)
            right = self._agent_type_member(node.orelse)
            if left is not None and right is not None:
                return ("static", tuple(sorted({left, right})))
        return ("dynamic", ())

    def _resolve_module(self, module: str | None, level: int) -> str | None:
        if level == 0:
            return module
        parts = self._package.split(".")
        if level > 1:
            parts = parts[: len(parts) - (level - 1)]
        if module:
            parts.extend(module.split("."))
        return ".".join(part for part in parts if part)

    def _visit_block(self, stmts: Sequence[ast.stmt]) -> None:
        for stmt in stmts:
            self.visit(stmt)

    def _visit_non_name_target(self, target: ast.AST) -> None:
        if not isinstance(target, ast.Name):
            self.visit(target)

    def visit_Module(self, node: ast.Module) -> None:
        self._collect_deferred_bindings(node.body)
        self._visit_block(node.body)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            top = alias.name.split(".", 1)[0]
            if top in DIRECT_SDK_PACKAGES:
                self._record("sdk", top)
        self._bind_stmt(node, env=self._scopes[-1].current, accumulate=False, use_deferred=False)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = self._resolve_module(node.module, node.level or 0)
        if module is not None:
            top = module.split(".", 1)[0]
            if (node.level or 0) == 0 and top in DIRECT_SDK_PACKAGES:
                self._record("sdk", top)
        self._bind_stmt(node, env=self._scopes[-1].current, accumulate=False, use_deferred=False)

    def visit_Assign(self, node: ast.Assign) -> None:
        self.visit(node.value)
        for target in node.targets:
            self._visit_non_name_target(target)
        self._bind_stmt(node, env=self._scopes[-1].current, accumulate=False, use_deferred=False)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.annotation is not None:
            self.visit(node.annotation)
        if node.value is not None:
            self.visit(node.value)
        self._visit_non_name_target(node.target)
        self._bind_stmt(node, env=self._scopes[-1].current, accumulate=False, use_deferred=False)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self.visit(node.value)
        rhs = self._expr_bindings(node.value) or {("other", "")}
        self._scopes[-1].current[node.target.id] = rhs

    def visit_If(self, node: ast.If) -> None:
        self.visit(node.test)
        pre_env = _clone_env(self._scopes[-1].current)
        self._visit_block(node.body)
        body_env = self._scopes[-1].current
        self._scopes[-1].current = _clone_env(pre_env)
        self._visit_block(node.orelse)
        else_env = self._scopes[-1].current
        self._scopes[-1].current = _merge_envs(body_env, else_env)

    def _visit_for(self, node: ast.For | ast.AsyncFor) -> None:
        self.visit(node.iter)
        pre_env = _clone_env(self._scopes[-1].current)
        self._visit_non_name_target(node.target)
        body_env = _clone_env(pre_env)
        for name in _target_names(node.target):
            body_env[name] = {("other", "")}
        self._scopes[-1].current = body_env
        self._visit_block(node.body)
        after_body = self._scopes[-1].current
        self._scopes[-1].current = _merge_envs(pre_env, after_body)
        self._visit_block(node.orelse)
        self._scopes[-1].current = _merge_envs(pre_env, after_body, self._scopes[-1].current)

    visit_For = _visit_for
    visit_AsyncFor = _visit_for

    def visit_While(self, node: ast.While) -> None:
        self.visit(node.test)
        pre_env = _clone_env(self._scopes[-1].current)
        self._visit_block(node.body)
        after_body = self._scopes[-1].current
        self._scopes[-1].current = _merge_envs(pre_env, after_body)
        self._visit_block(node.orelse)
        self._scopes[-1].current = _merge_envs(pre_env, after_body, self._scopes[-1].current)

    def _visit_with(self, node: ast.With | ast.AsyncWith) -> None:
        for item in node.items:
            self.visit(item.context_expr)
            if item.optional_vars is not None:
                self._visit_non_name_target(item.optional_vars)
                for name in _target_names(item.optional_vars):
                    self._scopes[-1].current[name] = {("other", "")}
        self._visit_block(node.body)

    visit_With = _visit_with
    visit_AsyncWith = _visit_with

    def _visit_try(self, node: ast.Try | ast.TryStar) -> None:
        pre_env = _clone_env(self._scopes[-1].current)
        self._visit_block(node.body)
        body_env = self._scopes[-1].current
        handler_in = _merge_envs(pre_env, body_env)
        branch_outs: list[Env] = []
        for handler in node.handlers:
            self._scopes[-1].current = _clone_env(handler_in)
            if handler.type is not None:
                self.visit(handler.type)
            if handler.name:
                self._scopes[-1].current[handler.name] = {("other", "")}
            self._visit_block(handler.body)
            branch_outs.append(self._scopes[-1].current)
        self._scopes[-1].current = _clone_env(body_env)
        self._visit_block(node.orelse)
        branch_outs.append(self._scopes[-1].current)
        self._scopes[-1].current = _merge_envs(*branch_outs)
        self._visit_block(node.finalbody)

    visit_Try = _visit_try
    visit_TryStar = _visit_try

    def visit_Match(self, node: ast.Match) -> None:
        self.visit(node.subject)
        pre_env = _clone_env(self._scopes[-1].current)
        branch_outs = [pre_env]
        for case in node.cases:
            self._scopes[-1].current = _clone_env(pre_env)
            if case.guard is not None:
                self.visit(case.guard)
            self._visit_block(case.body)
            branch_outs.append(self._scopes[-1].current)
        self._scopes[-1].current = _merge_envs(*branch_outs)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for expr in (*node.decorator_list, *node.bases):
            self.visit(expr)
        for kw in node.keywords:
            self.visit(kw.value)
        self._functions.append(node.name)
        self._scopes.append(_Scope(is_class=True, is_func=False, current={}, deferred={}))
        self._visit_block(node.body)
        self._scopes.pop()
        self._functions.pop()
        self._bind_stmt(node, env=self._scopes[-1].current, accumulate=False, use_deferred=False)

    def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for expr in (*node.args.defaults, *node.args.kw_defaults, *node.decorator_list):
            if expr is not None:
                self.visit(expr)
        self._bind_stmt(node, env=self._scopes[-1].current, accumulate=False, use_deferred=False)
        params = _param_env(node.args)
        self._scopes.append(_Scope(is_class=False, is_func=True, current=params, deferred=_clone_env(params)))
        self._collect_deferred_bindings(node.body)
        self._functions.append(node.name)
        self._visit_block(node.body)
        self._functions.pop()
        self._scopes.pop()

    visit_FunctionDef = _visit_func
    visit_AsyncFunctionDef = _visit_func

    def visit_Lambda(self, node: ast.Lambda) -> None:
        for expr in (*node.args.defaults, *node.args.kw_defaults):
            if expr is not None:
                self.visit(expr)
        params = _param_env(node.args)
        self._scopes.append(_Scope(is_class=False, is_func=True, current=params, deferred=_clone_env(params)))
        self.visit(node.body)
        self._scopes.pop()

    def visit_Call(self, node: ast.Call) -> None:
        if ("launch", "looper.agents.agent_settings") in self._expr_bindings(node.func):
            role_node = next((kw.value for kw in node.keywords if kw.arg == "role"), None)
            if role_node is None and len(node.args) >= 4:
                role_node = node.args[3]
            role_kind, static_roles = self._classify_role(role_node)
            self._record("launch", "Launch", role_kind=role_kind, static_roles=static_roles)
        elif (
            node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and self._is_import_module(node.func)
        ):
            top = node.args[0].value.split(".", 1)[0]
            if top in DIRECT_SDK_PACKAGES:
                self._record("sdk", top)
        elif (
            not self._is_runtimes
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)
            and node.args[1].value in COMMAND_METHODS
        ):
            self._record("command", node.args[1].value)
        self.generic_visit(node)

    def _is_import_module(self, func: ast.AST) -> bool:
        if isinstance(func, ast.Name):
            return ("import_module", "importlib") in self._lookup(func.id)
        return (
            isinstance(func, ast.Attribute)
            and func.attr == "import_module"
            and ("importlib", "importlib") in self._expr_bindings(func.value)
        )

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if not self._is_runtimes and node.attr in COMMAND_METHODS:
            self._record("command", node.attr)
        self.generic_visit(node)


def scan_model_sites(package: Path, *, root: Path) -> list[Site]:
    """Scan ``package`` for Launch(...) calls, runtime command refs, and direct LLM SDK imports."""
    sites: list[Site] = []
    for path in sorted(package.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(root).as_posix()
        scanner = _SiteScanner(rel)
        scanner.visit(ast.parse(path.read_text(encoding="utf-8"), filename=rel))
        sites.extend(scanner.sites)
    return sites


def check_sites(
    sites: list[Site],
    *,
    mapped: Mapping[SiteKey, tuple[str, ...]] = MAPPED_SITES,
    exemptions: Mapping[SiteKey, str] = EXEMPTIONS,
) -> list[Violation]:
    """Return every RFC 0001 static violation as a typed Violation."""
    problems: list[Violation] = []

    for key, uses in mapped.items():
        if not uses:
            problems.append(Violation("empty_mapping", key, "at least one REGISTRY use id is required"))
        unknown = sorted(set(uses) - REGISTRY_IDS)
        if unknown:
            problems.append(Violation("unknown_use_id", key, f"unknown REGISTRY use id(s): {', '.join(unknown)}"))
        if key in exemptions:
            problems.append(Violation("duplicate_mapping", key, "listed in both MAPPED_SITES and EXEMPTIONS"))
    for key, reason in exemptions.items():
        if not reason or not reason.strip():
            problems.append(Violation("empty_exemption_reason", key, "exemption requires a non-empty reason"))

    seen = {site.key for site in sites}
    for site in sites:
        if site.key in exemptions:
            continue
        if site.kind == "sdk":
            problems.append(Violation("direct_sdk_import", site.key, f"direct '{site.target}' SDK import"))
            continue
        if site.key not in mapped:
            code = "unregistered_launch" if site.kind == "launch" else "unregistered_command"
            problems.append(Violation(code, site.key, f"unregistered {site.kind} ({site.target})"))
            continue
        if site.kind != "launch":
            continue
        if site.role_kind in ("missing", "none"):
            problems.append(Violation("missing_role", site.key, "Launch(...) omits role or passes role=None"))
            continue
        if site.role_kind == "static":
            mapped_roles = {REGISTRY_BY_ID[uid].role for uid in mapped[site.key] if uid in REGISTRY_BY_ID}
            for member in site.static_roles:
                agent_type = AgentType.__members__.get(member)
                if agent_type is None:
                    problems.append(Violation("unknown_agent_type", site.key, f"unknown AgentType.{member}"))
                elif agent_type not in mapped_roles:
                    problems.append(Violation("role_mismatch", site.key, f"AgentType.{member} not in {mapped[site.key]}"))

    for key in sorted(set(mapped) - seen):
        problems.append(Violation("stale_mapping", key, "mapped site no longer exists"))
    for key in sorted(set(exemptions) - seen):
        problems.append(Violation("stale_exemption", key, "exempted site no longer exists"))
    return problems


# --- Real-codebase enforcement ---


def test_every_model_launch_command_and_sdk_import_is_registered_or_exempt() -> None:
    sites = scan_model_sites(PACKAGE, root=ROOT)
    assert check_sites(sites) == []
    assert len(sites) == len(MAPPED_SITES) + len(EXEMPTIONS)


def test_every_registry_use_is_covered_by_launch_and_command_sites() -> None:
    launch_uses = {
        uid
        for (kind, path, _fn, _idx, _tgt), uses in MAPPED_SITES.items()
        if kind == "launch" and path not in ("looper/agents/model_uses.py", "looper/agents/prompt_preview.py")
        for uid in uses
    }
    command_uses = {
        uid for (kind, *_), uses in MAPPED_SITES.items() if kind == "command" for uid in uses
    }
    assert launch_uses == REGISTRY_IDS
    assert command_uses == REGISTRY_IDS


# --- Positive & negative controls ---


def _scan_snippet(tmp_path: Path, filename: str, source: str) -> list[Site]:
    agents = tmp_path / "looper" / "agents"
    agents.mkdir(parents=True, exist_ok=True)
    (agents / filename).write_text(source, encoding="utf-8")
    return scan_model_sites(tmp_path / "looper", root=tmp_path)


def test_positive_control_registered_launch_and_decoys_pass(tmp_path: Path) -> None:
    _scan_snippet(
        tmp_path,
        "decoy.py",
        "# Launch(settings) and import anthropic in comments are ignored\n"
        "TEXT = 'import openai; runtime.run_command()'\n"
        "class Launch:\n    pass\n"
        "def unrelated():\n    return Launch()\n",
    )
    sites = _scan_snippet(
        tmp_path,
        "valid.py",
        "from looper.agents.agent_settings import AgentType, Launch\n"
        "def run_worker(s):\n"
        "    launch = Launch(s, role=AgentType.WORKER)\n"
        "    return launch.runtime.run_command('bin', launch=launch)\n"
        "def shadowed(Launch):\n"
        "    return Launch()\n"
        "def rebound_after_unrelated_call(s):\n"
        "    alias = object\n"
        "    alias()\n"
        "    alias = Launch\n"
        "    return alias\n",
    )
    assert [(s.kind, s.function, s.target, s.role_kind, s.static_roles) for s in sites] == [
        ("launch", "run_worker", "Launch", "static", ("WORKER",)),
        ("command", "run_worker", "run_command", "", ()),
    ]
    assert check_sites(
        sites,
        mapped={
            ("launch", "looper/agents/valid.py", "run_worker", 0, "Launch"): ("worker",),
            ("command", "looper/agents/valid.py", "run_worker", 0, "run_command"): ("worker",),
        },
        exemptions={},
    ) == []


@pytest.mark.parametrize(
    "source",
    [
        "from looper.agents.agent_settings import AgentType, Launch\ndef f(s):\n    return Launch(s, role=AgentType.WORKER)\n",
        "from looper.agents.agent_settings import Launch as L\ndef f(s):\n    return L(s)\n",
        "from looper.agents import agent_settings as cfg\ndef f(s):\n    return cfg.Launch(s)\n",
        "from . import agent_settings\ndef f(s):\n    ctor = agent_settings.Launch\n    return ctor(s)\n",
        "from . import agent_settings\ndef f(s):\n    return getattr(agent_settings, 'Launch')(s)\n",
        "def f(s):\n    from .agent_settings import *\n    return Launch(s)\n",
        "def f(s):\n    return L(s)\nfrom looper.agents.agent_settings import Launch as L\n",
        "def f(s):\n    return ctor(s)\nfrom looper.agents import agent_settings as cfg\nctor = cfg.Launch\n",
        "from looper.agents import agent_settings as cfg\ndef f(s):\n    alias = cfg.Launch\n    alias(s)\n    alias = cfg\n",
        "def f(s):\n    return ctor(s)\nfrom looper.agents import agent_settings as cfg\nctor = cfg.Launch\nctor = cfg\n",
        "from looper.agents import agent_settings as cfg\ndef f(s, flag):\n    if flag:\n        alias = cfg.Launch\n    else:\n        alias = cfg\n    return alias(s)\n",
    ],
    ids=[
        "direct",
        "aliased",
        "module-attr",
        "rebound",
        "getattr",
        "star-import",
        "late-module-import",
        "late-module-rebound",
        "rebound-after-call",
        "late-module-rebound-then-overwritten",
        "branch-rebound",
    ],
)
def test_negative_control_unregistered_launch_forms_fail(tmp_path: Path, source: str) -> None:
    sites = _scan_snippet(tmp_path, "rogue.py", source)
    assert [(v.code, v.key) for v in check_sites(sites, mapped={}, exemptions={})] == [
        ("unregistered_launch", ("launch", "looper/agents/rogue.py", "f", 0, "Launch")),
    ]


def test_negative_control_missing_or_mismatched_role_fails(tmp_path: Path) -> None:
    sites = _scan_snippet(
        tmp_path,
        "bad_roles.py",
        "from looper.agents import agent_settings as cfg\n"
        "from looper.agents.agent_settings import AgentType, Launch\n"
        "def omitted(s):\n    return Launch(s)\n"
        "def explicit_none(s):\n    return Launch(s, role=None)\n"
        "def wrong_role(s):\n    return Launch(s, role=cfg.AgentType.WORKER)\n",
    )
    problems = check_sites(
        sites,
        mapped={
            ("launch", "looper/agents/bad_roles.py", "omitted", 0, "Launch"): ("worker",),
            ("launch", "looper/agents/bad_roles.py", "explicit_none", 0, "Launch"): ("worker",),
            ("launch", "looper/agents/bad_roles.py", "wrong_role", 0, "Launch"): ("planner",),
        },
        exemptions={},
    )
    assert [(v.code, v.key[2]) for v in problems] == [
        ("missing_role", "omitted"),
        ("missing_role", "explicit_none"),
        ("role_mismatch", "wrong_role"),
    ]


def test_negative_control_unregistered_command_and_sdk_imports_fail(tmp_path: Path) -> None:
    sites = _scan_snippet(
        tmp_path,
        "rogue_all.py",
        "import anthropic\n"
        "from openai import AsyncOpenAI\n"
        "import importlib\n"
        "from importlib import import_module\n"
        "def f(rt):\n"
        "    importlib.import_module('anthropic')\n"
        "    import_module('openai.types')\n"
        "    fn = rt.run_command\n"
        "    getattr(rt, 'resident_command')\n"
        "    return fn, rt.consult_command('bin')\n",
    )
    assert [(v.code, v.key[4]) for v in check_sites(sites, mapped={}, exemptions={})] == [
        ("direct_sdk_import", "anthropic"),
        ("direct_sdk_import", "openai"),
        ("direct_sdk_import", "anthropic"),
        ("direct_sdk_import", "openai"),
        ("unregistered_command", "run_command"),
        ("unregistered_command", "resident_command"),
        ("unregistered_command", "consult_command"),
    ]


def test_negative_control_table_hygiene_fails() -> None:
    problems = check_sites(
        [],
        mapped={("launch", "looper/agents/gone.py", "fn", 0, "Launch"): ("not_a_real_use",)},
        exemptions={("sdk", "looper/agents/gone.py", "fn2", 0, "anthropic"): "   "},
    )
    assert {v.code for v in problems} == {
        "unknown_use_id",
        "empty_exemption_reason",
        "stale_mapping",
        "stale_exemption",
    }
