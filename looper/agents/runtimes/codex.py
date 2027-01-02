"""The Codex runtime: the ``codex`` CLI's ``exec --json`` mode, one process per turn.

Verified against Codex CLI 0.162.0 (the multi-runtime RFC, section 6):

- **A run** with the probed ``STEER`` capability uses ``codex app-server``
  (``codex_steer``), so a running Worker can receive steering. Otherwise it
  uses ``codex exec --json ... -``: the prompt comes on stdin, read to its
  end, and the process runs one turn and exits (``write_turn`` closes stdin).
- **A resident session** (the Manager, a Planner) is one such process per
  turn, resuming the session: ``codex exec ... resume <thread id> -``
  (``ResidentCodex``). ``thread.started`` names the thread on every turn; a
  thread that is gone makes Codex exit 1 without a single event, which the
  tiers already read as a session that could not be resumed.
- **Isolation**: every process gets a ``CODEX_HOME`` of Looper's own under
  ``<runtime_root>/.local/codex``, holding only the ``config.toml`` and the
  ``AGENTS.md`` Looper writes, so the operator's ``~/.codex`` is never read.
  The home is named on the command line (``env CODEX_HOME=<home> codex ...``)
  because what it holds depends on the run's system prompt. The config also
  turns off Codex's own skill list, which always includes
  ``$HOME/.agents/skills`` (the operator's personal skills), and its plugin
  sync, which clones a plugin marketplace into every new home.
- **The project's instruction files**: Codex reads a project's ``AGENTS.md``
  files, and its ``CLAUDE.md`` in a directory without one
  (``project_doc_fallback_filenames``, ``FALLBACK_NAMES``; ``instructions``).
- **The system prompt** is the home's ``AGENTS.md``: Codex puts it in the
  conversation as a user message, before the project's own ``AGENTS.md``,
  and when it changes between turns of a session it sends the new text,
  saying it replaces the old one. A short block of runtime notes comes first
  (``runtime_notes``); Looper's prompts themselves stay runtime-neutral.
- **The provider** is ``model_provider`` and ``[model_providers.looper]`` in
  the config (``wire_api = "responses"``); its key is only in the
  environment variable the config names (``KEY_ENV``), which the agent's
  shell commands do not inherit (``shell_environment_policy.exclude``).
- **Codex's own login** (ChatGPT, an OAuth provider; RFC P1,
  ``codex_login``): the config sets no ``model_provider`` (Codex's built-in
  OpenAI one) and ``cli_auth_credentials_store = "file"``, the home's
  ``auth.json`` is a link to the operator's login file, never a copy, and
  ``CODEX_API_KEY`` and ``CODEX_ACCESS_TOKEN`` are removed from the
  environment. The agent's shell commands get a ``CODEX_HOME`` without the
  link (``shell_environment_policy.set``), and every home is inspected after
  the run for a forked login (``after_run``). ChatGPT's apps are off.
- **The catalog** (RFC P9): MCP servers become ``[mcp_servers.<name>]``
  (stdio and streamable HTTP; Codex has no SSE). Skills are mounted
  read-only like project knowledge (``--add-dir``) and listed in the runtime
  notes for the agent to read; a plugin's hooks, commands, agents and MCP
  file are left out. What was left out is in the run's record
  (``launch_record``).
- **Events and usage**: ``CodexStream`` turns ``exec --json`` events into
  Looper's internal events (Claude Code's stream-json shapes). Codex reports
  tokens only, as the session's running totals, at the end of a turn; it
  reports no compaction and runs no turn of its own.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import tomllib
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, ClassVar

from ... import child_env
from ..run_usage import Usage, reported_totals, run_usage
from ..reported_files import prompt_name
from ..system_prompt_mode import SystemPromptMode
from . import (
    ApiProtocol, AuthKind, Capability, Launcher, LoadedSources, Probe, PromptBlock, ProviderBinding, ReadOnly, RoomPush,
    RunCost, RuntimeAdapter, RuntimeUnsupported, codex_login, instructions, runtime_prompt_text, ttadk,
)
from .instructions import InstructionFile
from .per_turn import PerTurnSession, session_dir_name
from .pricing import usage_event

if TYPE_CHECKING:
    from ..profile_registry import LegacyProviderSpec as ProviderSpec
    from ..agent_settings import Launch
    from ..failures import Evidence, Failure
    from ..library import AgentLibrary
    from .channel import RunChannel

_PROBE_TIMEOUT_SEC = 10.0
GRACEFUL_INTERRUPT_TIMEOUT_SEC = 1.5
STEER_MIN_VERSION = (0, 162, 0)
logger = logging.getLogger(__name__)
# The provider's id in the generated config, and the variable that holds its key.
PROVIDER_ID = "looper"
KEY_ENV = "LOOPER_PROVIDER_API_KEY"
# Where an API key provider without a base_url sends its requests: OpenAI's own endpoint.
DEFAULT_BASE_URL = "https://api.openai.com/v1"
# Explicit loopback recording upstream for native Codex OAuth (ChatGPT backend Responses API).
OAUTH_LLMREC_UPSTREAM = "https://chatgpt.com/backend-api/codex"
OAUTH_LLMREC_PROVIDER_ID = "looper_oauth"
# Names the layout of a generated home in each run's record; change it when the layout changes.
HOME_LAYOUT_ID = "codex-home/v1"
# What Codex reads in a directory without AGENTS.md (project_doc_fallback_filenames): a project's CLAUDE.md.
FALLBACK_NAMES = (instructions.CLAUDE_MD,)
# The parts of a Claude Code plugin Codex cannot load.
_PLUGIN_PARTS_LEFT_OUT = ("commands", "agents", "hooks", ".mcp.json", "output-styles")
_DESCRIPTION_MAX_CHARS = 300
# How long a run home may go unwritten before it is removed (``_remove_idle_homes``): far beyond any run.
RUN_HOME_IDLE_SEC = 24 * 3600
_HASHED = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class CodexHome:
    """The CLI-specific names of an isolated Codex-family home.

    The login module owns its link's parent directories when LOGIN_FILE contains a slash.
    """

    env: str
    config: str
    state: str
    local: str
    layout_id: str
    login: ModuleType
    runtime: str
    top_config: tuple[str, ...] = ()
    features: tuple[str, ...] = ()
    title: str = "Codex"


CODEX = CodexHome("CODEX_HOME", "config.toml", "", "codex", HOME_LAYOUT_ID, codex_login, "codex")


class CodexRuntime(RuntimeAdapter):
    room_push = RoomPush.STEER
    first_event_known = True
    resident_compaction_events = True
    home: ClassVar[CodexHome] = CODEX
    can_replace_system_prompt = True
    type = "codex"
    label = "Codex"
    default_executable = "codex"
    launchers = frozenset({Launcher.NATIVE, Launcher.TTADK})
    ttadk_tool = "codex"
    ttadk_runtime_name = "ttadk-codex"
    # Verified against Codex CLI 0.162.0: --output-schema holds on resumed turns too (Looper keeps its replies'
    # contracts in the prompt all the same). No compaction events, no turns of its own, tokens only.
    capabilities = frozenset({Capability.RUN, Capability.RESIDENT_SESSION, Capability.RESUME,
                              Capability.STRUCTURED_OUTPUT, Capability.MCP, Capability.ADD_DIRS})
    protocols = frozenset({ApiProtocol.OPENAI_RESPONSES})
    # An API key provider, or Codex's own login (RFC P1, ``codex_login``).
    auth_kinds = frozenset({AuthKind.API_KEY, AuthKind.OAUTH})
    login_models = codex_login.SUGGESTED_MODELS
    isolation_id = HOME_LAYOUT_ID
    # A read-only run (a Planner's, a consult) has Codex's read-only sandbox, where a write fails (``launch_args``).
    read_only = ReadOnly.SANDBOX
    can_fork_consult = True
    # Set by the binding and the run's home: a provider's own variables cannot set them.
    provider_env_owned: ClassVar[frozenset[str]] = frozenset({KEY_ENV, CODEX.env})
    probe_env_vars = ("OPENAI_BASE_URL",)
    default_probe_url = DEFAULT_BASE_URL
    oauth_probe_url = "https://chatgpt.com"

    def is_model_event(self, event: Mapping[str, Any]) -> bool:
        if event.get("type") == "system" and event.get("subtype") == "codex_usage":
            usage = event.get("usage") or {}
            return any(type(usage.get(key)) is int and usage[key] > 0 for key in (
                "inputTokens", "outputTokens", "cachedInputTokens", "cacheWriteInputTokens", "reasoningOutputTokens"))
        if event.get("type") == "system" and event.get("subtype") == "codex_item":
            # Unknown and partial items may already represent work; startup warnings do not.
            item = event.get("item") or {}
            return bool(item.get("type")) and item["type"] != "error"
        return super().is_model_event(event)

    def auth_kinds_for(self, launcher: Launcher) -> frozenset[AuthKind]:
        return frozenset({AuthKind.OAUTH}) if launcher is Launcher.TTADK else self.auth_kinds

    def probe_for(self, executable: str, launcher: Launcher) -> Probe:
        if launcher is Launcher.NATIVE:
            return self.probe(executable)
        version, error = ttadk.probe_version(executable)
        if error:
            return Probe(None, self.capabilities, error)
        command = ttadk.tool_command("codex")
        try:
            words = shlex.split(command)
        except ValueError:
            words = []
        single = len(words) == 1
        native = self.probe(words[0] if single else "codex")
        note = None if single else "TTADK's configured codex command is not a single word; probed PATH's codex instead"
        return Probe(f"ttadk {version} / {native.version or 'unknown'}", native.capabilities,
                     native.error or note)

    def probe(self, executable: str) -> Probe:
        """The version and steering schema, with empty ``CODEX_HOME`` directories of their own."""
        home = tempfile.mkdtemp(prefix="looper-codex-probe-")
        try:
            done = subprocess.run([executable, "--version"], capture_output=True, text=True,
                                  timeout=_PROBE_TIMEOUT_SEC, check=False, env={**child_env.inherited(), self.home.env: home})
        except FileNotFoundError:
            return Probe(None, self.capabilities, f"{executable!r} was not found")
        except (OSError, subprocess.TimeoutExpired) as exc:
            return Probe(None, self.capabilities, f"{executable} --version did not run: {type(exc).__name__}: {exc}")
        finally:
            shutil.rmtree(home, ignore_errors=True)
        first = next((line.strip() for line in (done.stdout or done.stderr).splitlines() if line.strip()), "")
        if done.returncode != 0 or not first:
            return Probe(None, self.capabilities, f"{executable} --version failed (exit code {done.returncode})"
                                                  + (f": {first}" if first else ""))
        capabilities = self.capabilities_for(first)
        found = re.search(r"(\d+)\.(\d+)\.(\d+)", first)
        if found and tuple(map(int, found.groups())) >= STEER_MIN_VERSION:
            try:
                with tempfile.TemporaryDirectory(prefix="looper-codex-schema-") as directory:
                    root = Path(directory)
                    home = root / "home"
                    home.mkdir()
                    schema = subprocess.run(
                        [executable, "app-server", "generate-json-schema", "--out", str(root / "schema")],
                        capture_output=True, text=True, timeout=_PROBE_TIMEOUT_SEC, check=False,
                        env={**child_env.inherited(), self.home.env: str(home)},
                    )
                    if schema.returncode == 0 and '"turn/steer"' in (root / "schema" / "ClientRequest.json").read_text(
                        encoding="utf-8",
                    ):
                        capabilities |= {Capability.STEER}
            except (OSError, ValueError, subprocess.TimeoutExpired):
                pass
        return Probe(first[:200], capabilities)

    def isolation_args(self, cwd: str | Path) -> list[str]:
        """None: Codex's isolation is its own ``CODEX_HOME`` and the config Looper writes there (``config_toml``)."""
        return []

    def bind_provider(self, provider: ProviderSpec, model: str, effort: str) -> ProviderBinding:
        """The model and the effort as flags; the provider's own variables, then its key in ``KEY_ENV`` (Codex
        sends it as a bearer token). The provider's endpoint is in the generated config (``config_toml``). With
        Codex's own login there is no key: what would replace the login is removed from the environment."""
        if provider.auth is AuthKind.OAUTH and provider.oauth_runtime_type != self.type:
            raise RuntimeUnsupported(f"provider {provider.name!r} is the login of {provider.oauth_runtime_type} "
                                     "runtimes, not of Codex")
        if provider.protocols != self.protocols:
            raise RuntimeUnsupported(f"Codex speaks openai-responses; provider {provider.name!r} "
                                     "must supply that exact protocol")
        if len(provider.catalog) != 1 or provider.catalog[0].name != model:
            raise RuntimeUnsupported("Codex requires one resolved model matching the launch model")
        args = ("-m", model, *(("-c", f"model_reasoning_effort={_toml_value(effort)}") if effort else ()))
        if provider.auth is AuthKind.OAUTH:
            return ProviderBinding(args=args, env=provider.env, unset=self.home.login.ENV_UNSET)
        if not provider.api_key:
            raise RuntimeUnsupported(f"provider {provider.name!r} has no API key: set one in Settings")
        return ProviderBinding(args=args, env=(*provider.env, (KEY_ENV, provider.api_key)))

    def launch_args(self, launch: Launch) -> list[str]:
        """The ``exec`` flags of every run: JSON events, no git requirement, no approvals or sandbox (RFC
        decision 8), the model and the effort, and the knowledge and skill directories."""
        binding = self.bind_provider(launch.profile.provider, launch.model, launch.effort)
        mounts = [*launch.knowledge.add_dirs, *materialize(launch.library).skill_dirs]
        # A read-only run (an agent room consult) has Codex's read-only sandbox, where writing fails, in place of no
        # sandbox at all.
        permissions = ["-c", 'sandbox_mode="read-only"', "-c", 'approval_policy="never"'] if launch.read_only \
            else ["--dangerously-bypass-approvals-and-sandbox"]
        return [
            "--json", "--skip-git-repo-check", *permissions,
            *binding.args,
            *(["-c", 'web_search="disabled"'] if launch.no_web and not launch.explore else []),
            *(["-c", 'web_search="disabled"', "-c", "agents.enabled=false",
               "-c", "features.multi_agent=false", "-c", "features.multi_agent_v2=false"] if launch.explore else []),
            *(arg for directory in dict.fromkeys(mounts) for arg in ("--add-dir", directory)),
        ]

    def llmrec_upstream(self, launch: Launch) -> str | None:
        if (self.type == "codex"
                and launch.profile.provider.auth is AuthKind.OAUTH
                and launch.profile.runtime.launcher is not Launcher.TTADK):
            return OAUTH_LLMREC_UPSTREAM
        return None

    def environment(self, launch: Launch) -> dict[str, str]:
        """``child_env.inherited()``, then the settings' variables and the provider's binding (its own variables
        and its key)."""
        binding = self.bind_provider(launch.profile.provider, launch.model, launch.effort)
        env = {**{k: v for k, v in child_env.inherited().items() if k not in binding.unset}, **dict(launch.env),
               **dict(binding.env)}
        return ttadk.environment(env) if launch.profile.runtime.launcher is Launcher.TTADK else env

    def _program(self, executable: str, launch: Launch) -> list[str]:
        return ttadk.prefix(executable, "codex") if launch.profile.runtime.launcher is Launcher.TTADK else [executable]

    def _command(self, executable: str, prompt_file: Path, launch: Launch) -> list[str]:
        local = _local_dir(prompt_file)
        login = None
        if launch.profile.provider.auth is AuthKind.OAUTH:
            pool_acct = getattr(launch, "pool_account", None)
            if pool_acct is not None:
                login = pool_acct.account_dir(local.parent) / self.home.login.LOGIN_FILE
            else:
                login = self.home.login.login_file()
        agents = agents_md(prompt_file, launch, home=self.home)
        instructions = None
        if launch.system_prompt_mode is SystemPromptMode.REPLACE:
            instructions = write_instructions(local, agents, home=self.home)
            agents = ""
        config = config_toml(launch, shell_home=_shell_home(local, home=self.home) if login else None,
                             model_instructions_file=instructions, home=self.home)
        home = write_home(local, config, agents, login=login, home=self.home)
        args = ["exec", *self.launch_args(launch)]
        if launch.profile.runtime.launcher is Launcher.TTADK:
            ttadk.check_args(args)
        return ["env", f"{self.home.env}={home}", *self._program(executable, launch), *args]

    def _home_arg(self, command: list[str]) -> Path:
        return Path(command[1].removeprefix(f"{self.home.env}="))

    def prompt_blocks(self, launch: Launch, looper_prompt: str, *, cwd: str | Path | None = None) -> list[PromptBlock]:
        looper = PromptBlock("Looper instructions", "looper", _prompt_text(looper_prompt, launch, home=self.home),
                             "base instructions file" if launch.system_prompt_mode is SystemPromptMode.REPLACE
                             else "AGENTS.md")
        runtime = PromptBlock("Runtime instructions", "runtime", None, "skills/permissions notes (not shown)")
        environment = PromptBlock("Environment", "runtime", None, "environment (not shown)")
        if launch.system_prompt_mode is SystemPromptMode.REPLACE:
            return [looper, runtime, environment]
        return [PromptBlock("Base instructions", "runtime", None, "base instructions (not shown)"),
                runtime, looper, environment]

    def resident_command(self, executable: str, *, cwd: str | Path, prompt_file: Path, launch: Launch,
                         max_turns: int = 0) -> list[str]:
        """The command of the turns of a resident session, without the session to resume and the prompt
        (``ResidentCodex`` adds both). Codex has no cap on a turn's model calls, so ``max_turns`` is unused."""
        return self._command(executable, prompt_file, launch)

    def resume_args(self, session_id: str) -> list[str]:
        return ["resume", session_id]

    def run_command(self, executable: str, *, cwd: str | Path, prompt_file: Path, launch: Launch,
                    max_turns: int = 0, session_dir: Path | None = None) -> list[str]:
        """One run: no session kept (``--ephemeral``), the prompt read from stdin (``-``). With ``session_dir`` the
        run keeps its session there instead: that directory is its home, given the run home's configuration, its
        instructions and its login link as a resident session's is (``_sync_home``)."""
        command = self._command(executable, prompt_file, launch)
        if session_dir is None:
            return [*command, "--ephemeral", "-"]
        _sync_home(self._home_arg(command), session_dir, home=self.home)
        return ["env", f"{self.home.env}={session_dir}", *command[2:], "-"]

    def steer_command(self, executable: str, *, cwd: str | Path, prompt_file: Path, launch: Launch,
                      max_turns: int = 0, session_dir: Path | None = None) -> list[str]:
        """An app-server run with the same home and instructions as ``run_command``. ``--add-dir`` mounts are
        not passed: the run has no sandbox. The thread request carries the model and permissions."""
        command = self._command(executable, prompt_file, launch)
        home = self._home_arg(command)
        if session_dir is not None:
            _sync_home(home, session_dir, home=self.home)
            home = session_dir
        binding = self.bind_provider(launch.profile.provider, launch.model, launch.effort)
        effort_args = list(binding.args[2:])
        args = ["app-server", *effort_args]
        if launch.profile.runtime.launcher is Launcher.TTADK:
            ttadk.check_args(args)
        return ["env", f"{self.home.env}={home}", *self._program(executable, launch), *args]

    def run_channel(self, process: asyncio.subprocess.Process, *, launch: Launch, cwd: str | Path,
                    session_dir: Path | None = None, prompt_file: Path | None = None, max_turns: int = 0) -> RunChannel:
        from .codex_steer import CodexChannel

        if not launch.steers:
            return super().run_channel(process, launch=launch, cwd=cwd, session_dir=session_dir)
        return CodexChannel(process, model=launch.model, effort=launch.effort, cwd=str(cwd),
                            keep_session=session_dir is not None, runtime=self.type)

    def shared_server_launch_key(
        self,
        executable: str,
        *,
        launch: Launch,
        home: Path | None = None,
    ) -> str:
        """Stable launch fingerprint for sharing a persistent ``codex app-server`` across turns."""
        from ..llmrec import LlmrecRoute

        llmrec = getattr(launch, "llmrec", None)
        parts = [
            self.type,
            executable,
            launch.profile.runtime.launcher.value,
            launch.profile.provider.id,
            launch.effort or "",
            str(home) if home is not None else "",
            llmrec.url if isinstance(llmrec, LlmrecRoute) else "",
        ]
        return hashlib.sha256("\0".join(parts).encode("utf-8", "surrogateescape")).hexdigest()

    def app_server_session(
        self,
        executable: str,
        *,
        cwd: str | Path,
        prompt_file: Path,
        launch: Launch,
        env: Mapping[str, str] | None = None,
        session_dir: Path | None = None,
        resume_session_id: str | None = None,
        shared_pool: Any | None = None,
        use_shared_pool: bool = True,
    ) -> Any:
        """Create a ``CodexAppServerSession``, multiplexing via ``CodexSharedServerPool`` when enabled."""
        from .codex_steer import CodexAppServerSession, get_shared_server_pool

        command = self.steer_command(
            executable,
            cwd=cwd,
            prompt_file=prompt_file,
            launch=launch,
            session_dir=session_dir,
        )
        home = self._home_arg(command)
        pool = shared_pool if shared_pool is not None else (get_shared_server_pool() if use_shared_pool else None)
        launch_key = self.shared_server_launch_key(executable, launch=launch, home=home) if pool is not None else None
        return CodexAppServerSession(
            command,
            cwd=str(cwd),
            model=launch.model,
            effort=launch.effort,
            keep_session=True,
            runtime=self.type,
            env=self.environment(launch) if env is None else env,
            resume_session_id=resume_session_id,
            shared_pool=pool,
            launch_key=launch_key,
            cwd_root=str(cwd),
        )

    def consult_command(self, executable: str, *, cwd: str | Path, prompt_file: Path, launch: Launch,
                        session_id: str, session_dir: Path | None, fork_dir: Path, max_turns: int = 0) -> list[str]:
        """A run that resumes a fork of a finished run's session: the session files of its home (``session_dir``,
        where the run kept them: ``sessions/``) are copied into a new home, ``fork_dir``, which gets this run's
        configuration, instructions and login link like any run's (``_sync_home``), and resumed there (``exec ...
        resume <id> -``), so the original stays as it was. Nothing else of the run's home is copied: not its
        ``auth.json``, and not Codex's state databases, which name the run's own rollout file by its absolute path,
        so that the consult would write to it (seen with Codex 0.162.0); without them Codex finds the copy's."""
        sessions = None if session_dir is None else session_dir / self.home.state / SESSIONS_DIR
        if sessions is None or not sessions.is_dir():
            raise RuntimeUnsupported("the run kept no session to resume")
        shutil.copytree(sessions, fork_dir / self.home.state / SESSIONS_DIR, symlinks=True, dirs_exist_ok=False)
        command = self._command(executable, prompt_file, launch)
        _sync_home(self._home_arg(command), fork_dir, home=self.home)
        return ["env", f"{self.home.env}={fork_dir}", *command[2:], "resume", session_id, "-"]

    def resident_session(self, label: str) -> ResidentCodex:
        return ResidentCodex(label=label, home=self.home, runtime_label=self.label)

    async def write_turn(self, stdin: asyncio.StreamWriter, text: str, *, uuid: str | None = None) -> None:
        """Write a run's prompt and close stdin, which is how Codex knows the prompt ended. There is no second
        user turn: writing one raises ``RuntimeError``."""
        if stdin.is_closing():
            raise RuntimeError("Codex reads one prompt per run: it takes no user turn while it runs")
        stdin.write(text.encode("utf-8"))
        await stdin.drain()
        stdin.close()

    def parse(self, stdout: asyncio.StreamReader, *, model: str | None = None) -> AsyncIterator[dict[str, Any]]:
        """A run's events; Codex does not name the model, so the run's (``model``) names its tokens."""
        return CodexStream(model=model, runtime=self.home.runtime).events(stdout)

    def tool_summary(self, tool_name: str, tool_input: dict[str, Any]) -> str:
        if tool_name == SHELL_TOOL:
            return f"Running: {shell_command(str(tool_input.get('command') or ''))[:80]}"
        if tool_name == PATCH_TOOL:
            paths = [str(c.get("path") or "?") for c in tool_input.get("changes") or [] if isinstance(c, dict)]
            return f"Editing: {', '.join(paths)[:80] or '?'}"
        if tool_name == SEARCH_TOOL:
            return f"Searching: {str(tool_input.get('query') or '')[:60]}"
        if tool_name == PLAN_TOOL:
            return "Updating its plan"
        return f"Tool: {tool_name}"

    def cost(self, usage: Usage, provider: ProviderSpec) -> RunCost:
        """Codex reports tokens only: the run's ``usage`` as priced from its ``modelUsage`` at the provider's prices
        (``cost_source``, ``Launch.price``)."""
        return RunCost(usage, self.cost_source(provider))

    def failure_signal(self, result_event: dict[str, Any] | None, evidence: Evidence) -> Failure | None:
        from .. import failures

        return failures.codex(result_event, evidence)

    def budget_error(self, result_event: dict[str, Any] | None) -> str | None:
        """Why Looper stopped the run at its per-run soft cap; Codex has no spend cap of its own."""
        from .. import claude_cli

        return claude_cli.budget_error(result_event) if (result_event or {}).get(claude_cli.SOFT_CAP) else None

    async def login_problem(self, provider: ProviderSpec, *, executable: str | None = None,
                            launcher: Launcher = Launcher.NATIVE, wait: bool = True) -> str | None:
        """Why a run with Codex's own login cannot start now (``codex_login.launch_problem``)."""
        return await self.home.login.launch_problem() if provider.auth is AuthKind.OAUTH else None

    async def after_run(self, launch: Launch, command: list[str]) -> list[str]:
        """After a run with Codex's own login: CAS-sync pooled credentials to their vault slot, or inspect host
        login symlinks when running unpooled."""
        if launch.profile.provider.auth is not AuthKind.OAUTH:
            return []
        home = next((arg.partition("=")[2] for arg in command[:2] if arg.startswith(f"{self.home.env}=")), "")
        pool_acct = getattr(launch, "pool_account", None)
        if pool_acct is not None:
            from .. import account_pool, pool_quota

            if home:
                try:
                    await account_pool.sync_refreshed_codex_family_token(
                        Path(home),
                        pool_acct.account_id,
                        runtime_type=self.home.runtime,
                        storage_relpath=pool_acct.storage_relpath,
                    )
                except Exception:
                    pass
            pool_quota.schedule_poll_account(pool_acct.account_id)
            return []
        if not home:
            return []
        problems = await asyncio.to_thread(self.home.login.inspect_homes, Path(home).parent.parent,
                                           self.home.login.login_file())
        return [await self.home.login.record_problems(problems)] if problems else []

    def instruction_files(self, cwd: str | Path) -> tuple[InstructionFile, ...]:
        """One file a directory of the project, ``AGENTS.md`` else ``CLAUDE.md`` (``FALLBACK_NAMES``), which Codex
        reads itself."""
        names = (instructions.AGENTS_MD, *FALLBACK_NAMES)
        return tuple(map(InstructionFile, instructions.first_per_directory(cwd, names)))

    def loaded_sources(self, launch: Launch) -> LoadedSources:
        """The MCP servers Codex reaches (no SSE) and the skills it gets as documents (``materialize``)."""
        return LoadedSources(tuple(name for name, _ in mcp_servers(launch.library)[0]),
                             tuple(sorted({skill.name.rpartition(":")[2]
                                           for skill in materialize(launch.library).skills})))

    def launch_record(self, launch: Launch) -> dict[str, Any]:
        """The skills given as documents and what Codex could not load, when there are any (RFC P9)."""
        catalog = materialize(launch.library)
        skipped = [*catalog.skipped, *mcp_servers(launch.library)[1]]
        record: dict[str, Any] = {}
        if catalog.skills or skipped:
            record["runtime_catalog"] = {"runtime": self.type,
                                         "skills_as_documents": [skill.name for skill in catalog.skills],
                                         "skipped": skipped}
        if launch.profile.runtime.launcher is Launcher.TTADK:
            record["launcher"] = {"kind": "ttadk", "version": launch.profile.runtime.version,
                                  "tool": "codex", "mode": "mixed"}
        pool_acct = getattr(launch, "pool_account", None)
        if pool_acct is not None:
            record["pool_account"] = {"account_id": pool_acct.account_id, "label": pool_acct.label}
        return record


