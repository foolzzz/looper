"""DSH native ACP v1 runtime (``dsh --profile acp``) with Option-A blank warm pooling.

Replaces the legacy host-owned SDK runner as the default transport for DSH
profiles (``[runtimes] dsh = "acp"``, per RFC 0002):

- **ACP v1 over ``AcpResidentSession``**: serves Manager, Planner, Task Manager,
  Worker, Reviewer, and Live Worker sessions through native ``dsh --profile acp``
  stdio JSON-RPC, streaming canonical events incrementally and cancelling turns
  via native ``session/cancel``.
- **Option-A blank-initialized ``WarmAcpPool``**: prewarms blank ACP processes
  keyed strictly on ``(runtime_name, executable, base_argv, account_key,
  permission_mode, state_dir)`` — explicitly excluding ``cwd``, ``prompt_file``,
  ``mcp_servers``, ``model``, and ``effort``. All catalog models of a provider
  are declared in ``llm-deepseek.models`` inside the deterministic ``--patch``
  file so one blank warm process switches models/effort per session via
  ``session/set_config_option`` using compact JSON (no whitespace).
- **In-process Streamable HTTP MCP**: attaches Looper's ``/api/agent/v1/mcp``
  endpoint over HTTP MCP (``type: "http"``) with Bearer authentication, avoiding
  per-session stdio MCP bridge child processes.
- **Permission boundaries**: ``dsh-acp``'s ``session/request_permission`` does
  not include tool ``kind`` or tool names, so ``read_only`` and
  ``platform_tools_only`` boundaries are enforced inside the DSH process via
  the deterministic ``--patch`` file (disabling shell/write/edit/applyPatch or
  all built-in tools respectively).
- **Hardened ``no_tools`` boundary**: every ``Launch.no_tools`` role delegates
  unchanged to ``DshRuntime`` (``dsh --profile headless`` with
  ``dsh_bootstrap.mjs`` and ``dsh_key_fd.cjs``).
- **Incremental JSONL usage readback**: ``DshJsonlUsageTracker`` tails
  ``$DSH_HOME/sessions/**/session*.jsonl`` off the event loop by byte offset per
  session so every turn reports exact bucketed tokens without double-counting.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import shutil
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar

from ... import child_env
from .. import file_io
from ..agent_settings import AgentType
from ..chat_scopes import LaunchMode
from ..claude_cli import iter_lines
from ..profile_registry import RegistryError
from . import (
    ADAPTERS,
    ApiProtocol,
    AuthKind,
    PromptBlock,
    ResidentTransport,
    ResultShape,
    RuntimeUnsupported,
    dsh,
    dsh_runner,
    instructions,
    runtime_prompt_text,
)
from .acp_channel import INIT_TIMEOUT_SEC, PROTOCOL_VERSION, SESSION_TIMEOUT_SEC
from .acp_resident import AcpResidentSession, AcpResidentSpec, AcpUnavailable
from .agy import _acp_http_headers
from .channel import DeliveryResult
from .warm_pool import WarmAcpPool, WarmProcessKey, schedule_initialized_prewarm

if TYPE_CHECKING:
    from ..agent_settings import Launch
    from .channel import RunChannel

logger = logging.getLogger(__name__)

SUPPORTED_VERSION = dsh.SUPPORTED_VERSION
ISOLATION_ID = "dsh-acp/v1"
PROVIDER_ROUTE = dsh.PROVIDER_ID
OPENAI_PROVIDER_ROUTE = dsh.OPENAI_PROVIDER_ID
KEY_ENV = dsh.KEY_ENV
DEFAULT_EXECUTABLE = dsh.DshRuntime.default_executable
_PACKAGE = dsh._PACKAGE

PERM_FULL = "full"
PERM_READ_ONLY = "read_only"
PERM_PLATFORM_TOOLS = "platform_tools_only"
VALID_PERMISSION_MODES = frozenset({PERM_FULL, PERM_READ_ONLY, PERM_PLATFORM_TOOLS})

_RESIDENT_ROLES = (
    AgentType.MANAGER,
    AgentType.PLANNER,
    AgentType.TASK_MANAGER,
    AgentType.WORKER,
    AgentType.REVIEWER,
)

# Plugins disabled in every DSH ACP launch (0.3.0-rc.4 composition):
# telemetry, account/login, HMR, recommendations, reverse channels, subagents,
# workflows, goals, plan-mode, built-in web/skills/jobs, and permission presets.
ACP_BASE_DISABLED: tuple[str, ...] = (
    "hmr",
    "settings",
    "config-editor",
    "plugin-manager",
    "tool-plugin-manager",
    "credentials",
    "authorization",
    "deepseek-account",
    "llm-deepseek-account",
    "llm-pi-ai",
    "otel",
    "session-telemetry-otel",
    "session-log-deepseek",
    "plugin-package-inventory-deepseek",
    "session-title",
    "session-title-llm",
    "agent-instructions",
    "recommended-bundles",
    "tool-cordis",
    "mcp-manager",
    "upstream-skills",
    "cli-account",
    "action-cards",
    "creation-recommendations",
    "plugin-recommendations",
    "cordis-host-runner",
    "remote-access",
    "typert",
    "typert-loader",
    "typert-gateway",
    "subagent",
    "agent-team",
    "tool-agent-team",
    "subagent-spawn-in-process",
    "subagent-fork-in-process",
    "tool-subagent-control",
    "tool-subagent",
    "tool-subagent-fork",
    "ptc-runtime",
    "workflow-ptc",
    "tool-workflow",
    "goal",
    "goal-round-driver",
    "command-goal",
    "tool-goal",
    "plan-mode",
    "tool-todo",
    "mcp-resources",
    "command-feedback",
    "skill",
    "skill-filesystem",
    "tool-skill",
    "web",
    "web-search-deepseek",
    "web-deepseek-api",
    "web-fetch-http",
    "tool-web",
    "tool-jobs",
    "jobs",
    "permission",
)

# Extra plugins disabled for read_only mode (keeps read-only tool-fs and tool-fs-search).
ACP_READ_ONLY_DISABLED: tuple[str, ...] = (
    "tool-bash",
    "tool-pwsh",
    "bash-sandbox",
    "pwsh-sandbox",
)

# Extra plugins disabled for platform_tools_only mode (keeps only session-mounted MCP tools).
ACP_PLATFORM_TOOLS_DISABLED: tuple[str, ...] = (
    "tool-fs",
    "tool-fs-search",
    "tool-bash",
    "tool-pwsh",
    "bash-sandbox",
    "pwsh-sandbox",
    "working-directory-context",
)

# Read-only tool-fs configuration: only read and readImage are registered.
READ_ONLY_TOOL_FS_CONFIG: dict[str, Any] = {
    "read": True,
    "readImage": True,
    "write": False,
    "edit": False,
    "applyPatch": False,
}

_LOCAL_DIRNAME = Path("dsh") / "acp"
_MCP_TRANSPORT_ENV = "LOOPER_MCP_TRANSPORT"
CONSULT_META_FILE = ".looper-consult.json"


def _canonical_executable(executable: str) -> str:
    """Resolve an executable name or path consistently so WarmProcessKey matches across startup and sessions."""
    raw = str(executable).strip()
    if not raw:
        return raw
    found = shutil.which(raw)
    if found:
        try:
            return str(Path(found).resolve())
        except OSError:
            return found
    return raw


def _opt_out(cause: str) -> str:
    return (
        f"DSH ACP cannot start: {cause}; install {_PACKAGE} {SUPPORTED_VERSION}, "
        'or set [runtimes] dsh = "runner" or "cli" in the ops file; restart Looper'
    )


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def format_model_config_option(
    model: str,
    *,
    provider_route: str = PROVIDER_ROUTE,
    protocol: ApiProtocol | None = None,
    base_url: str = "",
) -> str:
    """Format the ACP ``model`` config option value as compact JSON (no whitespace).

    ``dsh-acp`` 0.3.0-rc.4 matches ``JSON.stringify([provider, model])`` verbatim
    in ``AcpModelControl``; any extra spaces cause ``unknown model option``.
    """
    eff_proto = (
        protocol
        if protocol is not None
        else (ApiProtocol.OPENAI_CHAT if provider_route == OPENAI_PROVIDER_ROUTE else ApiProtocol.ANTHROPIC_MESSAGES)
    )
    wire = dsh.wire_model_for(model, protocol=eff_proto, base_url=base_url)
    return json.dumps([provider_route, wire], separators=(",", ":"), ensure_ascii=False)


def _acp_provider_state_id(provider_id: str, protocol: ApiProtocol) -> str:
    """Separate on-disk state roots when one provider serves both Anthropic and OpenAI endpoints."""
    base = provider_id or "default"
    return base if protocol is ApiProtocol.ANTHROPIC_MESSAGES else f"{base}:{protocol.value}"


def permission_mode_for_launch(launch: Launch) -> str:
    """Resolve the DSH ACP permission mode for a tool-bearing launch."""
    if launch.platform_tools_only:
        return PERM_PLATFORM_TOOLS
    if launch.read_only:
        return PERM_READ_ONLY
    return PERM_FULL


def _normalize_catalog_models(
    catalog: Sequence[Any],
    *,
    extra_model: str | None = None,
    extra_context_window: int | None = None,
    protocol: ApiProtocol = ApiProtocol.ANTHROPIC_MESSAGES,
    base_url: str = "",
    override_extra_window: bool = False,
) -> list[dict[str, Any]]:
    """Build a deterministic, sorted model catalog list for a DSH provider."""
    by_id: dict[str, int | None] = {}
    for entry in catalog:
        if isinstance(entry, Mapping):
            raw_id = entry.get("id") or entry.get("name") or entry.get("model")
            window = entry.get("context_window") or entry.get("contextWindow")
        else:
            raw_id = getattr(entry, "name", None) or getattr(entry, "id", None)
            window = getattr(entry, "context_window", None)
        if not isinstance(raw_id, str) or not raw_id.strip():
            continue
        wire = dsh.wire_model_for(raw_id.strip(), protocol=protocol, base_url=base_url)
        valid_window = window if isinstance(window, int) and not isinstance(window, bool) and window > 0 else None
        existing = by_id.get(wire)
        if existing is None or (valid_window is not None and valid_window > existing):
            by_id[wire] = valid_window

    if extra_model and extra_model.strip():
        wire = dsh.wire_model_for(extra_model.strip(), protocol=protocol, base_url=base_url)
        valid_window = (
            extra_context_window
            if isinstance(extra_context_window, int) and not isinstance(extra_context_window, bool) and extra_context_window > 0
            else None
        )
        if wire not in by_id or (valid_window is not None and (override_extra_window or by_id[wire] is None)):
            by_id[wire] = valid_window

    models: list[dict[str, Any]] = []
    for wire_id in sorted(by_id):
        window = by_id[wire_id]
        item: dict[str, Any] = {
            "id": wire_id,
            "maxTokens": dsh.session_max_output_tokens(window),
        }
        if window is not None:
            item["contextWindow"] = window
        models.append(item)
    return models


_BUILTIN_WIRE_MODELS = frozenset(dsh.MODEL_MAP.values())
_OFFICIAL_CONTEXT_WINDOW = 1_048_576


def _uses_builtin_catalog(models: Sequence[Mapping[str, Any]]) -> bool:
    """True when every configured model is covered by DSH's built-in catalog with standard 1M window."""
    if not models:
        return True
    for item in models:
        wire_id = item.get("id")
        if wire_id not in _BUILTIN_WIRE_MODELS:
            return False
        window = item.get("contextWindow")
        if window is not None and window != _OFFICIAL_CONTEXT_WINDOW:
            return False
    return True


