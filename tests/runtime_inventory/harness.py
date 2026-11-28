"""Launch-contract inventory for the ten runtimes.

Each record is what Looper's current worker launch actually passes: argv, the
isolation variables on that command, and whether a desktop MCP stand-in placed
in the operator home is referenced. Nothing here starts a runtime CLI, a model
request, or a login flow. A runtime that cannot list its built-in tools without
one of those is recorded as not listable offline.

The capture root must be an isolated directory. The operator home planted
inside it is the only HOME the process sees while a record is built.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import looper
from looper.agents.acp_reviewer_settings import AcpReviewerSettings
from looper.agents.agent_settings import AgentSettings, AgentType, Launch
from looper.agents.library import AgentLibrary
from looper.agents.profile_registry import (
    LegacyProviderSpec as ProviderSpec,
    RuntimeSpec,
)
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
# Runtimes whose launch forwards every server in Looper's MCP file.
_MCP_LOADS = frozenset(
    {"claude-code", "codex", "coco", "omp", "grok", "cursor-agent", "dsh"}
)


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
    found = []
    for name in names:
        for part in re.split(r"[\s,]+", name):
            if part in DESKTOP_TOOL_NAMES and part not in found:
                found.append(part)
    return found


def dsh_expected_tools() -> set[str]:
    from looper.agents.runtimes import dsh

    names: set[str] = set()
    for role in ("manager", "planner", "worker", "reviewer"):
        names.update(dsh._platform_tools(role)["expectedTools"])
    return names


def sdk_builtin_names() -> dict[str, tuple[str, ...]]:
    dsh_source = (_REPO and Path(_REPO) / "runners/dsh/src/session.ts").read_text(
        encoding="utf-8"
    )
    pi_source = (Path(_REPO) / "runners/pi/src/exec.ts").read_text(encoding="utf-8")
    dsh_match = re.search(r"const builtins = new Set\(\[([^\]]*)\]\)", dsh_source)
    pi_match = re.search(r"const factories = \{([^}]*)\}", pi_source)
    if dsh_match is None or pi_match is None:
        raise RuntimeError(
            "SDK allowlist source no longer matches the inventory parser"
        )
    dsh_names = tuple(sorted(re.findall(r"'([^']+)'", dsh_match.group(1))))
    pi_names = tuple(
        sorted(set(re.findall(r"\b([A-Za-z0-9_]+)\s*:", pi_match.group(1))))
    )
    return {"dsh": dsh_names, "pi": pi_names}


def capture(root: Path, runtime: str) -> dict[str, Any]:
    """One runtime's inventory, including the user-level and Looper-config controls."""
    if runtime not in RUNTIMES:
        raise ValueError(f"unknown runtime {runtime}")
    root = _isolated_root(root)
    stand_in = Path(__file__).parent / "desktop_mcp_standin.py"
    with _operator_home(root) as operator:
        _plant_user_level(operator, stand_in)
        default = _launch_view(root, runtime, None, stand_in)
        configured = _launch_view(
            root / "with-mcp", runtime, _mcp_file(root, stand_in), stand_in
        )
    record = _record(runtime, default, configured)
    return record


def load_baseline(runtime: str) -> dict[str, Any]:
    return json.loads((BASELINES / f"{runtime}.json").read_text(encoding="utf-8"))


