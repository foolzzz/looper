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

from . import RuntimeUnsupported

log = logging.getLogger(__name__)

SUPPORTED_VERSION = "0.2.2-rc.5"
PLUGIN_DIR = Path(__file__).resolve().parent / "dsh_plugins"

# The plugins today's default runner turns off (runners/dsh/src/sdk.ts), minus the two headless-only ids that do not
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
)
# Plugins only the sdk profile ships (the installed sdk dump minus the headless dump) that must stay off. The kept
# ones are ``sdk-app-startup`` and ``sdk-jsonrpc-server`` (the entry itself) and ``time-context`` (a read-only clock).
SDK_ONLY_DISABLED = (
    "connection", "deliverable-file-references", "file-reference-local", "file-upload", "office-kit", "present",
    "schedule", "skill-office", "tool-ask-user", "tool-office", "tool-schedule", "workspace", "workspace-dependencies",
)
SDK_ONLY_KEPT = ("sdk-app-startup", "sdk-jsonrpc-server", "time-context")
# Plugins that open a listener or a channel from outside to the session.
REVERSE_CHANNEL_DISABLED = ("remote-access", "typert", "typert-loader", "typert-gateway")
REVERSE_CHANNEL_PREFIX = "typert"
# Tool plugins whose tools the model must not see: the shell is Looper's own (see ``dsh_plugins/bash``), and the
# working-directory, todo, plan-mode and MCP-resource tools are not part of the runner's tool set either.
TOOL_PLUGINS_DISABLED = (
    "bash-sandbox", "pwsh-sandbox", "tool-todo", "tool-working-directory", "plan-mode", "mcp-resources",
)
DISABLED = tuple(dict.fromkeys((*RUNNER_DISABLED, *SDK_ONLY_DISABLED, *REVERSE_CHANNEL_DISABLED,
                                *TOOL_PLUGINS_DISABLED)))

# Tool names the model sees, by role. Every other tool, built in or from a plugin, is refused by the guard.
WORKER_TOOLS = ("bash", "edit", "glob", "grep", "read", "write")
MODEL_VISIBLE_TOOLS: Mapping[str, tuple[str, ...]] = {"worker": WORKER_TOOLS}
# Plugins Looper ships; each is loaded from the package directory by file URL and fingerprinted.
LOOPER_PLUGINS = ("guard", "bash")
LOOPER_PLUGIN_IDS = {"guard": "looper-dsh-guard", "bash": "looper-dsh-bash"}

KEY_ENV = "DEEPSEEK_API_KEY"
DEFAULT_TOOL_TIMEOUT_S = 120
MAX_TOOL_TIMEOUT_S = 600
# Names that load code or change what the process links against. Refused when a setting names them, dropped when
# only the service's own environment carries them.
_REFUSED_ENV = re.compile(r"^(?:NODE_.*|LD_.*|DYLD_.*|BASH_ENV|ENV|PYTHONSTARTUP)$", re.IGNORECASE)
# Names Looper alone sets: its layout and the provider binding win over any setting.
_OWNED_PREFIXES = ("DSH_", "XDG_", "DEEPSEEK_", "ANTHROPIC_", "OPENAI_")
_LAYOUT_NAMES = frozenset({"HOME", "TMPDIR", "TEMP", "TMP"})
REVERSE_REQUEST_REFUSED = -32601


