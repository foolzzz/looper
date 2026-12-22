"""RFC 0001 static check: every module under looper/ that references ``Launch``, every direct
``Launch(...)`` call or role-changing dataclass replacement, every runtime command-builder
reference, and every direct LLM SDK import maps to a registered model use in
``looper.agents.model_uses.REGISTRY`` or carries a reasoned exemption.

Complements ``tests/test_model_launch_ratchet.py`` (high-level seams) by guarding lower-level AST
boundaries directly without substring heuristics or scope/alias analysis:
1. Module-level ``Launch`` boundary: any module under ``looper/`` whose AST references ``Launch``
   (import, star import of ``agent_settings``, attribute ``x.Launch``, name ``Launch``,
   ``class Launch``, or ``getattr(..., "Launch")``) must either own registered/exempted
   ``Launch`` call sites, define the class, or be listed in ``TYPE_ONLY_LAUNCH_MODULES`` with a reason.
   In ``TYPE_ONLY_LAUNCH_MODULES``, ``from ... import Launch`` is allowed only in annotation-only
   positions (module top-level under ``from __future__ import annotations``, or direct statements
   inside top-level ``if TYPE_CHECKING:``); runtime-scope imports fail as
   ``runtime_launch_in_type_only_module``.
2. Direct-call-only discipline & role-changing replacement: even inside authorized modules,
   ``Launch`` may appear only as an unaliased ``from ... import Launch``, inside PEP 563 type
   annotations (with ``from __future__ import annotations``), as the ``class Launch`` definition
   in ``looper/agents/agent_settings.py``, or as a direct ``Launch(...)`` call target registered
   in ``MAPPED_SITES`` (with verified ``role``) or ``EXEMPTIONS``. Aliased imports, ``x.Launch``,
   ``from ...agent_settings import *``, ``getattr(..., "Launch")``, and non-call value uses of
   ``Launch`` are rejected as ``indirect_launch_reference``. Inside a module that references
   ``Launch``, any ``dataclasses.replace``, ``copy.replace``, bare/aliased ``replace``, or
   ``.__replace__`` call that sets ``role=...`` or unpacks ``**kwargs`` is scanned as a ``launch``
   site requiring registration and role verification; field-only updates that leave ``role``
   untouched stay allowed, and modules that do not reference ``Launch`` are not flagged.
3. Every ``RuntimeAdapter`` command-builder reference outside ``looper/agents/runtimes/`` maps to
   ``REGISTRY`` use id(s).
4. Every direct ``anthropic`` / ``openai`` SDK import under ``looper/`` is explicitly exempted
   (in-process API runtime adapters only).
"""

from __future__ import annotations

import ast
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import pytest

from looper.agents.agent_settings import AgentType
from looper.agents.model_uses import LAUNCH_ROLES, REGISTRY

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "looper"
LAUNCH_DEFINITION_MODULE = "looper/agents/agent_settings.py"

REGISTRY_BY_ID = {use.id: use for use in REGISTRY}
REGISTRY_IDS = frozenset(REGISTRY_BY_ID)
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
    "chat_router",
    "explorer",
    "memory_draft",
    "memory_retro",
    "outbound_check",
    "specialist_memory_distill",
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
    kind: str  # "launch" | "launch_ref" | "command" | "sdk"
    path: str
    function: str
    index: int
    target: str
    role_kind: str = ""  # "static" | "dynamic" | "none" | "missing" (direct launches only)
    static_roles: tuple[str, ...] = ()

    @property
    def key(self) -> SiteKey:
        return (self.kind, self.path, self.function, self.index, self.target)


@dataclass(frozen=True)
class ScanResult:
    sites: tuple[Site, ...]
    launch_modules: frozenset[str]
    runtime_launch_imports: tuple[Site, ...] = ()


@dataclass(frozen=True)
class Violation:
    code: str
    key: SiteKey
    detail: str


# Mapped lower-level Launch(...) calls and RuntimeAdapter command references -> REGISTRY use ids.
MAPPED_SITES: dict[SiteKey, tuple[str, ...]] = {
    ("launch", "looper/agents/advisor_profile.py", "incompatibilities_for", 0, "Launch"): ("advice_check", "advisor"),
    ("launch", "looper/agents/consult.py", "ConsultService._consult", 0, "Launch"): ("consult",),
    ("launch", "looper/agents/cost_guard.py", "_schedule_launch", 0, "Launch"): ("planner", "processor.extraction", "processor.subscription"),
    ("launch", "looper/agents/live_workers.py", "LiveWorkerPool._build_session", 0, "Launch"): WORKER_REVIEWER_IDS,
    ("launch", "looper/agents/model_uses.py", "_launch_stop", 0, "Launch"): PROCESSOR_AND_LEADS_IDS,
    ("launch", "looper/agents/model_uses.py", "_launch_stop", 1, "Launch"): SPAWN_AND_EXPLORER_IDS,
    ("launch", "looper/agents/outbound_hook.py", "managers_without_hook", 0, "Launch"): ("manager",),
    ("launch", "looper/agents/processor.py", "_launch", 0, "Launch"): (*PROCESSOR_AND_LEADS_IDS, "processor.profile_check"),
    ("launch", "looper/agents/prompt_preview.py", "preview", 0, "Launch"): ("prompt_preview",),
    ("launch", "looper/agents/spawn.py", "run_child", 0, "Launch"): SPAWN_AND_EXPLORER_IDS,
    ("launch", "looper/agents/subagents.py", "SpawnService._admit", 0, "Launch"): ("explorer",),
    ("launch", "looper/agents/subagents.py", "SpawnService._run", 0, "Launch"): ("explorer",),
    ("launch", "looper/agents/subagents.py", "SpawnService._resume_kept", 0, "Launch"): ("explorer",),
    ("launch", "looper/agents/tiers/background_side_run.py", "run_turn", 0, "Launch"): ("manager.background",),
    ("launch", "looper/agents/tiers/gate_side_run.py", "ask_gate", 0, "Launch"): ("gate",),
    ("launch", "looper/agents/tiers/manager.py", "ManagerAgent._prepare_turn", 0, "Launch"): MANAGER_IDS,
    ("launch", "looper/agents/tiers/manager.py", "ManagerAgent.prime_session_warm_standby", 0, "Launch"): ("manager",),
    ("launch", "looper/agents/tiers/manager.py", "ManagerAgent._record_new_session", 0, "Launch"): ("manager",),
    ("launch", "looper/agents/tiers/manager.py", "ManagerAgent._record_profile_choice", 0, "Launch"): ("manager",),
    ("launch", "looper/agents/tiers/planner.py", "PlannerAgent._run_turn", 0, "Launch"): ("gate", "planner"),
    ("launch", "looper/agents/tiers/planner_budget.py", "_launch", 0, "Launch"): ("planner", "reviewer", "worker"),
    ("launch", "looper/agents/tiers/task_manager.py", "TaskManagerAgent._prepare.configure", 0, "Launch"): ("task_manager",),
    ("launch", "looper/agents/tiers/task_manager.py", "TaskManagerAgent._configure_hosted", 0, "Launch"): ("task_manager",),
    ("launch", "looper/agents/tiers/worker.py", "WorkerPool.adopt_dir", 0, "Launch"): WORKER_REVIEWER_IDS,
    ("launch", "looper/agents/tiers/worker.py", "WorkerPool._prepare", 0, "Launch"): WORKER_REVIEWER_IDS,
    ("launch", "looper/agents/tiers/worker.py", "WorkerPool._prepare", 1, "Launch"): WORKER_REVIEWER_IDS,
    ("command", "looper/agents/consult.py", "ConsultService._consult", 0, "consult_command"): ("consult",),
    ("command", "looper/agents/processor.py", "_run_once", 0, "run_command"): PROCESSOR_AND_LEADS_IDS,
    ("command", "looper/agents/spawn.py", "run_child", 0, "run_command"): SPAWN_AND_EXPLORER_IDS,
    ("command", "looper/agents/tiers/background_side_run.py", "run_turn", 0, "resident_command"): ("manager.background",),
    ("command", "looper/agents/tiers/manager.py", "ManagerAgent._claude_command", 0, "resident_command"): MANAGER_IDS,
    ("command", "looper/agents/tiers/manager.py", "ManagerAgent._claude_command", 1, "resident_command"): MANAGER_IDS,
    ("command", "looper/agents/tiers/planner.py", "PlannerAgent._claude_command", 0, "resident_command"): ("gate", "planner"),
    ("command", "looper/agents/tiers/task_manager.py", "TaskManagerAgent._prepare.command_for", 0, "resident_command"): ("task_manager",),
    ("command", "looper/agents/tiers/task_manager.py", "TaskManagerAgent._prepare.command_for", 0, "operator_resident_command"): ("task_manager",),
    ("command", "looper/agents/tiers/task_manager.py", "TaskManagerAgent._prepare.command_for", 1, "resident_command"): ("task_manager",),
    ("command", "looper/agents/tiers/worker.py", "WorkerPool._prepare", 0, "steer_command"): WORKER_REVIEWER_IDS,
    ("command", "looper/agents/tiers/worker.py", "WorkerPool._prepare", 0, "run_command"): WORKER_REVIEWER_IDS,
}

