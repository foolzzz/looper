"""The launch composition of the DSH ``sdk`` entry: which plugins run, which tools the model sees, and the
environment, directory layout and reverse-request policy the process is started with.

The official ``sdk`` profile ships more than the default runner exposes (schedules, goals, background jobs, file
upload, office tools, remote access ...). Left alone, the model would see tools that open turns of their own, keep
processes alive past a turn or reach the network. This module is the single source of that composition:

    disabled set = the runner's disabled set  ∪  the sdk-only plugins that must stay off  ∪  reverse-channel plugins
                   ∪  the tool plugins replaced by Looper-shipped ones

and the model-visible tool set is an allowlist enforced inside the process by a Looper-shipped guard plugin and
pinned by tests against the installed ``--dump-config``. Nothing here starts a process: a transport asks for a
``SdkComposition`` and launches ``dsh --profile sdk --patch <composition.patch_file>`` with ``composition.env``.
The one-shot, tool-less launch of ``dsh.py`` does not use any of this.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ... import child_env
from . import RuntimeUnsupported, dsh

log = logging.getLogger(__name__)

SUPPORTED_VERSION = "0.3.0-rc.4"
PLUGIN_DIR = Path(__file__).resolve().parent / "dsh_plugins"

# The plugins today's default runner turns off (runners/dsh/src/sdk.ts), minus the headless-only ids that do not
# exist in the sdk profile and minus ``llm-deepseek``, which here is the model adapter that points at the endpoint.
RUNNER_DISABLED = (
    "hmr", "settings", "config-editor", "plugin-manager", "tool-plugin-manager", "credentials", "authorization",
    "deepseek-account", "llm-deepseek-account", "llm-pi-ai", "otel", "session-telemetry-otel", "session-log-deepseek",
    "plugin-package-inventory-deepseek", "session-title", "session-title-llm", "agent-instructions",
    "llm-retry", "spill-policy", "tool-bash", "tool-pwsh", "tool-jobs", "jobs",
    "subagent", "subagent-spawn-in-process", "subagent-fork-in-process", "tool-subagent-control", "tool-subagent",
    "agent-team", "tool-agent-team", "tool-subagent-fork", "ptc-runtime", "workflow-ptc", "tool-workflow",
    "web", "web-search-deepseek", "web-deepseek-api", "web-fetch-http", "tool-web",
    "skill", "skill-filesystem", "tool-skill", "goal", "goal-round-driver", "command-goal", "tool-goal",
    "upstream-skills", "cli-account",
)
# Plugins only the sdk profile ships (the installed sdk dump minus the headless dump) that must stay off. The kept
# ones are ``sdk-app-startup`` and ``sdk-jsonrpc-server`` (the entry itself) and ``time-context`` (a read-only clock).
SDK_ONLY_DISABLED = (
    "action-cards", "connection", "cordis-host-runner", "creation-recommendations", "deliverable-file-references",
    "file-reference-local", "file-upload", "mcp-manager", "office-kit", "plugin-recommendations", "present",
    "schedule", "skill-office", "tool-ask-user", "tool-cordis", "tool-document", "tool-schedule", "workspace",
    "workspace-dependencies",
)
# Plugins that open a listener or a channel from outside to the session.
REVERSE_CHANNEL_DISABLED = ("remote-access", "typert", "typert-loader", "typert-gateway")
REVERSE_CHANNEL_PREFIX = "typert"
# Tool plugins whose tools the model must not see: the shell is Looper's own (see ``dsh_plugins/bash``), and the
# todo, plan-mode and MCP-resource tools are not part of the runner's tool set either.
TOOL_PLUGINS_DISABLED = (
    "bash-sandbox", "pwsh-sandbox", "tool-todo", "plan-mode", "mcp-resources",
)
# The permission presets wait for a confining shell service that Looper's shell is not, so the entry could never
# activate. Off, a healthy launch has no inactive entry and any "did not activate" warning is a hard signal.
PERMISSION_DISABLED = ("permission",)
DISABLED = tuple(dict.fromkeys((*RUNNER_DISABLED, *SDK_ONLY_DISABLED, *REVERSE_CHANNEL_DISABLED,
                                *TOOL_PLUGINS_DISABLED, *PERMISSION_DISABLED)))

# Tool names the model sees, by role. Every other tool, built in or from a plugin, is refused by the guard.
WORKER_TOOLS = ("bash", "edit", "glob", "grep", "read", "write")
WRITE_TOOLS = frozenset({"bash", "edit", "write"})
# A read-only session sees these and nothing else: the shell and both file writers are not composed at all (no shell
# plugin, not in the allowlist, not shown to the model), and the guard, told ``readOnly``, refuses any other name and
# refuses to start with a list that names one (a read-only role composes the read tools and no
# plugin, because a guard only stops model-initiated calls).
READ_ONLY_TOOLS = ("glob", "grep", "read")
MODEL_VISIBLE_TOOLS: Mapping[str, tuple[str, ...]] = {"worker": WORKER_TOOLS}
# Plugins Looper ships; each is loaded from the package directory by file URL and fingerprinted. ``steer`` is
# inserted only for a launch that has a steer endpoint, ``bash`` only when the role has a shell.
LOOPER_PLUGINS = ("guard", "bash", "timeouts", "steer", "platform", "gateway")
LOOPER_PLUGIN_IDS = {"guard": "looper-dsh-guard", "bash": "looper-dsh-bash", "timeouts": "looper-dsh-timeouts",
                     "steer": "looper-dsh-steer", "platform": "looper-dsh-platform", "gateway": "looper-dsh-gateway"}
# The platform tools plugin forwards the role's looper_* tools to the serve's agent API with the run's own token.
# The token is in neither the patch file (hashed and recorded) nor any environment (the process table shows a process's
# environment to the model's shell): it waits in a private file whose path travels in this variable, and the plugin
# reads and removes it before any tool runs. (It is a different token from the gateway's: this one authenticates the
# platform calls to the serve's agent API, the gateway's one authenticates the model requests to the gateway.)
PLATFORM_TOKEN_FILE_ENV = "DSH_LOOPER_PLATFORM_TOKEN_FILE"
# The inherited descriptor that carries a launch's gateway token (see ``dsh_plugins/gateway``). Its number is the
# only thing in the environment; the plugin removes the variable as it reads the token.
GATEWAY_FD_ENV = "LOOPER_GATEWAY_FD"
# Entry ids the patch uses itself; an Agent Profile's plugin may not take one (``engine_options.RESERVED_IDS``).
RESERVED_IDS = frozenset({"agent-default-model", "llm-deepseek", "sandbox-policy", "approval", "compaction-basic",
                          "system-prompt", *LOOPER_PLUGIN_IDS.values()})

# The line the guard plugin writes to stderr when it refuses a model request over the limit.
REQUEST_LIMIT_MARKER = "LOOPER_REQUEST_LIMIT:"
KEY_ENV = "DEEPSEEK_API_KEY"
DEFAULT_TOOL_TIMEOUT_S = 120
MAX_TOOL_TIMEOUT_S = 600
# What a failed entry looks like on the process's stderr after start-up: DSH's own warning, and the guard's
# deny-all notice (it stays active but refuses every call when it cannot use its config).
_INACTIVE_MARKERS = ("did not activate", "LOOPER_GUARD_DENY_ALL", "LOOPER_PLATFORM_DENY_ALL",
                     "LOOPER_GATEWAY_DENY_ALL")
# The child environment is an allowlist. A settings entry may name only these (locale, time zone, terminal); the
# service's own environment may add the proxy and certificate names below and PATH. Anything else (NODE_*, LD_*,
# OPENSSL_*, BASH_ENV, PATH ...) is refused in settings and dropped from the service environment: these names load
# code or pick the interpreter before any plugin runs. PATH is never taken from settings.
SETTINGS_ENV_ALLOWED = frozenset({
    "LANG", "LANGUAGE", "LC_ALL", "LC_COLLATE", "LC_CTYPE", "LC_MESSAGES", "LC_MONETARY", "LC_NUMERIC", "LC_TIME",
    "TZ", "TERM", "NO_COLOR",
})
SERVICE_ENV_ALLOWED = frozenset({
    "PATH", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "all_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR",
}) | SETTINGS_ENV_ALLOWED
# The run's identity: the one variable Looper itself sets on every agent run (``Launch.environment()``), so the
# in-run refusals of ``looper`` commands apply in the model's shell. Only this entry may carry it, and only from the
# launch's own environment, never from settings, the service's environment or the key binding.
IDENTITY_ENV_ALLOWED = frozenset({child_env.AGENT_RUN_ENV})
REVERSE_REQUEST_REFUSED = -32601
INVALID_REQUEST = -32600


class CompositionRefused(RuntimeUnsupported):
    """The requested sdk launch cannot be composed safely; nothing was started."""


class PluginInactive(CompositionRefused):
    """The process started but an entry did not activate (or the tool set is not the role's): stop it, do not prompt."""


# --- platform tools ------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class PlatformTools:
    """The role's platform tools for one run: the serve's agent API address, the run's own bearer token and the tool
    listing that token is entitled to (``{name, description, inputSchema}`` each, as ``/api/agent/v1/tools`` lists
    them). Which tools a run may have, at which level and with which confirmation, is decided by the serve for that
    token: this carries the answer into the process and never widens it. ``turn`` is sent as ``X-Looper-Turn``."""

    url: str
    token: str = field(repr=False)
    tools: tuple[Mapping[str, Any], ...]
    turn: str | None = None

    def __post_init__(self) -> None:
        parts = urlsplit(self.url) if isinstance(self.url, str) else None
        if parts is None or parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
            raise CompositionRefused("the platform tools need an http(s) address of Looper's agent API")
        if not isinstance(self.token, str) or not self.token or not self.token.isprintable() or " " in self.token:
            raise CompositionRefused("the platform tools need the run's token")
        if self.turn is not None and (not isinstance(self.turn, str) or not self.turn or not self.turn.isprintable()):
            raise CompositionRefused("the platform tools' turn must be printable text")
        names = []
        for tool in self.tools:
            schema = tool.get("inputSchema") if isinstance(tool, Mapping) else None
            if (not isinstance(tool, Mapping) or set(tool) - {"name", "description", "inputSchema"}
                    or not isinstance(tool.get("name"), str) or not _PLATFORM_NAME.fullmatch(tool["name"])
                    or not isinstance(tool.get("description"), str) or not isinstance(schema, Mapping)
                    or schema.get("type", "object") != "object"):
                raise CompositionRefused("a platform tool is not {name: looper_*, description, inputSchema}")
            names.append(tool["name"])
        if len(set(names)) != len(names):
            raise CompositionRefused("a platform tool is listed twice")

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(sorted(tool["name"] for tool in self.tools))

    def config(self) -> dict[str, Any]:
        """The plugin's config; the token is not in it."""
        return {"url": self.url, "tools": [json.loads(json.dumps(dict(tool))) for tool in self.tools],
                **({"turn": self.turn} if self.turn else {})}


_PLATFORM_NAME = re.compile(r"looper_[A-Za-z0-9_]+")


# --- plugins shipped with Looper -----------------------------------------------------------------------------------


def plugin_fingerprint(directory: Path = PLUGIN_DIR) -> str:
    """SHA-256 over every file of the shipped plugin tree: relative path and content, in sorted order.

    A symlink or a file that is not plain text/JS is part of the digest by name, so adding one changes it."""
    digest = hashlib.sha256()
    for path in sorted(p for p in directory.rglob("*") if p.is_file() or p.is_symlink()):
        if "node_modules" in path.relative_to(directory).parts or path.name == ".DS_Store":
            continue
        digest.update(path.relative_to(directory).as_posix().encode() + b"\0")
        digest.update(b"link\0" if path.is_symlink() else path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


# The digest of the tree that ships. A change to any plugin file must change this line in the same commit; the
# launch recomputes the digest and refuses to start on a difference (a tampered or half-upgraded installation).
LOOPER_PLUGINS_FINGERPRINT = "8c2f2effa6721cec6ff69e17017037ea9f583ae87061ffee92bfabccdadd88d2"


def require_plugin_integrity(directory: Path = PLUGIN_DIR, expected: str | None = None) -> str:
    expected = LOOPER_PLUGINS_FINGERPRINT if expected is None else expected
    found = plugin_fingerprint(directory)
    if found != expected:
        raise CompositionRefused("the Looper DSH plugins do not match this release; refusing to start the sdk entry")
    for name in LOOPER_PLUGINS:
        try:
            manifest = json.loads((directory / name / "package.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise CompositionRefused(f"the Looper DSH plugin {name} has no readable manifest") from None
        if manifest.get("engines", {}).get("dsh") != SUPPORTED_VERSION:
            raise CompositionRefused(f"the Looper DSH plugin {name} is not for DSH {SUPPORTED_VERSION}")
    return found


# --- patch ---------------------------------------------------------------------------------------------------------


def _inside(path: Path, roots: Sequence[Path]) -> bool:
    return any(path == root or root in path.parents for root in roots)


def sdk_patch(*, role: str, route: str, model: str, base_url: str, workspace: str | Path,
              add_dirs: Sequence[str | Path] = (), effort: str = "high", context_window: int | None = None,
              key_env: str = KEY_ENV, plugin_dir: Path = PLUGIN_DIR,
              tool_timeout_s: int = DEFAULT_TOOL_TIMEOUT_S, read_only: bool = False,
              shell_env: Sequence[str] = (), plugins: Sequence[Mapping[str, Any]] = (),
              plugin_tools: Sequence[str] = (), system_prompt: str | None = None,
              max_requests: int | None = None, steer: Mapping[str, str] | None = None,
              platform: PlatformTools | None = None, gateway: bool = False) -> list[dict[str, Any]]:
    """The ``--patch`` rows of one sdk launch for a role.

    ``gateway``: the launch's ``base_url`` is Looper's loopback gateway and the adapter's key is the per-launch token
    the gateway plugin holds in memory; the real provider key is not part of the launch.

    Complete configs: a patch replaces each plugin's config. ``add_dirs`` are the extra directories the session
    may touch besides ``workspace``; every file tool and the shell are held to those roots. ``system_prompt`` is
    appended to the end of DSH's own system prompt; without it the rows are unchanged.

    ``plugins`` are the registered user plugins an Agent Profile loads (``{id, name, config}``: ``dsh_sdk_launch``
    verified them) and ``plugin_tools`` exactly the tools they registered at registration: the guard's allowlist is
    the role's tool set plus those names and nothing else. A plugin's tools are write-level, so a read-only
    composition has none. ``platform`` adds the role's platform tools (a Looper-shipped plugin forwards them to the
    serve): their names join the guard's allowlist and nothing else changes; without it the rows are unchanged.

    ``read_only`` composes ``READ_ONLY_TOOLS`` for the role instead of its own set. ``steer`` is the pull endpoint of
    the steer plugin (``{url, token}``); without it the plugin is not loaded and the rows are as before."""
    tools = MODEL_VISIBLE_TOOLS.get(role)
    if tools is None:
        raise CompositionRefused(f"the sdk entry has no composition for the {role} role yet")
    if platform is not None and read_only:
        raise CompositionRefused("the sdk entry has no read-only composition with platform tools: they can write")
    if read_only:
        tools = READ_ONLY_TOOLS
    if plugins and read_only:
        raise CompositionRefused("the sdk entry has no read-only composition with plugins: their tools can write")
    plugin_ids = [p.get("id") for p in plugins]
    if (any(set(p) != {"id", "name", "config"} or not isinstance(p["id"], str) or not isinstance(p["name"], str)
            or not isinstance(p["config"], Mapping) for p in plugins) or len(set(plugin_ids)) != len(plugin_ids)
            or set(plugin_ids) & (set(DISABLED) | RESERVED_IDS)):
        raise CompositionRefused("a plugin entry is not {id, name, config}, repeats an id or takes one of Looper's own")
    if set(plugin_tools) & set(tools) or len(set(plugin_tools)) != len(list(plugin_tools)) or (
            plugin_tools and not plugins):
        raise CompositionRefused("a plugin tool repeats a built-in tool, repeats itself or has no plugin")
    platform_names = platform.names if platform is not None else ()
    if set(platform_names) & (set(tools) | set(plugin_tools)):
        raise CompositionRefused("a user plugin's tool takes the name of a platform tool")
    if (isinstance(tool_timeout_s, bool) or not isinstance(tool_timeout_s, int)
            or not 0 < tool_timeout_s <= MAX_TOOL_TIMEOUT_S):
        raise CompositionRefused(f"the tool timeout must be a whole number of seconds from 1 to {MAX_TOOL_TIMEOUT_S}")
    if max_requests is not None and (isinstance(max_requests, bool) or not isinstance(max_requests, int)
                                     or max_requests < 1):
        raise CompositionRefused("the request limit must be a positive whole number")
    if not route or not model or not base_url:
        raise CompositionRefused("the sdk entry needs a route, a model and an endpoint")
    if steer is not None and not _steer_endpoint(steer):
        raise CompositionRefused("the steer endpoint must be {url, token}: a loopback http address and a token")
    cwd = Path(workspace).absolute()
    roots = [str(cwd), *(str(Path(d).absolute()) for d in add_dirs)]
    config = {
        "agent-default-model": {"provider": route, "model": model},
        "llm-deepseek": {"apiKeyEnv": key_env, "baseURL": base_url, "reasoningEffort": effort,
                         "models": [{"id": model,
                                     "maxTokens": dsh.session_max_output_tokens(context_window),
                                     **({"contextWindow": context_window} if context_window else {})}]},
        "sandbox-policy": {"mode": "danger-full-access", "workspaceRoot": str(cwd)},
        "approval": {"policy": "never"},
        "compaction-basic": {"auto": True, "thresholdRatio": .8, "headroomTokens": 65536, "retainRatio": .16,
                             "maxTokens": 65536, "compactionRetries": 1, "maxOverflowRetries": 1,
                             "summarizationProvider": route, "summarizationModel": model, "modelPolicies": []},
    }
    rows: list[dict[str, Any]] = [{"id": name, "disabled": True} for name in DISABLED]
    rows += [{"id": name, "config": value} for name, value in config.items()]
    for plugin, extra in (
        ("guard", {"allow": [*tools, *sorted(plugin_tools), *platform_names], "roots": roots, "cwd": str(cwd),
                   **({"maxRequests": max_requests} if max_requests is not None else {}),
                   **({"readOnly": True} if read_only else {})}),
        ("bash", {"roots": roots, "cwd": str(cwd), "envNames": sorted(shell_env),
                  "defaultTimeoutS": tool_timeout_s, "maxTimeoutS": MAX_TOOL_TIMEOUT_S}),
        # Every model-visible tool except the shell and platform tools (each keeps its own deadline, and waiting
        # platform tools extend theirs by wait_seconds + 20s) runs under the same deadline.
        ("timeouts", {"timeoutS": tool_timeout_s,
                      "tools": sorted({*(t for t in tools if t != "bash"), *plugin_tools})}),
        ("steer", dict(steer) if steer is not None else {}),
    ):
        if (plugin == "bash" and "bash" not in tools) or (plugin == "steer" and steer is None):
            continue
        rows.append({"insert": [{"id": LOOPER_PLUGIN_IDS[plugin],
                                 "name": (plugin_dir / plugin / "index.js").as_uri(), "config": extra}]})
    if platform is not None and platform.tools:
        rows.append({"insert": [{"id": LOOPER_PLUGIN_IDS["platform"],
                                 "name": (plugin_dir / "platform" / "index.js").as_uri(), "config": platform.config()}]})
    if gateway:
        rows.append({"insert": [{"id": LOOPER_PLUGIN_IDS["gateway"], "name": (plugin_dir / "gateway" / "index.js").as_uri(),
                                 "config": {"keyEnv": key_env}}]})
    rows += [{"insert": [{"id": p["id"], "name": p["name"], "config": json.loads(json.dumps(dict(p["config"])))}]}
             for p in plugins]
    if system_prompt:
        rows.append({"id": "system-prompt", "config": {"personaSuffix": system_prompt}})
    return rows


def _steer_endpoint(steer: Mapping[str, Any]) -> bool:
    if set(steer) != {"url", "token"} or not all(isinstance(v, str) and v for v in steer.values()):
        return False
    parsed = urlsplit(steer["url"])
    return parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1") and not (
        parsed.username or parsed.password or parsed.path.strip("/") or parsed.query or parsed.fragment)


# --- environment and layout ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SdkLayout:
    """One process's private directories. The patch file sits in ``control``, outside the working directory and
    every added directory, so the session's own file tools cannot reach it."""

    root: Path

    @property
    def home(self) -> Path:
        return self.root / "home"

    @property
    def control(self) -> Path:
        return self.root / "control"

    @property
    def patch_file(self) -> Path:
        return self.control / "looper.json"

    @property
    def token_file(self) -> Path:
        """Where the run's platform token waits for the plugin to take it (read once, then removed)."""
        return self.control / "platform-token"

    @property
    def env(self) -> dict[str, str]:
        home = self.home
        return {"HOME": str(home), "DSH_HOME": str(self.root / "dsh"), "DSH_AGENTS_HOME": str(self.root / "agents"),
                "TMPDIR": str(self.root / "tmp"), "XDG_CONFIG_HOME": str(home / ".config"),
                "XDG_DATA_HOME": str(home / ".local" / "share"), "XDG_STATE_HOME": str(home / ".local" / "state"),
                "XDG_CACHE_HOME": str(home / ".cache"), "XDG_RUNTIME_DIR": str(home / ".run"),
                "XDG_CONFIG_DIRS": str(home / ".config-dirs"), "XDG_DATA_DIRS": str(home / ".data-dirs")}

    def directories(self) -> list[Path]:
        return [self.home, self.control, self.root / "dsh", self.root / "agents", self.root / "tmp",
                *(Path(v) for k, v in self.env.items() if k.startswith("XDG_"))]


def _private_dir(directory: Path, *, root: Path) -> None:
    if directory.is_symlink():
        raise CompositionRefused("a DSH private directory cannot be a symlink")
    if directory != root:
        _private_dir(directory.parent, root=root)
    directory.mkdir(mode=0o700, exist_ok=True)
    directory.chmod(0o700)


def prepare_layout(root: str | Path, *, workspace: str | Path, add_dirs: Sequence[str | Path] = ()) -> SdkLayout:
    """Create the private tree under ``root``; ``root`` must be outside the working directory and added directories."""
    layout = SdkLayout(Path(root).absolute())
    if layout.root.is_symlink() or (layout.root.exists() and (not layout.root.is_dir() or any(layout.root.iterdir()))):
        # A launch never reuses an earlier launch's files: DSH applies patch layers it finds under its home.
        raise CompositionRefused("the DSH private directory of a launch must be new or empty")
    guarded = [Path(p).absolute().resolve() for p in (workspace, *add_dirs)]
    resolved = layout.root.resolve()
    if _inside(resolved, guarded) or any(_inside(g, [resolved]) for g in guarded):
        raise CompositionRefused("the DSH private directory must be outside the working directory and added directories")
    layout.root.parent.mkdir(parents=True, exist_ok=True)
    _private_dir(layout.root, root=layout.root)
    for directory in layout.directories():
        _private_dir(directory, root=layout.root)
    return layout


def sdk_environment(layout: SdkLayout, *, inherited: Mapping[str, str], settings: Mapping[str, str] = {},
                    binding: Mapping[str, str] = {}, identity: Mapping[str, str] = {},
                    platform_token_file: str | Path | None = None) -> dict[str, str]:
    """The child environment, built from fixed name lists. A settings name outside ``SETTINGS_ENV_ALLOWED`` and a
    binding name other than the provider key are refused (they would run code or pick the interpreter before and
    outside every plugin check); the service's own variables outside ``SERVICE_ENV_ALLOWED`` are dropped. ``PATH``
    comes from the service only. Looper's layout, the run's identity (``IDENTITY_ENV_ALLOWED`` only) and the provider
    binding are authoritative. ``platform_token_file`` (the private file that holds the run's token for the platform tools plugin, which
    reads and removes it before any tool runs) is set under ``PLATFORM_TOKEN_FILE_ENV`` and nowhere else: the token
    itself never goes into an environment, because the process table shows it to the model's shell."""
    refused = sorted({*(n for n in settings if n not in SETTINGS_ENV_ALLOWED), *(n for n in binding if n != KEY_ENV),
                      *(n for n in identity if n not in IDENTITY_ENV_ALLOWED)})
    if refused:
        raise CompositionRefused("the sdk entry refuses these environment settings: " + ", ".join(refused))
    visible = {k: v for k, v in inherited.items() if k in SERVICE_ENV_ALLOWED and k not in settings}
    visible.update(settings)
    visible.setdefault("PATH", os.defpath)
    token = {PLATFORM_TOKEN_FILE_ENV: str(platform_token_file)} if platform_token_file else {}
    return {**visible, **layout.env, **identity, **binding, **token}


def shell_environment_names(env: Mapping[str, str]) -> list[str]:
    """The names the model's shell receives: the process environment without DSH's own variables and the binding."""
    return sorted(name for name in env if name != KEY_ENV and not name.startswith("DSH_"))


@dataclass(frozen=True)
class SdkComposition:
    layout: SdkLayout
    patch: list[dict[str, Any]] = field(repr=False)
    env: dict[str, str] = field(repr=False)
    tools: tuple[str, ...]
    plugin_fingerprint: str
    patch_sha256: str
    gateway: bool = False  # the launch's key is a gateway token: its process needs the token channel (``manager.start``)
    profile: str = "sdk"  # the DSH profile the launch runs in: a launch with user plugins runs in its own fresh one

    @property
    def patch_file(self) -> Path:
        return self.layout.patch_file

    def argv(self, executable: str) -> list[str]:
        return [executable, "--profile", self.profile, "--patch", str(self.patch_file)]

    def require_active(self, *, stderr: str, tool_names: Sequence[str] | None = None) -> None:
        """Fail closed after start: DSH keeps serving when an optional entry (such as the Looper guard or shell)
        fails to activate, so the host calls this with the process's stderr as soon as ``initialize`` returned (and
        with the first request's tool names when it has them) and stops the process on ``PluginInactive`` before any
        prompt is sent."""
        if any(marker in stderr for marker in _INACTIVE_MARKERS):
            raise PluginInactive("a DSH entry did not activate; the sdk process must be stopped")
        if tool_names is not None and sorted(tool_names) != sorted(self.tools):
            raise PluginInactive("the model-visible tool set is not the role's; the sdk process must be stopped")


def _require_directory(path: str | Path, what: str) -> None:
    if not Path(path).is_dir():
        raise CompositionRefused(f"the {what} does not exist or is not a directory")


def _require_plugin_files(directory: Path) -> None:
    for name in LOOPER_PLUGINS:
        if not (directory / name / "index.js").is_file():
            raise CompositionRefused(f"the Looper DSH plugin {name} is missing")


def compose(*, root: str | Path, role: str, route: str, model: str, base_url: str, workspace: str | Path,
            inherited: Mapping[str, str], settings: Mapping[str, str] = {}, binding: Mapping[str, str] = {},
            add_dirs: Sequence[str | Path] = (), effort: str = "high", context_window: int | None = None,
            tool_timeout_s: int = DEFAULT_TOOL_TIMEOUT_S, read_only: bool = False,
            plugin_dir: Path = PLUGIN_DIR, expected_fingerprint: str | None = None,
            plugins: Sequence[Mapping[str, Any]] = (), plugin_tools: Sequence[str] = (),
            system_prompt: str | None = None, identity: Mapping[str, str] = {},
            max_requests: int | None = None, steer: Mapping[str, str] | None = None,
            platform: PlatformTools | None = None, gateway: bool = False) -> SdkComposition:
    """Everything a transport needs to start one sdk process for ``role``, or a refusal before anything is written."""
    if gateway and binding:
        # The provider key is exactly what the gateway keeps out of the process: a launch cannot have both.
        raise CompositionRefused("a gateway launch carries no provider key in its environment")
    fingerprint = require_plugin_integrity(plugin_dir, expected_fingerprint)
    platform = platform if platform is not None and platform.tools else None
    _require_plugin_files(plugin_dir)
    # A missing directory would make the Looper plugins fail to activate, and DSH starts anyway without them.
    _require_directory(workspace, "working directory")
    for extra in add_dirs:
        _require_directory(extra, "added directory")
    layout_for_env = SdkLayout(Path(root).absolute())
    env = sdk_environment(layout_for_env, inherited=inherited, settings=settings, binding=binding,
                          identity=identity,
                          platform_token_file=layout_for_env.token_file if platform else None)
    patch = sdk_patch(role=role, route=route, model=model, base_url=base_url, workspace=workspace,
                      add_dirs=add_dirs, effort=effort, context_window=context_window,
                      tool_timeout_s=tool_timeout_s, read_only=read_only, plugin_dir=plugin_dir,
                      shell_env=shell_environment_names(env), plugins=plugins, plugin_tools=plugin_tools,
                      system_prompt=system_prompt, max_requests=max_requests, steer=steer, platform=platform,
                      gateway=gateway)
    # Every refusal above comes before anything is created on disk.
    layout = prepare_layout(root, workspace=workspace, add_dirs=add_dirs)
    text = json.dumps(patch, sort_keys=True, ensure_ascii=False)
    fd = os.open(layout.patch_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    if platform is not None:
        # Created after the layout, private and exclusive; the plugin unlinks it in apply(), before any tool runs.
        token_fd = os.open(layout.token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(token_fd, "w", encoding="utf-8") as handle:
            handle.write(platform.token)
    visible = READ_ONLY_TOOLS if read_only else MODEL_VISIBLE_TOOLS[role]
    return SdkComposition(layout, patch, env, (*visible, *sorted(plugin_tools), *(platform.names if platform else ())),
                          fingerprint, hashlib.sha256(text.encode("utf-8")).hexdigest(), gateway)


# --- reverse requests ----------------------------------------------------------------------------------------------


def refuse_reverse_request(frame: Any, record: Callable[[str], None] | None = None) -> dict[str, Any] | None:
    """The answer to a frame the dsh process sent to the host. A request (a method and an id) is refused with -32601
    and logged; a request that is not well formed (a method that is not text, an id that is neither an integer, a
    string nor null, a frame that is not an object) is answered with -32600 and logged; a notification and a response
    get no answer. Looper registers no host handler on this path, so there is no method it would run on the
    process's behalf. The process controls the text it sends, so only a bounded repr of the method is logged."""
    write = record or log.warning
    if not isinstance(frame, Mapping):
        write("dsh sdk process sent a frame that is not a request: refused")
        return {"jsonrpc": "2.0", "id": None, "error": {"code": INVALID_REQUEST, "message": "invalid request"}}
    if "method" not in frame:
        return None  # a response to one of the host's own requests
    method, ident = frame.get("method"), frame.get("id")
    valid_id = ident is None or (isinstance(ident, (int, str)) and not isinstance(ident, bool))
    if not isinstance(method, str) or not valid_id:
        if "id" not in frame and isinstance(method, str):
            return None
        write(f"dsh sdk process malformed request refused: {repr(method)[:80]}")
        return {"jsonrpc": "2.0", "id": ident if valid_id else None,
                "error": {"code": INVALID_REQUEST, "message": "invalid request"}}
    if "id" not in frame:
        return None
    write(f"dsh sdk process request refused: {method[:80].encode('unicode_escape').decode()}")
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": REVERSE_REQUEST_REFUSED,
                                                    "message": "this host serves no requests"}}
