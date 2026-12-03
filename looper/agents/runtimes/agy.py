"""The Agy runtime: Google's ``agy`` CLI (Antigravity), a Worker or Reviewer run over its ACP server.

Skeleton only. The runtime is off unless ``LOOPER_AGY_RUNTIME`` is set in the server's environment
(``enabled``): without it the type is not in ``ADAPTERS``, so no runtime row is registered, no probe runs and no
listing, signature or record changes. Verified against agy 1.5.22 by reading its help and running it with ACP
(the stand-in server in the tests models what was measured, no real ``agy`` runs in CI).

- **A run** is one ``agy acp --gemini-dir <private> --disable-telemetry`` process: ACP v1 on stdio, one session,
  one prompt (``agy_channel.AgyChannel``). The prompt is Looper's system prompt file, then the task, as two text
  parts: agy has no flag for a system prompt and no print-mode permission gate, so print mode is not used.
- **Isolation** is ``--gemini-dir``: it points agy at a directory of Looper's own (``write_gemini_dir``) instead of
  the operator's ``~/.gemini``, which holds the operator's MCP servers (the knowledge vault's among them), rules,
  skills and hooks. Measured: with it the operator's skills, MCP servers and rules do not load. What it does not
  cover is the project's own ``AGENTS.md``, ``.agents/skills`` and ``.agents/hooks.json``: agy loads them from the
  work directory (the hooks run commands, and nothing switches them off), so ``run_command`` refuses to start a run
  when the work directory, an added directory or any parent of them up to the repository root holds
  ``.agents/hooks.json`` or ``.agents/agents`` (``workspace_hooks_refusal``).
- **Login.** agy keeps its login in the macOS login keychain (a generic password item), found through ``HOME``;
  there is no credential file to link. A run therefore keeps the operator's real ``HOME`` (never a private one),
  and Looper never reads, copies or passes the token. The key variables agy would take instead of that login
  (``CREDENTIAL_VARS``) are removed from the environment, whichever layer set them. The login probe, the
  "sign in again" notice and the sandbox deny list for the keychain item are the next change.
- **Tools.** agy cannot be started without tools and has no allow-list of them, so the roles with no tool are not
  served. Read-only and explore launches are refused too (``read_only`` is ``ReadOnly.CHECK`` and ``launch_args``
  raises): agy's web tools cannot be switched off and hooks run commands without a request. Every tool call that
  needs permission asks the client first (``agy_channel``): a full run is allowed the kinds in ``FULL_KINDS``;
  anything else is refused and reported. The channel keeps its read-only gate (``READ_ONLY_KINDS``) as a second line.
- **MCP servers** of the run go to ``session/new`` (never to a file); the operator's own never load.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from ... import child_env
from ..chat_scopes import LaunchMode
from . import (ApiProtocol, AuthKind, Capability, CostSource, Launcher, Probe, PromptBlock, ProviderBinding,
               ReadOnly, RunCost, RuntimeAdapter, RuntimeUnsupported)
from .instructions import InstructionFile

if TYPE_CHECKING:
    from ..agent_settings import Launch
    from ..failures import Evidence, Failure
    from ..profile_registry import LegacyProviderSpec as ProviderSpec
    from ..run_usage import Usage
    from .channel import RunChannel

ENABLE_VAR = "LOOPER_AGY_RUNTIME"
HOME_LAYOUT_ID = "agy-home-v1"
# Not found through PATH: another tool's wrapper of the same name can sit first there and brings its own hooks.
DEFAULT_EXECUTABLE = str(Path.home() / ".local" / "bin" / "agy")
# What would make agy authenticate or bill another way than the operator's login, or move its home.
CREDENTIAL_VARS = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_USE_GCA",
                   "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION",
                   "GEMINI_CLI_HOME", "GEMINI_CLI_SYSTEM_SETTINGS_PATH")
# The flags every run gets, spelled out here so that a test can pin them. Never added: the remote-agent,
# remote-control, skip-permissions and IDE flags.
ARGV_TAIL = ("--disable-telemetry",)
RUN_HOME_IDLE_SEC = 24 * 3600
_PROBE_TIMEOUT_SEC = 15
# What agy runs or loads from a workspace without being asked, and with no way to switch it off (measured with
# --sandbox and --disable-slash-commands: both leave workspace hooks running): hook commands and agent definitions.
WORKSPACE_HOOK_PATHS = (".agents/hooks.json", ".agents/agents")
_RUN_HOME = re.compile(r"[0-9a-f]{32}")
_VERSION = re.compile(r"\d+\.\d+\.\d+\S*")


def enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Whether the operator switched the runtime on (``LOOPER_AGY_RUNTIME`` set to 1, true, yes or on)."""
    value = (os.environ if environ is None else environ).get(ENABLE_VAR, "")
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _base_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """What an agy process gets: ``child_env.inherited()`` and ``extra``, less the other runtimes' logins and keys and
    ``CREDENTIAL_VARS``. ``HOME`` stays the operator's (the login lives in its keychain)."""
    own = {*child_env.RUNTIMES, *CREDENTIAL_VARS}
    return {name: value for name, value in {**child_env.inherited(), **dict(extra or {})}.items() if name not in own}