# Explicit per-site exemption table. Every entry must carry a concrete, non-empty reason.
EXEMPTIONS: dict[SiteKey, str] = {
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

_RUNTIME_TYPE_ONLY_REASON = (
    "Runtime adapter interface/implementation; references Launch only in PEP 563 type annotations and never constructs it."
)
_HELPER_TYPE_ONLY_REASON = (
    "Helper module accepting an already-constructed Launch; references Launch only in PEP 563 type annotations."
)

# Modules that reference Launch exclusively in PEP 563 type annotations (never construct or alias it).
TYPE_ONLY_LAUNCH_MODULES: dict[str, str] = {
    "looper/agents/claude_cli.py": _HELPER_TYPE_ONLY_REASON,
    "looper/agents/manager_shell_sandbox.py": _HELPER_TYPE_ONLY_REASON,
    "looper/agents/mode_selection.py": _HELPER_TYPE_ONLY_REASON,
    "looper/agents/runtimes/__init__.py": _RUNTIME_TYPE_ONLY_REASON,
    "looper/agents/runtimes/acp.py": _RUNTIME_TYPE_ONLY_REASON,
    "looper/agents/runtimes/agy.py": _RUNTIME_TYPE_ONLY_REASON,
    "looper/agents/runtimes/api/adapter.py": _RUNTIME_TYPE_ONLY_REASON,
    "looper/agents/runtimes/claude_code.py": _RUNTIME_TYPE_ONLY_REASON,
    "looper/agents/runtimes/coco.py": _RUNTIME_TYPE_ONLY_REASON,
    "looper/agents/runtimes/codex.py": _RUNTIME_TYPE_ONLY_REASON,
    "looper/agents/runtimes/cursor_agent.py": _RUNTIME_TYPE_ONLY_REASON,
    "looper/agents/runtimes/dsh.py": _RUNTIME_TYPE_ONLY_REASON,
    "looper/agents/runtimes/dsh_acp.py": _RUNTIME_TYPE_ONLY_REASON,
    "looper/agents/runtimes/dsh_runner.py": _RUNTIME_TYPE_ONLY_REASON,
    "looper/agents/runtimes/dsh_sdk/worker.py": _RUNTIME_TYPE_ONLY_REASON,
    "looper/agents/runtimes/grok.py": _RUNTIME_TYPE_ONLY_REASON,
    "looper/agents/runtimes/omp.py": _RUNTIME_TYPE_ONLY_REASON,
    "looper/agents/runtimes/pi.py": _RUNTIME_TYPE_ONLY_REASON,
    "looper/agents/runtimes/pi_runner.py": _RUNTIME_TYPE_ONLY_REASON,
    "looper/agents/session_switch.py": _HELPER_TYPE_ONLY_REASON,
    "looper/agents/single_run.py": _HELPER_TYPE_ONLY_REASON,
    "looper/agents/task_manager_safety.py": _HELPER_TYPE_ONLY_REASON,
    "looper/agents/tiers/manager_budget.py": _HELPER_TYPE_ONLY_REASON,
    "looper/agents/tiers/manager_session.py": _HELPER_TYPE_ONLY_REASON,
    "looper/agents/worker_confinement.py": _HELPER_TYPE_ONLY_REASON,
}


def _has_future_annotations(tree: ast.Module) -> bool:
    for idx, stmt in enumerate(tree.body):
        if idx == 0 and isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
            continue
        if isinstance(stmt, ast.ImportFrom) and stmt.module == "__future__":
            if any(alias.name == "annotations" for alias in stmt.names):
                return True
            continue
        break
    return False


def _getattr_literal(node: ast.Call) -> str | None:
    func = node.func
    is_getattr = (
        (isinstance(func, ast.Name) and func.id == "getattr")
        or (isinstance(func, ast.Attribute) and func.attr == "getattr")
    )
    if (
        is_getattr
        and len(node.args) >= 2
        and isinstance(node.args[1], ast.Constant)
        and isinstance(node.args[1].value, str)
    ):
        return node.args[1].value
    return None


def _agent_type_member(node: ast.AST) -> str | None:
    if isinstance(node, ast.Attribute):
        owner = node.value
        if (isinstance(owner, ast.Name) and owner.id == "AgentType") or (
            isinstance(owner, ast.Attribute) and owner.attr == "AgentType"
        ):
            return node.attr
    return None


def _classify_role(node: ast.AST | None) -> tuple[str, tuple[str, ...]]:
    if node is None:
        return ("missing", ())
    if isinstance(node, ast.Constant) and node.value is None:
        return ("none", ())
    if (member := _agent_type_member(node)) is not None:
        return ("static", (member,))
    if isinstance(node, ast.IfExp):
        left = _agent_type_member(node.body)
        right = _agent_type_member(node.orelse)
        if left is not None and right is not None:
            return ("static", tuple(sorted({left, right})))
    return ("dynamic", ())


def _is_type_checking_guard(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute)
        and isinstance(test.value, ast.Name)
        and test.value.id == "typing"
        and test.attr == "TYPE_CHECKING"
    )