# --- What a run's home holds ---


def _local_dir(prompt_file: Path) -> Path:
    """``<runtime_root>/.local``: the prompt file is ``<runtime_root>/.local/prompts/<sha256>.md``
    (``SystemPrompt.write_file``)."""
    return Path(prompt_file).absolute().parent.parent


def _toml_value(value: Any) -> str:
    """``value`` (a string, number, boolean, list or mapping) in TOML; a mapping as an inline table."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return json.dumps(value)
    if isinstance(value, str):
        return json.dumps(value)  # escaped to ASCII: a valid TOML basic string
    if isinstance(value, Mapping):
        return "{ " + ", ".join(f"{_toml_key(str(k))} = {_toml_value(v)}" for k, v in value.items()) + " }" \
            if value else "{}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    raise TypeError(f"no TOML for {type(value).__name__}")


def _toml_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else json.dumps(key)


# Where Codex keeps a home's sessions (its rollout files).
SESSIONS_DIR = "sessions"
# Looper's own MCP entry (``ops.service.SERVER_NAME``), and how long Codex waits for one of its tool calls.
LOOPER_SERVER = "looper"
LOOPER_TOOL_TIMEOUT_SEC = 150


def mcp_servers(library: AgentLibrary) -> tuple[list[tuple[str, dict[str, Any]]], list[str]]:
    """The run's MCP servers as Codex's ``[mcp_servers.<name>]`` tables, and the ones Codex cannot reach.

    They come from the run's ``--mcp-config`` file (``mcp.write_config``), the
    servers in Claude Code's shape: stdio servers keep their command, arguments
    and environment, HTTP servers their URL and headers. Codex has no SSE
    transport, so an SSE server is left out.
    """
    if not library.mcp_config:
        return [], []
    servers = json.loads(Path(library.mcp_config).read_text(encoding="utf-8")).get("mcpServers") or {}
    tables: list[tuple[str, dict[str, Any]]] = []
    skipped: list[str] = []
    for name, server in sorted(servers.items()):
        transport = server.get("type") or ("stdio" if server.get("command") else "")
        if transport == "stdio":
            table: dict[str, Any] = {"command": server["command"], "args": list(server.get("args") or [])}
            if server.get("env"):
                table["env"] = dict(server["env"])
            if name == LOOPER_SERVER:
                # Over the agent room inbox's longest wait and its margin (``mcp_server.WAIT_MARGIN_SECONDS``);
                # Codex 0.162.0 reads the key (``codex mcp get --json``), and its own default is shorter.
                table["tool_timeout_sec"] = LOOPER_TOOL_TIMEOUT_SEC
        elif transport == "http":
            table = {"url": server["url"]}
            if server.get("headers"):
                table["http_headers"] = dict(server["headers"])
        else:
            skipped.append(f"MCP server {name}: Codex has no {transport or 'unknown'} transport")
            continue
        tables.append((name, table))
    return tables, skipped


def config_toml(launch: Launch, *, shell_home: Path | None = None,
                model_instructions_file: Path | None = None, home: CodexHome = CODEX) -> str:
    """The ``config.toml`` of a run's home: isolation, the project's CLAUDE.md where it has no AGENTS.md, the
    provider, and the MCP servers. With Codex's own login (``shell_home``, the ``CODEX_HOME`` the agent's shell
    commands get), see ``_login_config``."""
    launch.runtime.bind_provider(launch.profile.provider, launch.model, launch.effort)
    if launch.profile.provider.auth is AuthKind.OAUTH:
        from ..llmrec import LlmrecRoute

        assert shell_home is not None
        llmrec = getattr(launch, "llmrec", None)
        llmrec_url = llmrec.url if isinstance(llmrec, LlmrecRoute) else None
        lines = _login_config(shell_home, launcher=launch.profile.runtime.launcher, home=home,
                              llmrec_url=llmrec_url)
        if model_instructions_file is not None:
            lines.insert(lines.index(home.login.CONFIG_MARKER) + 1 + len(home.top_config),
                         f"model_instructions_file = {_toml_value(str(model_instructions_file))}")
        return _with_mcp(lines, launch)
    provider = launch.profile.provider
    lines = [
        "# Written by Looper for its Codex runs. Only this file and AGENTS.md come from Looper.",
        f"model_provider = {_toml_value(PROVIDER_ID)}",
        *([f"model_instructions_file = {_toml_value(str(model_instructions_file))}"]
          if model_instructions_file is not None else []),
        *_instruction_lines(),
        "",
        "# Codex's own skill list always includes $HOME/.agents/skills; Looper lists the run's skills itself.",
        "[skills]",
        "include_instructions = false",
        "",
        "# No plugin marketplace sync into this home.",
        "[features]",
        "plugins = false",
        "",
        "# The agent's shell commands do not get the provider's key.",
        "[shell_environment_policy]",
        f"exclude = {_toml_value([KEY_ENV])}",
        "",
        f"[model_providers.{PROVIDER_ID}]",
        f"name = {_toml_value(provider.name)}",
        f"base_url = {_toml_value(provider.base_url or DEFAULT_BASE_URL)}",
        f"env_key = {_toml_value(KEY_ENV)}",
        'wire_api = "responses"',
    ]
    return _with_mcp(lines, launch)


def _login_config(shell_home: Path, *, launcher: Launcher = Launcher.NATIVE, home: CodexHome = CODEX,
                  llmrec_url: str | None = None) -> list[str]:
    """A login home's config: Codex's built-in OpenAI provider (no ``model_provider``) and its login read from
    this home's ``auth.json`` (a link to the operator's login file), ChatGPT's apps off, and a ``CODEX_HOME``
    without the login for the agent's shell commands."""
    lines = [
        f"# Written by Looper for its {home.title} runs. Only this file, AGENTS.md and the auth.json link come from Looper.",
        f"# {home.title}'s own login: auth.json here links to the operator's login file, never a copy.",
        home.login.CONFIG_MARKER,
        *([f"model_provider = {_toml_value(OAUTH_LLMREC_PROVIDER_ID)}"] if llmrec_url else []),
        *home.top_config,
        *_instruction_lines(),
        "",
        f"# {home.title}'s own skill list always includes $HOME/.agents/skills; Looper lists the run's skills itself.",
        "[skills]",
        "include_instructions = false",
        "",
        "# No plugin marketplace sync and no ChatGPT apps in this home.",
        "[features]",
        "plugins = false",
        "apps = false",
        *(["responses_websockets = false", "responses_websockets_v2 = false"] if llmrec_url else []),
        *home.features,
        "",
        f"# The agent's shell commands get a {home.env} without the login, so a {home.runtime} command there cannot use it",
        "# or log it out.",
        "[shell_environment_policy]",
        *(['exclude = ["TTADK_OPENAI_API_KEY"]'] if launcher is Launcher.TTADK else []),
        f"set = {_toml_value({home.env: str(shell_home)})}",
    ]
    if llmrec_url:
        lines += [
            "",
            f"[model_providers.{OAUTH_LLMREC_PROVIDER_ID}]",
            'name = "OpenAI"',
            f"base_url = {_toml_value(llmrec_url)}",
            'wire_api = "responses"',
            "requires_openai_auth = true",
        ]
    return lines


