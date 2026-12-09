"""Native and TTADK Coco agents, using the Codex stream and an isolated Coco home."""
from __future__ import annotations

import asyncio
import json
import shlex
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ... import child_env
from . import ApiProtocol, AuthKind, Capability, Launcher, Probe, ProviderBinding, ReadOnly, RuntimeUnsupported
from . import coco_login, ttadk
from .codex import CodexHome, CodexRuntime, ResidentCodex

if TYPE_CHECKING:
    from ..agent_settings import Launch
    from ..profile_registry import LegacyProviderSpec as ProviderSpec
    from . import ResidentSession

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
        return ResidentCodex(label=label, home=COCO, runtime_label=self.label)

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