def _annotation_only_import_ids(tree: ast.Module, *, has_future_annotations: bool) -> frozenset[int]:
    allowed: set[int] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom) and has_future_annotations:
            allowed.add(id(stmt))
        elif isinstance(stmt, ast.If) and _is_type_checking_guard(stmt.test):
            for sub in stmt.body:
                if isinstance(sub, ast.ImportFrom):
                    allowed.add(id(sub))
    return frozenset(allowed)


def _replace_aliases(tree: ast.Module) -> frozenset[str]:
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in ("dataclasses", "copy"):
            for alias in node.names:
                if alias.name == "replace" and alias.asname:
                    aliases.add(alias.asname)
    return frozenset(aliases)


def _replace_target(node: ast.Call, replace_aliases: frozenset[str]) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        if func.id == "replace" or func.id in replace_aliases:
            return "replace"
        if func.id == "__replace__":
            return "__replace__"
    elif isinstance(func, ast.Attribute):
        if func.attr == "replace":
            return "replace"
        if func.attr == "__replace__":
            return "__replace__"
    return None


class _SiteScanner(ast.NodeVisitor):
    """Module-granularity and direct-call AST scanner without scope or alias analysis."""

    def __init__(
        self,
        rel_path: str,
        *,
        has_future_annotations: bool,
        annotation_only_imports: frozenset[int],
        replace_aliases: frozenset[str],
    ) -> None:
        parts = Path(rel_path).parts
        self._rel_path = rel_path
        self._package = ".".join(parts[:-1])
        self._is_agent_settings = parts == ("looper", "agents", "agent_settings.py")
        self._is_runtimes = parts[:3] == ("looper", "agents", "runtimes")
        self._has_future_annotations = has_future_annotations
        self._annotation_only_imports = annotation_only_imports
        self._replace_aliases = replace_aliases
        self._functions: list[str] = []
        self._counts: dict[tuple[str, str, str], int] = {}
        self._sites: list[tuple[bool, Site]] = []
        self.references_launch = False
        self.sites: list[Site] = []
        self.runtime_launch_imports: list[Site] = []

    def _qual(self) -> str:
        return ".".join(self._functions) if self._functions else "<module>"

    def _next_site(
        self,
        kind: str,
        qual: str,
        target: str,
        *,
        role_kind: str = "",
        static_roles: tuple[str, ...] = (),
    ) -> Site:
        index = self._counts.get((kind, qual, target), 0)
        self._counts[(kind, qual, target)] = index + 1
        return Site(kind, self._rel_path, qual, index, target, role_kind, static_roles)

    def _record(
        self,
        kind: str,
        target: str,
        *,
        role_kind: str = "",
        static_roles: tuple[str, ...] = (),
        requires_launch_ref: bool = False,
    ) -> None:
        self._sites.append(
            (
                requires_launch_ref,
                self._next_site(kind, self._qual(), target, role_kind=role_kind, static_roles=static_roles),
            )
        )

    def _record_runtime_import(self, target: str) -> None:
        self.runtime_launch_imports.append(self._next_site("launch_import", self._qual(), target))

    def finalize(self) -> None:
        self.sites = [
            site
            for requires_launch_ref, site in self._sites
            if not requires_launch_ref or self.references_launch
        ]

    def _resolve_module(self, module: str | None, level: int) -> str | None:
        if level == 0:
            return module
        parts = self._package.split(".")
        if level - 1 > len(parts):
            return None
        if level > 1:
            parts = parts[: len(parts) - (level - 1)]
        if module:
            parts.extend(module.split("."))
        return ".".join(part for part in parts if part)

    def _visit_annotation(self, node: ast.AST | None) -> None:
        if node is None:
            return
        if not self._has_future_annotations:
            self.visit(node)
            return
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name) and sub.id == "Launch":
                self.references_launch = True
            elif isinstance(sub, ast.Attribute) and sub.attr == "Launch":
                self.references_launch = True
                self._record("launch_ref", "attribute")
            elif isinstance(sub, ast.Call) and _getattr_literal(sub) == "Launch":
                self.references_launch = True
                self._record("launch_ref", "getattr")

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            top = alias.name.split(".", 1)[0]
            if top in DIRECT_SDK_PACKAGES:
                self._record("sdk", top)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = self._resolve_module(node.module, node.level or 0)
        if module is not None and (node.level or 0) == 0:
            top = module.split(".", 1)[0]
            if top in DIRECT_SDK_PACKAGES:
                self._record("sdk", top)
        for alias in node.names:
            if alias.name == "Launch":
                self.references_launch = True
                if alias.asname is not None:
                    self._record("launch_ref", "import_alias")
                if id(node) not in self._annotation_only_imports:
                    self._record_runtime_import("Launch")
            elif alias.name == "*" and module == "looper.agents.agent_settings":
                self.references_launch = True
                self._record("launch_ref", "star_import")

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for expr in (*node.decorator_list, *node.bases):
            self.visit(expr)
        for kw in node.keywords:
            self.visit(kw.value)
        if node.name == "Launch":
            self.references_launch = True
            if not self._is_agent_settings:
                self._record("launch_ref", "class_def")
        self._functions.append(node.name)
        for stmt in node.body:
            self.visit(stmt)
        self._functions.pop()

    def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for expr in (*node.decorator_list, *node.args.defaults):
            self.visit(expr)
        for expr in node.args.kw_defaults:
            if expr is not None:
                self.visit(expr)
        for arg in (
            *node.args.posonlyargs,
            *node.args.args,
            *node.args.kwonlyargs,
            *(a for a in (node.args.vararg, node.args.kwarg) if a is not None),
        ):
            self._visit_annotation(arg.annotation)
        self._visit_annotation(node.returns)
        if node.name == "Launch":
            self.references_launch = True
            self._record("launch_ref", "func_def")
        self._functions.append(node.name)
        for stmt in node.body:
            self.visit(stmt)
        self._functions.pop()

    visit_FunctionDef = _visit_func
    visit_AsyncFunctionDef = _visit_func

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self.visit(node.target)
        self._visit_annotation(node.annotation)
        if node.value is not None:
            self.visit(node.value)

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Name) and node.func.id == "Launch":
            self.references_launch = True
            role_node = next((kw.value for kw in node.keywords if kw.arg == "role"), None)
            if role_node is None and len(node.args) >= 4:
                role_node = node.args[3]
            role_kind, static_roles = _classify_role(role_node)
            self._record("launch", "Launch", role_kind=role_kind, static_roles=static_roles)
            for arg in node.args:
                self.visit(arg)
            for kw in node.keywords:
                self.visit(kw.value)
            return
        replace_target = _replace_target(node, self._replace_aliases)
        if replace_target is not None:
            role_node = next((kw.value for kw in node.keywords if kw.arg == "role"), None)
            if role_node is not None:
                role_kind, static_roles = _classify_role(role_node)
                self._record(
                    "launch",
                    replace_target,
                    role_kind=role_kind,
                    static_roles=static_roles,
                    requires_launch_ref=True,
                )
            elif any(kw.arg is None for kw in node.keywords):
                self._record(
                    "launch",
                    replace_target,
                    role_kind="missing",
                    requires_launch_ref=True,
                )
        attr_name = _getattr_literal(node)
        if attr_name == "Launch":
            self.references_launch = True
            self._record("launch_ref", "getattr")
        elif not self._is_runtimes and attr_name in COMMAND_METHODS:
            self._record("command", attr_name)
        elif (
            node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and (
                (isinstance(node.func, ast.Name) and node.func.id == "import_module")
                or (isinstance(node.func, ast.Attribute) and node.func.attr == "import_module")
            )
        ):
            top = node.args[0].value.split(".", 1)[0]
            if top in DIRECT_SDK_PACKAGES:
                self._record("sdk", top)
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr == "Launch":
            self.references_launch = True
            self._record("launch_ref", "attribute")
        elif not self._is_runtimes and node.attr in COMMAND_METHODS:
            self._record("command", node.attr)
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if node.id == "Launch":
            self.references_launch = True
            self._record("launch_ref", "name")


