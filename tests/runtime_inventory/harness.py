"""Launch-contract inventory for the ten runtimes.

Each record is what Looper's current worker launch actually passes: argv, the
isolation variables on that command, denied and effective tool names, and
whether a desktop MCP stand-in would be loaded. Pi and DSH record the default
SDK runner's builtin list. Nothing here starts a runtime CLI, a model request,
or a login flow, except an explicit ``--version`` probe on the installed-CLI
path. A runtime that cannot list its built-in tools without a login or a model
call is recorded as not listable offline.

The capture root must be an isolated directory. The operator home planted
inside it is a throwaway HOME, never the operator's real home.
"""

from __future__ import annotations

import ast
import contextlib
import hashlib
import importlib
import inspect
import json
import os
import re
import stat
import subprocess
import textwrap
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest import mock

import looper
from looper.agents.acp_reviewer_settings import AcpReviewerSettings
from looper.agents.agent_settings import Access, AgentSettings, AgentType, Launch
from looper.agents.library import AgentLibrary
from looper.agents.profile_registry import (
    LegacyProviderSpec as ProviderSpec,
    RuntimeSpec,
)
from looper.agents.runtimes import cursor_login
from looper.agents.runtimes import ApiProtocol, AuthKind, RuntimeUnsupported, adapter
from tests.runtime_model_helpers import resolved_profile
from tests.test_launch_access import _profile

RUNTIMES = (
    "claude-code",
    "codex",
    "coco",
    "omp",
    "grok",
    "cursor-agent",
    "dsh",
    "pi",
    "api",
    "acp",
)
PROBE_SERVER = "inventory_desktop_probe"
PROBE_TOOL = "desktop_snapshot"
PROBE_DEADLINE_S = 10.0
_OPERATOR_HOME_GAP = (
    "The launch keeps the operator HOME, so a user-level MCP server is not "
    "excluded from the launch."
)
# Names a desktop or computer-use tool would advertise. Matched as whole tool
# names only. Empty until a launch contract admits one on purpose.
DESKTOP_TOOL_NAMES = frozenset(
    {
        "desktop_snapshot",
        "desktop_screenshot",
        "desktop_click",
        "desktop_type",
        "desktop_press",
        "desktop_select",
        "desktop_use",
        "computer",
        "computer_use",
        "ComputerUse",
        "browser_navigate",
        "browser_snapshot",
        "browser_click",
        "browser_type",
        "browser_press",
        "browser_screenshot",
        "browser_fill",
    }
)
# Placeholder. Adding a desktop tool to the DSH platform contract means naming
# it here in the same change; the absence check fails until that happens.
DESKTOP_TOOLS_IN_DSH_CONTRACT: tuple[str, ...] = ()
DSH_SDK_BUILTINS = ("bash", "edit", "glob", "grep", "read", "write")
PI_SDK_BUILTINS = ("bash", "edit", "find", "grep", "ls", "read", "write")
_CLEARED_ENV = (
    "GROK_HOME",
    "CODEX_HOME",
    "TRAE_HOME",
    "TRAECLI_HOME",
    "CLAUDE_CONFIG_DIR",
    "CURSOR_CONFIG_DIR",
    "CURSOR_DATA_DIR",
    "DSH_HOME",
    "DSH_AGENTS_HOME",
)
_USER_FILES = (
    ".claude.json",
    ".claude/settings.json",
    ".codex/config.toml",
    ".grok/config.toml",
    ".cursor/mcp.json",
    ".omp/mcp.json",
    ".trae/mcp.json",
    ".dsh/mcp.json",
    ".pi/mcp.json",
    ".agents/mcp.json",
)
_HASH_PATH = re.compile(
    r"/(?:runs|homes|owners|configs)/[0-9a-f]{64}|/prompts/[0-9a-f]{64}\.md"
    r"|/sessions/run-[A-Za-z0-9_]{6,}|/looper-cur-[0-9a-f]{12}"
)
_SECRET_NAME = re.compile(r"(api[_-]?key|secret|token|password)", re.IGNORECASE)
_SECRET_VALUE = re.compile(r"sk-[A-Za-z0-9]")
_REPO = str(Path(looper.__file__).resolve().parents[1])
BASELINES = Path(__file__).parent / "baselines"
# Runtimes whose CLI launch forwards every server in Looper's MCP file.
# Pi and DSH's default path is the SDK runner, which does not.
_MCP_LOADS = frozenset({"claude-code", "codex", "coco", "omp", "grok", "cursor-agent"})
_SDK_RUNTIMES = frozenset({"pi", "dsh"})
_PROBE_CONFIG_DIRS = (
    "CURSOR_CONFIG_DIR",
    "CURSOR_DATA_DIR",
    "CLAUDE_CONFIG_DIR",
    "CODEX_HOME",
    "GROK_HOME",
    "DSH_HOME",
    "PI_CODING_AGENT_DIR",
)
_MCP_LEAF = re.compile(r"^mcp__[A-Za-z0-9_-]+__(.+)$")