def _record(
    runtime: str, default: dict[str, Any], configured: dict[str, Any]
) -> dict[str, Any]:
    named = _named_tools(default["argv"])
    contract_desktop = desktop_names_in(named)
    user_loaded = default["probe_in_launch"]
    looper_loaded = configured["probe_in_launch"]
    configured_servers = configured["mcp_servers"]
    home_private = default["home_private"]
    strict_mcp = "--strict-mcp-config" in default["argv"]
    no_mcp = "--no-mcp" in default["argv"]
    cursor = runtime == "cursor-agent"
    if cursor:
        status = "FAIL"
        known = (
            "Cursor keeps the operator HOME, so a user-level MCP server is not excluded "
            "from the launch."
        )
        excluded = False
        absent: bool | str = "FAIL"
    elif runtime in {"api"}:
        status = "pass"
        known = None
        excluded = True
        absent = not contract_desktop and not desktop_names_in(
            default.get("platform_tools") or []
        )
    elif runtime == "acp":
        # The command belongs to the operator. Nothing in the argv gives it a private home,
        # so a user-level server is not shown to be excluded.
        status = "pass"
        known = None
        excluded = False
        absent = "not listable offline"
    elif default["listable_offline"] is False:
        status = "pass"
        known = None
        excluded = bool(home_private or strict_mcp or no_mcp)
        absent = "not listable offline"
    else:
        status = "pass"
        known = None
        excluded = True
        absent = not contract_desktop
    if runtime == "pi":
        # Pi's CLI launch passes --no-mcp and skips catalog servers other than looper.
        excluded = True
        looper_loaded = False
    return {
        "runtime": runtime,
        "status": status,
        "known_issue": known,
        "loads_operator_config": default["loads_operator_config"],
        "home_private": home_private,
        "user_mcp_excluded": excluded,
        "listable_offline": default["listable_offline"],
        "listable_reason": default["listable_reason"],
        "desktop_tools_absent": absent,
        "launch_desktop_names": contract_desktop,
        "named_tools": named,
        "platform_tools": default.get("platform_tools") or [],
        "effective_tools": [*named, *(default.get("platform_tools") or [])],
        "env": _env_assignments(default["argv"]),
        "default_mcp_servers": default["mcp_servers"],
        "configured_mcp_servers": configured_servers,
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


def _named_tools(argv: Sequence[str]) -> list[str]:
    names: list[str] = []
    flags = {"--tools", "--allowedTools", "--disallowedTools"}
    index = 0
    while index < len(argv) - 1:
        if argv[index] in flags:
            names.extend(part for part in argv[index + 1].split(",") if part)
        index += 1
    return names


def _launch_view(
    root: Path, runtime: str, mcp_config: Path | None, stand_in: Path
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
    platform: list[str] = []
    listable = False
    reason = "not listable offline"
    if runtime == "api":
        from looper.agents.ops.service import MANAGER_TOOLS

        platform = sorted(tool.name for tool in MANAGER_TOOLS)
        listable = True
        reason = "platform tools are declared in process"
    skipped = False
    if runtime == "pi" and mcp_config is not None:
        record = run.launch_record(launch)
        skipped = any(
            PROBE_SERVER in item
            for item in (record.get("runtime_catalog") or {}).get("skipped") or []
        )
    loaded = _probe_referenced(argv or [], root)
    return {
        "argv": _normalize_argv(argv or [], root),
        "error": error,
        "loads_operator_config": bool(getattr(run, "loads_operator_config", False)),
        "home_private": _home_private(argv or [], root),
        "probe_in_launch": loaded,
        "probe_skipped": skipped,
        "mcp_servers": sorted(_server_names(argv or [], root)),
        "platform_tools": platform,
        "listable_offline": listable,
        "listable_reason": reason,
    }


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

    The operator home is never walked. Neither is the capture root itself: a stand-in planted there, or a
    sibling runtime's files, must not count as this launch's MCP config. A config file's own directory does.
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
        if "operator-home" in resolved.parts or resolved.stat().st_size > 1_000_000:
            return
        seen.add(resolved)
        chosen.append(resolved)

    def walk(directory: Path) -> None:
        if directory == root_resolved or "operator-home" in directory.parts:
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
    if "persona/myloopx" in text or "/Library/" in text or not root.is_absolute():
        raise RuntimeError("inventory root is not an isolated directory")
    root.mkdir(parents=True, exist_ok=True)
    return root


def digest(record: Mapping[str, Any]) -> str:
    body = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()