class CompositionRefused(RuntimeUnsupported):
    """The requested sdk launch cannot be composed safely; nothing was started."""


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
LOOPER_PLUGINS_FINGERPRINT = "1749dbe796b8cd0457d7a7041616ac9f6ce706307f4aad41961d4c759280c9a7"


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
              tool_timeout_s: int = DEFAULT_TOOL_TIMEOUT_S, read_only: bool = False) -> list[dict[str, Any]]:
    """The ``--patch`` rows of one sdk launch for a role.

    Complete configs: a patch replaces each plugin's config. ``add_dirs`` are the extra directories the session
    may touch besides ``workspace``; every file tool and the shell are held to those roots."""
    tools = MODEL_VISIBLE_TOOLS.get(role)
    if tools is None:
        raise CompositionRefused(f"the sdk entry has no composition for the {role} role yet")
    if not route or not model or not base_url:
        raise CompositionRefused("the sdk entry needs a route, a model and an endpoint")
    cwd = Path(workspace).absolute()
    roots = [str(cwd), *(str(Path(d).absolute()) for d in add_dirs)]
    config = {
        "agent-default-model": {"provider": route, "model": model},
        "llm-deepseek": {"apiKeyEnv": key_env, "baseURL": base_url, "reasoningEffort": effort,
                         "models": [{"id": model, **({"contextWindow": context_window} if context_window else {})}]},
        "sandbox-policy": {"mode": "danger-full-access", "workspaceRoot": str(cwd)},
        "approval": {"policy": "never"},
        "compaction-basic": {"auto": True, "thresholdRatio": .8, "headroomTokens": 65536, "retainRatio": .16,
                             "maxTokens": 65536, "compactionRetries": 1, "maxOverflowRetries": 1,
                             "summarizationProvider": route, "summarizationModel": model, "modelPolicies": []},
    }
    rows: list[dict[str, Any]] = [{"id": name, "disabled": True} for name in DISABLED]
    rows += [{"id": name, "config": value} for name, value in config.items()]
    for plugin, extra in (
        ("guard", {"allow": list(tools), "roots": roots, "cwd": str(cwd), "readOnly": read_only}),
        ("bash", {"roots": roots, "cwd": str(cwd), "defaultTimeoutS": tool_timeout_s,
                  "maxTimeoutS": MAX_TOOL_TIMEOUT_S}),
    ):
        if plugin == "bash" and "bash" not in tools:
            continue
        rows.append({"insert": [{"id": LOOPER_PLUGIN_IDS[plugin],
                                 "name": (plugin_dir / plugin / "index.js").as_uri(), "config": extra}]})
    return rows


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
                    binding: Mapping[str, str] = {}) -> dict[str, str]:
    """The child environment. Explicit settings naming a module-loading or linker variable are refused (they would
    run before and outside every plugin check); the service's own such variables are dropped. Looper's layout and the
    provider binding are authoritative over both."""
    refused = sorted(name for name in (*settings, *binding) if _REFUSED_ENV.match(name))
    if refused:
        raise CompositionRefused("the sdk entry refuses these environment settings: " + ", ".join(refused))
    visible = {k: v for k, v in {**inherited, **settings}.items()
               if not _REFUSED_ENV.match(k) and k not in _LAYOUT_NAMES and not k.startswith(_OWNED_PREFIXES)}
    return {**visible, **layout.env, **binding}


@dataclass(frozen=True)
class SdkComposition:
    layout: SdkLayout
    patch: list[dict[str, Any]] = field(repr=False)
    env: dict[str, str] = field(repr=False)
    tools: tuple[str, ...]
    plugin_fingerprint: str
    patch_sha256: str

    @property
    def patch_file(self) -> Path:
        return self.layout.patch_file

    def argv(self, executable: str) -> list[str]:
        return [executable, "--profile", "sdk", "--patch", str(self.patch_file)]


def compose(*, root: str | Path, role: str, route: str, model: str, base_url: str, workspace: str | Path,
            inherited: Mapping[str, str], settings: Mapping[str, str] = {}, binding: Mapping[str, str] = {},
            add_dirs: Sequence[str | Path] = (), effort: str = "high", context_window: int | None = None,
            tool_timeout_s: int = DEFAULT_TOOL_TIMEOUT_S, read_only: bool = False,
            plugin_dir: Path = PLUGIN_DIR, expected_fingerprint: str | None = None) -> SdkComposition:
    """Everything a transport needs to start one sdk process for ``role``, or a refusal before anything is written."""
    fingerprint = require_plugin_integrity(plugin_dir, expected_fingerprint)
    patch = sdk_patch(role=role, route=route, model=model, base_url=base_url, workspace=workspace,
                      add_dirs=add_dirs, effort=effort, context_window=context_window,
                      tool_timeout_s=tool_timeout_s, read_only=read_only, plugin_dir=plugin_dir)
    # Refusals come before anything is created on disk.
    env = sdk_environment(SdkLayout(Path(root).absolute()), inherited=inherited, settings=settings, binding=binding)
    layout = prepare_layout(root, workspace=workspace, add_dirs=add_dirs)
    text = json.dumps(patch, sort_keys=True, ensure_ascii=False)
    fd = os.open(layout.patch_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    return SdkComposition(layout, patch, env, MODEL_VISIBLE_TOOLS[role], fingerprint,
                          hashlib.sha256(text.encode("utf-8")).hexdigest())


# --- reverse requests ----------------------------------------------------------------------------------------------


def refuse_reverse_request(frame: Mapping[str, Any], record: Callable[[str], None] | None = None) -> dict[str, Any] | None:
    """The answer to a frame the dsh process sent to the host: a request (it has a method and an id) is refused with
    -32601 and logged; a notification gets no answer. Looper registers no host handler on this path, so there is no
    method it would run on the process's behalf."""
    method, ident = frame.get("method"), frame.get("id")
    if not isinstance(method, str) or "id" not in frame:
        return None
    if ident is not None and (not isinstance(ident, (int, str)) or isinstance(ident, bool)):
        return None
    text = f"dsh sdk process request refused: {method[:80]}"
    (record or log.warning)(text)
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": REVERSE_REQUEST_REFUSED,
                                                    "message": "this host serves no requests"}}