def _instruction_lines() -> list[str]:
    """A project's CLAUDE.md is read where it has no AGENTS.md (``instructions``)."""
    return ["# A directory of the project without AGENTS.md: its CLAUDE.md instead.",
            f"project_doc_fallback_filenames = {_toml_value(list(FALLBACK_NAMES))}"]


def _with_mcp(lines: list[str], launch: Launch) -> str:
    from ..agent_settings import AgentType

    if launch.no_web:
        lines.insert(0, 'web_search = "disabled"')
    if launch.explore:
        features = lines.index("[features]")
        lines[features + 1:features + 1] = ["multi_agent = false", "multi_agent_v2 = false"]
        lines += ["", "[agents]", "enabled = false"]
    for name, table in mcp_servers(launch.library)[0]:
        if launch.role is AgentType.PLANNER:
            # With approvals never asked, Codex refuses every MCP tool call unless its server is approved (seen
            # with 0.162.0, in a run and in a resumed turn). The Planner's own tools are all it has to act with.
            table = {**table, "default_tools_approval_mode": "approve"}
        lines += ["", f"[mcp_servers.{_toml_key(name)}]", *(f"{_toml_key(k)} = {_toml_value(v)}" for k, v in table.items())]
    return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class SkillDocument:
    """A skill given to the agent as a document to read: its name, what it is for, and its ``SKILL.md``."""

    name: str
    description: str
    path: str


