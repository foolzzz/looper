"""Resolve and apply the shared process policy at Worker and Reviewer launch."""

from __future__ import annotations

import asyncio
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from ..db import projects, system_settings
from ..db.connection import PoolNotInitializedError
from ..ops_config import DOTENV
from . import process_confinement as engine, vault
from .library import ItemKind, item_directory
from .process_confinement import ConfinementError, ConfinementMode, ConfinementReason
from .runtimes import AuthKind, Launcher
from .runtimes.codex import CodexRuntime

if TYPE_CHECKING:
    from .agent_settings import Launch


@dataclass(frozen=True)
class Host:
    ops_path: Path
    database_url: str | None
    http_port: int


@dataclass(frozen=True)
class LaunchPlan:
    argv: list[str]
    environment: dict[str, str]
    record: dict[str, str] | None = None
    profile: str = ""


async def _selection(host: Host | None, project_id: str | None) -> tuple[ConfinementMode, str | None]:
    try:
        settings = await system_settings.get_settings([engine.MODE_KEY])
        mode = engine.parse_mode(settings.get(engine.MODE_KEY)) or engine.DEFAULT_MODE
        if mode is ConfinementMode.OFF or project_id is None:
            return mode, None
        project = await projects.get_project(project_id)
        if project is None:
            raise ConfinementError(ConfinementReason.POLICY_UNREADABLE, "The project's confinement policy is missing.")
        if project["sandbox_exemption"] == "exempt":
            return mode, project["sandbox_exemption_reason"]
        return mode, None
    except PoolNotInitializedError as exc:
        # Standalone callers have no server policy. A serving pool must be able to read its setting.
        if host is None:
            return engine.DEFAULT_MODE, None
        raise ConfinementError(ConfinementReason.POLICY_UNREADABLE, "The confinement setting is unavailable.") from exc
    except ConfinementError:
        raise
    except Exception as exc:
        raise ConfinementError(ConfinementReason.POLICY_UNREADABLE,
                               f"The confinement policy could not be read ({type(exc).__name__}).") from exc


def _exemption_record(detail: str) -> dict[str, str]:
    return {"mode": "exempt", "reason": "exempt", "detail": detail}


async def hosted_decision(host: Host | None, project_id: str | None) -> dict[str, str] | None:
    """Check the policy before calling an in-process runner factory."""
    mode, exemption = await _selection(host, project_id)
    if mode is ConfinementMode.ENFORCED and exemption is None:
        raise ConfinementError(ConfinementReason.SANDBOX_UNAVAILABLE,
                               "Hosted runs cannot apply the required process confinement.")
    return _exemption_record(exemption) if exemption is not None else None


def _assignments(command: list[str]) -> dict[str, str]:
    paths: dict[str, str] = {}
    if command[:1] == ["env"]:
        for argument in command[1:]:
            name, separator, value = argument.partition("=")
            if not separator or not name.isidentifier():
                break
            paths[name] = value
    return paths


def _runtime_paths(command: list[str], launch: Launch, root: Path, session_dir: Path | None) -> tuple[Path, ...]:
    runtime = launch.runtime
    paths = _assignments(command)
    primary = {
        "codex": "CODEX_HOME", "coco": "TRAE_HOME", "omp": "HOME", "pi": "HOME",
        "cursor-agent": "CURSOR_CONFIG_DIR",
    }.get(runtime.type)
    if primary and paths.get(primary):
        home = Path(paths[primary])
        if runtime.type == "cursor-agent":
            home = home.parent
    elif runtime.type == "agy" and command[2:3] == ["--gemini-dir"]:
        home = Path(command[3])
    else:
        home = runtime.kept_session_dir(command)
    isolated = [path for path in (home, session_dir) if path is not None]
    if runtime.type == "pi" and paths.get("PI_CODING_AGENT_SESSION_DIR"):
        isolated.append(Path(paths["PI_CODING_AGENT_SESSION_DIR"]))
    area = root / ".local" / runtime.type
    resolved = tuple(dict.fromkeys(path.resolve() for path in isolated))
    if any(path == area or not path.is_relative_to(area) for path in resolved):
        raise ConfinementError(ConfinementReason.PATH_OVERLAP_REFUSED, "A runtime directory is outside its run area.")
    return resolved


def _auth(launch: Launch) -> tuple[str | None, Path | None]:
    runtime = launch.runtime
    if launch.profile.provider.auth is not AuthKind.OAUTH:
        return ("claude-api-key" if runtime.type == "claude-code" else None), None
    if isinstance(runtime, CodexRuntime):
        return f"{runtime.type}-login", runtime.home.login.login_file()
    if runtime.type == "grok":
        from .runtimes import grok_login

        return "grok-login", grok_login.login_file()
    return {"claude-code": "claude-subscription", "cursor-agent": "cursor-login",
            "agy": "agy-login"}.get(runtime.type), None