def build_acp_patch(
    *,
    base_url: str,
    models: Sequence[Mapping[str, Any]] | None = None,
    permission_mode: str = PERM_FULL,
    default_effort: str = "high",
    provider_route: str = PROVIDER_ROUTE,
    protocol: ApiProtocol = ApiProtocol.ANTHROPIC_MESSAGES,
) -> list[dict[str, Any]]:
    """Build a deterministic, ``cwd``-free DSH ``--profile acp`` patch list.

    The patch depends only on ``(base_url, models, permission_mode, default_effort, protocol)``
    and never embeds ``cwd``, ``prompt_file``, ``mcp_servers``, or per-turn model
    selection, enabling Option-A blank ``WarmAcpPool`` sharing across sessions.
    When ``models`` is ``None`` under ``anthropic-messages``, DSH's built-in model
    catalog is preserved so one blank warm process serves every standard model
    without baking model ids into the patch.
    """
    if permission_mode not in VALID_PERMISSION_MODES:
        raise RuntimeUnsupported(f"unsupported DSH ACP permission mode: {permission_mode!r}")
    if protocol not in (ApiProtocol.ANTHROPIC_MESSAGES, ApiProtocol.OPENAI_CHAT):
        raise RuntimeUnsupported(f"unsupported DSH ACP protocol: {protocol!r}")
    if protocol is ApiProtocol.OPENAI_CHAT and provider_route == PROVIDER_ROUTE:
        provider_route = OPENAI_PROVIDER_ROUTE
    normalized_models: list[dict[str, Any]] | None = None
    default_model: str | None = None
    if models is not None:
        normalized_models = [dict(m) for m in models if isinstance(m, Mapping) and m.get("id")]
        if not normalized_models:
            raise RuntimeUnsupported("DSH ACP patch requires at least one configured model")
        normalized_models.sort(key=lambda item: str(item["id"]))
        default_model = str(normalized_models[0]["id"])
    elif protocol is ApiProtocol.OPENAI_CHAT:
        raise RuntimeUnsupported("DSH ACP OpenAI patch requires at least one configured model")
    effort = default_effort if default_effort in dsh.EFFORT_LEVELS else "high"

    disabled_ids: list[str] = [
        ("llm-deepseek" if protocol is ApiProtocol.OPENAI_CHAT and pid == "llm-pi-ai" else pid)
        for pid in ACP_BASE_DISABLED
    ]
    if permission_mode == PERM_READ_ONLY:
        disabled_ids.extend(ACP_READ_ONLY_DISABLED)
    elif permission_mode == PERM_PLATFORM_TOOLS:
        disabled_ids.extend(ACP_PLATFORM_TOOLS_DISABLED)

    rows: list[dict[str, Any]] = [
        {"id": plugin_id, "disabled": True}
        for plugin_id in dict.fromkeys(disabled_ids)
    ]

    if permission_mode == PERM_READ_ONLY:
        rows.append({"id": "tool-fs", "config": dict(READ_ONLY_TOOL_FS_CONFIG)})

    if protocol is ApiProtocol.OPENAI_CHAT:
        assert normalized_models is not None and default_model is not None
        rows.append(
            {
                "id": "agent-default-model",
                "config": {
                    "provider": provider_route,
                    "model": default_model,
                    "reasoningEffort": effort,
                },
            }
        )
        rows.append({"id": "acp", "config": {"provider": provider_route, "model": default_model}})
        rows.append(
            {
                "id": "llm-pi-ai",
                "config": {
                    "providers": {
                        provider_route: {
                            "api": "openai-completions",
                            "apiKeyEnv": KEY_ENV,
                            "baseURL": base_url,
                            "displayName": "Looper OpenAI",
                            "reasoning": effort,
                            "models": [
                                dsh.openai_pi_ai_model_entry(
                                    str(item["id"]),
                                    context_window=item.get("contextWindow"),
                                    max_tokens=item.get("maxTokens"),
                                )
                                for item in normalized_models
                            ],
                        }
                    }
                },
            }
        )
    else:
        llm_config: dict[str, Any] = {
            "apiKeyEnv": KEY_ENV,
            "baseURL": base_url,
            "reasoningEffort": effort,
        }
        if normalized_models is not None:
            llm_config["models"] = normalized_models
            rows.append({"id": "agent-default-model", "config": {"provider": provider_route, "model": default_model}})
            rows.append({"id": "acp", "config": {"provider": provider_route, "model": default_model}})
        rows.append({"id": "llm-deepseek", "config": llm_config})

    rows.extend(
        [
            {
                "id": "sandbox-policy",
                "config": {
                    "mode": "danger-full-access",
                    "workspaceRoot": {"__jsExpr": "process.cwd()"},
                },
            },
            {"id": "approval", "config": {"policy": "never"}},
            {
                "id": "session-persistence-jsonl",
                "config": {
                    "root": {"__jsExpr": "dshHomePath('sessions')"},
                    "compression": "none",
                },
            },
        ]
    )
    if default_model is not None:
        rows.append(
            {
                "id": "compaction-basic",
                "config": {
                    "auto": True,
                    "thresholdRatio": 0.8,
                    "headroomTokens": 65536,
                    "retainRatio": 0.16,
                    "maxTokens": 65536,
                    "compactionRetries": 1,
                    "maxOverflowRetries": 1,
                    "summarizationProvider": provider_route,
                    "summarizationModel": default_model,
                    "modelPolicies": [],
                },
            }
        )
    return rows


def write_acp_patch(local_dir: Path, patch_rows: Sequence[Mapping[str, Any]]) -> Path:
    """Write a deterministic, content-hashed patch file under ``<local>/dsh-acp/patches/``."""
    local = Path(local_dir).absolute()
    patches_dir = local / _LOCAL_DIRNAME / "patches"
    dsh._private_dir(patches_dir, root=local)
    canonical = json.dumps(list(patch_rows), ensure_ascii=False, sort_keys=True) + "\n"
    digest = _sha256(canonical)[:24]
    target = patches_dir / f"{digest}.json"
    if target.is_symlink():
        raise RuntimeUnsupported("DSH ACP patch file cannot be a symlink")
    if not target.is_file():
        dsh._write_private(target, canonical)
    return target


def acp_state_root(local_dir: Path, provider_id: str, permission_mode: str) -> Path:
    """Deterministic private state root for ``(provider_id, permission_mode)``."""
    if permission_mode not in VALID_PERMISSION_MODES:
        raise RuntimeUnsupported(f"unsupported DSH ACP permission mode: {permission_mode!r}")
    local = Path(local_dir).absolute()
    provider_hash = _sha256(provider_id or "default")[:16]
    return local / _LOCAL_DIRNAME / "state" / provider_hash / permission_mode


def _state_boundary_for(state_root: Path, *, patch_path: Path | None = None) -> Path | None:
    """Infer the trusted ``.local`` boundary for a DSH ACP state dir so macOS ``/var``/``/tmp`` symlinks above it are never walked."""
    root = Path(state_root).absolute()
    parents = root.parents
    if len(parents) >= 5 and parents[1].name == "state" and parents[2].name == "acp" and parents[3].name == "dsh":
        candidate = parents[4]
        if candidate.parent != candidate:
            return candidate
    if patch_path is not None:
        patch_parents = Path(patch_path).absolute().parents
        if (
            len(patch_parents) >= 4
            and patch_parents[0].name == "patches"
            and patch_parents[1].name == "acp"
            and patch_parents[2].name == "dsh"
        ):
            candidate = patch_parents[3]
            if candidate.parent != candidate and ".." not in root.parts and root.is_relative_to(candidate):
                return candidate
    return None


def ensure_state_dirs(state_root: Path, *, boundary: Path | None = None) -> dsh.DshHome:
    """Create private ``0o700`` subdirectories for ``state_root`` and return its ``DshHome``."""
    root = Path(state_root).absolute()
    if ".." in root.parts:
        raise RuntimeUnsupported("DSH state path cannot contain parent traversal")
    home = dsh.DshHome(root, root)
    boundary_abs = Path(boundary).absolute() if boundary is not None else None
    if boundary_abs is not None:
        if ".." in boundary_abs.parts:
            raise RuntimeUnsupported("DSH state boundary cannot contain parent traversal")
        if not root.is_relative_to(boundary_abs):
            raise RuntimeUnsupported("DSH state path must be inside its boundary")
        if boundary_abs != root:
            dsh._private_dir(root, root=boundary_abs)
        else:
            dsh._snapshot_parent(root.parent)
            dsh._private_dir(root, root=root)
    else:
        dsh._snapshot_parent(root.parent)
        dsh._private_dir(root, root=root)
    for directory in home.paths.values():
        dsh._private_dir(Path(directory), root=root)
    return home