@dataclass(frozen=True)
class RuntimeCatalog:
    """What a run's installed items become for Codex (RFC P9): the skills as documents, the directories to mount,
    and what was left out."""

    skills: tuple[SkillDocument, ...] = ()
    skill_dirs: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()


@lru_cache(maxsize=64)
def materialize(library: AgentLibrary) -> RuntimeCatalog:
    """The skills of the run's plugin directories (each ``skills/<name>/SKILL.md``, named ``<plugin>:<name>``
    as Claude Code names them) and the plugin parts Codex cannot load. Read from the read-only copies
    ``library.load_installed`` wrote, which are named by their content, so the result is cached."""
    from ..catalog_sources import split_skill_md

    skills: list[SkillDocument] = []
    dirs: list[str] = []
    skipped: list[str] = []
    for directory in map(Path, library.plugin_dirs):
        plugin = directory.name
        found = False
        for skill in sorted((directory / "skills").iterdir()) if (directory / "skills").is_dir() else []:
            skill_md = skill / "SKILL.md"
            if not skill_md.is_file():
                continue
            fields, _ = split_skill_md(skill_md.read_text(encoding="utf-8", errors="replace"))
            description = " ".join(str(fields.get("description") or "").split())
            if len(description) > _DESCRIPTION_MAX_CHARS:
                description = description[:_DESCRIPTION_MAX_CHARS - 1] + "…"
            skills.append(SkillDocument(f"{plugin}:{skill.name}", description, str(skill_md)))
            found = True
        if found:
            dirs.append(str(directory))
        parts = [part for part in _PLUGIN_PARTS_LEFT_OUT if (directory / part).exists()]
        if parts:
            skipped.append(f"plugin {plugin}: {', '.join(parts)} (Codex cannot load them)")
    return RuntimeCatalog(tuple(skills), tuple(dirs), tuple(skipped))