def scan_model_sites(package: Path, *, root: Path) -> ScanResult:
    """Scan ``package`` for Launch references/calls, runtime command refs, and direct LLM SDK imports."""
    sites: list[Site] = []
    launch_modules: set[str] = set()
    runtime_launch_imports: list[Site] = []
    for path in sorted(package.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(root).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        has_future = _has_future_annotations(tree)
        scanner = _SiteScanner(
            rel,
            has_future_annotations=has_future,
            annotation_only_imports=_annotation_only_import_ids(tree, has_future_annotations=has_future),
            replace_aliases=_replace_aliases(tree),
        )
        scanner.visit(tree)
        scanner.finalize()
        sites.extend(scanner.sites)
        runtime_launch_imports.extend(scanner.runtime_launch_imports)
        if scanner.references_launch:
            launch_modules.add(rel)
    return ScanResult(
        sites=tuple(sites),
        launch_modules=frozenset(launch_modules),
        runtime_launch_imports=tuple(runtime_launch_imports),
    )


def check_sites(
    scan: ScanResult,
    *,
    mapped: Mapping[SiteKey, tuple[str, ...]] = MAPPED_SITES,
    exemptions: Mapping[SiteKey, str] = EXEMPTIONS,
    type_only_modules: Mapping[str, str] = TYPE_ONLY_LAUNCH_MODULES,
) -> list[Violation]:
    """Return every RFC 0001 static violation as a typed Violation."""
    problems: list[Violation] = []

    for key, uses in mapped.items():
        if not uses:
            problems.append(Violation("empty_mapping", key, "at least one REGISTRY use id is required"))
        unknown = sorted(set(uses) - LAUNCH_ROLES.keys())
        if unknown:
            problems.append(Violation("unknown_use_id", key, f"unknown REGISTRY use id(s): {', '.join(unknown)}"))
        if key in exemptions:
            problems.append(Violation("duplicate_mapping", key, "listed in both MAPPED_SITES and EXEMPTIONS"))
    for key, reason in exemptions.items():
        if not reason or not reason.strip():
            problems.append(Violation("empty_exemption_reason", key, "exemption requires a non-empty reason"))

    call_site_launch_modules = {
        path for (kind, path, *_) in (*mapped, *exemptions) if kind == "launch"
    }
    for path, reason in type_only_modules.items():
        key: SiteKey = ("module", path, "<module>", 0, "Launch")
        if not reason or not reason.strip():
            problems.append(Violation("empty_exemption_reason", key, "type-only module exemption requires a non-empty reason"))
        if path in call_site_launch_modules:
            problems.append(Violation("duplicate_mapping", key, "listed in both call-site Launch tables and TYPE_ONLY_LAUNCH_MODULES"))

    authorized_launch_modules = call_site_launch_modules | set(type_only_modules) | {LAUNCH_DEFINITION_MODULE}
    for path in sorted(scan.launch_modules - authorized_launch_modules):
        problems.append(
            Violation(
                "unregistered_launch_module",
                ("module", path, "<module>", 0, "Launch"),
                "module references Launch without registered launch sites or type-only exemption",
            )
        )

    for site in scan.runtime_launch_imports:
        if site.path in type_only_modules:
            problems.append(
                Violation(
                    "runtime_launch_in_type_only_module",
                    site.key,
                    "runtime Launch import is not allowed in a type-only exempted module",
                )
            )

    seen = {site.key for site in scan.sites}
    for site in scan.sites:
        if site.key in exemptions:
            continue
        if site.kind == "launch_ref":
            problems.append(
                Violation(
                    "indirect_launch_reference",
                    site.key,
                    f"indirect or aliased Launch reference ({site.target}); use direct Launch(...) calls only",
                )
            )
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
        mapped_roles = {role for use in mapped[site.key] for role in LAUNCH_ROLES.get(use, ())}
        if site.role_kind in ("missing", "none") and not (site.role_kind == "none" and None in mapped_roles):
            problems.append(Violation("missing_role", site.key, "Launch(...) omits role or passes role=None"))
            continue
        if site.role_kind == "static":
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
    for path in sorted(set(type_only_modules) - scan.launch_modules):
        problems.append(
            Violation(
                "stale_exemption",
                ("module", path, "<module>", 0, "Launch"),
                "type-only exempted module no longer references Launch",
            )
        )
    return problems


# --- Real-codebase enforcement ---


def test_every_model_launch_command_and_sdk_import_is_registered_or_exempt() -> None:
    scan = scan_model_sites(PACKAGE, root=ROOT)
    assert check_sites(scan) == []
    assert len(scan.sites) == len(MAPPED_SITES) + len(EXEMPTIONS)
    expected_modules = {
        path for (kind, path, *_) in (*MAPPED_SITES, *EXEMPTIONS) if kind == "launch"
    } | set(TYPE_ONLY_LAUNCH_MODULES) | {LAUNCH_DEFINITION_MODULE}
    assert scan.launch_modules == expected_modules


def test_every_registry_use_is_covered_by_launch_and_command_sites() -> None:
    from looper.agents.model_uses import Follows

    catalog_bound = frozenset(use.id for use in REGISTRY if use.follows is Follows.ACTIVE_PROFILE_CATALOG)
    assert catalog_bound == frozenset({"background_model"})
    expected = REGISTRY_IDS - catalog_bound
    launch_uses = {
        uid
        for (kind, path, _fn, _idx, _tgt), uses in MAPPED_SITES.items()
        if kind == "launch" and path not in ("looper/agents/model_uses.py", "looper/agents/prompt_preview.py")
        for uid in uses
    }
    command_uses = {
        uid for (kind, *_), uses in MAPPED_SITES.items() if kind == "command" for uid in uses
    }
    assert launch_uses & REGISTRY_IDS == expected
    assert command_uses == expected


# --- Positive & negative controls ---


def _scan_snippet(tmp_path: Path, filename: str, source: str) -> ScanResult:
    agents = tmp_path / "looper" / "agents"
    agents.mkdir(parents=True, exist_ok=True)
    (agents / filename).write_text(source, encoding="utf-8")
    return scan_model_sites(tmp_path / "looper", root=tmp_path)


def test_positive_control_registered_launch_type_only_and_decoys_pass(tmp_path: Path) -> None:
    _scan_snippet(
        tmp_path,
        "decoy.py",
        "# Launch(settings) and import anthropic in comments are ignored\n"
        "from dataclasses import replace\n"
        "TEXT = 'import openai; runtime.run_command(); cfg.Launch'\n"
        "def unrelated(obj, changes):\n"
        "    return replace(obj, **changes)\n",
    )
    _scan_snippet(
        tmp_path,
        "typed_helper.py",
        "from __future__ import annotations\n"
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    from looper.agents.agent_settings import Launch\n"
        "def inspect(launch: Launch) -> Launch:\n"
        "    return launch\n",
    )
    _scan_snippet(
        tmp_path,
        "typed_top_level.py",
        "from __future__ import annotations\n"
        "import dataclasses\n"
        "from looper.agents.agent_settings import Launch\n"
        "def attach_sandbox(launch: Launch, box) -> Launch:\n"
        "    return dataclasses.replace(launch, shell_sandbox=box)\n",
    )
    scan = _scan_snippet(
        tmp_path,
        "valid.py",
        "from __future__ import annotations\n"
        "import dataclasses\n"
        "from looper.agents.agent_settings import AgentType, Launch\n"
        "def run_worker(s) -> Launch:\n"
        "    launch: Launch = Launch(s, role=AgentType.WORKER)\n"
        "    launch.runtime.run_command('bin', launch=launch)\n"
        "    return launch\n"
        "def retarget_worker(launch: Launch) -> Launch:\n"
        "    return dataclasses.replace(launch, role=AgentType.WORKER)\n"
        "def lazy_worker(s) -> Launch:\n"
        "    from .agent_settings import Launch\n"
        "    return Launch(s, role=AgentType.WORKER)\n",
    )
    assert [(s.kind, s.function, s.target, s.role_kind, s.static_roles) for s in scan.sites] == [
        ("launch", "run_worker", "Launch", "static", ("WORKER",)),
        ("command", "run_worker", "run_command", "", ()),
        ("launch", "retarget_worker", "replace", "static", ("WORKER",)),
        ("launch", "lazy_worker", "Launch", "static", ("WORKER",)),
    ]
    assert scan.launch_modules == frozenset({
        "looper/agents/typed_helper.py",
        "looper/agents/typed_top_level.py",
        "looper/agents/valid.py",
    })
    assert check_sites(
        scan,
        mapped={
            ("launch", "looper/agents/valid.py", "run_worker", 0, "Launch"): ("worker",),
            ("command", "looper/agents/valid.py", "run_worker", 0, "run_command"): ("worker",),
            ("launch", "looper/agents/valid.py", "retarget_worker", 0, "replace"): ("worker",),
            ("launch", "looper/agents/valid.py", "lazy_worker", 0, "Launch"): ("worker",),
        },
        exemptions={},
        type_only_modules={
            "looper/agents/typed_helper.py": "Type annotations only.",
            "looper/agents/typed_top_level.py": "Type annotations and field-only replace.",
        },
    ) == []


@pytest.mark.parametrize(
    "source",
    [
        "from looper.agents.agent_settings import AgentType, Launch\ndef f(s):\n    return Launch(s, role=AgentType.WORKER)\n",
        "from looper.agents.agent_settings import Launch as L\ndef f(s):\n    return L(s)\n",
        "from looper.agents import agent_settings as cfg\ndef f(s):\n    return cfg.Launch(s)\n",
        "from . import agent_settings\ndef f(s):\n    ctor = agent_settings.Launch\n    return ctor(s)\n",
        "from . import agent_settings\ndef f(s):\n    return getattr(agent_settings, 'Launch')(s)\n",
        "from .agent_settings import *\ndef f(s):\n    return Launch(s)\n",
        "def f(s):\n    return L(s)\nfrom looper.agents.agent_settings import Launch as L\n",
        "def f(s):\n    return ctor(s)\nfrom looper.agents import agent_settings as cfg\nctor = cfg.Launch\n",
        "from looper.agents import agent_settings as cfg\ndef f(s):\n    alias = cfg.Launch\n    alias(s)\n    alias = cfg\n",
        "def f(s):\n    return ctor(s)\nfrom looper.agents import agent_settings as cfg\nctor = cfg.Launch\nctor = cfg\n",
        "from looper.agents import agent_settings as cfg\ndef f(s, flag):\n    if flag:\n        alias = cfg.Launch\n    else:\n        alias = cfg\n    return alias(s)\n",
        "from looper.agents import agent_settings as cfg\ndef f(s):\n    alias = object\n    alias(s)\n    alias = cfg.Launch\n",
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
        "bound-after-call",
    ],
)
def test_negative_control_unregistered_launch_forms_fail(tmp_path: Path, source: str) -> None:
    compile(source, "rogue.py", "exec")
    scan = _scan_snippet(tmp_path, "rogue.py", source)
    problems = check_sites(scan, mapped={}, exemptions={}, type_only_modules={})
    codes = {v.code for v in problems}
    assert "unregistered_launch_module" in codes
    assert codes & {"unregistered_launch", "indirect_launch_reference"}


@pytest.mark.parametrize(
    "source",
    [
        "from looper.agents import agent_settings as cfg\n"
        "alias = cfg.Launch\n"
        "class C:\n"
        "    if flag:\n"
        "        alias = cfg\n"
        "    alias(s)\n",
        "from looper.agents import agent_settings as cfg\n"
        "def f(s):\n"
        "    alias = object\n"
        "    for _ in range(2):\n"
        "        alias(s)\n"
        "        alias = cfg.Launch\n",
        "from looper.agents import agent_settings as cfg\n"
        "def f(s, cond):\n"
        "    alias = object\n"
        "    while cond():\n"
        "        alias(s)\n"
        "        alias = cfg.Launch\n",
        "from looper.agents import agent_settings as cfg\n"
        "def f(s, maybe_fail):\n"
        "    alias = object\n"
        "    try:\n"
        "        alias = cfg.Launch\n"
        "        maybe_fail()\n"
        "        alias = object\n"
        "    except RuntimeError:\n"
        "        alias(s)\n",
        "from looper.agents import agent_settings as cfg\n"
        "def f(s, suppress, maybe_fail):\n"
        "    alias = object\n"
        "    with suppress():\n"
        "        alias = cfg.Launch\n"
        "        maybe_fail()\n"
        "        alias = object\n"
        "    alias(s)\n",
        "from looper.agents import agent_settings as cfg\n"
        "def f(s, value):\n"
        "    alias = object\n"
        "    match value:\n"
        "        case _ if (alias := cfg.Launch) and False:\n"
        "            pass\n"
        "        case _:\n"
        "            alias(s)\n",
    ],
    ids=[
        "if-class-branch-fallthrough",
        "for-back-edge",
        "while-back-edge",
        "try-except-intermediate",
        "with-suppressed-intermediate",
        "match-guard-fallthrough",
    ],
)
def test_negative_control_may_alias_control_flow_paths_fail(tmp_path: Path, source: str) -> None:
    compile(source, "rogue_cf.py", "exec")
    scan = _scan_snippet(tmp_path, "rogue_cf.py", source)
    problems = check_sites(scan, mapped={}, exemptions={}, type_only_modules={})
    codes = {v.code for v in problems}
    assert "unregistered_launch_module" in codes
    assert "indirect_launch_reference" in codes


@pytest.mark.parametrize(
    "source",
    [
        "from looper.agents import agent_settings as cfg\n"
        "alias = object\n"
        "def f(s):\n"
        "    return alias(s)\n"
        "def bind():\n"
        "    global alias\n"
        "    alias = cfg.Launch\n",
        "from looper.agents import agent_settings as cfg\n"
        "def outer(s):\n"
        "    alias = object\n"
        "    def f():\n"
        "        return alias(s)\n"
        "    def bind():\n"
        "        nonlocal alias\n"
        "        alias = cfg.Launch\n"
        "    bind()\n"
        "    return f()\n",
        "from looper.agents import agent_settings as cfg\n"
        "def f(s):\n"
        "    return alias(s)\n"
        "[(alias := candidate) for candidate in (cfg.Launch,)]\n",
        "from looper.agents import agent_settings as cfg\n"
        "def f(s):\n"
        "    return [cfg.Launch][0](s)\n",
        "from looper.agents import agent_settings as cfg\n"
        "def get_ctor():\n"
        "    return cfg.Launch\n"
        "def f(s):\n"
        "    return get_ctor()(s)\n",
        "from functools import partial\n"
        "from looper.agents.agent_settings import Launch\n"
        "def f(s):\n"
        "    return partial(Launch, s)()\n",
    ],
    ids=[
        "global-late-rebind",
        "nonlocal-sibling-rebind",
        "comprehension-walrus",
        "container-dispatch",
        "return-value-factory",
        "higher-order-partial",
    ],
)
def test_negative_control_cross_scope_and_indirect_forms_fail(tmp_path: Path, source: str) -> None:
    compile(source, "rogue_scope.py", "exec")
    scan = _scan_snippet(tmp_path, "rogue_scope.py", source)
    problems = check_sites(scan, mapped={}, exemptions={}, type_only_modules={})
    codes = {v.code for v in problems}
    assert "unregistered_launch_module" in codes
    assert "indirect_launch_reference" in codes


def test_negative_control_unregistered_module_level_import_only_fails(tmp_path: Path) -> None:
    scan = _scan_snippet(
        tmp_path,
        "import_only.py",
        "from __future__ import annotations\n"
        "from looper.agents.agent_settings import Launch\n"
        "def take(launch: Launch) -> Launch:\n"
        "    return launch\n",
    )
    problems = check_sites(scan, mapped={}, exemptions={}, type_only_modules={})
    assert [(v.code, v.key) for v in problems] == [
        ("unregistered_launch_module", ("module", "looper/agents/import_only.py", "<module>", 0, "Launch")),
    ]


@pytest.mark.parametrize(
    ("source", "expected_target"),
    [
        (
            "from __future__ import annotations\n"
            "from looper.agents.agent_settings import AgentType, Launch\n"
            "def ok(s):\n    return Launch(s, role=AgentType.WORKER)\n"
            "def sneak(s):\n    alias = Launch\n    return alias(s)\n",
            "name",
        ),
        (
            "from __future__ import annotations\n"
            "from looper.agents.agent_settings import AgentType, Launch\n"
            "from looper.agents.agent_settings import Launch as L\n"
            "def ok(s):\n    return Launch(s, role=AgentType.WORKER)\n"
            "def sneak(s):\n    return L(s)\n",
            "import_alias",
        ),
        (
            "from __future__ import annotations\n"
            "from looper.agents.agent_settings import AgentType, Launch\n"
            "from . import agent_settings as cfg\n"
            "def ok(s):\n    return Launch(s, role=AgentType.WORKER)\n"
            "def sneak(s):\n    return getattr(cfg, 'Launch')(s)\n",
            "getattr",
        ),
        (
            "from __future__ import annotations\n"
            "from looper.agents.agent_settings import AgentType, Launch\n"
            "from .agent_settings import *\n"
            "def ok(s):\n    return Launch(s, role=AgentType.WORKER)\n",
            "star_import",
        ),
    ],
    ids=["value-alias", "import-alias", "getattr-literal", "star-import"],
)
def test_negative_control_indirect_launch_inside_registered_module_fails(
    tmp_path: Path, source: str, expected_target: str
) -> None:
    compile(source, "registered.py", "exec")
    scan = _scan_snippet(tmp_path, "registered.py", source)
    problems = check_sites(
        scan,
        mapped={("launch", "looper/agents/registered.py", "ok", 0, "Launch"): ("worker",)},
        exemptions={},
        type_only_modules={},
    )
    assert [(v.code, v.key[4]) for v in problems] == [("indirect_launch_reference", expected_target)]


def test_negative_control_type_only_module_rejects_runtime_and_non_pep563_launch(tmp_path: Path) -> None:
    non_future = _scan_snippet(
        tmp_path,
        "no_future.py",
        "from looper.agents.agent_settings import Launch\n"
        "def f(launch: Launch) -> Launch:\n"
        "    return launch\n",
    )
    problems = check_sites(
        non_future,
        mapped={},
        exemptions={},
        type_only_modules={"looper/agents/no_future.py": "Claimed type-only without future annotations."},
    )
    assert [v.code for v in problems] == [
        "runtime_launch_in_type_only_module",
        "indirect_launch_reference",
        "indirect_launch_reference",
    ]

    rogue_call = _scan_snippet(
        tmp_path,
        "typed_sneak.py",
        "from __future__ import annotations\n"
        "from looper.agents.agent_settings import AgentType, Launch\n"
        "def f(s) -> Launch:\n"
        "    return Launch(s, role=AgentType.WORKER)\n",
    )
    problems_call = check_sites(
        rogue_call,
        mapped={},
        exemptions={},
        type_only_modules={
            "looper/agents/no_future.py": "Claimed type-only.",
            "looper/agents/typed_sneak.py": "Claimed type-only.",
        },
    )
    assert ("unregistered_launch", "typed_sneak.py") in [
        (v.code, Path(v.key[1]).name) for v in problems_call
    ]


@pytest.mark.parametrize(
    ("source", "expected_function"),
    [
        (
            "from __future__ import annotations\n"
            "def f():\n"
            "    from .agent_settings import Launch\n"
            "    return None\n",
            "f",
        ),
        (
            "from __future__ import annotations\n"
            "async def f():\n"
            "    from .agent_settings import Launch\n"
            "    return None\n",
            "f",
        ),
        (
            "from __future__ import annotations\n"
            "class C:\n"
            "    def m(self):\n"
            "        from .agent_settings import Launch\n",
            "C.m",
        ),
        (
            "from __future__ import annotations\n"
            "class C:\n"
            "    from .agent_settings import Launch\n",
            "C",
        ),
        (
            "from __future__ import annotations\n"
            "flag = True\n"
            "if flag:\n"
            "    from .agent_settings import Launch\n",
            "<module>",
        ),
        (
            "from __future__ import annotations\n"
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            "    pass\n"
            "else:\n"
            "    from .agent_settings import Launch\n",
            "<module>",
        ),
        (
            "from __future__ import annotations\n"
            "try:\n"
            "    from .agent_settings import Launch\n"
            "except ImportError:\n"
            "    pass\n",
            "<module>",
        ),
        (
            "from .agent_settings import Launch\n"
            "def f(launch: 'Launch') -> 'Launch':\n"
            "    return launch\n",
            "<module>",
        ),
    ],
    ids=[
        "func-body",
        "async-func-body",
        "method-body",
        "class-body",
        "runtime-if",
        "type-checking-else",
        "try-block",
        "module-level-without-future",
    ],
)
def test_negative_control_runtime_launch_import_in_type_only_module_fails(
    tmp_path: Path, source: str, expected_function: str
) -> None:
    compile(source, "typed_runtime_import.py", "exec")
    scan = _scan_snippet(tmp_path, "typed_runtime_import.py", source)
    problems = check_sites(
        scan,
        mapped={},
        exemptions={},
        type_only_modules={"looper/agents/typed_runtime_import.py": "Type annotations only."},
    )
    assert [(v.code, v.key) for v in problems] == [
        (
            "runtime_launch_in_type_only_module",
            ("launch_import", "looper/agents/typed_runtime_import.py", expected_function, 0, "Launch"),
        ),
    ]


@pytest.mark.parametrize(
    ("source", "expected_target", "as_type_only"),
    [
        (
            "from __future__ import annotations\n"
            "import dataclasses\n"
            "from .agent_settings import Launch\n"
            "def f(launch: Launch) -> Launch:\n"
            "    return dataclasses.replace(launch, role=None)\n",
            "replace",
            True,
        ),
        (
            "from __future__ import annotations\n"
            "from dataclasses import replace\n"
            "from .agent_settings import AgentType, Launch\n"
            "def f(launch: Launch) -> Launch:\n"
            "    return replace(launch, role=AgentType.WORKER)\n",
            "replace",
            True,
        ),
        (
            "from __future__ import annotations\n"
            "from dataclasses import replace as dc_replace\n"
            "from .agent_settings import Launch\n"
            "def f(launch: Launch) -> Launch:\n"
            "    return dc_replace(launch, role=None)\n",
            "replace",
            True,
        ),
        (
            "from __future__ import annotations\n"
            "import copy\n"
            "from .agent_settings import Launch\n"
            "def f(launch: Launch) -> Launch:\n"
            "    return copy.replace(launch, role=None)\n",
            "replace",
            True,
        ),
        (
            "from __future__ import annotations\n"
            "from copy import replace as copy_replace\n"
            "from .agent_settings import Launch\n"
            "def f(launch: Launch) -> Launch:\n"
            "    return copy_replace(launch, role=None)\n",
            "replace",
            True,
        ),
        (
            "from __future__ import annotations\n"
            "from .agent_settings import Launch\n"
            "def f(launch: Launch) -> Launch:\n"
            "    return launch.__replace__(role=None)\n",
            "__replace__",
            True,
        ),
        (
            "from __future__ import annotations\n"
            "import dataclasses\n"
            "from .agent_settings import Launch\n"
            "def f(existing):\n"
            "    return dataclasses.replace(existing, role=None)\n",
            "replace",
            False,
        ),
        (
            "from __future__ import annotations\n"
            "import dataclasses\n"
            "from .agent_settings import Launch\n"
            "def f(launch: Launch, updates) -> Launch:\n"
            "    return dataclasses.replace(launch, **updates)\n",
            "replace",
            True,
        ),
    ],
    ids=[
        "dataclasses-replace",
        "from-dataclasses-replace",
        "aliased-dataclasses-replace",
        "copy-replace",
        "aliased-copy-replace",
        "dunder-replace",
        "unannotated-in-unregistered-launch-module",
        "kwargs-unpack-in-launch-module",
    ],
)
def test_negative_control_replace_role_forms_fail(
    tmp_path: Path, source: str, expected_target: str, as_type_only: bool
) -> None:
    compile(source, "replace_role.py", "exec")
    scan = _scan_snippet(tmp_path, "replace_role.py", source)
    type_only = {"looper/agents/replace_role.py": "Type annotations only."} if as_type_only else {}
    problems = check_sites(scan, mapped={}, exemptions={}, type_only_modules=type_only)
    expected = [("unregistered_launch", ("launch", "looper/agents/replace_role.py", "f", 0, expected_target))]
    if not as_type_only:
        expected.insert(
            0, ("unregistered_launch_module", ("module", "looper/agents/replace_role.py", "<module>", 0, "Launch"))
        )
    assert [(v.code, v.key) for v in problems] == expected


def test_negative_control_unrelated_dataclass_replace_role_outside_launch_module_passes(tmp_path: Path) -> None:
    non_launch_source = (
        "from dataclasses import dataclass, replace\n"
        "import copy\n"
        "import dataclasses\n"
        "@dataclass(frozen=True)\n"
        "class Member:\n"
        "    name: str\n"
        "    role: str\n"
        "def promote(member: Member, new_role: str, changes: dict[str, str]) -> tuple[Member, Member, Member, Member]:\n"
        "    return (\n"
        "        dataclasses.replace(member, role=new_role),\n"
        "        copy.replace(member, role=new_role),\n"
        "        member.__replace__(role=new_role),\n"
        "        replace(member, **changes),\n"
        "    )\n"
    )
    compile(non_launch_source, "unrelated_member.py", "exec")
    non_launch_scan = _scan_snippet(tmp_path, "unrelated_member.py", non_launch_source)
    assert non_launch_scan.launch_modules == frozenset()
    assert non_launch_scan.sites == ()
    assert check_sites(non_launch_scan, mapped={}, exemptions={}, type_only_modules={}) == []

    launch_module_dir = tmp_path / "with_launch"
    launch_source = (
        "from __future__ import annotations\n"
        "import dataclasses\n"
        "from looper.agents.agent_settings import Launch\n"
        "def promote(member, new_role: str, launch: Launch):\n"
        "    return dataclasses.replace(member, role=new_role), launch\n"
    )
    compile(launch_source, "launch_module_replace.py", "exec")
    launch_scan = _scan_snippet(launch_module_dir, "launch_module_replace.py", launch_source)
    assert launch_scan.launch_modules == frozenset({"looper/agents/launch_module_replace.py"})
    problems = check_sites(
        launch_scan,
        mapped={},
        exemptions={},
        type_only_modules={"looper/agents/launch_module_replace.py": "Type annotations only."},
    )
    assert [(v.code, v.key) for v in problems] == [
        ("unregistered_launch", ("launch", "looper/agents/launch_module_replace.py", "promote", 0, "replace")),
    ]


def test_negative_control_registered_replace_checks_role(tmp_path: Path) -> None:
    source = (
        "from __future__ import annotations\n"
        "import dataclasses\n"
        "from looper.agents.agent_settings import AgentType, Launch\n"
        "def none_role(launch: Launch) -> Launch:\n"
        "    return dataclasses.replace(launch, role=None)\n"
        "def wrong_role(launch: Launch) -> Launch:\n"
        "    return launch.__replace__(role=AgentType.WORKER)\n"
        "def unpacked(launch: Launch, extra) -> Launch:\n"
        "    return dataclasses.replace(launch, **extra)\n"
    )
    compile(source, "bad_replace_roles.py", "exec")
    scan = _scan_snippet(tmp_path, "bad_replace_roles.py", source)
    problems = check_sites(
        scan,
        mapped={
            ("launch", "looper/agents/bad_replace_roles.py", "none_role", 0, "replace"): ("worker",),
            ("launch", "looper/agents/bad_replace_roles.py", "wrong_role", 0, "__replace__"): ("planner",),
            ("launch", "looper/agents/bad_replace_roles.py", "unpacked", 0, "replace"): ("worker",),
        },
        exemptions={},
        type_only_modules={},
    )
    assert [(v.code, v.key[2], v.key[4]) for v in problems] == [
        ("missing_role", "none_role", "replace"),
        ("role_mismatch", "wrong_role", "__replace__"),
        ("missing_role", "unpacked", "replace"),
    ]


def test_negative_control_missing_or_mismatched_role_fails(tmp_path: Path) -> None:
    scan = _scan_snippet(
        tmp_path,
        "bad_roles.py",
        "from looper.agents import agent_settings as cfg\n"
        "from looper.agents.agent_settings import AgentType, Launch\n"
        "def omitted(s):\n    return Launch(s)\n"
        "def explicit_none(s):\n    return Launch(s, role=None)\n"
        "def wrong_role(s):\n    return Launch(s, role=cfg.AgentType.WORKER)\n",
    )
    problems = check_sites(
        scan,
        mapped={
            ("launch", "looper/agents/bad_roles.py", "omitted", 0, "Launch"): ("worker",),
            ("launch", "looper/agents/bad_roles.py", "explicit_none", 0, "Launch"): ("worker",),
            ("launch", "looper/agents/bad_roles.py", "wrong_role", 0, "Launch"): ("planner",),
        },
        exemptions={},
        type_only_modules={},
    )
    assert [(v.code, v.key[2]) for v in problems] == [
        ("missing_role", "omitted"),
        ("missing_role", "explicit_none"),
        ("role_mismatch", "wrong_role"),
    ]


def test_negative_control_unregistered_command_and_sdk_imports_fail(tmp_path: Path) -> None:
    scan = _scan_snippet(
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
    assert [(v.code, v.key[4]) for v in check_sites(scan, mapped={}, exemptions={}, type_only_modules={})] == [
        ("direct_sdk_import", "anthropic"),
        ("direct_sdk_import", "openai"),
        ("direct_sdk_import", "anthropic"),
        ("direct_sdk_import", "openai"),
        ("unregistered_command", "run_command"),
        ("unregistered_command", "resident_command"),
        ("unregistered_command", "consult_command"),
    ]


@pytest.mark.parametrize(
    ("scan", "mapped", "exemptions", "type_only_modules", "expected"),
    [
        (
            ScanResult(
                sites=(Site("launch", "looper/agents/a.py", "fn", 0, "Launch", role_kind="dynamic"),),
                launch_modules=frozenset({"looper/agents/a.py"}),
            ),
            {("launch", "looper/agents/a.py", "fn", 0, "Launch"): ()},
            {},
            {},
            [("empty_mapping", ("launch", "looper/agents/a.py", "fn", 0, "Launch"))],
        ),
        (
            ScanResult(
                sites=(Site("launch", "looper/agents/a.py", "fn", 0, "Launch", role_kind="dynamic"),),
                launch_modules=frozenset({"looper/agents/a.py"}),
            ),
            {("launch", "looper/agents/a.py", "fn", 0, "Launch"): ("not_a_real_use",)},
            {},
            {},
            [("unknown_use_id", ("launch", "looper/agents/a.py", "fn", 0, "Launch"))],
        ),
        (
            ScanResult(
                sites=(Site("launch", "looper/agents/a.py", "fn", 0, "Launch", role_kind="static", static_roles=("WORKER",)),),
                launch_modules=frozenset({"looper/agents/a.py"}),
            ),
            {("launch", "looper/agents/a.py", "fn", 0, "Launch"): ("worker",)},
            {("launch", "looper/agents/a.py", "fn", 0, "Launch"): "Duplicate exemption."},
            {},
            [("duplicate_mapping", ("launch", "looper/agents/a.py", "fn", 0, "Launch"))],
        ),
        (
            ScanResult(
                sites=(Site("sdk", "looper/agents/a.py", "fn", 0, "anthropic"),),
                launch_modules=frozenset(),
            ),
            {},
            {("sdk", "looper/agents/a.py", "fn", 0, "anthropic"): "   "},
            {},
            [("empty_exemption_reason", ("sdk", "looper/agents/a.py", "fn", 0, "anthropic"))],
        ),
        (
            ScanResult(
                sites=(),
                launch_modules=frozenset({"looper/agents/a.py"}),
            ),
            {},
            {},
            {"looper/agents/a.py": "   "},
            [("empty_exemption_reason", ("module", "looper/agents/a.py", "<module>", 0, "Launch"))],
        ),
        (
            ScanResult(
                sites=(Site("launch", "looper/agents/a.py", "fn", 0, "Launch", role_kind="static", static_roles=("WORKER",)),),
                launch_modules=frozenset({"looper/agents/a.py"}),
            ),
            {("launch", "looper/agents/a.py", "fn", 0, "Launch"): ("worker",)},
            {},
            {"looper/agents/a.py": "Also claimed type-only."},
            [("duplicate_mapping", ("module", "looper/agents/a.py", "<module>", 0, "Launch"))],
        ),
        (
            ScanResult(sites=(), launch_modules=frozenset()),
            {("launch", "looper/agents/gone.py", "fn", 0, "Launch"): ("worker",)},
            {},
            {},
            [("stale_mapping", ("launch", "looper/agents/gone.py", "fn", 0, "Launch"))],
        ),
        (
            ScanResult(sites=(), launch_modules=frozenset()),
            {},
            {("sdk", "looper/agents/gone.py", "fn", 0, "anthropic"): "No longer present."},
            {},
            [("stale_exemption", ("sdk", "looper/agents/gone.py", "fn", 0, "anthropic"))],
        ),
        (
            ScanResult(sites=(), launch_modules=frozenset()),
            {},
            {},
            {"looper/agents/gone.py": "No longer references Launch."},
            [("stale_exemption", ("module", "looper/agents/gone.py", "<module>", 0, "Launch"))],
        ),
    ],
    ids=[
        "empty-mapping",
        "unknown-use-id",
        "duplicate-site-mapping-and-exemption",
        "empty-site-exemption-reason",
        "empty-type-only-exemption-reason",
        "duplicate-launch-and-type-only-module",
        "stale-mapping",
        "stale-site-exemption",
        "stale-type-only-exemption",
    ],
)
def test_negative_control_table_hygiene_fails(
    scan: ScanResult,
    mapped: Mapping[SiteKey, tuple[str, ...]],
    exemptions: Mapping[SiteKey, str],
    type_only_modules: Mapping[str, str],
    expected: list[tuple[str, SiteKey]],
) -> None:
    problems = check_sites(
        scan,
        mapped=mapped,
        exemptions=exemptions,
        type_only_modules=type_only_modules,
    )
    assert [(v.code, v.key) for v in problems] == expected