class WorkspaceHooksRefused(RuntimeUnsupported):
    """A directory the run would use carries agy workspace hooks or agent definitions; ``path`` is the file."""

    def __init__(self, path: Path) -> None:
        super().__init__(f"agy runs the workspace hooks and agent definitions in {path} and cannot be told not to: "
                         "remove it from the repository or use another runtime for this Agent Profile")
        self.path = path


def _chain(directory: Path, home: Path) -> list[Path]:
    """``directory`` and its parents up to the repository root (the first directory holding ``.git``, included). With
    no repository the chain ends below the operator's HOME (agy's user-level files are Looper's ``--gemini-dir``
    business, not the workspace's) or at the filesystem root."""
    chain: list[Path] = []
    for current in (directory, *directory.parents):
        if current == home:
            break
        chain.append(current)
        if os.path.lexists(current / ".git"):
            break
    return chain


def workspace_hooks_refusal(directories: Iterable[str | Path], *, home: Path | None = None) -> WorkspaceHooksRefused | None:
    """The refusal for the first of ``directories`` (the work directory, then every added directory) whose own or
    parent chain holds ``WORKSPACE_HOOK_PATHS``; None when none does. Symlinks are resolved first, and a dangling
    link counts as present."""
    own_home = Path(home if home is not None else child_env.inherited().get("HOME") or Path.home())
    own_home = Path(os.path.realpath(own_home))
    seen: set[Path] = set()
    for directory in directories:
        for current in _chain(Path(os.path.realpath(directory)), own_home):
            if current in seen:
                continue
            seen.add(current)
            for relative in WORKSPACE_HOOK_PATHS:
                if os.path.lexists(current / relative):
                    return WorkspaceHooksRefused(current / relative)
    return None


def _local_dir(prompt_file: Path) -> Path:
    """``<runtime_root>/.local``: the prompt file is ``<runtime_root>/.local/prompts/<sha256>.md``."""
    return Path(prompt_file).absolute().parent.parent


def _remove_idle_homes(runs: Path, now: float) -> None:
    for home in runs.iterdir():
        if not _RUN_HOME.fullmatch(home.name) or not home.is_dir() or home.is_symlink():
            continue
        try:
            newest = max([home.stat().st_mtime, *(path.lstat().st_mtime for path in home.rglob("*"))])
        except OSError:
            continue
        if now - newest > RUN_HOME_IDLE_SEC:
            shutil.rmtree(home, ignore_errors=True)


def write_gemini_dir(local: Path) -> Path:
    """A directory for one run, ``<local>/agy/runs/<random>``, readable by this user only: agy keeps its sessions and
    logs there. Its MCP configuration is written empty, so nothing the operator configured can appear in it; the
    run's own servers go to ``session/new``. Idle ones are removed (``RUN_HOME_IDLE_SEC``)."""
    runs = local / "agy" / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    for directory in (runs.parent, runs):
        os.chmod(directory, 0o700)
    _remove_idle_homes(runs, time.time())
    home = runs / uuid.uuid4().hex
    (home / "config").mkdir(parents=True)
    os.chmod(home, 0o700)
    private = home / "config" / "mcp_config.json"
    private.write_text(json.dumps({"mcpServers": {}}) + "\n", encoding="utf-8")
    os.chmod(private, 0o600)
    return home