def runtime_notes(catalog: RuntimeCatalog, *, name: str = "Codex") -> str:
    """What only a Codex agent needs to know, written before Looper's own prompt in its ``AGENTS.md``."""
    lines = [
        f"# Runtime notes ({name})",
        "",
        f"Looper runs you through {name}. The instructions after these notes are Looper's, not a repository's "
        "AGENTS.md.",
        "",
        "- Looper reads only your last message of each turn. When the instructions ask for a reply or a report in "
        "a given shape (such as a JSON block), put all of it in that last message.",
    ]
    if catalog.skills:
        lines += [
            "- Skills are installed for you as read-only files. Before you use one, read its SKILL.md in full and "
            "follow it; a path it names is relative to its directory.",
            "",
            "## Available skills",
            "",
            *(f"- {prompt_name(skill.name)}: {skill.description or '(no description)'} ({prompt_name(skill.path)})" for skill in catalog.skills),
        ]
    return "\n".join(lines)


def agents_md(prompt_file: Path, launch: Launch, *, home: CodexHome = CODEX) -> str:
    """A run's ``AGENTS.md``: custom text first when set, with adapter notes before the harness."""
    return _prompt_text(Path(prompt_file).read_text(encoding="utf-8"), launch, home=home)


def _prompt_text(looper_prompt: str, launch: Launch, *, home: CodexHome = CODEX) -> str:
    return runtime_prompt_text(launch, looper_prompt, runtime_notes(materialize(launch.library), name=home.title))