def warm_process_key(
    *,
    executable: str,
    patch_path: str | Path,
    provider_id: str,
    permission_mode: str,
    dsh_home: str | Path,
) -> WarmProcessKey:
    """Build an RFC 0002 Option-A ``WarmProcessKey`` for DSH ACP.

    Explicitly excludes session-level fields (``cwd``, ``prompt_file``,
    ``mcp_servers``, ``model``, and ``effort``).
    """
    return WarmProcessKey(
        runtime_name="dsh",
        executable=str(executable),
        base_argv=("--profile", "acp", "--patch", os.path.normpath(os.fspath(patch_path))),
        account_key=provider_id or "default",
        permission_mode=permission_mode,
        state_dir=os.path.normpath(os.fspath(dsh_home)),
    )


def _acp_env_argv(executable: str, patch_path: str | Path, state_root: Path) -> list[str]:
    """Build the spawned argv with private ``HOME``/``DSH_HOME``/``XDG_*`` bindings."""
    home = dsh.DshHome(state_root, state_root)
    return [
        "env",
        *(f"{name}={value}" for name, value in home.paths.items()),
        str(executable),
        "--profile",
        "acp",
        "--patch",
        str(patch_path),
    ]


def acp_mcp_servers(
    mcp_config: str | Path | None,
    visible: Mapping[str, str] | None = None,
    *,
    read_only: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Translate ``--mcp-config`` entries into ACP ``McpServer`` objects for ``dsh --profile acp``.

    Prefers in-process Streamable HTTP MCP (``type: "http"``) whenever an HTTP
    entry is present OR when Looper's own ``looper`` server carries
    ``LOOPER_AGENT_URL`` and ``LOOPER_AGENT_TOKEN`` (unless ``LOOPER_MCP_TRANSPORT=stdio``
    explicitly requests stdio). External non-``looper`` MCP servers are omitted in
    ``read_only`` mode.
    """
    if not mcp_config:
        return [], []
    env_map = visible if visible is not None else {}
    force_stdio = (env_map.get(_MCP_TRANSPORT_ENV) or os.environ.get(_MCP_TRANSPORT_ENV, "")).strip().lower() == "stdio"
    restored = {name: env_map[name] for name in ("PATH", "HOME") if env_map.get(name)}
    raw = json.loads(Path(mcp_config).read_text(encoding="utf-8"))
    servers = raw.get("mcpServers") if isinstance(raw, Mapping) else None
    if not isinstance(servers, Mapping):
        return [], []
    passed: list[dict[str, Any]] = []
    skipped: list[str] = []
    for name, server in sorted(servers.items()):
        if not isinstance(server, Mapping):
            continue
        if read_only and name != "looper":
            skipped.append(f"MCP server {name}: omitted in a read-only DSH ACP session")
            continue
        transport = server.get("type") or ("stdio" if server.get("command") else "")
        if transport in ("http", "streamable-http", "streamable_http") and isinstance(server.get("url"), str):
            passed.append(
                {
                    "type": "http",
                    "name": name,
                    "url": server["url"],
                    "headers": _acp_http_headers(server.get("headers")),
                }
            )
        elif transport == "stdio" and isinstance(server.get("command"), str):
            server_env = server.get("env") if isinstance(server.get("env"), Mapping) else {}
            agent_url = str(server_env.get("LOOPER_AGENT_URL") or "").strip()
            agent_token = str(server_env.get("LOOPER_AGENT_TOKEN") or "").strip()
            if name == "looper" and agent_url and agent_token and not force_stdio:
                passed.append(
                    {
                        "type": "http",
                        "name": "looper",
                        "url": f"{agent_url.rstrip('/')}/api/agent/v1/mcp",
                        "headers": [{"name": "Authorization", "value": f"Bearer {agent_token}"}],
                    }
                )
            else:
                merged_env = {**restored, **{str(k): str(v) for k, v in server_env.items()}}
                raw_cmd = server["command"]
                resolved_cmd = (
                    raw_cmd
                    if os.path.isabs(raw_cmd)
                    else (shutil.which(raw_cmd, path=env_map.get("PATH")) or raw_cmd)
                )
                passed.append(
                    {
                        "name": name,
                        "command": resolved_cmd,
                        "args": [str(a) for a in (server.get("args") or ())],
                        "env": [{"name": k, "value": v} for k, v in merged_env.items()],
                    }
                )
        else:
            skipped.append(f"MCP server {name}: DSH ACP does not support {transport or 'unknown'} transport")
    return passed, skipped


def _prompt_text(looper_prompt: str, launch: Launch, *, cwd: str | Path | None = None) -> str:
    project = (
        instructions.injected_section(launch.runtime.instruction_files(cwd), launch.runtime.label, cwd)
        if cwd is not None and not launch.platform_tools_only and launch.role is not AgentType.TASK_MANAGER
        else ""
    )
    notes = dsh.runtime_notes()
    if not launch.consult:
        notes += "\n- Looper's platform tools are named looper_* (for example looper_tasks)."
    return runtime_prompt_text(launch, looper_prompt, notes, project, keep_empty=False)


def _write_acp_prompt(local_dir: Path, prompt_file: Path, launch: Launch, cwd: str | Path) -> Path:
    text = _prompt_text(Path(prompt_file).read_text(encoding="utf-8"), launch, cwd=cwd)
    local = Path(local_dir).absolute()
    prompts_dir = local / _LOCAL_DIRNAME / "prompts"
    dsh._private_dir(prompts_dir, root=local)
    target = prompts_dir / f"{_sha256(text)}.md"
    if target.is_symlink():
        raise RuntimeUnsupported("DSH ACP prompt file cannot be a symlink")
    if not target.is_file():
        dsh._write_private(target, text)
    return target


# --- Incremental JSONL usage readback ---


def _nonneg_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


class DshJsonlUsageTracker:
    """Incrementally read ``assistant/message`` usage records from ``$DSH_HOME/sessions/*.jsonl``.

    Tracks the last-read byte offset per JSONL file path so repeated turns on the
    same session report only newly committed steps without double-counting. All
    filesystem reads run off the asyncio event loop via ``asyncio.to_thread``.
    """

    def __init__(self, dsh_home: Path) -> None:
        self._dsh_home = Path(dsh_home)
        self._offsets: dict[Path, int] = {}
        self.last_reasoning_tokens: int = 0

    @staticmethod
    def _sort_key(path: Path) -> tuple[int, str]:
        try:
            return (path.stat().st_mtime_ns, path.name)
        except OSError:
            return (-1, path.name)

    def _find_session_jsonl(self, session_id: str | None) -> Path | None:
        if not session_id:
            return None
        sessions_root = self._dsh_home / "sessions"
        if not sessions_root.is_dir():
            return None

        # Flat layout: $DSH_HOME/sessions/<session_id>.jsonl
        flat = sessions_root / f"{session_id}.jsonl"
        if flat.is_file() and not flat.is_symlink():
            return flat
        # DSH 0.3.x nested layout: $DSH_HOME/sessions/<project-slug>/<session_id>/session*.jsonl
        candidates: list[Path] = []
        try:
            for project_entry in os.scandir(sessions_root):
                if not project_entry.is_dir(follow_symlinks=False):
                    continue
                session_dir = Path(project_entry.path) / session_id
                if session_dir.is_dir() and not session_dir.is_symlink():
                    for log_entry in os.scandir(session_dir):
                        if log_entry.is_file(follow_symlinks=False) and log_entry.name.endswith(".jsonl"):
                            candidates.append(Path(log_entry.path))
        except OSError:
            pass
        if candidates:
            candidates.sort(key=self._sort_key, reverse=True)
            return candidates[0]

        # Fallback: scan for a matching jsonl under sessions_root carrying session_id in its path.
        fallback: list[Path] = []
        for root_str, _, filenames in os.walk(sessions_root, followlinks=False):
            for fname in filenames:
                if not fname.endswith(".jsonl"):
                    continue
                candidate = Path(root_str) / fname
                if session_id not in str(candidate):
                    continue
                if not candidate.is_symlink():
                    fallback.append(candidate)
        if not fallback:
            return None
        fallback.sort(key=self._sort_key, reverse=True)
        return fallback[0]

    def prime_offset_sync(self, session_id: str | None) -> int:
        """Advance the byte offset for ``session_id`` to the end of its last complete line.

        Called before a resumed turn executes so historical turns already persisted
        in the session's JSONL log are never double-counted.
        """
        path = self._find_session_jsonl(session_id)
        if path is None:
            return 0
        try:
            data = path.read_bytes()
        except OSError:
            return 0
        last_nl = data.rfind(b"\n")
        offset = (last_nl + 1) if last_nl >= 0 else 0
        self._offsets[path] = offset
        return offset

    async def prime_offset(self, session_id: str | None) -> int:
        """Async wrapper around ``prime_offset_sync`` (never blocks the event loop)."""
        return await asyncio.to_thread(self.prime_offset_sync, session_id)

    def _read_sync(self, session_id: str | None) -> dict[str, int]:
        path = self._find_session_jsonl(session_id)
        if path is None:
            return {}
        try:
            st = path.stat()
        except OSError:
            return {}

        offset = self._offsets.get(path, 0)
        if st.st_size < offset:
            offset = 0
        if st.st_size == offset:
            return {}

        try:
            with path.open("rb") as handle:
                handle.seek(offset)
                chunk = handle.read()
        except OSError:
            return {}

        if not chunk:
            return {}

        last_nl = chunk.rfind(b"\n")
        if last_nl < 0:
            return {}
        complete = chunk[: last_nl + 1]
        self._offsets[path] = offset + last_nl + 1

        # DSH TokenUsage.outputTokens already includes reasoningTokens (see dsh.py);
        # track reasoning_tokens only as informational metadata so AcpResidentSession
        # never adds thoughtTokens on top of outputTokens.
        totals = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        }
        reasoning_total = 0
        found_any = False

        for raw_line in complete.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                record = json.loads(line.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if not isinstance(record, Mapping) or record.get("type") != "assistant/message":
                continue
            data = record.get("data")
            usage = data.get("usage") if isinstance(data, Mapping) else None
            if not isinstance(usage, Mapping):
                usage = record.get("usage")
            if not isinstance(usage, Mapping):
                continue

            in_tok = _nonneg_int(usage.get("inputTokens") if "inputTokens" in usage else usage.get("input_tokens"))
            out_tok = _nonneg_int(usage.get("outputTokens") if "outputTokens" in usage else usage.get("output_tokens"))
            cache_read = _nonneg_int(
                usage.get("cacheReadTokens")
                if "cacheReadTokens" in usage
                else (
                    usage.get("cache_read_input_tokens")
                    if "cache_read_input_tokens" in usage
                    else usage.get("cache_read_tokens")
                )
            )
            cache_write = _nonneg_int(
                usage.get("cacheWriteTokens")
                if "cacheWriteTokens" in usage
                else (
                    usage.get("cacheCreationTokens")
                    if "cacheCreationTokens" in usage
                    else (
                        usage.get("cache_creation_input_tokens")
                        if "cache_creation_input_tokens" in usage
                        else usage.get("cache_creation_tokens")
                    )
                )
            )
            reasoning = _nonneg_int(
                usage.get("reasoningTokens")
                if "reasoningTokens" in usage
                else (usage.get("reasoning_tokens") if "reasoning_tokens" in usage else usage.get("thoughtTokens"))
            )
            if in_tok or out_tok or cache_read or cache_write or reasoning:
                found_any = True
                totals["input_tokens"] += in_tok
                totals["output_tokens"] += out_tok
                totals["cache_read_input_tokens"] += cache_read
                totals["cache_creation_input_tokens"] += cache_write
                reasoning_total += reasoning

        self.last_reasoning_tokens = reasoning_total
        return totals if found_any else {}

    async def read_turn_usage(self, session_id: str | None) -> dict[str, int]:
        """Async ``turn_usage_hook`` for ``AcpResidentSpec`` (never blocks the event loop)."""
        return await asyncio.to_thread(self._read_sync, session_id)


# --- Resident command parsing -> AcpResidentSpec ---


def parse_resident_command(
    command: list[str],
    *,
    label: str,
    cwd: str = "",
    env: Mapping[str, str] | None = None,
) -> AcpResidentSpec:
    """Parse ``DshAcpRuntime.resident_command`` (+ optional ``resume_args``) into ``AcpResidentSpec``."""
    del label, cwd
    if len(command) < 3 or command[1:3] != ["--profile", "acp"]:
        raise ValueError("not a DSH ACP resident command")

    executable = command[0]
    patch_path: Path | None = None
    provider_id: str = "default"
    provider_route: str = PROVIDER_ROUTE
    state_root: Path | None = None
    permission_mode: str = PERM_FULL
    prompt_file: Path | None = None
    model: str | None = None
    effort: str | None = None
    mcp_config: str | None = None
    max_turns = 0
    session_id: str | None = None

    args = command[3:]
    i = 0
    while i < len(args):
        flag = args[i]
        if flag in (
            "--patch",
            "--provider-id",
            "--provider-route",
            "--state-dir",
            "--permission-mode",
            "--prompt-file",
            "--model",
            "--effort",
            "--mcp-config",
            "--max-turns",
            "--resume",
            "--session-id",
        ) and i + 1 < len(args):
            value = args[i + 1]
            if flag == "--patch":
                patch_path = Path(value)
            elif flag == "--provider-id":
                provider_id = value
            elif flag == "--provider-route":
                provider_route = value
            elif flag == "--state-dir":
                state_root = Path(value)
            elif flag == "--permission-mode":
                permission_mode = value
            elif flag == "--prompt-file":
                prompt_file = Path(value)
            elif flag == "--model":
                model = value
            elif flag == "--effort":
                effort = value
            elif flag == "--mcp-config":
                mcp_config = value
            elif flag == "--max-turns":
                try:
                    max_turns = int(value)
                except ValueError:
                    raise AcpUnavailable(f"--max-turns {value!r} is not a number") from None
            elif flag in ("--resume", "--session-id"):
                session_id = value
            i += 2
        else:
            raise AcpUnavailable(f"unsupported DSH ACP resident flag: {flag}")

    if patch_path is None:
        raise ValueError("DSH ACP resident command is missing --patch")
    if prompt_file is None:
        raise ValueError("DSH ACP resident command is missing --prompt-file")
    if state_root is None:
        local = Path(prompt_file).absolute().parent.parent
        state_root = acp_state_root(local, provider_id, permission_mode)
    if permission_mode not in VALID_PERMISSION_MODES:
        raise AcpUnavailable(f"unsupported DSH ACP permission mode: {permission_mode!r}")

    dsh_home = state_root / "dsh"
    canonical_exe = _canonical_executable(executable)
    visible = {**child_env.inherited(), **dict(env or {})}
    servers, _ = acp_mcp_servers(mcp_config, visible, read_only=(permission_mode == PERM_READ_ONLY))

    config_options: list[tuple[str, str]] = []
    if model:
        config_options.append(("model", format_model_config_option(model, provider_route=provider_route)))
    if effort:
        config_options.append(("reasoning_effort", effort))

    key = warm_process_key(
        executable=canonical_exe,
        patch_path=patch_path,
        provider_id=provider_id,
        permission_mode=permission_mode,
        dsh_home=dsh_home,
    )
    resolved_argv = _acp_env_argv(canonical_exe, patch_path, state_root)
    tracker = DshJsonlUsageTracker(dsh_home)
    if session_id:
        # parse_resident_command runs off-loop inside AcpResidentSession.start(); priming here
        # ensures resumed sessions never double-count historical turns even on warm-pool adoption.
        tracker.prime_offset_sync(session_id)

    state_boundary = _state_boundary_for(state_root, patch_path=patch_path)
    return AcpResidentSpec(
        argv=resolved_argv,
        runtime_name="dsh",
        executable=canonical_exe,
        session_id=session_id,
        model=model,
        set_model=False,
        config_options=tuple(config_options),
        prompt_file=prompt_file,
        mcp_servers=tuple(servers),
        pass_mcp_on_load=True,
        directories=(),
        require_additional_dirs=False,
        read_only=(permission_mode == PERM_READ_ONLY),
        # Tool restriction for read_only and platform_tools_only is enforced inside DSH via --patch
        # (dsh-acp's session/request_permission does not carry tool kind or tool name).
        platform_tools_only=False,
        auto_approve_all=True,
        permission_mode=permission_mode,
        max_turns=max_turns,
        api_key_source="api_key",
        prepare=lambda root=state_root, bound=state_boundary: ensure_state_dirs(root, boundary=bound),
        turn_usage_hook=tracker.read_turn_usage,
        prompt_steers=False,
        warm_key=key,
        auto_prime_blank=True,
    )


# --- Single-shot ACP channel for non-resident Worker/Reviewer runs ---


class DshAcpChannel:
    """One single-shot ACP v1 run over ``dsh --profile acp`` with HTTP MCP and JSONL usage readback."""

    send_timeout = 0.0

    def __init__(
        self,
        process: asyncio.subprocess.Process,
        *,
        cwd: str,
        prompt_file: Path | None,
        model: str | None,
        api_model: str | None,
        effort: str | None,
        mcp_servers: Sequence[Mapping[str, Any]] = (),
        dsh_home: Path,
        permission_mode: str = PERM_FULL,
        resume_session_id: str | None = None,
        consult_meta: Path | None = None,
        mcp_config: str | Path | None = None,
        visible_env: Mapping[str, str] | None = None,
        launch: Launch | None = None,
        provider_route: str = PROVIDER_ROUTE,
    ) -> None:
        self._process = process
        self._cwd = cwd
        self._prompt_file = prompt_file
        self._model = model
        self._api_model = api_model or model
        self._provider_route = provider_route
        self._effort = effort
        self._mcp_servers = [dict(server) for server in mcp_servers]
        self._mcp_config = mcp_config
        self._visible_env = dict(visible_env) if visible_env is not None else None
        self._launch = launch
        self._tracker = DshJsonlUsageTracker(dsh_home)
        self._permission_mode = permission_mode
        self._resume_session_id = resume_session_id
        self._consult_meta = consult_meta
        self._session: str | None = None
        self._prompt: list[dict[str, str]] = []
        self._startup_error: str | None = None
        self._started = False
        self._finished = False
        self._req_id = 0
        self._cancel_sent = False
        self._text: list[str] = []
        self._tools: set[str] = set()

    async def _write(self, message: Mapping[str, Any]) -> None:
        stdin = self._process.stdin
        if stdin is None or stdin.is_closing():
            raise BrokenPipeError("DSH ACP stdin is closed")
        payload = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False).encode("utf-8") + b"\n"
        stdin.write(payload)
        await stdin.drain()

    async def _request(self, method: str, params: dict[str, Any]) -> int:
        self._req_id += 1
        await self._write({"id": self._req_id, "method": method, "params": params})
        return self._req_id

    def _cancel(self) -> None:
        stdin = self._process.stdin
        if self._session and not self._cancel_sent and stdin is not None and not stdin.is_closing():
            self._cancel_sent = True
            with contextlib.suppress(OSError, RuntimeError):
                stdin.write(
                    (
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "method": "session/cancel",
                                "params": {"sessionId": self._session},
                            }
                        )
                        + "\n"
                    ).encode("utf-8")
                )

    def _read_consult_meta_sync(self) -> Mapping[str, Any] | None:
        if self._consult_meta is None:
            return None
        try:
            if self._consult_meta.is_symlink() or not self._consult_meta.is_file():
                return None
            raw = json.loads(self._consult_meta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return raw if isinstance(raw, Mapping) else None

    async def start(self, prompt: str) -> None:
        if self._started:
            raise RuntimeError("DSH ACP run accepts one prompt")
        self._started = True
        try:
            meta = await asyncio.to_thread(self._read_consult_meta_sync)
            if meta is not None:
                if self._resume_session_id is None and isinstance(meta.get("session_id"), str) and meta["session_id"]:
                    self._resume_session_id = meta["session_id"]
                if self._prompt_file is None and isinstance(meta.get("prompt_file"), str) and meta["prompt_file"]:
                    self._prompt_file = Path(meta["prompt_file"])
            if self._mcp_config and not self._mcp_servers:
                servers, _ = await asyncio.to_thread(
                    acp_mcp_servers,
                    self._mcp_config,
                    self._visible_env,
                    read_only=(self._permission_mode == PERM_READ_ONLY),
                )
                self._mcp_servers = servers
            if self._prompt_file is not None and self._resume_session_id is None:
                raw_contract = (await file_io.read_bytes(self._prompt_file)).decode("utf-8")
                contract = (
                    await asyncio.to_thread(_prompt_text, raw_contract, self._launch, cwd=self._cwd)
                    if self._launch is not None
                    else raw_contract
                )
                self._prompt = [{"type": "text", "text": contract}, {"type": "text", "text": prompt}]
            else:
                self._prompt = [{"type": "text", "text": prompt}]
        except (OSError, UnicodeError, ValueError) as exc:
            self._startup_error = f"DSH ACP prompt_file is unreadable: {exc}"
            return
        try:
            await self._request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "looper", "version": "1"},
                },
            )
        except (OSError, RuntimeError) as exc:
            self._startup_error = f"DSH ACP initialize could not be sent: {exc}"

    async def _handle_permission(self, message: Mapping[str, Any]) -> None:
        params = message.get("params") if isinstance(message.get("params"), Mapping) else {}
        options = params.get("options") if isinstance(params.get("options"), list) else []
        chosen = next(
            (
                opt["optionId"]
                for opt in options
                if isinstance(opt, Mapping)
                and opt.get("kind") in ("allow_once", "allow_always")
                and isinstance(opt.get("optionId"), str)
            ),
            None,
        )
        outcome = {"outcome": "selected", "optionId": chosen} if chosen is not None else {"outcome": "cancelled"}
        await self._write({"id": message["id"], "result": {"outcome": outcome}})

    def _translate_update(self, update: Mapping[str, Any]) -> list[dict[str, Any]]:
        kind = update.get("sessionUpdate")
        if kind in {"agent_message_chunk", "agent_thought_chunk"}:
            content = update.get("content")
            text = content.get("text") if isinstance(content, Mapping) and content.get("type", "text") == "text" else None
            if isinstance(text, str) and text:
                field = "text" if kind == "agent_message_chunk" else "thinking"
                if field == "text":
                    self._text.append(text)
                return [
                    {
                        "type": "assistant",
                        "session_id": self._session,
                        "message": {"role": "assistant", "model": self._model, "content": [{"type": field, field: text}]},
                    }
                ]
        elif kind in {"tool_call", "tool_call_update"}:
            ident = update.get("toolCallId")
            if not isinstance(ident, str) or not ident:
                return []
            events: list[dict[str, Any]] = []
            if ident not in self._tools:
                self._tools.add(ident)
                raw = update.get("rawInput")
                events.append(
                    {
                        "type": "assistant",
                        "session_id": self._session,
                        "message": {
                            "role": "assistant",
                            "model": self._model,
                            "content": [
                                {
                                    "type": "tool_use",
                                    "id": ident,
                                    "name": str(update.get("name") or update.get("title") or update.get("kind") or "dsh tool"),
                                    "input": raw if isinstance(raw, dict) else ({"value": raw} if raw is not None else {}),
                                }
                            ],
                        },
                    }
                )
            if update.get("status") in {"completed", "failed"}:
                parts: list[str] = []
                for block in update.get("content") or ():
                    content = block.get("content") if isinstance(block, Mapping) else None
                    if isinstance(content, Mapping) and content.get("type", "text") == "text" and isinstance(content.get("text"), str):
                        parts.append(content["text"])
                if not parts and "rawOutput" in update:
                    raw_out = update["rawOutput"]
                    parts.append(json.dumps(raw_out, ensure_ascii=False, default=str) if not isinstance(raw_out, str) else raw_out)
                events.append(
                    {
                        "type": "user",
                        "session_id": self._session,
                        "message": {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": ident,
                                    "content": "\n".join(parts),
                                    "is_error": update.get("status") == "failed",
                                }
                            ],
                        },
                    }
                )
            return events
        return []

    async def _build_result(self, *, error: str | None = None, stop_reason: str | None = None) -> dict[str, Any]:
        usage = await self._tracker.read_turn_usage(self._session)
        event: dict[str, Any] = {
            "type": "result",
            "subtype": "error_during_execution" if error else "success",
            "is_error": error is not None,
            "result": "".join(self._text),
            "stop_reason": stop_reason,
            "session_id": self._session,
            "usage_complete": bool(usage),
            "cost_basis": "observed",
        }
        if usage:
            # DSH outputTokens already includes reasoningTokens; do not add reasoning on top.
            out_total = usage.get("output_tokens", 0)
            event["usage"] = {
                "input_tokens": usage.get("input_tokens", 0),
                "output_tokens": out_total,
                "cache_read_input_tokens": usage.get("cache_read_input_tokens", 0),
                "cache_creation_input_tokens": usage.get("cache_creation_input_tokens", 0),
            }
            event["modelUsage"] = {
                self._model or "dsh": {
                    "inputTokens": usage.get("input_tokens", 0),
                    "outputTokens": out_total,
                    "cacheReadInputTokens": usage.get("cache_read_input_tokens", 0),
                    "cacheCreationInputTokens": usage.get("cache_creation_input_tokens", 0),
                }
            }
        if error:
            event["errors"] = [error]
        return event

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        assert self._process.stdout is not None
        lines = iter_lines(self._process.stdout)
        succeeded = False
        try:
            if self._startup_error:
                raise RuntimeError(self._startup_error)
            if not self._started:
                raise RuntimeError("DSH ACP channel has not started")

            async def _read_response(expected_id: int, timeout: float | None) -> Mapping[str, Any]:
                async def _loop() -> Mapping[str, Any]:
                    while True:
                        try:
                            raw = await anext(lines)
                        except StopAsyncIteration:
                            raise RuntimeError("DSH ACP process exited before replying") from None
                        text = raw.decode("utf-8", errors="replace").strip()
                        if not text:
                            continue
                        try:
                            msg = json.loads(text)
                        except ValueError:
                            continue
                        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
                            continue
                        method = msg.get("method")
                        ident = msg.get("id")
                        if method is not None:
                            if ident is not None:
                                if method == "session/request_permission":
                                    await self._handle_permission(msg)
                                else:
                                    await self._write(
                                        {"id": ident, "error": {"code": -32601, "message": "DSH ACP client request denied"}}
                                    )
                            continue
                        if ident == expected_id:
                            if "error" in msg:
                                err = msg["error"]
                                detail = err.get("message") if isinstance(err, Mapping) else str(err)
                                raise RuntimeError(f"DSH ACP request failed: {detail}")
                            res = msg.get("result")
                            if not isinstance(res, Mapping):
                                raise RuntimeError("DSH ACP returned an invalid response")
                            return res

                if timeout is None:
                    return await _loop()
                async with asyncio.timeout(timeout):
                    return await _loop()

            init = await _read_response(1, INIT_TIMEOUT_SEC)
            if init.get("protocolVersion") != PROTOCOL_VERSION:
                raise RuntimeError("DSH ACP returned unsupported protocolVersion")

            if self._resume_session_id:
                req = await self._request(
                    "session/resume",
                    {
                        "sessionId": self._resume_session_id,
                        "cwd": self._cwd,
                        "mcpServers": self._mcp_servers,
                    },
                )
                await _read_response(req, SESSION_TIMEOUT_SEC)
                self._session = self._resume_session_id
                await self._tracker.prime_offset(self._session)
            else:
                req = await self._request("session/new", {"cwd": self._cwd, "mcpServers": self._mcp_servers})
                created = await _read_response(req, SESSION_TIMEOUT_SEC)
                sid = created.get("sessionId")
                if not isinstance(sid, str) or not sid:
                    raise RuntimeError("DSH ACP session/new returned no sessionId")
                self._session = sid

            if self._api_model:
                req = await self._request(
                    "session/set_config_option",
                    {
                        "sessionId": self._session,
                        "configId": "model",
                        "value": format_model_config_option(self._api_model, provider_route=self._provider_route),
                    },
                )
                await _read_response(req, SESSION_TIMEOUT_SEC)
            if self._effort:
                req = await self._request(
                    "session/set_config_option",
                    {
                        "sessionId": self._session,
                        "configId": "reasoning_effort",
                        "value": self._effort,
                    },
                )
                await _read_response(req, SESSION_TIMEOUT_SEC)

            yield {
                "type": "system",
                "subtype": "init",
                "session_id": self._session,
                "runtime": "dsh",
                "transport": "acp",
                "model": self._model,
                "cwd": self._cwd,
                "permissionMode": self._permission_mode,
            }

            prompt_id = await self._request(
                "session/prompt",
                {"sessionId": self._session, "prompt": self._prompt},
            )
            while True:
                try:
                    raw = await anext(lines)
                except StopAsyncIteration:
                    raise RuntimeError("DSH ACP process exited before session/prompt finished") from None
                text = raw.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
                    continue
                method = msg.get("method")
                ident = msg.get("id")
                if method is not None:
                    if ident is not None:
                        if method == "session/request_permission":
                            await self._handle_permission(msg)
                        else:
                            await self._write(
                                {"id": ident, "error": {"code": -32601, "message": "DSH ACP client request denied"}}
                            )
                    elif method == "session/update":
                        params = msg.get("params")
                        if isinstance(params, Mapping) and params.get("sessionId") == self._session:
                            update = params.get("update")
                            if isinstance(update, Mapping):
                                for ev in self._translate_update(update):
                                    yield ev
                    continue
                if ident == prompt_id:
                    if "error" in msg:
                        err = msg["error"]
                        detail = err.get("message") if isinstance(err, Mapping) else str(err)
                        yield await self._build_result(error=f"DSH ACP session/prompt failed: {detail}")
                    else:
                        res = msg.get("result") if isinstance(msg.get("result"), Mapping) else {}
                        stop_reason = res.get("stopReason")
                        if stop_reason != "end_turn":
                            yield await self._build_result(
                                error=f"DSH ACP turn ended with stop reason {stop_reason!r}",
                                stop_reason=str(stop_reason) if stop_reason is not None else None,
                            )
                        else:
                            succeeded = True
                            yield await self._build_result(stop_reason="end_turn")
                    self._finished = True
                    break
        except TimeoutError:
            self._finished = True
            yield await self._build_result(error="DSH ACP setup timed out")
        except (OSError, RuntimeError, ValueError) as exc:
            self._finished = True
            yield await self._build_result(error=str(exc))
        finally:
            if not succeeded:
                self._cancel()
            self.end_input()
            await lines.aclose()

    async def wait_input_ready(self) -> None:
        raise RuntimeError("DSH ACP single-shot run does not support mid-turn steering")

    async def send(self, text: str, *, uuid: str | None = None) -> DeliveryResult:
        raise RuntimeError("DSH ACP single-shot run does not support mid-turn steering")

    def end_input(self) -> None:
        if not self._finished:
            self._cancel()
        self._finished = True
        stdin = self._process.stdin
        if stdin is not None and not stdin.is_closing():
            stdin.close()


# --- DshAcpRuntime adapter ---


class DshAcpRuntime(dsh.DshRuntime):
    """Native ``dsh --profile acp`` runtime adapter with Option-A blank warm pooling.

    All ``Launch.no_tools`` launches delegate strictly to ``super()`` (``DshRuntime``
    hardened ``dsh --profile headless`` with ``dsh_bootstrap.mjs`` & ``dsh_key_fd.cjs``).
    """

    type: ClassVar[str] = "dsh"
    label: ClassVar[str] = "DSH"
    isolation_id: ClassVar[str] = ISOLATION_ID
    resident_transport: ClassVar[ResidentTransport] = ResidentTransport.ACP
    can_interrupt: ClassVar[bool] = True
    can_side_run: ClassVar[bool] = True
    task_manager_launch: ClassVar[bool] = True
    launch_modes: ClassVar[frozenset[LaunchMode]] = frozenset({LaunchMode.PLATFORM_TOOLS, LaunchMode.FULL})
    result_shapes: ClassVar[frozenset[ResultShape]] = dsh.DshRuntime.result_shapes | {ResultShape.TASK_MANAGER_TURNS}

    def __init__(
        self,
        *,
        dsh_bin: Path | None = None,
        runtime_root: Path | None = None,
        unavailable: str | None = None,
    ) -> None:
        self.dsh = dsh_bin
        self.runtime_root = runtime_root
        self.unavailable = unavailable
        self._provider_catalogs: dict[str, tuple[dict[str, Any], ...]] = {}

    def _shared_local(self, prompt_file: Path | None = None) -> Path:
        """Shared ``<runtime_root>/.local`` directory for warm-pool patches and ACP state.

        Falls back to ``prompt_file.parent.parent`` when ``runtime_root`` is not configured
        (for standalone callers/tests) and to ``instructions.runtime_root() / '.local'`` when
        neither is given.
        """
        if self.runtime_root is not None:
            return Path(self.runtime_root).absolute() / ".local"
        if prompt_file is not None:
            return Path(prompt_file).absolute().parent.parent
        return instructions.runtime_root().absolute() / ".local"

    def remember_provider_catalog(
        self,
        provider_id: str,
        models: Sequence[Mapping[str, Any]],
        *,
        protocol: ApiProtocol = ApiProtocol.ANTHROPIC_MESSAGES,
        base_url: str = "",
    ) -> None:
        """Remember a provider's normalized model catalog so 1-model launches match startup warm patches."""
        pid = str(provider_id or "").strip()
        if not pid:
            return
        normalized = _normalize_catalog_models(models, protocol=protocol, base_url=base_url)
        if normalized:
            state_id = _acp_provider_state_id(pid, protocol)
            self._provider_catalogs[state_id] = tuple(dict(item) for item in normalized)

    def _require_available(self) -> None:
        if self.unavailable:
            raise RuntimeUnsupported(self.unavailable)

    def llmrec_upstream(self, launch: Launch) -> str | None:
        if launch.no_tools:
            return None
        from .. import credential_broker

        policy = dsh.validate_provider(launch.profile.provider, launch.model, launch.effort)
        broker_route = credential_broker.resolve_route_for_launch(launch, runtime_type=self.type)
        if broker_route is not None:
            return credential_broker.broker_upstream_url(broker_route, protocol=policy.protocol.value)
        return policy.base_url

    def _patch_for_launch(self, launch: Launch, local_dir: Path, permission_mode: str) -> Path:
        from .. import credential_broker
        from ..llmrec import LlmrecRoute

        provider = launch.profile.provider
        policy = dsh.validate_provider(provider, launch.model, launch.effort)
        broker_route = credential_broker.resolve_route_for_launch(launch, runtime_type=self.type)
        llmrec_route = launch.llmrec if isinstance(launch.llmrec, LlmrecRoute) else None
        effective_base_url = policy.base_url
        if llmrec_route is not None:
            effective_base_url = llmrec_route.url
        elif broker_route is not None:
            effective_base_url = credential_broker.broker_upstream_url(
                broker_route,
                protocol=policy.protocol.value,
            )
        window = launch.settings.resolved_model.model.context_window
        state_provider_id = _acp_provider_state_id(provider.id, policy.protocol)
        cached = self._provider_catalogs.get(state_provider_id, ())
        launch_catalog = getattr(provider, "catalog", ()) or ()
        models = _normalize_catalog_models(
            (*cached, *launch_catalog),
            extra_model=policy.model,
            extra_context_window=window,
            protocol=policy.protocol,
            base_url=effective_base_url,
            override_extra_window=True,
        )
        rows = build_acp_patch(
            base_url=effective_base_url,
            models=None if (policy.protocol is ApiProtocol.ANTHROPIC_MESSAGES and _uses_builtin_catalog(models)) else models,
            permission_mode=permission_mode,
            provider_route=policy.route,
            protocol=policy.protocol,
        )
        return write_acp_patch(local_dir, rows)

    def environment(self, launch: Launch) -> dict[str, str]:
        if launch.no_tools:
            return super().environment(launch)
        try:
            provider = launch.profile.provider
        except RegistryError as exc:
            raise RuntimeUnsupported(str(exc)) from None
        binding = dsh.bind_provider(provider, launch.model, launch.effort)
        visible = dsh._external_environment({**child_env.inherited(), **dict(launch.env)})
        env = {
            **{name: value for name, value in visible.items() if name not in binding.unset},
            **dict(binding.env),
        }
        from ..llmrec import LlmrecRoute, no_proxy

        if isinstance(launch.llmrec, LlmrecRoute):
            no_proxy(env)
        return env

    def launch_args(self, launch: Launch) -> list[str]:
        if launch.no_tools:
            return super().launch_args(launch)
        self.bind_provider(launch.profile.provider, launch.model, launch.effort)
        return ["--profile", "acp"]

    def prompt_blocks(self, launch: Launch, looper_prompt: str, *, cwd: str | Path | None = None) -> list[PromptBlock]:
        if launch.no_tools:
            return super().prompt_blocks(launch, looper_prompt, cwd=cwd)
        return [
            PromptBlock("Default prompt", "runtime", None, "DSH's default prompt (not shown; append only)"),
            PromptBlock("Looper instructions", "looper", _prompt_text(looper_prompt, launch, cwd=cwd), "the first ACP prompt text part"),
        ]

    def resident_command(
        self,
        executable: str,
        *,
        cwd: str | Path,
        prompt_file: Path,
        launch: Launch,
        max_turns: int = 0,
    ) -> list[str]:
        self._require_available()
        if launch.no_tools:
            raise RuntimeUnsupported("DSH ACP resident sessions require tools")
        if launch.platform_tools_only and launch.role is not AgentType.MANAGER:
            raise RuntimeUnsupported("DSH ACP restricts only a Manager session to platform tools")
        dsh._require_role_matches_tools(launch)
        provider = launch.profile.provider
        policy = dsh.validate_provider(provider, launch.model, launch.effort)
        dsh.bind_provider(provider, launch.model, launch.effort)

        perm_mode = permission_mode_for_launch(launch)
        session_local = Path(prompt_file).absolute().parent.parent
        shared_local = self._shared_local(prompt_file)
        from .. import credential_broker
        from ..llmrec import LlmrecRoute

        per_session_route = (
            credential_broker.resolve_route_for_launch(launch, runtime_type=self.type) is not None
            or isinstance(launch.llmrec, LlmrecRoute)
        )
        patch_dir = session_local if per_session_route else shared_local
        patch_path = self._patch_for_launch(launch, patch_dir, perm_mode)
        prepared_prompt = _write_acp_prompt(session_local, prompt_file, launch, cwd)
        state_provider_id = _acp_provider_state_id(provider.id, policy.protocol)
        state_root = acp_state_root(shared_local, state_provider_id, perm_mode)
        ensure_state_dirs(state_root, boundary=shared_local)

        mcp_config = getattr(launch.library, "mcp_config", None)
        return [
            executable,
            "--profile",
            "acp",
            "--patch",
            str(patch_path),
            "--provider-id",
            state_provider_id,
            *(["--provider-route", policy.route] if policy.route != PROVIDER_ROUTE else []),
            "--state-dir",
            str(state_root),
            "--permission-mode",
            perm_mode,
            "--prompt-file",
            str(prepared_prompt),
            "--model",
            policy.model,
            "--effort",
            policy.effort,
            *(["--mcp-config", str(mcp_config)] if mcp_config else []),
            *(["--max-turns", str(max_turns)] if max_turns > 0 else []),
        ]

    def resume_args(self, session_id: str) -> list[str]:
        return ["--resume", session_id]

    def resident_session(self, label: str) -> AcpResidentSession:
        return AcpResidentSession(label=label, runtime_label=self.label, parse_resident=parse_resident_command)

    def run_command(
        self,
        executable: str,
        *,
        cwd: str | Path,
        prompt_file: Path,
        launch: Launch,
        max_turns: int = 0,
        session_dir: Path | None = None,
    ) -> list[str]:
        if launch.no_tools:
            return super().run_command(
                executable,
                cwd=cwd,
                prompt_file=prompt_file,
                launch=launch,
                max_turns=max_turns,
                session_dir=session_dir,
            )
        self._require_available()
        dsh._require_role_matches_tools(launch)
        provider = launch.profile.provider
        policy = dsh.validate_provider(provider, launch.model, launch.effort)
        dsh.bind_provider(provider, launch.model, launch.effort)
        perm_mode = permission_mode_for_launch(launch)
        shared_local = self._shared_local(prompt_file)
        from .. import credential_broker
        from ..llmrec import LlmrecRoute

        per_session_route = (
            credential_broker.resolve_route_for_launch(launch, runtime_type=self.type) is not None
            or isinstance(launch.llmrec, LlmrecRoute)
        )
        patch_dir = (
            Path(session_dir).absolute()
            if (session_dir is not None and per_session_route)
            else (Path(prompt_file).absolute().parent if per_session_route else shared_local)
        )
        patch_path = self._patch_for_launch(launch, patch_dir, perm_mode)
        state_provider_id = _acp_provider_state_id(provider.id, policy.protocol)
        state_root = (
            Path(session_dir).absolute()
            if session_dir is not None
            else acp_state_root(shared_local, state_provider_id, perm_mode)
        )
        state_boundary = (
            shared_local
            if session_dir is None or (".." not in state_root.parts and state_root.is_relative_to(shared_local))
            else None
        )
        ensure_state_dirs(state_root, boundary=state_boundary)
        return _acp_env_argv(executable, patch_path, state_root)

    def consult_command(
        self,
        executable: str,
        *,
        cwd: str | Path,
        prompt_file: Path,
        launch: Launch,
        session_id: str,
        session_dir: Path | None,
        fork_dir: Path,
        max_turns: int = 0,
    ) -> list[str]:
        """Copy the kept DSH snapshot into ``fork_dir`` and launch a read-only ACP consult session.

        Writes ``CONSULT_META_FILE`` inside ``fork_dir`` so ``DshAcpChannel`` issues
        JSON-RPC ``session/resume`` without passing ``--resume`` on the CLI argv.
        """
        del cwd, max_turns
        self._require_available()
        if launch.no_tools or not launch.consult or not launch.read_only:
            raise RuntimeUnsupported("DSH ACP session consult requires a read-only consult launch")
        if not session_id or session_dir is None:
            raise RuntimeUnsupported("the run kept no DSH snapshot to resume")
        dsh.bind_provider(launch.profile.provider, launch.model, launch.effort)
        source, fork = Path(session_dir).absolute(), Path(fork_dir).absolute()
        dsh._snapshot_tree(source)
        if not (source / "dsh").is_dir() or not any((source / "dsh").iterdir()):
            raise RuntimeUnsupported("the run kept no DSH snapshot to resume")
        if source == fork or source in fork.parents or fork in source.parents:
            raise RuntimeUnsupported("DSH consult fork must be separate from its source")
        dsh._snapshot_parent(fork.parent)
        fork.mkdir(mode=0o700)
        try:
            shutil.copytree(source / "dsh", fork / "dsh", symlinks=True)
            dsh._snapshot_tree(fork / "dsh")
            ensure_state_dirs(fork)
            shared_local = self._shared_local(prompt_file)
            patch_path = self._patch_for_launch(launch, shared_local, PERM_READ_ONLY)
            meta = fork / CONSULT_META_FILE
            if meta.is_symlink():
                raise RuntimeUnsupported("DSH consult metadata cannot be a symlink")
            dsh._write_private(
                meta,
                json.dumps({"session_id": session_id, "prompt_file": str(prompt_file)}, ensure_ascii=False) + "\n",
            )
            return _acp_env_argv(executable, patch_path, fork)
        except BaseException as exc:
            shutil.rmtree(fork, ignore_errors=True)
            if isinstance(exc, OSError):
                raise RuntimeUnsupported("cannot copy or prepare the DSH snapshot") from None
            raise

    def run_channel(
        self,
        process: asyncio.subprocess.Process,
        *,
        launch: Launch,
        cwd: str | Path,
        session_dir: Path | None = None,
        prompt_file: Path | None = None,
        max_turns: int = 0,
        resume_session_id: str | None = None,
    ) -> RunChannel:
        del max_turns
        if launch.no_tools:
            return super().run_channel(
                process,
                launch=launch,
                cwd=cwd,
                session_dir=session_dir,
                prompt_file=prompt_file,
            )
        provider = launch.profile.provider
        policy = dsh.validate_provider(provider, launch.model, launch.effort)
        perm_mode = permission_mode_for_launch(launch)
        shared_local = self._shared_local(prompt_file)
        state_provider_id = _acp_provider_state_id(provider.id, policy.protocol)
        state_root = (
            Path(session_dir).absolute()
            if session_dir is not None
            else acp_state_root(shared_local, state_provider_id, perm_mode)
        )
        visible = {**child_env.inherited(), **dict(launch.env)}
        mcp_config = getattr(launch.library, "mcp_config", None)
        consult_meta = (state_root / CONSULT_META_FILE) if (launch.consult and session_dir is not None) else None
        # Zero sync disk I/O here: DshAcpChannel.start() resolves consult_meta, MCP config,
        # and prompt text off the event loop via file_io / asyncio.to_thread.
        return DshAcpChannel(
            process,
            cwd=str(cwd),
            prompt_file=prompt_file,
            model=launch.model,
            api_model=policy.model,
            effort=policy.effort,
            mcp_servers=(),
            mcp_config=mcp_config,
            visible_env=visible,
            launch=launch,
            dsh_home=state_root / "dsh",
            permission_mode=perm_mode,
            resume_session_id=resume_session_id,
            consult_meta=consult_meta,
            provider_route=policy.route,
        )

    def kept_session_dir(self, command: Sequence[str]) -> Path | None:
        kept = super().kept_session_dir(command)
        if kept is not None:
            return kept
        if not command or command[0] != "env":
            return None
        paths: dict[str, str] = {}
        index = 1
        while index < len(command) and "=" in command[index]:
            name, value = command[index].split("=", 1)
            if name in paths:
                return None
            paths[name] = value
            index += 1
        args = list(command[index + 1 :])
        if args[:3] != ["--profile", "acp", "--patch"]:
            return None
        dsh_home = paths.get("DSH_HOME")
        if not dsh_home:
            return None
        owner = Path(dsh_home).parent
        if not owner.is_absolute() or ".." in owner.parts:
            return None
        return owner

    def given_instructions(self, cwd: str | Path, command: Sequence[str]) -> list[dict[str, Any]]:
        if "--permission-mode" in command:
            idx = command.index("--permission-mode")
            if idx + 1 < len(command) and command[idx + 1] == PERM_PLATFORM_TOOLS:
                return []
        return super().given_instructions(cwd, command)

    def launch_record(self, launch: Launch) -> dict[str, Any]:
        if launch.no_tools:
            return super().launch_record(launch)
        visible = {**child_env.inherited(), **dict(launch.env)}
        mcp_config = getattr(launch.library, "mcp_config", None)
        perm_mode = permission_mode_for_launch(launch)
        passed, skipped = acp_mcp_servers(mcp_config, visible, read_only=(perm_mode == PERM_READ_ONLY))
        return {
            "model": launch.model,
            "isolation": self.isolation_id,
            "transport": "acp",
            "permission_mode": perm_mode,
            "system_prompt_mode": "append",
            "web_search": False,
            "mcp_servers": [s["name"] for s in passed],
            "skipped": skipped,
        }


# --- Startup activation & RFC 0001-compliant WarmAcpPool prewarm ---


def enable(runtime_root: Path) -> DshAcpRuntime | None:
    """Install ``DshAcpRuntime`` into ``ADAPTERS['dsh']``, checking the pinned DSH version."""
    dsh_bin = shutil.which("dsh")
    unavailable: str | None = None
    resolved: Path | None = None
    if not dsh_bin:
        unavailable = _opt_out("dsh is not on PATH")
    else:
        found = dsh_runner._package_version(dsh_bin, _PACKAGE)
        if found is not None and found != SUPPORTED_VERSION:
            unavailable = _opt_out(
                f"{_PACKAGE} {SUPPORTED_VERSION} is required (found {found or 'not inside ' + _PACKAGE})"
            )
        else:
            try:
                resolved = Path(dsh_bin).resolve()
            except OSError as exc:
                unavailable = _opt_out(f"could not resolve dsh executable ({exc})")
    adapter = DshAcpRuntime(dsh_bin=resolved, runtime_root=runtime_root, unavailable=unavailable)
    ADAPTERS["dsh"] = adapter
    if unavailable:
        logger.warning("DSH ACP adapter installed as unavailable: %s", unavailable)
        return None
    logger.info("DSH ACP runtime enabled (%s, %s)", resolved, ISOLATION_ID)
    return adapter


_DEFAULT_ENABLE = enable


async def enable_async(runtime_root: Path) -> DshAcpRuntime | None:
    """Run ``enable`` off the event loop."""
    if enable is not _DEFAULT_ENABLE:
        return enable(runtime_root)
    return await asyncio.to_thread(enable, runtime_root)


def _prepare_startup_target(
    local_dir: Path,
    *,
    executable: str,
    provider_id: str,
    base_url: str,
    catalog: Sequence[Any],
    fallback_model: str,
    permission_mode: str,
    protocol: ApiProtocol = ApiProtocol.ANTHROPIC_MESSAGES,
) -> tuple[WarmProcessKey, list[str], Path, list[dict[str, Any]]]:
    canonical_exe = _canonical_executable(executable)
    models = _normalize_catalog_models(
        catalog,
        extra_model=fallback_model,
        protocol=protocol,
        base_url=base_url,
    )
    rows = build_acp_patch(
        base_url=base_url,
        models=None if (protocol is ApiProtocol.ANTHROPIC_MESSAGES and _uses_builtin_catalog(models)) else models,
        permission_mode=permission_mode,
        protocol=protocol,
    )
    patch_path = write_acp_patch(local_dir, rows)
    state_provider_id = _acp_provider_state_id(provider_id, protocol)
    state_root = acp_state_root(local_dir, state_provider_id, permission_mode)
    ensure_state_dirs(state_root, boundary=local_dir)
    key = warm_process_key(
        executable=canonical_exe,
        patch_path=patch_path,
        provider_id=state_provider_id,
        permission_mode=permission_mode,
        dsh_home=state_root / "dsh",
    )
    command = _acp_env_argv(canonical_exe, patch_path, state_root)
    return key, command, state_root, models


async def prime_startup_warm_pool(
    runtime_root: Path,
    *,
    profiles: Sequence[Mapping[str, Any]] | None = None,
    pool: WarmAcpPool | None = None,
    permission_modes: Sequence[str] = (PERM_FULL,),
) -> list[asyncio.Task[None]]:
    """Prewarm blank DSH ACP processes from configured ``AgentProfile`` records (RFC 0001 + RFC 0002).

    Reads registered profiles dynamically (never hardcodes model or provider names)
    and schedules non-blocking ``WarmAcpPool`` blank ``initialize`` tasks after the
    HTTP server starts listening.
    """
    adapter = ADAPTERS.get("dsh")
    if isinstance(adapter, DshAcpRuntime) and adapter.unavailable:
        return []

    db_profiles: Any = None
    if profiles is None:
        from ...db import profile_registry as db_profiles

        try:
            profiles = await db_profiles.list_profiles()
        except Exception as exc:
            logger.debug("DSH ACP startup warm skipped: could not read profiles: %s", exc)
            return []

    local_dir = Path(runtime_root).absolute() / ".local"
    scheduled: list[asyncio.Task[None]] = []
    seen: set[tuple[str, str, str]] = set()
    inherited_ext = dsh._external_environment(child_env.inherited())
    api_key_cache: dict[str, str | None] = {}
    models_cache: dict[tuple[str, str], list[dict[str, Any]]] = {}

    # Aggregate model entries across sibling DSH profiles for each provider before building patches,
    # so providers with multiple profiles (and no explicit provider.catalog) share one full-catalog patch.
    provider_profile_models: dict[str, list[dict[str, Any]]] = {}
    for profile in profiles:
        if not isinstance(profile, Mapping):
            continue
        provider = profile.get("provider")
        if not isinstance(provider, Mapping):
            continue
        runtime_obj = profile.get("runtime") if isinstance(profile.get("runtime"), Mapping) else {}
        runtime_type = profile.get("runtime_type") or runtime_obj.get("type")
        if runtime_type != "dsh" or provider.get("enabled", True) is False:
            continue
        if provider.get("auth") != AuthKind.API_KEY.value:
            continue
        endpoint = profile.get("endpoint") if isinstance(profile.get("endpoint"), Mapping) else None
        proto_enum: ApiProtocol | None = None
        if endpoint is not None:
            ep_proto = endpoint.get("protocol")
            if ep_proto == ApiProtocol.ANTHROPIC_MESSAGES.value:
                proto_enum = ApiProtocol.ANTHROPIC_MESSAGES
            elif ep_proto == ApiProtocol.OPENAI_CHAT.value:
                proto_enum = ApiProtocol.OPENAI_CHAT
        else:
            protocols = provider.get("protocols") or ()
            if ApiProtocol.ANTHROPIC_MESSAGES.value in protocols:
                proto_enum = ApiProtocol.ANTHROPIC_MESSAGES
            elif ApiProtocol.OPENAI_CHAT.value in protocols:
                proto_enum = ApiProtocol.OPENAI_CHAT
        if proto_enum is None:
            continue
        pid = str(profile.get("provider_id") or provider.get("id") or "").strip()
        if not pid:
            continue
        bucket = provider_profile_models.setdefault(_acp_provider_state_id(pid, proto_enum), [])
        raw_model = profile.get("model")
        if isinstance(raw_model, Mapping):
            pname = str(raw_model.get("name") or raw_model.get("id") or "").strip()
            if pname:
                bucket.append({"name": pname, "context_window": raw_model.get("context_window")})
        elif isinstance(raw_model, str) and raw_model.strip():
            bucket.append({"name": raw_model.strip()})

    for profile in profiles:
        if not isinstance(profile, Mapping):
            continue
        provider = profile.get("provider")
        if not isinstance(provider, Mapping):
            continue

        # Support both the real DB PROFILE_JSON shape (flat runtime_type / runtime_executable /
        # provider_id / endpoint / model dict) and nested test dicts (runtime={type, executable}).
        runtime_obj = profile.get("runtime") if isinstance(profile.get("runtime"), Mapping) else {}
        runtime_type = profile.get("runtime_type") or runtime_obj.get("type")
        if runtime_type != "dsh":
            continue
        if provider.get("enabled", True) is False:
            continue
        if provider.get("auth") != AuthKind.API_KEY.value:
            continue

        endpoint = profile.get("endpoint") if isinstance(profile.get("endpoint"), Mapping) else None
        proto_enum: ApiProtocol | None = None
        if endpoint is not None:
            ep_proto = endpoint.get("protocol")
            if ep_proto == ApiProtocol.ANTHROPIC_MESSAGES.value:
                proto_enum = ApiProtocol.ANTHROPIC_MESSAGES
            elif ep_proto == ApiProtocol.OPENAI_CHAT.value:
                proto_enum = ApiProtocol.OPENAI_CHAT
        else:
            protocols = provider.get("protocols") or ()
            if ApiProtocol.ANTHROPIC_MESSAGES.value in protocols:
                proto_enum = ApiProtocol.ANTHROPIC_MESSAGES
            elif ApiProtocol.OPENAI_CHAT.value in protocols:
                proto_enum = ApiProtocol.OPENAI_CHAT
        if proto_enum is None:
            continue

        provider_id = str(profile.get("provider_id") or provider.get("id") or "").strip()
        if not provider_id:
            continue

        api_key = provider.get("api_key")
        if (not isinstance(api_key, str) or not api_key.strip()) and db_profiles is not None:
            if provider_id not in api_key_cache:
                try:
                    api_key_cache[provider_id] = await db_profiles.get_api_key(provider_id)
                except Exception as exc:
                    logger.debug("DSH ACP startup warm skipped key lookup for %s: %s", provider_id, exc)
                    api_key_cache[provider_id] = None
            api_key = api_key_cache[provider_id]
        if not isinstance(api_key, str) or not api_key.strip():
            continue

        raw_executable = str(
            profile.get("runtime_executable") or runtime_obj.get("executable") or ""
        ).strip() or DEFAULT_EXECUTABLE
        which_hit = await asyncio.to_thread(shutil.which, raw_executable)
        if not which_hit:
            continue
        canonical_bin = await asyncio.to_thread(_canonical_executable, which_hit)

        default_base = (
            dsh.DEFAULT_BASE_URL
            if proto_enum is ApiProtocol.ANTHROPIC_MESSAGES
            else dsh.DEFAULT_OPENAI_BASE_URL
        )
        base_url = str(
            (endpoint.get("base_url") if endpoint is not None else None)
            or provider.get("base_url")
            or ""
        ).strip() or default_base

        raw_model = profile.get("model")
        if isinstance(raw_model, Mapping):
            profile_model = str(raw_model.get("name") or raw_model.get("id") or "").strip()
            # Project only wire model name + context_window (never DB surrogate primary key "id").
            profile_model_entry: list[dict[str, Any]] = (
                [{"name": profile_model, "context_window": raw_model.get("context_window")}]
                if profile_model
                else []
            )
        else:
            profile_model = str(raw_model or "").strip()
            profile_model_entry = []

        catalog = provider.get("catalog") or provider.get("models")
        catalog_entries: list[dict[str, Any]] = []
        if isinstance(catalog, Sequence) and not isinstance(catalog, (str, bytes)):
            for item in catalog:
                if isinstance(item, str) and item.strip():
                    catalog_entries.append({"id": item.strip()})
                elif isinstance(item, Mapping):
                    catalog_entries.append(dict(item))
        elif db_profiles is not None:
            cache_key = (provider_id, proto_enum.value)
            if cache_key not in models_cache:
                try:
                    rows = await db_profiles.list_models(provider_id=provider_id)
                except Exception as exc:
                    logger.debug("DSH ACP startup warm skipped model list for %s: %s", provider_id, exc)
                    rows = []
                models_cache[cache_key] = [
                    {"name": r["name"], "context_window": r.get("context_window")}
                    for r in rows
                    if isinstance(r, Mapping)
                    and r.get("protocol") == proto_enum.value
                    and isinstance(r.get("name"), str)
                    and r["name"].strip()
                ]
            catalog_entries = list(models_cache[cache_key])
        state_provider_id = _acp_provider_state_id(provider_id, proto_enum)
        if provider_profile_models.get(state_provider_id):
            catalog_entries.extend(provider_profile_models[state_provider_id])
        elif profile_model_entry:
            catalog_entries.extend(profile_model_entry)
        if not catalog_entries and not profile_model:
            continue

        provider_env = provider.get("env") if isinstance(provider.get("env"), Mapping) else {}
        proc_env = {
            **inherited_ext,
            **dsh._external_environment(dsh.effective_provider_env(provider_env)),
            KEY_ENV: api_key,
        }

        for perm_mode in permission_modes:
            if perm_mode not in VALID_PERMISSION_MODES:
                continue
            dedup = (canonical_bin, state_provider_id, perm_mode)
            if dedup in seen:
                continue
            seen.add(dedup)
            try:
                key, command, state_root, normalized_models = await asyncio.to_thread(
                    _prepare_startup_target,
                    local_dir,
                    executable=canonical_bin,
                    provider_id=provider_id,
                    base_url=base_url,
                    catalog=catalog_entries,
                    fallback_model=profile_model,
                    permission_mode=perm_mode,
                    protocol=proto_enum,
                )
            except Exception as exc:
                logger.warning("DSH ACP startup warm preparation failed for %s (%s): %s", provider_id, perm_mode, exc)
                continue

            if isinstance(adapter, DshAcpRuntime):
                adapter.remember_provider_catalog(
                    provider_id,
                    normalized_models,
                    protocol=proto_enum,
                    base_url=base_url,
                )

            task = schedule_initialized_prewarm(
                key,
                command=command,
                env=proc_env,
                cwd=str(runtime_root),
                prepare=lambda root=state_root, bound=local_dir: ensure_state_dirs(root, boundary=bound),
                label=f"dsh-acp:{state_provider_id}:{perm_mode}",
                pool=pool,
                target_count=1,
            )
            if task is not None:
                scheduled.append(task)

    return scheduled