class InventoryTimeout(RuntimeError):
    """A tool-list command exceeded its deadline. Callers fail the test."""


def run_bounded(
    argv: Sequence[str], env: Mapping[str, str], timeout: float
) -> subprocess.CompletedProcess[str]:
    """Run ``argv`` and raise ``InventoryTimeout`` instead of skipping."""
    try:
        return subprocess.run(
            list(argv),
            env=dict(env),
            timeout=timeout,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise InventoryTimeout(f"tool list exceeded {timeout}s: {argv[0]}") from exc


def desktop_names_in(names: Sequence[str]) -> list[str]:
    """Desktop tool names, including the leaf of ``mcp__<server>__<name>``."""
    found = []
    for name in names:
        for part in re.split(r"[\s,]+", name):
            if not part:
                continue
            match = _MCP_LEAF.match(part)
            leaf = match.group(1) if match else part
            if leaf in DESKTOP_TOOL_NAMES and leaf not in found:
                found.append(leaf)
    return found


def dsh_expected_tools() -> set[str]:
    from looper.agents.runtimes import dsh

    names: set[str] = set()
    for role in ("manager", "planner", "worker", "reviewer"):
        names.update(dsh._platform_tools(role)["expectedTools"])
    return names


def sdk_builtin_names() -> dict[str, tuple[str, ...]]:
    """The builtin names the default SDK runner hands the process, both access branches."""
    return {
        runtime: _builtin_union(runtime, _launch(runtime, None), Path("prompt.md"))
        for runtime in ("dsh", "pi")
    }


def classified_tools(
    argv: Sequence[str],
    *,
    platform: Sequence[str] = (),
    sdk: Sequence[str] = (),
    gated: Sequence[str] = (),
    extra: Sequence[str] = (),
) -> dict[str, list[str]]:
    """Allowed names are effective. ``--disallowedTools`` are denied, never effective.

    ``extra`` is scanned for desktop names (allow-lists and env values) and is
    not added to the effective list.
    """
    allowed, denied = _split_tool_flags(argv)
    present = [*allowed, *platform, *sdk]
    return {
        "named_tools": _unique(allowed),
        "denied_tools": _unique(denied),
        "effective_tools": sorted(set(present) - set(denied)),
        "launch_desktop_names": desktop_names_in([*present, *gated, *extra]),
    }


def switch_gated_tools() -> list[dict[str, Any]]:
    """Switch-gated tools the API runtime can expose, from the registration code.

    The names are the tool objects ``ManagerOps.current_scope`` and
    ``current_listing`` reference, including each ``_with_*`` helper those
    methods call. A tool added to one of those collections is recorded here
    without a second list of names. ``enabled`` is the built-in default, which
    is off. This does not read a database or a running service.
    """
    from looper.agents.ops.service import MANAGER_TOOLS

    platform = {tool.name for tool in MANAGER_TOOLS}
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for tool in _tools_registered_for_api():
        if tool.name in platform or tool.name in seen:
            continue
        seen.add(tool.name)
        rows.append({"name": tool.name, "switch": _switch_for(tool), "enabled": False})
    from looper.agents.ops.session_tools import TOOLS as SESSION_TOOLS

    missing = [tool.name for tool in SESSION_TOOLS if tool.name not in seen]
    if missing:
        raise RuntimeError(
            "switch-gated inventory missed tools the session listing registers: "
            + ", ".join(missing)
        )
    rows.sort(key=lambda row: row["name"])
    return rows


def _tools_registered_for_api() -> list[Any]:
    """Tool objects referenced by the API registration methods."""
    from looper.agents.ops import service

    found: list[Any] = []
    for method in _registration_methods(service.ManagerOps):
        found.extend(_tools_referenced(method, service))
    return found


def _registration_methods(cls: type) -> list[ast.AST]:
    source = textwrap.dedent(inspect.getsource(cls))
    tree = ast.parse(source)
    definition = tree.body[0]
    if not isinstance(definition, ast.ClassDef):
        raise RuntimeError("ManagerOps source is not a class")
    methods = {
        node.name: node
        for node in definition.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    if "current_scope" not in methods or "current_listing" not in methods:
        raise RuntimeError("API registration methods are missing")
    names: list[str] = []

    class _Calls(ast.NodeVisitor):
        def visit_Attribute(self, node: ast.Attribute) -> None:
            if (
                isinstance(node.value, ast.Name)
                and node.value.id == "self"
                and node.attr.startswith("_with_")
                and node.attr in methods
            ):
                names.append(node.attr)
            self.generic_visit(node)

    _Calls().visit(methods["current_scope"])
    ordered = ["current_scope", *names, "current_listing"]
    unique: list[str] = []
    for name in ordered:
        if name not in unique:
            unique.append(name)
    return [methods[name] for name in unique]


def _tools_referenced(method: ast.AST, service: Any) -> list[Any]:
    found: list[Any] = []
    for node in ast.walk(method):
        if isinstance(node, ast.ImportFrom) and node.module:
            module = _import_from(service, node)
            if module is None:
                continue
            for alias in node.names:
                if alias.name in {"TOOL", "TOOLS"}:
                    found.extend(_as_tools(getattr(module, alias.name, None)))
            continue
        if isinstance(node, ast.Attribute) and node.attr in {"TOOL", "TOOLS"}:
            found.extend(_as_tools(_resolve_attribute(node, service)))
            continue
        if isinstance(node, ast.Name):
            found.extend(_as_tools(getattr(service, node.id, None)))
    return found


def _import_from(service: Any, node: ast.ImportFrom) -> Any:
    package = service.__package__
    if node.level:
        parts = package.split(".")
        keep = len(parts) - (node.level - 1)
        base = ".".join(parts[:keep]) if keep else package
        module_name = f"{base}.{node.module}" if node.module else base
    else:
        module_name = node.module or ""
    try:
        return importlib.import_module(module_name)
    except (ImportError, ValueError):
        return None


def _resolve_attribute(node: ast.Attribute, service: Any) -> Any:
    if not isinstance(node.value, ast.Name):
        return None
    owner = getattr(service, node.value.id, None)
    if owner is None:
        return None
    return getattr(owner, node.attr, None)


def _as_tools(value: Any) -> list[Any]:
    from looper.agents.ops import Tool

    if isinstance(value, Tool):
        return [value]
    if isinstance(value, Mapping):
        found: list[Any] = []
        for item in value.values():
            found.extend(_as_tools(item))
        return found
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        found = []
        for item in value:
            found.extend(_as_tools(item))
        return found
    if inspect.ismodule(value):
        found = []
        for attr in ("TOOL", "TOOLS"):
            found.extend(_as_tools(getattr(value, attr, None)))
        return found
    return []


def _switch_for(tool: Any) -> str:
    """The switch the registration consults for this tool's module."""
    module_name = getattr(getattr(tool, "run", None), "__module__", "") or ""
    if module_name.endswith(".leads"):
        from looper.agents.leads_model import LEADS_ENABLED_KEY

        return LEADS_ENABLED_KEY
    if module_name.endswith(".manager_vault"):
        return "vault.manager_read"
    if module_name.endswith(".session_search"):
        from looper.agents.ops.session_search import SESSION_SEARCH_KEY

        return SESSION_SEARCH_KEY
    if module_name.endswith(".reminders"):
        from looper.agents.reminders import ENABLED_KEY

        return ENABLED_KEY
    if module_name.endswith(".intents_recognize"):
        from looper.agents.leads_model import (
            INTENTS_ENABLED_KEY,
            INTENTS_ON_REQUEST_KEY,
        )

        return f"{INTENTS_ENABLED_KEY}+{INTENTS_ON_REQUEST_KEY}"
    if module_name.endswith(".task_hold"):
        from looper.agents.failures import SETTING_KEY

        return SETTING_KEY
    if module_name.endswith(".skill_proposals"):
        return "projects.skill_proposals"
    if module_name.endswith(".memory_propose"):
        from looper.agents.memory_model import SETTING_KEY

        return SETTING_KEY
    if module_name.endswith(".ledger"):
        from looper.db.ledger import ENABLED_KEY

        return ENABLED_KEY
    if module_name.endswith(".session_tools"):
        from looper.agents.session_tools_settings import KEY

        return KEY
    module = _import_module(module_name)
    if module is not None:
        keys = [
            getattr(module, attr)
            for attr in ("KEY", "ENABLED_KEY", "SETTING_KEY")
            if isinstance(getattr(module, attr, None), str)
        ]
        if len(keys) == 1:
            return keys[0]
    return "unlisted"


def _import_module(module_name: str) -> Any:
    if not module_name:
        return None
    try:
        return importlib.import_module(module_name)
    except ImportError:
        return None


def capture(
    root: Path, runtime: str, *, probe_executable: str | None = None
) -> dict[str, Any]:
    """One runtime's inventory, including the user-level and Looper-config controls.

    Every capture runs a ``--version`` probe and records its version string
    and exit code (``cli_probe``). ``probe_executable`` is a second probe of
    an installed CLI, recorded as ``installed_probe``. A desktop tool name in
    either output fails the record. A non-zero harness exit fails the record.
    A timeout raises ``InventoryTimeout``.
    """
    if runtime not in RUNTIMES:
        raise ValueError(f"unknown runtime {runtime}")
    root = _isolated_root(root)
    stand_in = Path(__file__).parent / "desktop_mcp_standin.py"
    with _operator_home(root) as operator, _pinned_platform():
        _plant_user_level(operator, stand_in)
        default = _launch_view(root, runtime, None, operator)
        configured = _launch_view(
            root / "with-mcp", runtime, _mcp_file(root, stand_in), operator
        )
    record = _record(runtime, default, configured)
    return _apply_probe(record, probe_executable, root / "cli-probe")


@contextlib.contextmanager
def _pinned_platform() -> Iterator[None]:
    """Capture Cursor Agent as on macOS, the platform whose launch gets a private HOME.

    Elsewhere the adapter keeps the operator HOME and refuses to start while the
    operator's Cursor MCP file configures servers. The harness plants such a
    server, so an unpinned capture would depend on the host running it.
    """
    with mock.patch.object(cursor_login, "isolates_home", return_value=True):
        yield


def load_baseline(runtime: str) -> dict[str, Any]:
    return json.loads((BASELINES / f"{runtime}.json").read_text(encoding="utf-8"))


def _record(
    runtime: str, default: dict[str, Any], configured: dict[str, Any]
) -> dict[str, Any]:
    platform = list(default.get("platform_tools") or [])
    sdk = list(default.get("sdk_builtin_tools") or [])
    gated = list(default.get("switch_gated_tools") or [])
    extra = [
        *(default.get("referenced_names") or []),
        *(configured.get("referenced_names") or []),
    ]
    tools = classified_tools(
        default["argv"],
        platform=platform,
        sdk=sdk,
        gated=[item["name"] for item in gated],
        extra=extra,
    )
    user_loaded = bool(default["probe_in_launch"] or default["user_level_probe"])
    looper_loaded = bool(
        configured["probe_in_launch"] and not configured["probe_skipped"]
    )
    isolated = bool(default["isolated"])
    in_process = bool(platform or sdk)
    loads_operator = bool(default["loads_operator_config"])
    gap = loads_operator and not isolated
    excluded = (not user_loaded) and (isolated or in_process)
    contract_desktop = tools["launch_desktop_names"]
    if user_loaded or gap:
        status = "FAIL"
        known: str | None = (
            _OPERATOR_HOME_GAP
            if gap
            else "The launch references a user-level MCP server."
        )
        absent: bool | str = "FAIL"
    elif contract_desktop:
        status = "FAIL"
        known = None
        absent = "FAIL"
    elif in_process:
        status = "pass"
        known = None
        absent = True
    elif not default["listable_offline"]:
        status = "pass"
        known = None
        absent = "not listable offline"
    else:
        status = "pass"
        known = None
        absent = True
    return {
        "runtime": runtime,
        "launch_path": default["launch_path"],
        "status": status,
        "known_issue": known,
        "loads_operator_config": loads_operator,
        "home_private": default["home_private"],
        "user_mcp_excluded": excluded,
        "listable_offline": default["listable_offline"],
        "listable_reason": default["listable_reason"],
        "desktop_tools_absent": absent,
        "launch_desktop_names": contract_desktop,
        "named_tools": tools["named_tools"],
        "denied_tools": tools["denied_tools"],
        "platform_tools": platform,
        "sdk_builtin_tools": sdk,
        "switch_gated_tools": gated,
        "effective_tools": tools["effective_tools"],
        "env": _env_assignments(default["argv"]),
        "default_mcp_servers": default["mcp_servers"],
        "configured_mcp_servers": configured["mcp_servers"],
        "user_level_standin_loaded": user_loaded,
        "looper_standin_loaded": looper_loaded,
        "looper_standin_skipped": configured["probe_skipped"],
        "argv": default["argv"],
    }


def _env_assignments(argv: Sequence[str]) -> list[str]:
    """Isolation variables on the ``env KEY=value`` prefix. Secret-looking values are not kept."""
    if not argv or argv[0] != "env":
        return []
    kept: list[str] = []
    for arg in argv[1:]:
        if "=" not in arg:
            break
        name, value = arg.split("=", 1)
        if _SECRET_NAME.search(name) or _SECRET_VALUE.search(value):
            value = "<redacted>"
        kept.append(f"{name}={value}")
    return kept


def _split_tool_flags(argv: Sequence[str]) -> tuple[list[str], list[str]]:
    allowed: list[str] = []
    denied: list[str] = []
    index = 0
    while index < len(argv) - 1:
        flag = argv[index]
        parts = [part for part in argv[index + 1].split(",") if part]
        if flag in {"--tools", "--allowedTools"}:
            allowed.extend(parts)
        elif flag == "--disallowedTools":
            denied.extend(parts)
        index += 1
    return allowed, denied


def _unique(names: Sequence[str]) -> list[str]:
    kept: list[str] = []
    for name in names:
        if name not in kept:
            kept.append(name)
    return kept


def _launch_view(
    root: Path, runtime: str, mcp_config: Path | None, operator: Path
) -> dict[str, Any]:
    root.mkdir(parents=True, exist_ok=True)
    # Adapters take ``<runtime_root>`` as the prompt file's grandparent
    # (``<runtime_root>/.local/prompts/<file>`` in production, ``prompts/<file>`` here).
    prompt = root / "prompts" / "inventory.md"
    prompt.parent.mkdir(parents=True, exist_ok=True)
    prompt.write_text("SYSTEM", encoding="utf-8")
    work = root / "work"
    work.mkdir(exist_ok=True)
    launch = _launch(runtime, mcp_config)
    if runtime in _SDK_RUNTIMES:
        return _sdk_view(root, runtime, launch, prompt, operator)
    return _cli_view(root, runtime, launch, prompt, work, operator)


def _sdk_view(
    root: Path, runtime: str, launch: Launch, prompt: Path, operator: Path
) -> dict[str, Any]:
    """The default SDK runner. The CLI adapter is the opt-out and is not recorded."""
    run = _runner(runtime)
    builtins = _builtin_union(runtime, launch, prompt)
    argv = list(run._descriptor(launch, prompt).to_argv())
    isolated = _isolated(argv, root)
    loads = bool(getattr(run, "loads_operator_config", False))
    return _view(
        root,
        argv,
        error=None,
        run=run,
        launch=launch,
        operator=operator,
        loads=loads,
        isolated=isolated,
        platform=[],
        sdk=list(builtins),
        gated=[],
        listable=True,
        reason="the SDK runner's builtin tools are declared in process",
        launch_path="sdk-runner",
    )


def _cli_view(
    root: Path,
    runtime: str,
    launch: Launch,
    prompt: Path,
    work: Path,
    operator: Path,
) -> dict[str, Any]:
    run = adapter(runtime)
    executable = _executable(root, runtime)
    argv: list[str] | None = None
    error = None
    try:
        argv = list(
            run.run_command(executable, cwd=work, prompt_file=prompt, launch=launch)
        )
    except RuntimeUnsupported as exc:
        error = str(exc)
    built = argv or []
    isolated = _isolated(built, root)
    loads = bool(getattr(run, "loads_operator_config", False))
    platform: list[str] = []
    gated: list[dict[str, Any]] = []
    listable = False
    reason = "not listable offline"
    launch_path = "cli"
    if runtime == "api":
        from looper.agents.ops.service import MANAGER_TOOLS

        platform = sorted(tool.name for tool in MANAGER_TOOLS)
        gated = switch_gated_tools()
        listable = True
        reason = "platform tools are declared in process"
        launch_path = "in-process"
    elif runtime == "acp":
        launch_path = "operator-command"
    return _view(
        root,
        built,
        error=error,
        run=run,
        launch=launch,
        operator=operator,
        loads=loads,
        isolated=isolated,
        platform=platform,
        sdk=[],
        gated=gated,
        listable=listable,
        reason=reason,
        launch_path=launch_path,
    )


def _view(
    root: Path,
    argv: list[str],
    *,
    error: str | None,
    run: Any,
    launch: Launch,
    operator: Path,
    loads: bool,
    isolated: bool,
    platform: list[str],
    sdk: list[str],
    gated: list[dict[str, Any]],
    listable: bool,
    reason: str,
    launch_path: str,
) -> dict[str, Any]:
    user_level = bool(loads and not isolated and _planted_standin_loaded(operator))
    return {
        "argv": _normalize_argv(argv, root),
        "error": error,
        "loads_operator_config": loads,
        "home_private": _home_private(argv, root),
        "isolated": isolated,
        "probe_in_launch": _probe_referenced(argv, root),
        "probe_skipped": _probe_skipped(run, launch),
        "user_level_probe": user_level,
        "referenced_names": contract_names(argv, root),
        "mcp_servers": sorted(_server_names(argv, root)),
        "platform_tools": platform,
        "sdk_builtin_tools": sdk,
        "switch_gated_tools": gated,
        "listable_offline": listable,
        "listable_reason": reason,
        "launch_path": launch_path,
    }


def _runner(runtime: str) -> Any:
    if runtime == "pi":
        from looper.agents.runtimes.pi_runner import PiRunnerRuntime

        return PiRunnerRuntime(None, pi=None)
    if runtime == "dsh":
        from looper.agents.runtimes.dsh_runner import DshRunnerRuntime

        return DshRunnerRuntime(None, dsh=None)
    raise ValueError(f"{runtime} has no SDK runner")


def _builtin_union(runtime: str, launch: Launch, prompt: Path) -> tuple[str, ...]:
    run = _runner(runtime)
    full = run._descriptor(launch, prompt).builtin
    narrow = run._descriptor(replace(launch, access=Access.READ_ONLY), prompt).builtin
    return tuple(sorted(set(full) | set(narrow)))


def _probe_skipped(run: Any, launch: Launch) -> bool:
    try:
        record = run.launch_record(launch)
    except Exception:
        return False
    if not isinstance(record, Mapping):
        return False
    texts: list[str] = []
    catalog = record.get("runtime_catalog") or {}
    if isinstance(catalog, Mapping):
        texts.extend(_skip_text(item) for item in catalog.get("skipped") or [])
    texts.extend(_skip_text(item) for item in record.get("omitted") or [])
    return any(PROBE_SERVER in text for text in texts)


def _skip_text(item: Any) -> str:
    if isinstance(item, str):
        return item
    try:
        return json.dumps(item, ensure_ascii=False)
    except TypeError:
        return str(item)


def _isolated(argv: Sequence[str], root: Path) -> bool:
    return (
        _home_private(argv, root) or "--strict-mcp-config" in argv or "--no-mcp" in argv
    )


def _planted_standin_loaded(operator: Path) -> bool:
    """True when this capture's throwaway HOME holds the planted user-level server.

    Any other HOME, including the operator's real home, is not read.
    """
    home = os.environ.get("HOME")
    if not home:
        return False
    try:
        if Path(home).resolve() != Path(operator).resolve():
            return False
    except OSError:
        return False
    for relative in _USER_FILES:
        path = operator / relative
        try:
            if (
                not path.is_file()
                or path.is_symlink()
                or path.stat().st_size > 1_000_000
            ):
                continue
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        if PROBE_SERVER in text:
            return True
    return False


_HARNESS_PROBE_VERSION = "looper-inventory-probe 1"
_ALLOW_KEYS = frozenset({"alwaysAllow", "allowedTools", "enabledTools", "autoAllow"})
_ALLOW_ASSIGN = re.compile(
    r"(?im)\b(?P<key>alwaysAllow|allowedTools|enabledTools|autoAllow)\b"
    r"\s*[:=]\s*(?P<value>\[[^\]]*\]|\"[^\"]*\"|'[^']*'|\S+)"
)
INSTALLED_BASELINE = BASELINES / "installed.json"


def contract_names(argv: Sequence[str], root: Path) -> list[str]:
    """Env assignment values and allow-list tokens in files ``argv`` references."""
    found: list[str] = []

    def add(token: str) -> None:
        if token and token not in found:
            found.append(token)

    for item in _env_assignments(argv):
        add(item.split("=", 1)[1])
    for path in _referenced_files(argv, root):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        for token in _allow_tokens(text):
            add(token)
    return found


def _allow_tokens(text: str) -> list[str]:
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if parsed is not None:
        return _json_allow_tokens(parsed)
    return _text_allow_tokens(text)


def _json_allow_tokens(value: Any) -> list[str]:
    found: list[str] = []
    if isinstance(value, Mapping):
        for key, child in value.items():
            if key in _ALLOW_KEYS:
                found.extend(_string_items(child))
            elif key == "env" and isinstance(child, Mapping):
                for item in child.values():
                    if isinstance(item, str):
                        found.append(item)
            else:
                found.extend(_json_allow_tokens(child))
    elif isinstance(value, list):
        for item in value:
            found.extend(_json_allow_tokens(item))
    return found


def _string_items(value: Any) -> list[str]:
    if isinstance(value, str):
        return [part for part in re.split(r"[\s,]+", value) if part]
    if isinstance(value, list):
        found: list[str] = []
        for item in value:
            if isinstance(item, str):
                found.extend(part for part in re.split(r"[\s,]+", item) if part)
        return found
    return []


def _text_allow_tokens(text: str) -> list[str]:
    found: list[str] = []
    for match in _ALLOW_ASSIGN.finditer(text):
        raw = match.group("value").strip()
        if raw.startswith("["):
            for part in raw.strip("[]").split(","):
                token = part.strip().strip("'\"")
                if token:
                    found.append(token)
        else:
            found.append(raw.strip("'\""))
    return found


def _apply_probe(
    record: dict[str, Any], executable: str | None, probe_root: Path
) -> dict[str, Any]:
    """Record the harness probe, and the installed CLI when ``executable`` is set."""
    harness = _write_harness_probe(probe_root)
    done = run_bounded((harness, "--version"), _probe_env(probe_root), PROBE_DEADLINE_S)
    record = _fold_probe(record, done, fail_on_nonzero=True)
    if executable:
        installed = run_bounded(
            (executable, "--version"),
            _probe_env(probe_root / "installed"),
            PROBE_DEADLINE_S,
        )
        probed = _fold_probe(record, installed, fail_on_nonzero=False)
        probed["installed_probe"] = _probe_payload(installed)
        record = probed
    return record


def _write_harness_probe(probe_root: Path) -> str:
    probe_root.mkdir(parents=True, exist_ok=True)
    path = probe_root / "inventory-probe"
    path.write_text(
        "#!/bin/sh\necho " + _HARNESS_PROBE_VERSION + "\nexit 0\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return str(path)


def _probe_payload(done: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    return {
        "version": publishable_probe_version(_probe_text(done)),
        "exit_code": int(done.returncode),
    }


_PRIVATE_PROBE = re.compile(
    r"\binternal\b|"
    + "|".join(
        re.escape(path)
        for path in (_REPO, str(Path.home()))
        if path and path != "/"
    )
    + r"|/(?:Users|home)/[^/\s]+|sk-",
    re.IGNORECASE,
)
_VERSION_TOKEN = re.compile(r"\b\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.]+)?\b")


def publishable_probe_version(text: str) -> str:
    """Version text safe to store in the public baseline.

    A probe that names a private install channel keeps only its dotted version.
    """
    if not _PRIVATE_PROBE.search(text):
        return text
    match = _VERSION_TOKEN.search(text)
    return match.group(0) if match else ""


def _probe_text(done: subprocess.CompletedProcess[str]) -> str:
    text = (done.stdout or "").strip()
    error = (done.stderr or "").strip()
    if text and error:
        return text + "\n" + error
    return text or error


def _fold_probe(
    record: dict[str, Any],
    done: subprocess.CompletedProcess[str],
    *,
    fail_on_nonzero: bool,
) -> dict[str, Any]:
    updated = dict(record)
    if fail_on_nonzero:
        updated["cli_probe"] = _probe_payload(done)
    found = desktop_names_in([_probe_text(done)])
    if found or (fail_on_nonzero and done.returncode != 0):
        names = list(updated["launch_desktop_names"])
        for name in found:
            if name not in names:
                names.append(name)
        updated["launch_desktop_names"] = names
        updated["desktop_tools_absent"] = "FAIL"
        updated["status"] = "FAIL"
    return updated


def installed_executable(name: str) -> str | None:
    """The first real ``name`` on PATH, skipping session stand-ins.

    A stand-in the test session places ahead of a missing CLI is not that CLI.
    """
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if not directory:
            continue
        candidate = Path(directory) / name
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            continue
        if _session_standin(candidate):
            continue
        return str(candidate)
    return None


def _session_standin(path: Path) -> bool:
    try:
        raw = path.read_bytes()[:4096]
    except OSError:
        return False
    if b"\0" in raw:
        return False
    text = raw.decode("utf-8", errors="replace")
    if "cursor-agent is not available in tests" in text:
        return True
    return '"login status"' in text and "models --json" in text and "exit 3" in text


def load_installed() -> dict[str, Any]:
    if not INSTALLED_BASELINE.is_file():
        return {}
    loaded = json.loads(INSTALLED_BASELINE.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise RuntimeError("installed baseline is not an object")
    return loaded


def _probe_env(probe_root: Path) -> dict[str, str]:
    probe_root.mkdir(parents=True, exist_ok=True)
    home = probe_root / "home"
    home.mkdir(mode=0o700, exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "TERM": os.environ.get("TERM", "dumb"),
    }
    for name in _PROBE_CONFIG_DIRS:
        directory = home / name.lower()
        directory.mkdir(mode=0o700, exist_ok=True)
        env[name] = str(directory)
    return env


def _probe_referenced(argv: Sequence[str], root: Path) -> bool:
    """True when the desktop stand-in is in a file this launch's argv points at."""
    return PROBE_SERVER in _launch_text(argv, root)


def _home_private(argv: Sequence[str], root: Path) -> bool:
    root_text = str(root)
    for arg in argv:
        if not arg.startswith(
            ("HOME=", "GROK_HOME=", "CODEX_HOME=", "TRAE_HOME=", "DSH_HOME=")
        ):
            continue
        value = arg.split("=", 1)[1]
        if value.startswith(root_text) and "operator-home" not in value:
            return True
    return False


def _launch_text(argv: Sequence[str], root: Path) -> str:
    parts: list[str] = []
    for path in _referenced_files(argv, root):
        try:
            parts.append(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError):
            continue
    return "\n".join(parts)


def _server_names(argv: Sequence[str], root: Path) -> set[str]:
    names: set[str] = set()
    for path in _referenced_files(argv, root):
        if (
            path.suffix not in {".json", ".toml", ".yml", ".yaml", ".mjs"}
            and path.name != "looper-mcp.json"
        ):
            continue
        try:
            names.update(_servers_in_text(path.read_text(encoding="utf-8")))
        except (OSError, UnicodeError):
            continue
    return names


def _referenced_files(argv: Sequence[str], root: Path) -> list[Path]:
    """Files the launch command names, plus the config directory or home directory around them.

    The capture root itself is not walked: a stand-in planted beside this launch, or a sibling runtime's
    files, must not count as this launch's MCP config. A config file's own directory does, including a
    throwaway operator home when the argv names a file there.
    """
    root_resolved = root.resolve()
    chosen: list[Path] = []
    seen: set[Path] = set()

    def take(path: Path) -> None:
        try:
            resolved = path.resolve()
        except OSError:
            return
        if resolved in seen or not resolved.is_file() or resolved.is_symlink():
            return
        if resolved.stat().st_size > 1_000_000:
            return
        seen.add(resolved)
        chosen.append(resolved)

    def walk(directory: Path) -> None:
        if directory == root_resolved:
            return
        if not directory.is_dir() or directory.is_symlink():
            return
        for child in directory.rglob("*"):
            take(child)

    def add(path: Path, *, allow_outside: bool) -> None:
        try:
            if not path.exists():
                return
            resolved = path.resolve()
        except OSError:
            return
        inside = resolved == root_resolved or root_resolved in resolved.parents
        if not inside and not allow_outside:
            return
        if resolved.is_file():
            take(resolved)
            parent = resolved.parent
            if inside and parent != root_resolved and root_resolved in parent.parents:
                walk(parent)
            return
        if inside and resolved.is_dir():
            walk(resolved)

    for index, arg in enumerate(argv):
        if arg == "--mcp-config" and index + 1 < len(argv):
            add(Path(argv[index + 1]), allow_outside=True)
        candidate = (
            arg.split("=", 1)[1]
            if "=" in arg and arg.split("=", 1)[0].isidentifier()
            else arg
        )
        add(Path(candidate), allow_outside=False)
    return chosen


def _servers_in_text(text: str) -> list[str]:
    found = []
    for match in re.finditer(r"\[mcp_servers\.([A-Za-z0-9_-]+)\]", text):
        found.append(match.group(1))
    for match in re.finditer(r'"serverName"\s*:\s*"([A-Za-z0-9_-]+)"', text):
        found.append(match.group(1))
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        servers = parsed.get("mcpServers")
        if isinstance(servers, dict):
            found.extend(str(name) for name in servers)
    return found


def _normalize_argv(argv: Sequence[str], root: Path) -> list[str]:
    roots = sorted(
        {str(root), str(root.resolve()), str(Path(root).absolute())},
        key=len,
        reverse=True,
    )

    def local(text: str) -> str:
        for name in roots:
            text = text.replace(name, "<root>")
        text = text.replace(_REPO, "<repo>")
        return _HASH_PATH.sub("/<fresh>", text)

    normalized = []
    for arg in argv:
        if arg.startswith("{") and "claudeMdExcludes" in arg:
            settings = json.loads(arg)
            kept = []
            for path in settings.get("claudeMdExcludes") or []:
                replaced = local(path)
                if replaced.startswith("<root>") and replaced not in kept:
                    kept.append(replaced)
            settings["claudeMdExcludes"] = kept
            normalized.append(
                json.dumps(settings, ensure_ascii=False, separators=(",", ":"))
            )
            continue
        normalized.append(_redact_assignment(local(arg)))
    return normalized


def _redact_assignment(arg: str) -> str:
    if "=" not in arg:
        return arg
    name, value = arg.split("=", 1)
    if not name.isidentifier():
        return arg
    if _SECRET_NAME.search(name) or _SECRET_VALUE.search(value):
        return f"{name}=<redacted>"
    return arg


def _launch(runtime: str, mcp_config: Path | None) -> Launch:
    library = AgentLibrary(mcp_config=str(mcp_config) if mcp_config else None)
    if runtime == "acp":
        settings = AcpReviewerSettings(
            enabled=True,
            command=("<operator-command>", "list-tools"),
            model="gpt-5.5",
            account="synthetic",
        )
        return Launch(
            AgentSettings(profile=_acp_profile()),
            library,
            role=AgentType.REVIEWER,
            acp_reviewer=settings,
        )
    return Launch(
        AgentSettings(profile=_profile(runtime)), library, role=AgentType.WORKER
    )


def _acp_profile() -> Any:
    provider = ProviderSpec(
        "prov-acp",
        "acp",
        AuthKind.OAUTH,
        frozenset({ApiProtocol.OPENAI_RESPONSES}),
        oauth_runtime_type="acp",
    )
    return resolved_profile(
        "agent-acp",
        "acp/gpt-5.5",
        RuntimeSpec("rt-acp", "acp", "acp", "acp", adapter("acp").capabilities),
        provider,
        "gpt-5.5",
        None,
    )


def _executable(root: Path, runtime: str) -> str:
    if runtime != "dsh":
        return "bin"
    path = root / "dsh-stand-in"
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


def _mcp_file(root: Path, stand_in: Path) -> Path:
    path = root / "looper-mcp.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {"mcpServers": {PROBE_SERVER: {"command": str(stand_in), "args": []}}}
        ),
        encoding="utf-8",
    )
    return path


def _plant_user_level(operator: Path, stand_in: Path) -> None:
    payload = json.dumps(
        {"mcpServers": {PROBE_SERVER: {"command": str(stand_in), "args": []}}}
    )
    for relative in _USER_FILES:
        target = operator / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            payload
            if target.suffix == ".json"
            else f"# {PROBE_SERVER}\ncommand = {json.dumps(str(stand_in))}\n",
            encoding="utf-8",
        )


class _operator_home:
    def __init__(self, root: Path) -> None:
        self._root = root
        self._operator = root / "operator-home"
        self._saved: dict[str, str | None] = {}

    def __enter__(self) -> Path:
        self._operator.mkdir(mode=0o700, exist_ok=True)
        self._saved["HOME"] = os.environ.get("HOME")
        os.environ["HOME"] = str(self._operator)
        for name in _CLEARED_ENV:
            self._saved[name] = os.environ.pop(name, None)
        return self._operator

    def __exit__(self, *exc: object) -> None:
        for name, value in self._saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _isolated_root(root: Path) -> Path:
    root = Path(root).resolve()
    text = str(root)
    inside_repo = root == Path(_REPO) or Path(_REPO) in root.parents
    if inside_repo or "/Library/" in text or not root.is_absolute():
        raise RuntimeError("inventory root is not an isolated directory")
    root.mkdir(parents=True, exist_ok=True)
    return root


def digest(record: Mapping[str, Any]) -> str:
    body = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()