def _home_dir(local: Path, *, home: CodexHome = CODEX) -> Path:
    """``<runtime_root>/.local/codex``, readable by this user only: its configs hold MCP servers' values."""
    directory = local / home.local
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    return directory


def _shell_home(local: Path, *, home: CodexHome = CODEX) -> Path:
    """``<runtime_root>/.local/codex/shell-home``: the ``CODEX_HOME`` a login run's shell commands get, empty of
    any login of Looper's."""
    directory = _home_dir(local, home=home) / home.login.SHELL_HOME
    directory.mkdir(exist_ok=True)
    return directory


def _write_private(path: Path, text: str) -> None:
    """Write ``path`` (0600) through a temporary file beside it, so a reader never sees a partial one."""
    fd, building = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(building, path)
    except BaseException:
        Path(building).unlink(missing_ok=True)
        raise


def _remove_idle_homes(runs: Path, now: float, *, home: CodexHome = CODEX) -> None:
    """Remove the run homes in ``runs`` that nothing has written to for ``RUN_HOME_IDLE_SEC``.

    A home in use is written to all along (Codex keeps its state and logs
    there), and the tiers write the home of the next turn or run again when
    it is gone, so an idle one is garbage. The process list cannot tell: a
    run's command line names its home only through ``env``, which is gone
    once Codex runs.
    """
    for directory in runs.iterdir():
        if not _HASHED.fullmatch(directory.name) or not directory.is_dir() or directory.is_symlink():
            continue
        try:
            newest = max([directory.stat().st_mtime, *(path.lstat().st_mtime for path in directory.rglob("*"))])
        except OSError:
            continue
        if now - newest > RUN_HOME_IDLE_SEC:
            shutil.rmtree(directory, ignore_errors=True)
    _remove_idle_instructions(runs.parent, now, home=home)


def _remove_idle_instructions(codex: Path, now: float, *, home: CodexHome = CODEX) -> None:
    """Reclaim old instructions only after removing idle runs; resident session references never expire."""
    directory = codex / "instructions"
    if not directory.is_dir():
        return
    referenced: set[Path] = set()
    try:
        for root in (codex / "runs", codex / "sessions"):
            for config in root.rglob(home.config):
                value = tomllib.loads(config.read_text(encoding="utf-8")).get("model_instructions_file")
                if isinstance(value, str):
                    path = Path(value)
                    referenced.add((path if path.is_absolute() else config.parent / path).resolve())
    except (OSError, ValueError):
        # An unreadable or damaged home cannot prove its instructions are unreferenced.
        return
    for path in directory.iterdir():
        if path.suffix != ".md" or not _HASHED.fullmatch(path.stem) or path.is_symlink():
            continue
        try:
            if path.is_file() and path.resolve() not in referenced and now - path.stat().st_mtime > RUN_HOME_IDLE_SEC:
                path.unlink()
        except OSError:
            continue


def write_instructions(local: Path, text: str, *, home: CodexHome = CODEX) -> Path:
    """Keep replacing instructions outside run homes, so resident config copies retain a stable target."""
    directory = _home_dir(local, home=home) / "instructions"
    directory.mkdir(exist_ok=True)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    target = directory / (digest + ".md")
    try:
        if hashlib.sha256(target.read_bytes()).hexdigest() == digest:
            return target
    except FileNotFoundError:
        pass
    _write_private(target, text)
    return target


def _pooled_account_dir(local: Path, login: Path) -> Path | None:
    """Return ``login.parent`` when ``login`` points at a pooled account slot under ``<runtime_root>/.local/accounts``."""
    from .. import account_pool

    base = account_pool.accounts_root(local.parent)
    try:
        rel = login.parent.absolute().relative_to(base.absolute())
    except ValueError:
        return None
    if len(rel.parts) != 2:
        return None
    return login.parent


def write_home(local: Path, config: str, agents: str, *, login: Path | None = None, home: CodexHome = CODEX) -> Path:
    """The home of the runs of this ``config.toml`` and ``AGENTS.md``: ``<local>/codex/runs/<sha256>``, written
    once; Codex keeps its own state there too. With ``login`` (the operator's login file), its ``auth.json`` is a
    link to it (``codex_login.link_login``). Pooled account logins under ``.local/accounts`` stage an isolated
    private copy under ``pool-runs/<account_id>/<stage_id>``. Writing a new one removes the idle ones."""
    from .. import credential_broker

    broker_route = credential_broker.current_broker_route()
    if broker_route is not None and broker_route.runtime_type == home.runtime:
        login = None
    if login is not None:
        pool_dir = _pooled_account_dir(local, login)
        if pool_dir is not None:
            return _write_pool_home_dir(local, config, agents, account_dir=pool_dir, home=home)
    named = f"{home.layout_id}\n{config}\0{agents}" + (f"\0{login}" if login is not None else "")
    key = hashlib.sha256(named.encode("utf-8")).hexdigest()
    runs = _home_dir(local, home=home) / "runs"
    target = runs / key
    if (target / "AGENTS.md").is_file():
        if login is not None:
            home.login.link_login(target, login)
        return target
    runs.mkdir(exist_ok=True)
    building = Path(tempfile.mkdtemp(prefix=".building.", dir=runs))
    try:
        _write_private(building / home.config, config)
        _write_private(building / "AGENTS.md", agents)
        if login is not None:
            home.login.link_login(building, login)
        try:
            os.rename(building, target)
        except OSError:
            if not (target / "AGENTS.md").is_file():
                raise
        else:
            building = None  # type: ignore[assignment]
    finally:
        if building is not None:
            shutil.rmtree(building, ignore_errors=True)
    # Publish the new config before reclaiming instructions: it may reference an old file itself.
    _remove_idle_homes(runs, time.time(), home=home)
    return target


def _write_pool_home_dir(
    local: Path,
    config: str,
    agents: str,
    *,
    account_dir: Path,
    stage_id: str | None = None,
    home: CodexHome = CODEX,
) -> Path:
    import uuid
    from .. import account_pool

    account_id = account_dir.name
    pool_runs = _home_dir(local, home=home) / "pool-runs"
    pool_runs.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(pool_runs, 0o700)
    account_pool._prune_idle_staging(pool_runs)
    target = pool_runs / account_id / (stage_id or uuid.uuid4().hex[:12])
    account_pool.stage_codex_family_home(
        target,
        account_dir,
        home.runtime,
        allow_missing=True,
    )
    _write_private(target / home.config, config)
    _write_private(target / "AGENTS.md", agents)
    return target


def write_pool_home(
    local: Path,
    config: str,
    agents: str,
    *,
    pool_account: Any,
    home: CodexHome = CODEX,
) -> Path:
    """Create a per-account isolated ``CODEX_HOME`` under ``<local>/<runtime>/pool-runs/<account_id>/<stage_id>``.

    Stages ``auth.json`` as a mode-0600 private copy (never a symlink to host ``~/.codex`` or the vault)
    and keeps pooled homes outside ``runs/`` so host ``linked_login`` fork checks never touch them.
    """
    return _write_pool_home_dir(
        local,
        config,
        agents,
        account_dir=pool_account.account_dir(local.parent),
        stage_id=pool_account.stage_id,
        home=home,
    )


