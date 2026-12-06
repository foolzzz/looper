"""RFC 0001 static check: every module under looper/ that references ``Launch``, every direct
``Launch(...)`` call, every runtime command-builder reference, and every direct LLM SDK import
maps to a registered model use in ``looper.agents.model_uses.REGISTRY`` or carries a reasoned
exemption.

Complements ``tests/test_model_launch_ratchet.py`` (high-level seams) by guarding lower-level AST
boundaries directly without substring heuristics or scope/alias analysis:
1. Module-level ``Launch`` boundary: any module under ``looper/`` whose AST references ``Launch``
   (import, star import of ``agent_settings``, attribute ``x.Launch``, name ``Launch``,
   ``class Launch``, or ``getattr(..., "Launch")``) must either own registered/exempted
   ``Launch(...)`` call sites or be listed in ``TYPE_ONLY_LAUNCH_MODULES`` with a reason.
2. Direct-call-only discipline: even inside authorized modules, ``Launch`` may appear only as an
   unaliased ``from ... import Launch``, inside PEP 563 type annotations (with
   ``from __future__ import annotations``), as the ``class Launch`` definition in
   ``looper/agents/agent_settings.py``, or as a direct ``Launch(...)`` call target registered in
   ``MAPPED_SITES`` (with verified ``role``) or ``EXEMPTIONS``. Aliased imports, ``x.Launch``,
   ``from ...agent_settings import *``, ``getattr(..., "Launch")``, and non-call value uses of
   ``Launch`` are rejected as ``indirect_launch_reference``.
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

# Explicit per-site exemption table. Every entry must carry a concrete, non-empty reason.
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
    "looper/agents/runtimes/__init__.py": _RUNTIME_TYPE_ONLY_REASON,
    "looper/agents/runtimes/acp.py": _RUNTIME_TYPE_ONLY_REASON,
    "looper/agents/runtimes/agy.py": _RUNTIME_TYPE_ONLY_REASON,
    "looper/agents/runtimes/api/adapter.py": _RUNTIME_TYPE_ONLY_REASON,
    "looper/agents/runtimes/claude_code.py": _RUNTIME_TYPE_ONLY_REASON,
    "looper/agents/runtimes/coco.py": _RUNTIME_TYPE_ONLY_REASON,
    "looper/agents/runtimes/codex.py": _RUNTIME_TYPE_ONLY_REASON,
    "looper/agents/runtimes/cursor_agent.py": _RUNTIME_TYPE_ONLY_REASON,
    "looper/agents/runtimes/dsh.py": _RUNTIME_TYPE_ONLY_REASON,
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


class _SiteScanner(ast.NodeVisitor):
    """Module-granularity and direct-call AST scanner without scope or alias analysis."""

    def __init__(self, rel_path: str, *, has_future_annotations: bool) -> None:
        parts = Path(rel_path).parts
        self._rel_path = rel_path
        self._package = ".".join(parts[:-1])
        self._is_agent_settings = parts == ("looper", "agents", "agent_settings.py")
        self._is_runtimes = parts[:3] == ("looper", "agents", "runtimes")
        self._has_future_annotations = has_future_annotations
        self._functions: list[str] = []
        self._counts: dict[tuple[str, str, str], int] = {}
        self.references_launch = False
        self.sites: list[Site] = []

    def _record(
        self, kind: str, target: str, *, role_kind: str = "", static_roles: tuple[str, ...] = ()
    ) -> None:
        qual = ".".join(self._functions) if self._functions else "<module>"
        index = self._counts.get((kind, qual, target), 0)
        self._counts[(kind, qual, target)] = index + 1
        self.sites.append(Site(kind, self._rel_path, qual, index, target, role_kind, static_roles))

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
    for path in sorted(package.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(root).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        scanner = _SiteScanner(rel, has_future_annotations=_has_future_annotations(tree))
        scanner.visit(tree)
        sites.extend(scanner.sites)
        if scanner.references_launch:
            launch_modules.add(rel)
    return ScanResult(sites=tuple(sites), launch_modules=frozenset(launch_modules))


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
        unknown = sorted(set(uses) - REGISTRY_IDS)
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

    authorized_launch_modules = call_site_launch_modules | set(type_only_modules)
    for path in sorted(scan.launch_modules - authorized_launch_modules):
        problems.append(
            Violation(
                "unregistered_launch_module",
                ("module", path, "<module>", 0, "Launch"),
                "module references Launch without registered launch sites or type-only exemption",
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
    } | set(TYPE_ONLY_LAUNCH_MODULES)
    assert scan.launch_modules == expected_modules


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
        "TEXT = 'import openai; runtime.run_command(); cfg.Launch'\n"
        "def unrelated():\n    return object()\n",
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
    scan = _scan_snippet(
        tmp_path,
        "valid.py",
        "from __future__ import annotations\n"
        "from looper.agents.agent_settings import AgentType, Launch\n"
        "def run_worker(s) -> Launch:\n"
        "    launch: Launch = Launch(s, role=AgentType.WORKER)\n"
        "    launch.runtime.run_command('bin', launch=launch)\n"
        "    return launch\n",
    )
    assert [(s.kind, s.function, s.target, s.role_kind, s.static_roles) for s in scan.sites] == [
        ("launch", "run_worker", "Launch", "static", ("WORKER",)),
        ("command", "run_worker", "run_command", "", ()),
    ]
    assert scan.launch_modules == frozenset({"looper/agents/typed_helper.py", "looper/agents/valid.py"})
    assert check_sites(
        scan,
        mapped={
            ("launch", "looper/agents/valid.py", "run_worker", 0, "Launch"): ("worker",),
            ("command", "looper/agents/valid.py", "run_worker", 0, "run_command"): ("worker",),
        },
        exemptions={},
        type_only_modules={"looper/agents/typed_helper.py": "Type annotations only."},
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
    assert [v.code for v in problems] == ["indirect_launch_reference", "indirect_launch_reference"]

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


def test_negative_control_table_hygiene_fails() -> None:
    problems = check_sites(
        ScanResult(sites=(), launch_modules=frozenset()),
        mapped={("launch", "looper/agents/gone.py", "fn", 0, "Launch"): ("not_a_real_use",)},
        exemptions={("sdk", "looper/agents/gone.py", "fn2", 0, "anthropic"): "   "},
        type_only_modules={
            "looper/agents/gone.py": "   ",
            "looper/agents/also_gone.py": "No longer references Launch.",
        },
    )
    assert {v.code for v in problems} == {
        "unknown_use_id",
        "empty_exemption_reason",
        "duplicate_mapping",
        "stale_mapping",
        "stale_exemption",
    }