def _client_denials(env: dict[str, str], home: Path, auth: str | None) -> tuple[Path, ...]:
    names = ("CODEX_HOME", "GROK_HOME", "TRAE_HOME", "CURSOR_CONFIG_DIR", "PI_CODING_AGENT_DIR",
             "COPILOT_HOME", "LOOPER_CLIENT_FILE")
    paths = [home / name for name in (".trae", ".omp", ".ttadk")]
    if auth not in {"claude-api-key", "claude-subscription"}:
        paths.append(home / ".claude.json")
    if auth != "agy-login":
        paths.append(home / "Library" / "Application Support" / "antigravity")
    for source in (os.environ, env):
        paths.extend(Path(source[name]).expanduser() for name in names if source.get(name))
        config_base = Path(source.get("XDG_CONFIG_HOME") or (Path(source.get("HOME") or home) / ".config"))
        paths.extend(config_base.expanduser() / name for name in ("looper", "obs-cli"))
        if (claude := source.get("CLAUDE_CONFIG_DIR")) and auth not in {"claude-api-key", "claude-subscription"}:
            paths.append(Path(claude).expanduser())
        if (gemini := source.get("GEMINI_CLI_HOME")) and auth != "agy-login":
            paths.append(Path(gemini).expanduser() / ".gemini")
    return tuple(path for path in dict.fromkeys(paths) if path.is_absolute())


def _request(command: list[str], *, host: Host, root: Path, cwd: str | Path, launch: Launch,
             env: dict[str, str], prompt_file: Path | None, session_dir: Path | None,
             vault_denials: vault.SandboxDenials) -> engine.ConfinementRequest:
    home = Path.home().resolve()
    root, work = root.resolve(), Path(cwd).resolve()
    workspaces = tuple(root / area for area in (
        "worktrees", "task-worktrees", ".local/consults", ".local/explorers", ".local/verification"))
    readable = tuple(Path(path).resolve() for path in (
        *launch.library.plugin_dirs, *launch.knowledge.add_dirs, *launch.read_dirs))
    allowed_runtime_dirs = (*workspaces, root / ".local" / "library")
    if any(path.is_relative_to(root) and not any(area in path.parents for area in allowed_runtime_dirs)
           for path in (work, *readable)):
        raise ConfinementError(ConfinementReason.PATH_OVERLAP_REFUSED,
                               "A workspace or read directory overlaps protected runtime state.")
    library_root = root / ".local" / "library"
    library_dirs = tuple(dict.fromkeys((
        *(path for path in readable if path.is_relative_to(library_root)),
        *(item_directory(root, item) for item in launch.library.items if item.kind is ItemKind.SKILL),
    )))
    homes = _runtime_paths(command, launch, root, session_dir)
    auth, login_file = _auth(launch)
    mcp_config = Path(launch.library.mcp_config) if launch.library.mcp_config else None
    for path, area in ((prompt_file, "prompts"), (mcp_config, "mcp")):
        if path is not None and path.resolve().parent != root / ".local" / area:
            raise ConfinementError(ConfinementReason.PATH_OVERLAP_REFUSED,
                                   "A launch input points outside its generated file directory.")
    if login_file is not None and (
            login_file.resolve().is_relative_to(root) or login_file.resolve() == host.ops_path.resolve()):
        raise ConfinementError(ConfinementReason.PATH_OVERLAP_REFUSED, "The login file overlaps operator state.")
    settings_file = None
    if launch.runtime.type == "claude-code" and "--settings" in command:
        index = command.index("--settings") + 1
        if index < len(command) and Path(command[index]).is_absolute():
            candidate = Path(command[index]).resolve()
            if candidate.parent == root / ".local" / "prompts" / "claude-settings":
                settings_file = candidate
    read_files: list[Path] = []
    if launch.tool_hook is not None and launch.tool_hook.config_file is not None:
        read_files.append(launch.tool_hook.config_file)
    if isinstance(launch.runtime, CodexRuntime) and homes:
        config = homes[0] / launch.runtime.home.config
        if config.is_file():
            instructions = tomllib.loads(config.read_text(encoding="utf-8")).get("model_instructions_file")
            area = root / ".local" / launch.runtime.type / "instructions"
            if isinstance(instructions, str) and (file := Path(instructions).resolve()).parent == area:
                read_files.append(file)
    if launch.runtime.type == "dsh" and "--patch" in command:
        index = command.index("--patch") + 1
        if index < len(command) and Path(command[index]).is_absolute():
            candidate = Path(command[index]).resolve()
            if candidate.parent == root / ".local" / "dsh" / "acp" / "patches":
                read_files.append(candidate)
    auth_files: tuple[Path, ...] = ()
    if launch.runtime.type == "cursor-agent" and launch.profile.runtime.launcher is Launcher.TTADK:
        from .runtimes import cursor_login

        auth_files = tuple(home / path for path in cursor_login.TTADK_LINKS)
        read_files.append(root / ".local" / "cursor-agent" / "ttadk-bin" / "agent")
    return engine.ConfinementRequest(
        mode=ConfinementMode.ENFORCED, runtime_root=root, work_dir=work, home=home,
        role=launch.role.value if launch.role else "worker", runtime_type=launch.runtime.type, auth=auth,
        database_url=host.database_url, ops_path=host.ops_path, dotenv_path=DOTENV,
        prompt_file=prompt_file, claude_settings_file=settings_file,
        mcp_config=mcp_config,
        read_dirs=tuple(path for path in readable if not path.is_relative_to(work)
                        and not path.is_relative_to(library_root)),
        library_read_dirs=library_dirs,
        runtime_homes=homes,
        login_file=login_file, extra_read_files=tuple(read_files), extra_denials=_client_denials(env, home, auth),
        auth_read_files=auth_files, docker_host=_assignments(command).get("DOCKER_HOST", env.get("DOCKER_HOST")),
        vault_token_file=Path(vault_denials.token_file) if vault_denials.token_file else None,
        vault_admin_port=urlsplit(vault_denials.admin_url).port if vault_denials.admin_url else None,
        looper_http_port=host.http_port,
        shell_sandbox=engine.current_mechanism() == "macos-seatbelt" and (
            launch.shell_sandbox is not None or (
                isinstance(launch.runtime, CodexRuntime) and launch.read_only and not launch.steers)),
    )