def _sync_home(source: Path, destination: Path, *, home: CodexHome = CODEX) -> None:
    """Give a session's ``destination`` the config, the ``AGENTS.md`` and the login link or isolated pooled copy
    of the run home ``source``."""
    destination.mkdir(parents=True, exist_ok=True)
    os.chmod(destination, 0o700)
    src_login = source / home.login.LOGIN_FILE
    login = Path(os.readlink(src_login)) if src_login.is_symlink() else None
    marker = destination / ".looper-pooled-account"
    if login is not None:
        marker.unlink(missing_ok=True)
        home.login.link_login(destination, login)
    elif src_login.is_file():
        from .. import account_pool

        dst_login = destination / home.login.LOGIN_FILE
        if dst_login.is_symlink():
            dst_login.unlink(missing_ok=True)
        raw = account_pool._read_bounded_regular(src_login, account_pool.MAX_CREDENTIAL_BYTES)
        if raw:
            account_pool._atomic_write_private(dst_login, raw)
            account_pool._atomic_write_private(marker, b"pooled\n")
    for name in (home.config, "AGENTS.md"):
        text = (source / name).read_text(encoding="utf-8")
        target = destination / name
        if not target.is_file() or target.read_text(encoding="utf-8") != text:
            _write_private(target, text)
    if login is None and not src_login.is_file():
        home.login.unlink_login(destination)


# --- Events ---

# The names the internal events give Codex's tool calls (the activity feed reads them, ``tool_summary``).
SHELL_TOOL = "shell"
PATCH_TOOL = "apply_patch"
SEARCH_TOOL = "web_search"
PLAN_TOOL = "update_plan"


def shell_command(command: str) -> str:
    """The command a Codex shell call ran, without the ``<shell> -lc`` around it."""
    try:
        parts = shlex.split(command)
    except ValueError:
        return command
    if len(parts) == 3 and parts[1] in ("-c", "-lc"):
        return parts[2]
    return command


def codex_total_usage(usage: Mapping[str, Any]) -> Usage:
    """Normalize Codex cumulative/turn token counts into non-inclusive ``Usage``.

    Codex's ``input_tokens`` / ``inputTokens`` include cached and cache-write tokens, which
    Looper counts separately. Returns an all-None ``Usage()`` when no recognized counts exist.
    """
    if not isinstance(usage, Mapping) or not usage:
        return Usage()

    def _opt_count(*keys: str) -> int | None:
        for key in keys:
            value = usage.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                return value
        return None

    raw_in = _opt_count("input_tokens", "inputTokens")
    raw_out = _opt_count("output_tokens", "outputTokens")
    cached = _opt_count("cached_input_tokens", "cachedInputTokens", "cache_read_input_tokens", "cacheReadInputTokens")
    written = _opt_count("cache_write_input_tokens", "cacheWriteInputTokens", "cache_creation_input_tokens", "cacheCreationInputTokens")
    if raw_in is None and raw_out is None and cached is None and written is None:
        return Usage()
    cached_val = cached or 0
    written_val = written or 0
    non_cached_in = max((raw_in or 0) - cached_val - written_val, 0) if raw_in is not None else None
    return Usage(
        input_tokens=non_cached_in,
        output_tokens=raw_out,
        cache_read_tokens=cached_val if (cached is not None or raw_in is not None) else None,
        cache_creation_tokens=written_val if (written is not None or raw_in is not None) else None,
    )


def _codex_usage(usage: Mapping[str, Any]) -> dict[str, int]:
    """Codex's token counts in Claude Code's ``modelUsage`` terms: its ``input_tokens`` include the cached ones,
    which Claude Code counts apart; its ``output_tokens`` include the reasoning ones."""
    def count(key: str) -> int:
        value = usage.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0

    cached = count("cached_input_tokens")
    written = count("cache_write_input_tokens") or count("cache_creation_input_tokens")
    return {"inputTokens": max(count("input_tokens") - cached - written, 0), "outputTokens": count("output_tokens"),
            "cacheReadInputTokens": cached, "cacheCreationInputTokens": written}


@dataclass
class CodexStream:
    """One Codex process's ``exec --json`` events as Looper's internal events (Claude Code's stream-json shapes).

    - ``thread.started`` → ``system``/``init`` with the ``session_id`` (the thread);
    - an ``agent_message`` → an ``assistant`` text block; a ``reasoning`` item → a ``thinking`` block;
    - a command, a patch, an MCP call, a web search or a plan update → an ``assistant`` ``tool_use`` when it
      starts and a ``user`` ``tool_result`` when it completes (both at once when only its completion comes);
    - ``turn.completed`` → a ``usage`` event with the turn's own tokens (the running totals Codex reports, less
      ``before``, the session's totals when the turn started), then a successful ``result`` whose ``result`` is
      the turn's last message and whose ``modelUsage`` holds the running totals; ``turn.failed`` → a failed
      ``result``;
    - an ``error`` item or event (a warning, a retry) and anything unknown → ``system`` events the record keeps.

    A process that ends without ``turn.completed`` or ``turn.failed`` gives no ``result``.
    """

    model: str | None = None  # the run's model: Codex does not name it
    before: Usage = field(default_factory=Usage)  # the session's running totals when the turn started
    session_id: str | None = None
    _last_text: str = ""
    _open: set[str] = field(default_factory=set)
    runtime: str = "codex"

    async def events(self, stdout: asyncio.StreamReader) -> AsyncIterator[dict[str, Any]]:
        from ..claude_cli import stream_events

        async for raw in stream_events(stdout):
            for event in self.translate(raw):
                yield event

    def _base(self) -> dict[str, Any]:
        return {"session_id": self.session_id} if self.session_id else {}

    def translate(self, raw: Mapping[str, Any]) -> list[dict[str, Any]]:
        kind = raw.get("type")
        if kind == "thread.started":
            self.session_id = str(raw.get("thread_id") or "") or None
            return [{"type": "system", "subtype": "init", **self._base(), "runtime": self.runtime}]
        if kind == "turn.started":
            self._last_text = ""
            return []
        if kind in ("item.started", "item.updated", "item.completed"):
            item = raw.get("item")
            if not isinstance(item, Mapping):
                return []
            events = self._item(item, completed=kind == "item.completed")
            # Keep evidence even when a partial message is not ready to render.
            return events or [{"type": "system", "subtype": "codex_item", **self._base(), "item": dict(item)}]
        if kind == "turn.completed":
            raw_usage = raw.get("usage")
            if not isinstance(raw_usage, Mapping) or not raw_usage:
                return [{"type": "result", "subtype": "success", "is_error": False, "result": self._last_text,
                         **self._base()}]
            result = {"type": "result", "subtype": "success", "is_error": False, "result": self._last_text,
                      **self._base(), "modelUsage": {self.model or "codex": _codex_usage(raw_usage)}}
            totals = reported_totals(result)
            own = totals.since(self.before)
            self.before = totals
            return [usage_event(self.model, own, **self._base()), result]
        if kind in ("turn.failed", "thread.failed"):
            error = raw.get("error")
            message = str(error.get("message") if isinstance(error, Mapping) else error or "the turn failed")
            info = {"codex_error_info": error["codex_error_info"]} \
                if isinstance(error, Mapping) and error.get("codex_error_info") is not None else {}
            return [{"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "",
                     **self._base(), "errors": [message], **info}]
        if kind == "error":
            info = {key: raw[key] for key in ("codex_error_info", "will_retry") if key in raw}
            return [{"type": "system", "subtype": "codex_error", **self._base(), "message": str(raw.get("message")),
                     **info}]
        return [{"type": "system", "subtype": "codex_event", **self._base(), "event": dict(raw)}]

    def _item(self, item: Mapping[str, Any], *, completed: bool) -> list[dict[str, Any]]:
        item_type = item.get("type")
        item_id = str(item.get("id") or "")
        if item_type == "agent_message":
            if not completed:
                return []
            self._last_text = str(item.get("text") or "")
            return [self._assistant({"type": "text", "text": self._last_text})]
        if item_type == "reasoning":
            return [self._assistant({"type": "thinking", "thinking": str(item.get("text") or "")})] if completed else []
        if item_type == "error":
            return [{"type": "system", "subtype": "codex_warning", **self._base(),
                     "message": str(item.get("message") or "")}] if completed else []
        call = _tool_call(item)
        if call is None:
            return [{"type": "system", "subtype": "codex_item", **self._base(), "item": dict(item)}] if completed else []
        name, tool_input = call
        events = []
        if item_id not in self._open:
            self._open.add(item_id)
            events.append(self._assistant({"type": "tool_use", "id": item_id, "name": name, "input": tool_input}))
        if completed:
            self._open.discard(item_id)
            content, is_error = _tool_result(item)
            events.append({"type": "user", **self._base(), "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": item_id, "content": content, "is_error": is_error}]}})
        return events

    def _assistant(self, block: dict[str, Any]) -> dict[str, Any]:
        return {"type": "assistant", **self._base(), "parent_tool_use_id": None,
                "message": {"role": "assistant", "content": [block]}}


