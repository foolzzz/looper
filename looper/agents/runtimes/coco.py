"""Native and TTADK Coco agents, using the Codex stream and an isolated Coco home."""
from __future__ import annotations

import asyncio
import json
import shlex
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ... import child_env
from . import (
    ApiProtocol, AuthKind, Capability, Launcher, Probe, ProviderBinding, ReadOnly, ResidentTransport, RuntimeUnsupported,
)
from . import coco_login, ttadk
from .codex import CodexHome, CodexRuntime, ResidentCodex, _sync_home, _toml_value
from .per_turn import session_dir_name

if TYPE_CHECKING:
    from ..agent_settings import Launch
    from ..profile_registry import LegacyProviderSpec as ProviderSpec
    from . import ResidentSession
    from .acp_resident import AcpResidentSpec

COCO = CodexHome(env="TRAE_HOME", config="traecli.toml", state="cli", local="coco", layout_id="coco-home/v1",
                 login=coco_login, runtime="coco", top_config=("check_for_update_on_startup = false",),
                 features=("memories = false",), title="Coco (TRAE CLI)")


class CocoRuntime(CodexRuntime):
    type = "coco"
    label = "Coco (TRAE CLI)"
    default_executable = "coco"
    home = COCO
    launchers = frozenset({Launcher.NATIVE, Launcher.TTADK})
    ttadk_tool = "trae-cli"
    ttadk_runtime_name = "ttadk-coco"
    capabilities = frozenset({Capability.RUN, Capability.RESIDENT_SESSION, Capability.RESUME,
                              Capability.MCP, Capability.ADD_DIRS})
    protocols = frozenset({ApiProtocol.OPENAI_RESPONSES})
    auth_kinds = frozenset({AuthKind.OAUTH})
    login_models = coco_login.SUGGESTED_MODELS
    effort_levels = ()
    isolation_id = COCO.layout_id
    read_only = ReadOnly.SANDBOX
    resident_transport = ResidentTransport.ACP
    can_interrupt = True  # ACP's ``session/cancel`` (drops to False once fallen back to per-turn)
    can_fork_consult = False
    provider_env_owned = frozenset({"TRAE_HOME", "TRAECLI_HOME"})
    probe_env_vars = ("TRAE_BASE_URL", "OPENAI_BASE_URL")
    default_probe_url = "https://api.trae.ai"
    oauth_probe_url = "https://api.trae.ai"

    def auth_kinds_for(self, launcher: Launcher) -> frozenset[AuthKind]:
        return self.auth_kinds

    def probe_for(self, executable: str, launcher: Launcher) -> Probe:
        if launcher is Launcher.NATIVE:
            return self.probe(executable)
        version, error = ttadk.probe_version(executable)
        if error:
            return Probe(None, self.capabilities, error)
        command, note = _ttadk_command()
        native = self.probe(command)
        return Probe(f"ttadk {version} / {native.version or 'unknown'}", native.capabilities, native.error or note)

    def probe(self, executable: str) -> Probe:
        # Coco has its own version sequence: never apply Codex's app-server version gate.
        try:
            with tempfile.TemporaryDirectory(prefix="looper-coco-probe-") as home:
                done = subprocess.run([executable, "--version"], capture_output=True, text=True,
                                      timeout=10, check=False, env={**child_env.inherited(), "TRAE_HOME": home})
        except FileNotFoundError:
            return Probe(None, self.capabilities, f"{executable!r} was not found")
        except (OSError, subprocess.TimeoutExpired) as exc:
            return Probe(None, self.capabilities, f"{executable} --version did not run: {type(exc).__name__}: {exc}")
        first = next((line.strip() for line in (done.stdout or done.stderr).splitlines() if line.strip()), "")
        if done.returncode != 0 or not first:
            return Probe(None, self.capabilities, f"{executable} --version failed (exit code {done.returncode})"
                                                  + (f": {first}" if first else ""))
        capabilities = self.capabilities
        try:
            with tempfile.TemporaryDirectory(prefix="looper-coco-schema-") as directory:
                root = Path(directory)
                home = root / "home"
                home.mkdir()
                schema = subprocess.run(
                    [executable, "app-server", "generate-json-schema", "--out", str(root / "schema")],
                    capture_output=True, text=True, timeout=10, check=False,
                    env={**child_env.inherited(), "TRAE_HOME": str(home)},
                )
                if schema.returncode == 0:
                    requests = json.loads((root / "schema" / "ClientRequest.json").read_text(encoding="utf-8"))
                    if any(request.get("properties", {}).get("method", {}).get("enum") == ["turn/steer"]
                           for request in requests.get("oneOf", [])):
                        capabilities |= {Capability.STEER}
        except (OSError, ValueError, TypeError, AttributeError, subprocess.TimeoutExpired):
            pass  # Older Coco builds keep the exec path when the schema is unavailable.
        return Probe(first[:200], capabilities)

    def bind_provider(self, provider: ProviderSpec, model: str, effort: str) -> ProviderBinding:
        if provider.auth is not AuthKind.OAUTH or provider.oauth_runtime_type != self.type:
            raise RuntimeUnsupported(f"coco runs with the coco login only; provider {provider.name!r} is not it")
        if provider.protocols != self.protocols:
            raise RuntimeUnsupported(f"coco speaks openai-responses; provider {provider.name!r} "
                                     "must supply that exact protocol")
        if len(provider.catalog) != 1 or provider.catalog[0].name != model:
            raise RuntimeUnsupported("coco requires one resolved model matching the launch model")
        if effort:
            raise RuntimeUnsupported("coco takes no effort level in Looper yet")
        return ProviderBinding(args=("-m", model), env=provider.env, unset=coco_login.ENV_UNSET)

    def check_pairing(self, provider: ProviderSpec, model: str, effort: str | None = None, *,
                      executable: str | None = None, launcher: Launcher = Launcher.NATIVE) -> None:
        super().check_pairing(provider, model, effort, executable=executable, launcher=launcher)
        if effort:
            raise RuntimeUnsupported("coco takes no effort level in Looper yet")

    async def login_problem(self, provider: ProviderSpec, *, executable: str | None = None,
                            launcher: Launcher = Launcher.NATIVE, wait: bool = True) -> str | None:
        command = native_executable(executable, launcher)
        if launcher is Launcher.TTADK:
            problem = await ttadk.sign_in_problem(executable or "ttadk", "trae-cli", wait=wait)
            if problem and problem.blocks_launch:
                return problem.message(self.type)
        if problem := await coco_login.launch_problem(command, wait=wait):
            return problem
        # Resolved profiles expose only the selected model in their binding catalog.
        if len(provider.catalog) == 1:
            if not wait:
                return _catalog_problem(provider.catalog[0].name, coco_login.cached_models(command))
            return await asyncio.to_thread(model_problem, provider.catalog[0].name,
                                           command)
        return None

    def environment(self, launch: Launch) -> dict[str, str]:
        binding = self.bind_provider(launch.profile.provider, launch.model, launch.effort)
        for name in ("TRAE_HOME", "TRAECLI_HOME"):
            if name in dict(launch.env) or name in dict(binding.env):
                raise RuntimeUnsupported(f"coco runs in a home of Looper's: remove {name} from the Agent settings' "
                                         "or the provider's variables")
        return super().environment(launch)

    def _program(self, executable: str, launch: Launch) -> list[str]:
        return ttadk.prefix(executable, "trae-cli") if launch.profile.runtime.launcher is Launcher.TTADK else [executable]

    def resident_session(self, label: str) -> ResidentSession:
        fallback = ResidentCodex(label=label, home=COCO, runtime_label=self.label)
        if self.resident_transport is ResidentTransport.ACP:
            from .acp_resident import AcpResidentSession, FallbackAcpResidentSession

            return FallbackAcpResidentSession(
                label=label,
                acp=AcpResidentSession(
                    label=label,
                    runtime_label=self.label,
                    parse_resident=parse_coco_resident,
                    propagate_unavailable=True,
                ),
                fallback=fallback,
                fallback_command=_coco_fallback_command,
            )
        return fallback

    def consult_command(self, executable: str, *, cwd: str | Path, prompt_file: Path, launch: Launch,
                        session_id: str, session_dir: Path | None, fork_dir: Path, max_turns: int = 0) -> list[str]:
        raise RuntimeUnsupported("coco runs cannot be consulted yet")

    def launch_record(self, launch: Launch) -> dict[str, Any]:
        record = {**super().launch_record(launch), "commit_attribution": "trae"}
        if launch.profile.runtime.launcher is Launcher.TTADK:
            record["launcher"] = {"kind": "ttadk", "version": launch.profile.runtime.version, "tool": "trae-cli"}
        return record