async def prepare(command: list[str], *, host: Host | None = None, runtime_root: Path | None,
                  project_id: str | None, cwd: str | Path, launch: Launch, env: dict[str, str],
                  prompt_file: Path | None, session_dir: Path | None) -> LaunchPlan:
    mode, exemption = await _selection(host, project_id)
    if mode is ConfinementMode.OFF:
        return LaunchPlan(command, env)
    if exemption is not None:
        return LaunchPlan(command, env, _exemption_record(exemption))
    if host is None or runtime_root is None:
        raise ConfinementError(ConfinementReason.CONFIG_UNRESOLVABLE, "The serving runtime configuration is missing.")
    try:
        denials = await vault.sandbox_denials()
        request = await asyncio.to_thread(_request, command, host=host, root=runtime_root, cwd=cwd, launch=launch,
                                          env=env, prompt_file=prompt_file, session_dir=session_dir,
                                          vault_denials=denials)
        policy = await asyncio.to_thread(engine.prepare_launch, request)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ConfinementError(ConfinementReason.CONFIG_UNRESOLVABLE,
                               f"The runtime inputs could not be resolved ({type(exc).__name__}).") from exc
    argv = engine.wrap(command, policy)
    if not policy.applied or len(argv) <= len(command) or not Path(argv[0]).is_absolute():
        raise ConfinementError(ConfinementReason.SANDBOX_UNAVAILABLE, "The required process launcher is missing.")
    if not await asyncio.to_thread(engine.preflight, mechanism=policy.mechanism, executable=argv[0]):
        raise ConfinementError(ConfinementReason.PREFLIGHT_FAILED, "The host process confinement preflight failed.")
    record = {"mode": "enforced", "reason": "ok", "mechanism": policy.mechanism}
    if policy.detail:
        record["detail"] = policy.detail
    # The dynamic loader runs before the launcher applies the policy.
    environment = {name: value for name, value in env.items()
                   if not name.startswith(("LD_", "DYLD_"))
                   and name not in {"GLIBC_TUNABLES", "GCONV_PATH", "LOCPATH", "NLSPATH"}}
    return LaunchPlan(argv, environment, record, policy.profile)


def acp_rules(plan: LaunchPlan) -> str:
    """Use the shared restrictions inside the ACP Reviewer's one Seatbelt profile."""
    if not plan.record or plan.record["mode"] != "enforced":
        return ""
    if plan.record.get("mechanism") != "macos-seatbelt":
        raise ConfinementError(ConfinementReason.CONFINEMENT_CONFLICT,
                               "The process policy cannot share the ACP Reviewer's Seatbelt launcher.")
    header = "(version 1)\n(allow default)\n"
    body = plan.profile.removeprefix(header)
    if body == plan.profile or not body.strip():
        raise ConfinementError(ConfinementReason.PREFLIGHT_FAILED,
                               "The process policy has no compatible Seatbelt rules.")
    return body