def _tool_call(item: Mapping[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """A tool call item's name and input, as the internal ``tool_use`` gives them; None for any other item."""
    item_type = item.get("type")
    if item_type == "command_execution":
        return SHELL_TOOL, {"command": str(item.get("command") or "")}
    if item_type == "file_change":
        return PATCH_TOOL, {"changes": [{"path": c.get("path"), "kind": c.get("kind")}
                                        for c in item.get("changes") or [] if isinstance(c, Mapping)]}
    if item_type == "mcp_tool_call":
        return f"mcp__{item.get('server')}__{item.get('tool')}", dict(item.get("arguments") or {})
    if item_type == "web_search":
        return SEARCH_TOOL, {"query": str(item.get("query") or "")}
    if item_type == "todo_list":
        return PLAN_TOOL, {"items": list(item.get("items") or [])}
    if item_type == "collab_tool_call":
        return str(item.get("tool") or "collab_tool_call"), {k: v for k, v in item.items() if k not in ("id", "type")}
    return None


def _tool_result(item: Mapping[str, Any]) -> tuple[str, bool]:
    """A completed tool call's output and whether it failed."""
    failed = item.get("status") == "failed"
    item_type = item.get("type")
    if item_type == "command_execution":
        exit_code = item.get("exit_code")
        return str(item.get("aggregated_output") or ""), failed or (isinstance(exit_code, int) and exit_code != 0)
    if item_type == "file_change":
        changes = [f"{c.get('kind')} {c.get('path')}" for c in item.get("changes") or [] if isinstance(c, Mapping)]
        return "\n".join(changes), failed
    if item_type == "mcp_tool_call":
        error = item.get("error")
        if error:
            return str(error.get("message") if isinstance(error, Mapping) else error), True
        result = item.get("result") if isinstance(item.get("result"), Mapping) else {}
        texts = [str(c.get("text")) for c in result.get("content") or [] if isinstance(c, Mapping) and c.get("text")]
        return "\n".join(texts), failed
    return json.dumps({k: v for k, v in item.items() if k not in ("id", "type")}, ensure_ascii=False), failed


# --- Graceful interrupt ---


async def send_turn_interrupt(
    writer: asyncio.StreamWriter | None,
    *,
    thread_id: str | None,
    turn_id: str | None,
    request_id: int | str = "interrupt-1",
    wait_response: asyncio.Future[Any] | None = None,
    timeout: float = GRACEFUL_INTERRUPT_TIMEOUT_SEC,
) -> bool:
    """Send a graceful Codex app-server ``turn/interrupt`` JSON-RPC request guarded by ``asyncio.timeout``.

    Returns True when the request is sent (and accepted if ``wait_response`` is supplied). Returns False
    without raising if there is no active turn/transport, the transport is closed, an error occurs, or
    the timeout expires so the caller can fall back cleanly to force-terminating the process.
    """
    if writer is None or not thread_id or not turn_id or writer.is_closing():
        return False
    payload = {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "turn/interrupt",
        "params": {"threadId": thread_id, "turnId": turn_id},
    }
    try:
        async with asyncio.timeout(timeout):
            writer.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            await writer.drain()
            if wait_response is not None:
                response = await wait_response
                if isinstance(response, Mapping) and "error" in response:
                    return False
        return True
    except (TimeoutError, OSError, RuntimeError, ConnectionError) as exc:
        logger.debug("Codex graceful turn/interrupt fell back to force stop (%s)", type(exc).__name__)
        return False


# --- Resident sessions ---


class ResidentCodex(PerTurnSession):
    """The Manager's or a Planner's Codex session: one ``codex exec`` process per turn, resuming the session
    (``per_turn.PerTurnSession``).

    ``start`` keeps the command (``CodexRuntime.resident_command``, plus
    ``resume <thread>`` for a saved session); each turn runs
    ``codex exec ... [resume <thread>] -`` with the message on stdin, and the
    thread its first turn starts is resumed by the next.

    The session lives in a ``CODEX_HOME`` of the owner's own,
    ``<runtime_root>/.local/codex/sessions/<label>``: every session of the
    Manager (or of a task's Planner) is kept there, while what the turns run
    with, the ``config.toml`` and the ``AGENTS.md``, is copied in before each
    turn from the run home the command names, and so is its login link (never
    a copy of the login itself; ``_sync_home``). A changed system prompt
    restarts the session (its command changes): Codex then sends the new
    ``AGENTS.md`` into the resumed session.

    Codex reports the session's running totals at each turn's end, carrying on
    after a resume, so a turn's own tokens are the difference (``turn_usage``).
    """

    runtime_label = "Codex"
    home: CodexHome = CODEX

    def __init__(self, *, label: str, home: CodexHome = CODEX, runtime_label: str = "Codex") -> None:
        super().__init__(label=label)
        self.home = home
        self.runtime_label = runtime_label
        self._interrupt_channel: Any = None
        self._active_thread_id: str | None = None
        self._active_turn_id: str | None = None

    async def _graceful_interrupt(self, *, timeout: float = GRACEFUL_INTERRUPT_TIMEOUT_SEC) -> bool:
        """Attempt a bounded graceful ``turn/interrupt`` RPC before force-terminating the process."""
        channel = self._interrupt_channel
        if channel is not None and callable(getattr(channel, "interrupt", None)):
            try:
                async with asyncio.timeout(timeout):
                    return bool(await channel.interrupt(timeout=timeout))
            except (TimeoutError, OSError, RuntimeError, ConnectionError) as exc:
                logger.debug("%s: graceful Codex channel interrupt failed (%s)", self._label, type(exc).__name__)
                return False
        process = self._process
        if process is not None and self._active_thread_id and self._active_turn_id:
            return await send_turn_interrupt(
                process.stdin,
                thread_id=self._active_thread_id,
                turn_id=self._active_turn_id,
                timeout=timeout,
            )
        return False

    async def interrupt(self):
        if self._active or self._process is not None or self._interrupt_channel is not None:
            await self._graceful_interrupt()
        return await super().interrupt()

    async def stop(self, *, kill: bool = False) -> None:
        if self._process is not None or self._interrupt_channel is not None:
            await self._graceful_interrupt()
        self._active_thread_id = None
        self._active_turn_id = None
        self._interrupt_channel = None
        await super().stop(kill=kill)

    def _split(self, command: list[str]) -> tuple[list[str], str | None, str]:
        if len(command) < 4 or command[0] != "env" or not command[1].startswith(f"{self.home.env}="):
            raise ValueError(f"a resident {self.runtime_label} command starts with env {self.home.env}=<home> <codex> exec")
        if len(command) >= 2 and command[-2] == "resume":
            return command[:-2], command[-1], command[2]
        return command, None, command[2]

    def _turn_argv(self) -> list[str]:
        source = Path(self._base[1].partition("=")[2])
        if source.parent.parent.name == "pool-runs":
            home = source.parent.parent.parent / "pool-sessions" / session_dir_name(self._label) / source.parent.name
        else:
            home = source.parent.parent / "sessions" / session_dir_name(self._label)
        _sync_home(source, home, home=self.home)
        resume = ["resume", self._session] if self._session else []
        return ["env", f"{self.home.env}={home}", *self._base[2:], *resume, "-"]

    def _stream(self) -> CodexStream:
        base = self._base
        return CodexStream(model=base[base.index("-m") + 1] if "-m" in base else None, before=self._totals,
                           runtime=self.home.runtime)

    def turn_usage(self, result_event: dict[str, Any] | None) -> Usage:
        """A turn's own tokens: its result's running totals less the previous ones."""
        own = run_usage(result_event, before=self._totals, price=self._price)
        if result_event is not None:
            self._totals = self._totals.updated(reported_totals(result_event, self._price))
        return own