def _ttadk_command() -> tuple[str, str | None]:
    try:
        words = shlex.split(ttadk.tool_command("trae-cli"))
    except ValueError:
        words = []
    if len(words) == 1:
        return words[0], None
    return "traex", "TTADK's configured trae-cli command is not a single word; probed PATH's traex instead"


def native_executable(executable: str | None, launcher: Launcher) -> str:
    """The Coco CLI whose login and model catalog the run will use."""
    return _ttadk_command()[0] if launcher is Launcher.TTADK else executable or "coco"


def model_problem(model: str, executable: str) -> str | None:
    return _catalog_problem(model, coco_login.available_models(executable))


def _catalog_problem(model: str, models: dict[str, str] | None) -> str | None:
    if models is not None and model.casefold() not in models:
        return (f"coco has no model {model!r} on this machine; it has: "
                f"{', '.join(sorted(set(models.values()))[:20])}")
    return None


def _coco_fallback_command(command: list[str], session_id: str | None) -> list[str]:
    if session_id and (len(command) < 2 or command[-2] != "resume"):
        return [*command, "resume", session_id]
    return command


def parse_coco_resident(
    command: list[str],
    *,
    label: str,
    cwd: str = "",
    env: Mapping[str, str] | None = None,
) -> AcpResidentSpec:
    """Translate ``CocoRuntime.resident_command`` (plus optional ``resume <id>``) into an ``AcpResidentSpec``."""
    from .acp_resident import AcpResidentSpec, AcpUnavailable

    del cwd, env
    if len(command) < 4 or command[0] != "env" or not command[1].startswith(f"{COCO.env}="):
        raise ValueError(f"a resident {CocoRuntime.label} command starts with env {COCO.env}=<home> <codex> exec")
    executable = command[2]
    if command[3] != "exec":
        if len(command) > 5 and command[3:5] == ["code", "-t"]:
            raise AcpUnavailable("TTADK Coco wrapper uses per-turn transport")
        raise AcpUnavailable(f"unsupported Coco resident subcommand: {command[3]}")

    source = Path(command[1].partition("=")[2])
    session_home = source.parent.parent / "sessions" / session_dir_name(label)
    args = list(command[4:])
    session_id: str | None = None
    if len(args) >= 2 and args[-2] == "resume":
        session_id = args[-1]
        args = args[:-2]

    model: str | None = None
    yolo = False
    read_only = False
    directories: list[str] = []
    acp_args: list[str] = []

    i = 0
    while i < len(args):
        flag = args[i]
        if flag in ("--json", "--skip-git-repo-check"):
            i += 1
        elif flag == "--dangerously-bypass-approvals-and-sandbox":
            yolo = True
            i += 1
        elif flag == "-c" and i + 1 < len(args):
            value = args[i + 1]
            if value == 'sandbox_mode="read-only"':
                read_only = True
            acp_args.extend(("-c", value))
            i += 2
        elif flag == "-m" and i + 1 < len(args):
            model = args[i + 1]
            acp_args.extend(("-c", f"model={_toml_value(model)}"))
            i += 2
        elif flag == "--add-dir" and i + 1 < len(args):
            directories.append(args[i + 1])
            i += 2
        else:
            raise AcpUnavailable(f"unsupported Coco resident flag: {flag}")

    argv = [
        "env",
        f"{COCO.env}={session_home}",
        executable,
        "acp",
        "serve",
        *(["--yolo"] if yolo and not read_only else []),
        *acp_args,
    ]
    return AcpResidentSpec(
        argv=argv,
        runtime_name="coco",
        executable=executable,
        session_id=session_id,
        model=model,
        set_model=False,
        prompt_file=None,
        mcp_servers=(),
        directories=tuple(dict.fromkeys(directories)),
        require_additional_dirs=False,
        read_only=read_only,
        auto_approve_all=False,
        api_key_source="oauth",
        prepare=lambda: _sync_home(source, session_home, home=COCO),
    )