def acp_mcp_servers(library: Any, visible: Mapping[str, str] | None = None) -> tuple[list[dict[str, Any]], list[str]]:
    """The run's MCP servers (its ``--mcp-config`` file, Claude Code's shape) as ACP ``McpServer`` objects, and the
    ones agy cannot be given. HTTP servers keep their URL and headers; stdio servers their command, arguments and
    environment, with ``PATH`` and ``HOME`` of ``visible`` when the server sets none."""
    if not library.mcp_config:
        return [], []
    restored = {name: (visible or {})[name] for name in ("PATH", "HOME") if (visible or {}).get(name)}
    servers = json.loads(Path(library.mcp_config).read_text(encoding="utf-8")).get("mcpServers") or {}
    passed: list[dict[str, Any]] = []
    skipped: list[str] = []
    for name, server in sorted(servers.items()):
        transport = server.get("type") or ("stdio" if server.get("command") else "")
        if transport == "http":
            passed.append({"type": "http", "name": name, "url": server["url"],
                           "headers": [{"name": key, "value": str(value)}
                                       for key, value in (server.get("headers") or {}).items()]})
        elif transport == "stdio":
            env = {**restored, **(server.get("env") or {})}
            passed.append({"name": name, "command": server["command"], "args": list(server.get("args") or []),
                           "env": [{"name": key, "value": str(value)} for key, value in env.items()]})
        else:
            skipped.append(f"MCP server {name}: agy is given no {transport or 'unknown'} transport")
    return passed, skipped


