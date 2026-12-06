"""RFC 0001 static check: every model launch, runtime command and LLM SDK import under looper/
maps to a registered model use in ``looper.agents.model_uses.REGISTRY`` or carries an explicit
exemption with a written reason.

This check complements ``tests/test_model_launch_ratchet.py`` (which guards the higher-level
settings and execution seams ``load_agent_settings``, ``processor.run``, ``spawn``, ``run_child``,
``model_call.call``, ``single_run.run_once`` and ``fallback_settings``) by guarding the lower-level
boundaries directly:

1. Every ``looper.agents.agent_settings.Launch(...)`` construction under ``looper/`` must pass a
   ``role=`` that corresponds to mapped ``REGISTRY`` use id(s) (with static ``AgentType.<X>``
   arguments verified against those uses' roles), or appear in ``EXEMPT_LAUNCH_SITES``.
2. Every ``RuntimeAdapter`` command-builder reference (``consult_command``, ``resident_command``,
   ``operator_resident_command``, ``run_command``, ``steer_command``) outside
   ``looper/agents/runtimes/`` must map to ``REGISTRY`` use id(s) or appear in
   ``EXEMPT_COMMAND_SITES``.
3. Every direct import of an LLM provider SDK (``anthropic``, ``openai``) under ``looper/`` must
   appear in ``EXEMPT_SDK_IMPORTS`` (the in-process API runtime adapters only).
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

COMMAND_METHODS = frozenset({
    "consult_command",
    "operator_resident_command",
    "resident_command",
    "run_command",
    "steer_command",
})
DIRECT_SDK_PACKAGES = frozenset({"anthropic", "openai"})


@dataclass(frozen=True)
class LaunchSite:
    path: str
    function: str
    index: int
    role_kind: str  # "static", "dynamic", "none", "missing"
    static_roles: tuple[str, ...] = ()

    @property
    def key(self) -> tuple[str, str, int]:
        return (self.path, self.function, self.index)


@dataclass(frozen=True)
class CommandSite:
    path: str
    function: str
    index: int
    method: str

    @property
    def key(self) -> tuple[str, str, int, str]:
        return (self.path, self.function, self.index, self.method)


@dataclass(frozen=True)
class SdkImportSite:
    path: str
    function: str
    index: int
    sdk: str

    @property
    def key(self) -> tuple[str, str, int, str]:
        return (self.path, self.function, self.index, self.sdk)


# Mapped Launch(...) call sites: (path, enclosing_function, index) -> tuple of REGISTRY use ids.
MAPPED_LAUNCH_SITES: dict[tuple[str, str, int], tuple[str, ...]] = {
    ("looper/agents/consult.py", "ConsultService._consult", 0): ("consult",),
    ("looper/agents/cost_guard.py", "_schedule_launch", 0): ("planner", "processor.subscription"),
    ("looper/agents/model_uses.py", "_launch_stop", 0): PROCESSOR_AND_LEADS_IDS,
    ("looper/agents/model_uses.py", "_launch_stop", 1): SPAWN_AND_EXPLORER_IDS,
    ("looper/agents/outbound_hook.py", "managers_without_hook", 0): ("manager",),
    ("looper/agents/processor.py", "_launch", 0): PROCESSOR_AND_LEADS_IDS,
    ("looper/agents/prompt_preview.py", "preview", 0): ALL_REGISTRY_IDS,
    ("looper/agents/spawn.py", "run_child", 0): SPAWN_AND_EXPLORER_IDS,
    ("looper/agents/subagents.py", "SpawnService._admit", 0): ("explorer",),
    ("looper/agents/subagents.py", "SpawnService._run", 0): ("explorer",),
    ("looper/agents/subagents.py", "SpawnService._resume_kept", 0): ("explorer",),
    ("looper/agents/tiers/manager.py", "ManagerAgent._prepare_turn", 0): (
        "manager",
        "manager.background",
        "manager.handoff",
    ),
    ("looper/agents/tiers/manager.py", "ManagerAgent._record_new_session", 0): ("manager",),
    ("looper/agents/tiers/manager.py", "ManagerAgent._record_profile_choice", 0): ("manager",),
    ("looper/agents/tiers/planner.py", "PlannerAgent._run_turn", 0): ("gate", "planner"),
    ("looper/agents/tiers/planner_budget.py", "_launch", 0): ("planner", "reviewer", "worker"),
    ("looper/agents/tiers/task_manager.py", "TaskManagerAgent._configure_hosted", 0): ("task_manager",),
    ("looper/agents/tiers/worker.py", "WorkerPool.adopt_dir", 0): ("reviewer", "worker"),
    ("looper/agents/tiers/worker.py", "WorkerPool._prepare", 0): ("reviewer", "worker"),
    ("looper/agents/tiers/worker.py", "WorkerPool._prepare", 1): ("reviewer", "worker"),
}

# Explicit exemptions for Launch(...) call sites that do not pass a registered AgentType role.
# Every entry requires a concrete, non-empty reason.
EXEMPT_LAUNCH_SITES: dict[tuple[str, str, int], str] = {
    ("looper/agents/agent_settings.py", "_check_profile_settings", 0): (
        "Read-only cost_source probe during profile validation; does not launch a model run."
    ),
    ("looper/agents/tiers/task_manager.py", "TaskManagerAgent._prepare.configure", 0): (
        "Claude Code (non-hosted) task_manager launch whose settings come from "
        "load_task_manager_settings (AgentType.TASK_MANAGER); role=None preserves APPEND "
        "system_prompt_mode on this path (tracked as a known gap in RFC 0001)."
    ),
}

# Mapped RuntimeAdapter command-builder references outside looper/agents/runtimes/.
MAPPED_COMMAND_SITES: dict[tuple[str, str, int, str], tuple[str, ...]] = {
    ("looper/agents/consult.py", "ConsultService._consult", 0, "consult_command"): ("consult",),
    ("looper/agents/processor.py", "_run_once", 0, "run_command"): PROCESSOR_AND_LEADS_IDS,
    ("looper/agents/spawn.py", "run_child", 0, "run_command"): SPAWN_AND_EXPLORER_IDS,
    ("looper/agents/tiers/manager.py", "ManagerAgent._claude_command", 0, "resident_command"): (
        "manager",
        "manager.background",
        "manager.handoff",
    ),
    ("looper/agents/tiers/manager.py", "ManagerAgent._claude_command", 1, "resident_command"): (
        "manager",
        "manager.background",
        "manager.handoff",
    ),
    ("looper/agents/tiers/planner.py", "PlannerAgent._claude_command", 0, "resident_command"): (
        "gate",
        "planner",
    ),
    ("looper/agents/tiers/task_manager.py", "TaskManagerAgent._prepare.command_for", 0, "resident_command"): (
        "task_manager",
    ),
    ("looper/agents/tiers/task_manager.py", "TaskManagerAgent._prepare.command_for", 0, "operator_resident_command"): (
        "task_manager",
    ),
    ("looper/agents/tiers/task_manager.py", "TaskManagerAgent._prepare.command_for", 1, "resident_command"): (
        "task_manager",
    ),
    ("looper/agents/tiers/worker.py", "WorkerPool._prepare", 0, "steer_command"): ("reviewer", "worker"),
    ("looper/agents/tiers/worker.py", "WorkerPool._prepare", 0, "run_command"): ("reviewer", "worker"),
}

# Explicit exemptions for RuntimeAdapter command-builder references outside looper/agents/runtimes/.
EXEMPT_COMMAND_SITES: dict[tuple[str, str, int, str], str] = {}

# Explicit exemptions for direct LLM SDK imports under looper/.
# Only the in-process API runtime adapters may import provider SDKs directly, because they execute
# exclusively behind AgentProfile resolution and Launch.
EXEMPT_SDK_IMPORTS: dict[tuple[str, str, int, str], str] = {
    ("looper/agents/runtimes/api/messages.py", "MessagesCodec._get_client", 0, "anthropic"): (
        "In-process Anthropic Messages API runtime adapter invoked through Launch and AgentProfile resolution."
    ),
    ("looper/agents/runtimes/api/messages.py", "_Stream.__anext__", 0, "anthropic"): (
        "Anthropic SDK exception types inside the in-process Messages API runtime stream adapter."
    ),
    ("looper/agents/runtimes/api/responses.py", "ResponsesCodec._get_client", 0, "openai"): (
        "In-process OpenAI Responses API runtime adapter invoked through Launch and AgentProfile resolution."
    ),
    ("looper/agents/runtimes/api/responses.py", "_Stream.__anext__", 0, "openai"): (
        "OpenAI SDK exception types inside the in-process Responses API runtime stream adapter."
    ),
}


def _package_name(rel_path: str) -> str:
    parts = rel_path.split("/")
    return ".".join(parts[:-1])


def _extract_agent_type_name(node: ast.AST, agent_type_names: frozenset[str]) -> str | None:
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id in agent_type_names
    ):
        return node.attr
    return None


def _classify_role_arg(node: ast.AST | None, agent_type_names: frozenset[str]) -> tuple[str, tuple[str, ...]]:
    if node is None:
        return ("missing", ())
    if isinstance(node, ast.Constant) and node.value is None:
        return ("none", ())
    if (member := _extract_agent_type_name(node, agent_type_names)) is not None:
        return ("static", (member,))
    if isinstance(node, ast.IfExp):
        left = _extract_agent_type_name(node.body, agent_type_names)
        right = _extract_agent_type_name(node.orelse, agent_type_names)
        if left is not None and right is not None:
            return ("static", tuple(sorted({left, right})))
    return ("dynamic", ())


class _SiteScanner(ast.NodeVisitor):
    """Collect Launch(...) calls, runtime command references and direct LLM SDK imports."""

    def __init__(self, rel_path: str) -> None:
        self._rel_path = rel_path
        self._package = _package_name(rel_path)
        self._is_agent_settings = rel_path == "looper/agents/agent_settings.py"
        self._is_runtimes = rel_path.startswith("looper/agents/runtimes/")
        self._scopes: list[dict[str, tuple[str, str]]] = [{}]
        if self._is_agent_settings:
            self._scopes[0]["Launch"] = ("launch", "looper.agents.agent_settings")
            self._scopes[0]["AgentType"] = ("agent_type", "looper.agents.agent_settings")
        self._functions: list[str] = []
        self._launch_counts: dict[str, int] = {}
        self._cmd_counts: dict[tuple[str, str], int] = {}
        self._sdk_counts: dict[tuple[str, str], int] = {}
        self.launches: list[LaunchSite] = []
        self.commands: list[CommandSite] = []
        self.sdks: list[SdkImportSite] = []

    def _qual(self) -> str:
        return ".".join(self._functions) if self._functions else "<module>"

    def _bind(self, name: str, binding: tuple[str, str]) -> None:
        self._scopes[-1][name] = binding

    def _lookup(self, name: str) -> tuple[str, str] | None:
        for scope in reversed(self._scopes):
            if name in scope:
                return scope[name]
        return None

    def _star_has(self, kind: str) -> bool:
        for scope in reversed(self._scopes):
            for binding in scope.values():
                if binding == ("star", kind):
                    return True
        return False

    def _agent_type_names(self) -> frozenset[str]:
        names: set[str] = set()
        seen: set[str] = set()
        for scope in reversed(self._scopes):
            for name, binding in scope.items():
                if name in seen:
                    continue
                seen.add(name)
                if binding[0] == "agent_type":
                    names.add(name)
        if "AgentType" not in seen and self._star_has("agent_settings"):
            names.add("AgentType")
        return frozenset(names)

    def _resolve_module(self, module: str | None, level: int) -> str | None:
        if level == 0:
            return module
        base_parts = self._package.split(".")
        if module:
            base_parts = base_parts[: len(base_parts) - (level - 1)]
            base_parts.extend(module.split("."))
        elif level > 1:
            base_parts = base_parts[: len(base_parts) - (level - 1)]
        return ".".join(part for part in base_parts if part)

    def _is_launch_expr(self, node: ast.AST) -> bool:
        if isinstance(node, ast.Name):
            binding = self._lookup(node.id)
            if binding is not None:
                return binding[0] == "launch"
            return node.id == "Launch" and self._star_has("agent_settings")
        if isinstance(node, ast.Attribute) and node.attr == "Launch":
            binding = self._expr_binding(node.value)
            return binding == ("mod", "looper.agents.agent_settings")
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value == "Launch"
        ):
            return self._expr_binding(node.args[0]) == ("mod", "looper.agents.agent_settings")
        return False

    def _expr_binding(self, node: ast.AST) -> tuple[str, str] | None:
        if isinstance(node, ast.Name):
            return self._lookup(node.id)
        if isinstance(node, ast.Attribute):
            if node.attr == "Launch" and self._expr_binding(node.value) == ("mod", "looper.agents.agent_settings"):
                return ("launch", "looper.agents.agent_settings")
            if node.attr == "agent_settings" and self._expr_binding(node.value) == ("pkg", "looper.agents"):
                return ("mod", "looper.agents.agent_settings")
            if node.attr == "agents" and self._expr_binding(node.value) == ("pkg", "looper"):
                return ("pkg", "looper.agents")
        return None

    def _record_sdk(self, sdk: str) -> None:
        qual = self._qual()
        index = self._sdk_counts.get((qual, sdk), 0)
        self._sdk_counts[(qual, sdk)] = index + 1
        self.sdks.append(SdkImportSite(self._rel_path, qual, index, sdk))

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            top = alias.name.split(".")[0]
            if top in DIRECT_SDK_PACKAGES:
                self._record_sdk(top)
            bound = alias.asname or top
            if alias.name == "looper.agents.agent_settings" and alias.asname:
                self._bind(bound, ("mod", "looper.agents.agent_settings"))
            elif alias.name == "looper.agents.agent_settings" and not alias.asname:
                self._bind("looper", ("pkg", "looper"))
            elif alias.name == "looper.agents" and alias.asname:
                self._bind(bound, ("pkg", "looper.agents"))
            elif alias.name == "looper" and not alias.asname:
                self._bind("looper", ("pkg", "looper"))
            elif alias.name == "importlib":
                self._bind(bound, ("importlib", "importlib"))
            else:
                self._bind(bound, ("other", ""))

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = self._resolve_module(node.module, node.level or 0)
        if module is None:
            return
        top = module.split(".")[0]
        if (node.level or 0) == 0 and top in DIRECT_SDK_PACKAGES:
            self._record_sdk(top)
        for alias in node.names:
            bound = alias.asname or alias.name
            if alias.name == "*":
                if module == "looper.agents.agent_settings":
                    self._bind("*", ("star", "agent_settings"))
                continue
            if module == "looper.agents.agent_settings" and alias.name == "Launch":
                self._bind(bound, ("launch", "looper.agents.agent_settings"))
            elif module == "looper.agents.agent_settings" and alias.name == "AgentType":
                self._bind(bound, ("agent_type", "looper.agents.agent_settings"))
            elif module == "looper.agents" and alias.name == "agent_settings":
                self._bind(bound, ("mod", "looper.agents.agent_settings"))
            elif module == "importlib" and alias.name == "import_module":
                self._bind(bound, ("import_module", "importlib"))
            else:
                self._bind(bound, ("other", ""))

    def visit_Assign(self, node: ast.Assign) -> None:
        if len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            binding = self._expr_binding(node.value)
            self._bind(node.targets[0].id, binding if binding is not None else ("other", ""))
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if isinstance(node.target, ast.Name) and node.value is not None:
            binding = self._expr_binding(node.value)
            self._bind(node.target.id, binding if binding is not None else ("other", ""))
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        if not (self._is_agent_settings and node.name in ("Launch", "AgentType")):
            self._bind(node.name, ("other", ""))
        for decorator in node.decorator_list:
            self.visit(decorator)
        self._functions.append(node.name)
        self._scopes.append({})
        for stmt in node.body:
            self.visit(stmt)
        self._scopes.pop()
        self._functions.pop()

    def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self.visit(default)
        for decorator in node.decorator_list:
            self.visit(decorator)
        self._bind(node.name, ("other", ""))
        params = [arg.arg for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)]
        if node.args.vararg is not None:
            params.append(node.args.vararg.arg)
        if node.args.kwarg is not None:
            params.append(node.args.kwarg.arg)
        self._scopes.append({name: ("other", "") for name in params})
        self._functions.append(node.name)
        for stmt in node.body:
            self.visit(stmt)
        self._functions.pop()
        self._scopes.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_func(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_func(node)

    def visit_Call(self, node: ast.Call) -> None:
        if self._is_launch_expr(node.func):
            role_node = None
            for kw in node.keywords:
                if kw.arg == "role":
                    role_node = kw.value
                    break
            if role_node is None and len(node.args) >= 4:
                role_node = node.args[3]
            role_kind, static_roles = _classify_role_arg(role_node, self._agent_type_names())
            qual = self._qual()
            index = self._launch_counts.get(qual, 0)
            self._launch_counts[qual] = index + 1
            self.launches.append(LaunchSite(self._rel_path, qual, index, role_kind, static_roles))
        elif self._is_import_module_call(node):
            target = node.args[0]
            if isinstance(target, ast.Constant) and isinstance(target.value, str):
                top = target.value.split(".")[0]
                if top in DIRECT_SDK_PACKAGES:
                    self._record_sdk(top)
        self.generic_visit(node)

    def _is_import_module_call(self, node: ast.Call) -> bool:
        if not node.args:
            return False
        if isinstance(node.func, ast.Name):
            return self._lookup(node.func.id) == ("import_module", "importlib")
        if isinstance(node.func, ast.Attribute) and node.func.attr == "import_module":
            return self._expr_binding(node.func.value) == ("importlib", "importlib")
        return False

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if not self._is_runtimes and node.attr in COMMAND_METHODS:
            qual = self._qual()
            index = self._cmd_counts.get((qual, node.attr), 0)
            self._cmd_counts[(qual, node.attr)] = index + 1
            self.commands.append(CommandSite(self._rel_path, qual, index, node.attr))
        self.generic_visit(node)


def scan_model_sites(package: Path, *, root: Path) -> tuple[list[LaunchSite], list[CommandSite], list[SdkImportSite]]:
    """Scan ``package`` for Launch(...) calls, runtime command references and direct LLM SDK imports."""
    launches: list[LaunchSite] = []
    commands: list[CommandSite] = []
    sdks: list[SdkImportSite] = []
    for path in sorted(package.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(root).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        scanner = _SiteScanner(rel)
        scanner.visit(tree)
        launches.extend(scanner.launches)
        commands.extend(scanner.commands)
        sdks.extend(scanner.sdks)
    return launches, commands, sdks


def check_sites(
    launches: list[LaunchSite],
    commands: list[CommandSite],
    sdks: list[SdkImportSite],
    *,
    mapped_launches: Mapping[tuple[str, str, int], tuple[str, ...]] = MAPPED_LAUNCH_SITES,
    exempt_launches: Mapping[tuple[str, str, int], str] = EXEMPT_LAUNCH_SITES,
    mapped_commands: Mapping[tuple[str, str, int, str], tuple[str, ...]] = MAPPED_COMMAND_SITES,
    exempt_commands: Mapping[tuple[str, str, int, str], str] = EXEMPT_COMMAND_SITES,
    exempt_sdks: Mapping[tuple[str, str, int, str], str] = EXEMPT_SDK_IMPORTS,
) -> list[str]:
    """Return every RFC 0001 static violation. Empty list means every site is accounted for."""
    problems: list[str] = []

    # 1. Validate tables themselves: no unknown use ids, no empty reasons, no overlap.
    for key, uses in mapped_launches.items():
        if not uses:
            problems.append(f"mapped launch {key}: at least one REGISTRY use id is required")
        unknown = sorted(set(uses) - REGISTRY_IDS)
        if unknown:
            problems.append(f"mapped launch {key}: unknown REGISTRY use id(s): {', '.join(unknown)}")
        if key in exempt_launches:
            problems.append(f"launch {key}: listed in both MAPPED_LAUNCH_SITES and EXEMPT_LAUNCH_SITES")
    for key, reason in exempt_launches.items():
        if not reason or not reason.strip():
            problems.append(f"exempt launch {key}: exemption requires a non-empty reason")
    for key, uses in mapped_commands.items():
        if not uses:
            problems.append(f"mapped command {key}: at least one REGISTRY use id is required")
        unknown = sorted(set(uses) - REGISTRY_IDS)
        if unknown:
            problems.append(f"mapped command {key}: unknown REGISTRY use id(s): {', '.join(unknown)}")
        if key in exempt_commands:
            problems.append(f"command {key}: listed in both MAPPED_COMMAND_SITES and EXEMPT_COMMAND_SITES")
    for key, reason in exempt_commands.items():
        if not reason or not reason.strip():
            problems.append(f"exempt command {key}: exemption requires a non-empty reason")
    for key, reason in exempt_sdks.items():
        if not reason or not reason.strip():
            problems.append(f"exempt sdk import {key}: exemption requires a non-empty reason")

    # 2. Check discovered Launch(...) sites.
    seen_launches = {site.key for site in launches}
    for site in launches:
        if site.key in exempt_launches:
            continue
        if site.key not in mapped_launches:
            problems.append(
                f"{site.path}:{site.function}:{site.index}: unregistered Launch(...) call "
                f"(role={site.role_kind}); map it to a REGISTRY use id or add a reasoned exemption"
            )
            continue
        if site.role_kind in ("missing", "none"):
            problems.append(
                f"{site.path}:{site.function}:{site.index}: Launch(...) omits role or passes role=None; "
                "pass a registered AgentType or move it to EXEMPT_LAUNCH_SITES with a reason"
            )
            continue
        if site.role_kind == "static":
            mapped_roles = {REGISTRY_BY_ID[uid].role for uid in mapped_launches[site.key] if uid in REGISTRY_BY_ID}
            for member in site.static_roles:
                try:
                    agent_type = AgentType[member]
                except KeyError:
                    problems.append(
                        f"{site.path}:{site.function}:{site.index}: unknown AgentType.{member}"
                    )
                    continue
                if agent_type not in mapped_roles:
                    problems.append(
                        f"{site.path}:{site.function}:{site.index}: Launch role AgentType.{member} "
                        f"does not match mapped uses {mapped_launches[site.key]}"
                    )
    for key in sorted(set(mapped_launches) - seen_launches):
        problems.append(f"stale MAPPED_LAUNCH_SITES entry {key}: call site no longer exists")
    for key in sorted(set(exempt_launches) - seen_launches):
        problems.append(f"stale EXEMPT_LAUNCH_SITES entry {key}: call site no longer exists")

    # 3. Check discovered RuntimeAdapter command-builder references outside looper/agents/runtimes/.
    seen_commands = {site.key for site in commands}
    for site in commands:
        if site.key not in mapped_commands and site.key not in exempt_commands:
            problems.append(
                f"{site.path}:{site.function}:{site.index}: unregistered runtime .{site.method} reference; "
                "map it to a REGISTRY use id or add a reasoned exemption"
            )
    for key in sorted(set(mapped_commands) - seen_commands):
        problems.append(f"stale MAPPED_COMMAND_SITES entry {key}: reference no longer exists")
    for key in sorted(set(exempt_commands) - seen_commands):
        problems.append(f"stale EXEMPT_COMMAND_SITES entry {key}: reference no longer exists")

    # 4. Check discovered direct LLM SDK imports under looper/.
    seen_sdks = {site.key for site in sdks}
    for site in sdks:
        if site.key not in exempt_sdks:
            problems.append(
                f"{site.path}:{site.function}:{site.index}: direct '{site.sdk}' SDK import bypasses "
                "AgentProfile resolution; route through a runtime adapter or add a reasoned exemption"
            )
    for key in sorted(set(exempt_sdks) - seen_sdks):
        problems.append(f"stale EXEMPT_SDK_IMPORTS entry {key}: import no longer exists")

    return problems


# --- Real-codebase enforcement tests ---


def test_every_model_launch_command_and_sdk_import_is_registered_or_exempt() -> None:
    launches, commands, sdks = scan_model_sites(PACKAGE, root=ROOT)
    assert check_sites(launches, commands, sdks) == []
    assert len(launches) == len(MAPPED_LAUNCH_SITES) + len(EXEMPT_LAUNCH_SITES)
    assert len(commands) == len(MAPPED_COMMAND_SITES) + len(EXEMPT_COMMAND_SITES)
    assert len(sdks) == len(EXEMPT_SDK_IMPORTS)


def test_every_registry_use_is_covered_by_launch_and_command_sites() -> None:
    launch_uses = {
        uid
        for (path, _fn, _idx), uses in MAPPED_LAUNCH_SITES.items()
        if path not in ("looper/agents/model_uses.py", "looper/agents/prompt_preview.py")
        for uid in uses
    }
    command_uses = {uid for uses in MAPPED_COMMAND_SITES.values() for uid in uses}
    assert launch_uses == REGISTRY_IDS
    assert command_uses == REGISTRY_IDS


# --- Positive controls ---


def test_positive_control_registered_launch_and_unrelated_symbols_pass(tmp_path: Path) -> None:
    agents = tmp_path / "looper" / "agents"
    agents.mkdir(parents=True)
    (agents / "valid.py").write_text(
        "from looper.agents.agent_settings import AgentType, Launch\n"
        "\n"
        "def run_worker(settings):\n"
        "    launch = Launch(settings, role=AgentType.WORKER)\n"
        "    return launch.runtime.run_command('bin', launch=launch)\n",
        encoding="utf-8",
    )
    (agents / "decoy.py").write_text(
        "# Launch(settings) and import anthropic in comments are ignored\n"
        "TEXT = 'import openai; Launch(settings)'\n"
        "\n"
        "class Launch:\n"
        "    pass\n"
        "\n"
        "def unrelated():\n"
        "    return Launch()\n",
        encoding="utf-8",
    )
    launches, commands, sdks = scan_model_sites(tmp_path / "looper", root=tmp_path)
    assert launches == [LaunchSite("looper/agents/valid.py", "run_worker", 0, "static", ("WORKER",))]
    assert commands == [CommandSite("looper/agents/valid.py", "run_worker", 0, "run_command")]
    assert sdks == []
    problems = check_sites(
        launches,
        commands,
        sdks,
        mapped_launches={("looper/agents/valid.py", "run_worker", 0): ("worker",)},
        exempt_launches={},
        mapped_commands={("looper/agents/valid.py", "run_worker", 0, "run_command"): ("worker",)},
        exempt_commands={},
        exempt_sdks={},
    )
    assert problems == []


# --- Negative controls across all entry points ---


@pytest.mark.parametrize(
    "source",
    [
        "from looper.agents.agent_settings import AgentType, Launch\n"
        "def f(s):\n    return Launch(s, role=AgentType.WORKER)\n",
        "from looper.agents.agent_settings import Launch as L\n"
        "def f(s):\n    return L(s)\n",
        "from looper.agents import agent_settings as cfg\n"
        "def f(s):\n    return cfg.Launch(s)\n",
        "from . import agent_settings\n"
        "def f(s):\n    ctor = agent_settings.Launch\n    return ctor(s)\n",
        "from . import agent_settings\n"
        "def f(s):\n    return getattr(agent_settings, 'Launch')(s)\n",
        "def f(s):\n"
        "    from .agent_settings import *\n"
        "    return Launch(s)\n",
    ],
    ids=["direct", "aliased", "module-attr", "rebound", "getattr", "star-import"],
)
def test_negative_control_unregistered_launch_call_fails(tmp_path: Path, source: str) -> None:
    agents = tmp_path / "looper" / "agents"
    agents.mkdir(parents=True)
    (agents / "rogue.py").write_text(source, encoding="utf-8")
    launches, commands, sdks = scan_model_sites(tmp_path / "looper", root=tmp_path)
    assert len(launches) == 1
    problems = check_sites(
        launches, commands, sdks,
        mapped_launches={}, exempt_launches={}, mapped_commands={}, exempt_commands={}, exempt_sdks={},
    )
    assert any("unregistered Launch(...) call" in item for item in problems)


def test_negative_control_role_none_or_role_mismatch_fails(tmp_path: Path) -> None:
    agents = tmp_path / "looper" / "agents"
    agents.mkdir(parents=True)
    (agents / "bad_roles.py").write_text(
        "from looper.agents.agent_settings import AgentType, Launch\n"
        "def omitted(s):\n    return Launch(s)\n"
        "def explicit_none(s):\n    return Launch(s, role=None)\n"
        "def wrong_role(s):\n    return Launch(s, role=AgentType.WORKER)\n",
        encoding="utf-8",
    )
    launches, commands, sdks = scan_model_sites(tmp_path / "looper", root=tmp_path)
    problems = check_sites(
        launches,
        commands,
        sdks,
        mapped_launches={
            ("looper/agents/bad_roles.py", "omitted", 0): ("worker",),
            ("looper/agents/bad_roles.py", "explicit_none", 0): ("worker",),
            ("looper/agents/bad_roles.py", "wrong_role", 0): ("planner",),
        },
        exempt_launches={},
        mapped_commands={},
        exempt_commands={},
        exempt_sdks={},
    )
    assert len(problems) == 3
    assert any("omitted:0: Launch(...) omits role or passes role=None" in item for item in problems)
    assert any("explicit_none:0: Launch(...) omits role or passes role=None" in item for item in problems)
    assert any("wrong_role:0: Launch role AgentType.WORKER does not match mapped uses" in item for item in problems)


@pytest.mark.parametrize("method", sorted(COMMAND_METHODS))
def test_negative_control_unregistered_runtime_command_fails(tmp_path: Path, method: str) -> None:
    agents = tmp_path / "looper" / "agents"
    agents.mkdir(parents=True)
    (agents / "rogue_cmd.py").write_text(
        f"def f(runtime):\n    return runtime.{method}('bin')\n",
        encoding="utf-8",
    )
    launches, commands, sdks = scan_model_sites(tmp_path / "looper", root=tmp_path)
    problems = check_sites(
        launches, commands, sdks,
        mapped_launches={}, exempt_launches={}, mapped_commands={}, exempt_commands={}, exempt_sdks={},
    )
    assert any(f"unregistered runtime .{method} reference" in item for item in problems)


@pytest.mark.parametrize(
    "source, expected_sdk",
    [
        ("import anthropic\n", "anthropic"),
        ("from anthropic import AsyncAnthropic\n", "anthropic"),
        ("import openai\n", "openai"),
        ("from openai import AsyncOpenAI\n", "openai"),
        ("import importlib\ndef f():\n    return importlib.import_module('anthropic')\n", "anthropic"),
        ("from importlib import import_module\ndef f():\n    return import_module('openai.types')\n", "openai"),
    ],
    ids=["import-anthropic", "from-anthropic", "import-openai", "from-openai", "importlib-anthropic", "importlib-openai"],
)
def test_negative_control_direct_sdk_import_fails(tmp_path: Path, source: str, expected_sdk: str) -> None:
    agents = tmp_path / "looper" / "agents"
    agents.mkdir(parents=True)
    (agents / "rogue_sdk.py").write_text(source, encoding="utf-8")
    launches, commands, sdks = scan_model_sites(tmp_path / "looper", root=tmp_path)
    problems = check_sites(
        launches, commands, sdks,
        mapped_launches={}, exempt_launches={}, mapped_commands={}, exempt_commands={}, exempt_sdks={},
    )
    assert any(f"direct '{expected_sdk}' SDK import bypasses AgentProfile resolution" in item for item in problems)


def test_negative_control_empty_exemption_reason_and_stale_entries_fail() -> None:
    problems = check_sites(
        [],
        [],
        [],
        mapped_launches={("looper/agents/gone.py", "fn", 0): ("not_a_real_use",)},
        exempt_launches={("looper/agents/gone.py", "fn2", 0): "   "},
        mapped_commands={("looper/agents/gone.py", "fn", 0, "run_command"): ("worker",)},
        exempt_commands={("looper/agents/gone.py", "fn3", 0, "consult_command"): ""},
        exempt_sdks={("looper/agents/gone.py", "fn4", 0, "anthropic"): ""},
    )
    assert any("unknown REGISTRY use id(s): not_a_real_use" in item for item in problems)
    assert any("exemption requires a non-empty reason" in item for item in problems)
    assert any("stale MAPPED_LAUNCH_SITES" in item for item in problems)
    assert any("stale EXEMPT_LAUNCH_SITES" in item for item in problems)
    assert any("stale MAPPED_COMMAND_SITES" in item for item in problems)
    assert any("stale EXEMPT_COMMAND_SITES" in item for item in problems)
    assert any("stale EXEMPT_SDK_IMPORTS" in item for item in problems)