class AgyRuntime(RuntimeAdapter):
    type = "agy"
    label = "Agy"
    default_executable = DEFAULT_EXECUTABLE
    # RUN: one ACP session. MCP: the run's servers go to session/new. ADD_DIRS: ACP additionalDirectories. Not
    # claimed: steering, resident sessions and resume, mid-turn input, no-tool launches, structured output, plugins,
    # compaction events and the runtime's own cost: none was measured or can be had.
    capabilities = frozenset({Capability.RUN, Capability.MCP, Capability.ADD_DIRS})
    # Looper's own platform tools are not passed through its MCP entry in a verified way yet: the full set only.
    launch_modes = frozenset({LaunchMode.FULL})
    # Pairing only, as for Cursor and Grok: the CLI owns its model transport.
    protocols = frozenset({ApiProtocol.OPENAI_RESPONSES})
    auth_kinds = frozenset({AuthKind.OAUTH})
    isolation_id = HOME_LAYOUT_ID
    # Only the model id selects the model and the reasoning level (it is part of the id).
    effort_levels: ClassVar[tuple[str, ...] | None] = ()
    provider_env_owned = frozenset(CREDENTIAL_VARS)
    # No read-only mode is claimed: agy's web tools cannot be switched off, whether its read, search and web tools ask
    # for permission was not measured per tool, and a workspace hooks file runs commands without any request. A
    # read-only launch (an Explorer, a Consult) is therefore refused (``launch_args``), not served with a weaker
    # promise; it is claimed again once the hooks check and the per-tool measurement exist.
    read_only = ReadOnly.CHECK
    # The tokens come with the end of the prompt only; agy reports no money, so a price must be set for a cost.
    streams_usage = False
    runtime_cost_capped = False
    loads_operator_config = False

    def probe(self, executable: str) -> Probe:
        """The version, from ``--version``: no model call, no login needed."""
        try:
            done = subprocess.run([executable, "--version"], capture_output=True, text=True,
                                  timeout=_PROBE_TIMEOUT_SEC, check=False, env=_base_env())
        except FileNotFoundError:
            return Probe(None, self.capabilities, f"{executable!r} was not found")
        except (OSError, subprocess.TimeoutExpired) as exc:
            return Probe(None, self.capabilities, f"{executable} --version did not run: {type(exc).__name__}")
        first = next((line.strip() for line in (done.stdout or done.stderr).splitlines() if line.strip()), "")
        if done.returncode != 0 or not _VERSION.search(first):
            return Probe(None, self.capabilities, f"{executable} --version failed (exit code {done.returncode})")
        return Probe(first[:200], self.capabilities)

    async def login_problem(self, provider: ProviderSpec, *, executable: str | None = None,
                            launcher: Launcher = Launcher.NATIVE, wait: bool = True) -> str | None:
        """Why a run with agy's own login cannot start now (``agy_login.launch_problem``): signed out, or the check
        timed out or did not run. The executable is the profile's, else the absolute default, never ``PATH``."""
        from . import agy_login

        return await agy_login.launch_problem(executable or self.default_executable, wait=wait)

    async def after_run(self, launch: Launch, command: list[str]) -> list[str]:
        """Observe the account's quota windows (``agy_usage``: at most once a minute per process, and only with
        ``engine.limit_signals.enabled`` on). Nothing to report to the operator."""
        from . import agy_usage

        await agy_usage.observe(launch.profile.provider.id, command[0])
        return []

    def isolation_args(self, cwd: str | Path) -> list[str]:
        """None: the isolation is the private ``--gemini-dir`` the run command names."""
        return []

    def check_pairing(self, provider: ProviderSpec, model: str, effort: str | None = None, *,
                      executable: str | None = None, launcher: Launcher = Launcher.NATIVE) -> None:
        if executable and not os.path.isabs(executable):
            raise RuntimeUnsupported("Agy needs an absolute executable path (never resolved through PATH, where another "
                                     f"tool's wrapper of the same name can sit first); got {executable!r}")
        if effort:
            raise RuntimeUnsupported("Agy takes no effort level: the model id carries it; leave effort empty")

    def bind_provider(self, provider: ProviderSpec, model: str, effort: str) -> ProviderBinding:
        """No flags and no key: agy runs with the operator's own login only, and what would replace it is removed."""
        if provider.auth is not AuthKind.OAUTH or provider.oauth_runtime_type != self.type:
            raise RuntimeUnsupported(f"Agy runs with its own login only; provider {provider.name!r} is not it")
        return ProviderBinding(unset=CREDENTIAL_VARS)

    def launch_args(self, launch: Launch) -> list[str]:
        if launch.read_only:
            raise RuntimeUnsupported("Agy cannot keep a run read-only (its web tools cannot be turned off and workspace "
                                     "hooks run commands without a permission request); use another runtime for "
                                     "read-only and explore launches")
        self.bind_provider(launch.profile.provider, launch.model, launch.effort)
        return ["acp", *ARGV_TAIL]

    def environment(self, launch: Launch) -> dict[str, str]:
        self.bind_provider(launch.profile.provider, launch.model, launch.effort)
        return _base_env(dict(launch.env))

    def prompt_blocks(self, launch: Launch, looper_prompt: str, *, cwd: str | Path | None = None) -> list[PromptBlock]:
        return [PromptBlock("Looper instructions", "looper", looper_prompt, "the first ACP prompt text part")]

    def resident_command(self, executable: str, *, cwd: str | Path, prompt_file: Path, launch: Launch,
                         max_turns: int = 0) -> list[str]:
        raise RuntimeUnsupported("Agy resident sessions are not supported")

    def resume_args(self, session_id: str) -> list[str]:
        raise RuntimeUnsupported("Agy resume is not supported")

    def run_command(self, executable: str, *, cwd: str | Path, prompt_file: Path, launch: Launch,
                    max_turns: int = 0, session_dir: Path | None = None) -> list[str]:
        """``agy acp --gemini-dir <private> --disable-telemetry``; the prompt, the model, the servers and the
        directories travel over ACP, not on the command line."""
        args = self.launch_args(launch)  # refuses a provider it cannot run with before anything is written
        refusal = workspace_hooks_refusal([cwd, *launch.knowledge.add_dirs, *launch.read_dirs])
        if refusal is not None:
            raise refusal
        home = write_gemini_dir(_local_dir(prompt_file))
        return [executable, args[0], "--gemini-dir", str(home), *args[1:]]

    def run_channel(self, process: asyncio.subprocess.Process, *, launch: Launch, cwd: str | Path,
                    session_dir: Path | None = None, prompt_file: Path | None = None, max_turns: int = 0) -> RunChannel:
        from .agy_channel import AgyChannel

        visible = {**child_env.inherited(), **dict(launch.env)}
        servers, _ = acp_mcp_servers(launch.library, visible)
        directories = [*launch.knowledge.add_dirs, *launch.read_dirs]
        return AgyChannel(process, cwd=str(cwd), prompt_file=prompt_file, model=launch.model, mcp_servers=servers,
                          directories=list(dict.fromkeys(directories)), read_only=launch.read_only)

    def resident_session(self, label: str):
        raise RuntimeUnsupported("Agy resident sessions are not supported")

    async def write_turn(self, stdin: asyncio.StreamWriter, text: str, *, uuid: str | None = None) -> None:
        raise RuntimeUnsupported("Agy uses its ACP channel; write_turn is not supported")

    def parse(self, stdout: asyncio.StreamReader, *, model: str | None = None):
        raise RuntimeUnsupported("Agy uses its ACP channel; parse is not supported")

    def tool_summary(self, tool_name: str, tool_input: dict[str, Any]) -> str:
        return f"Tool: {tool_name}"

    def cost(self, usage: Usage, provider: ProviderSpec) -> RunCost:
        return RunCost(usage, CostSource.PROVIDER_PRICE)

    def failure_signal(self, result_event: dict[str, Any] | None, evidence: Evidence) -> Failure | None:
        """A signed-out login, or a rate limit (HTTP 429 by its status; by its words only as text)."""
        from ..failures import Failure, FailureCause, Signal

        if result_event is None or result_event.get("is_error") is not True:
            return None
        if result_event.get("login_required") is True:
            return Failure(FailureCause.LOGIN)
        if result_event.get("api_error_status") == 429:
            return Failure(FailureCause.RATE_LIMIT, Signal.TYPED if result_event.get("api_error_typed") else Signal.TEXT)
        return None

    def rate_limited(self, result: Mapping[str, Any]) -> bool:
        return result.get("is_error") is True and result.get("api_error_status") == 429

    def budget_error(self, result_event: dict[str, Any] | None) -> str | None:
        return None

    def permission_denials(self, result_event: dict[str, Any] | None) -> list[dict[str, str]]:
        return (result_event or {}).get("permission_denials") or []

    def failure_detail(self, result_event: dict[str, Any] | None, *, launch: Launch,
                       command: list[str], pid: int | None = None) -> str | None:
        from ..log_redaction import redact

        errors = (result_event or {}).get("errors")
        return redact(str(errors[0]))[:500] if isinstance(errors, list) and errors else None

    def instruction_files(self, cwd: str | Path) -> tuple[InstructionFile, ...]:
        """The work directory's ``AGENTS.md``, which agy reads itself (measured for that directory only)."""
        path = Path(cwd).absolute() / "AGENTS.md"
        return (InstructionFile(path),) if path.is_file() else ()

    def launch_record(self, launch: Launch) -> dict[str, Any]:
        visible = {**child_env.inherited(), **dict(launch.env)}
        passed, skipped = acp_mcp_servers(launch.library, visible)
        return {"agy": {"gemini_dir": "private (per run)", "login": "operator keychain through HOME",
                        "mcp_servers": [server["name"] for server in passed], "skipped": skipped,
                        "directories": len([*launch.knowledge.add_dirs, *launch.read_dirs])}}

    def loaded_sources(self, launch: Launch):
        from . import LoadedSources

        # Only HTTP servers were measured to load; a stdio server is passed but not claimed.
        passed, _ = acp_mcp_servers(launch.library)
        return LoadedSources(tuple(server["name"] for server in passed if server.get("type") == "http"), ())
