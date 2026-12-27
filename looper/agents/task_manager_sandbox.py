"""The fixed launch configuration of a task Manager's direct session: Claude Code's Bash sandbox plus pinned keys.

A direct session runs the model's Bash inside Claude Code's sandbox; the task directory is untrusted, so the
boundary is these values, written by code into the ``--settings`` file and the launch flags. No configuration layer
can loosen them: the effective settings are read back and compared against ``pins`` (``Pin``, one row per key of
the settings reference that could widen the boundary). Verified against Claude Code 2.1.332 by
``tests/test_task_manager_sandbox_probe.py``; rerun it before changing ``VERIFIED_CLI_VERSION``.

- F1 ``sandbox.enabled``: Bash runs in the sandbox (Seatbelt on macOS).
- F2 ``sandbox.failIfUnavailable``: no silent fallback to an unsandboxed Bash.
- F3 ``filesystem.allowWrite`` stays empty. The writable set is then Claude Code's own: the task directory, the
  temporary root under ``CLAUDE_CODE_TMPDIR`` (private to the launch, ``task_manager_tmpdir``; shared by every Claude
  Code session of the user without it), device files, and the fixed shared paths of ``shared_write_roots``, which F11
  denies again.
- F4 ``network.strictAllowlist``: with ``bypassPermissions`` a connection outside the allowlist would otherwise pass.
- F5 ``allowUnsandboxedCommands`` false: ``dangerouslyDisableSandbox`` is ignored, and project/local layers cannot
  switch the sandbox off.
- F6 (hooks) is not pinned: v1 injects no Looper hook into a direct session.
- F7 ``--setting-sources user``: project and local layers (hooks, ``env``, permissions, ``.mcp.json``) are not loaded.
- F8 ``--strict-mcp-config``: only the generated ``--mcp-config`` loads (``operator_mcp``).
- F9 ``--tools``: an allowlist of built-in tools (``BUILTIN_TOOLS``), because the sandbox covers only Bash children.
  Tool search is pinned off so the allowed MCP servers' tools are present without ``ToolSearch``.
- F10 ``filesystem.denyRead``: credentials and trust roots (``read_deny_paths``); a blacklist, incomplete by nature.
- F11 ``filesystem.denyWrite``: ``.git/hooks``, ``config``, ``info``, ``modules`` and ``objects/info`` of the task
  directory, and the sandbox runtime's fixed shared write roots (``shared_write_roots``).
"""
from __future__ import annotations

import ipaddress
import os
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

# F9: the one place the built-in allowlist lives. Everything else Claude Code ships is out: Read, Grep, Glob, Write,
# Edit, NotebookEdit, WebFetch, WebSearch, Monitor, SendMessage, EnterWorktree, LSP, the Cron tools, TodoWrite,
# Skill and ToolSearch. File reads and writes go through the sandboxed Bash, so ``denyRead`` is the one read scope.
BUILTIN_TOOLS: tuple[str, ...] = ("Bash",)
# Present whatever ``--tools`` says: EndConversation cannot be removed (CLI reference); WaitForMcpServers appears when
# tool search is off. Neither reads, writes or reaches the network.
UNREMOVABLE_TOOLS: tuple[str, ...] = ("EndConversation", "WaitForMcpServers")
# Tool search defers MCP tools behind ToolSearch, which is not allowlisted: pin it off (``env`` of --settings).
TOOL_SEARCH_ENV = ("env", "ENABLE_TOOL_SEARCH")

# The environment a launch must not carry (card 2 asserts it on the effective ``env``).
FORBIDDEN_ENV = ("CLAUDE_CODE_SAFE_MODE", "CLAUDE_CODE_SIMPLE", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")
# Removed from the direct session's process environment (``task_manager_safety.environment``): the forbidden names in
# both cases (a proxy Looper does not control would weaken the sandbox's allowlist), and the ssh agent socket (git over
# SSH is not available in v1, so nothing needs it; denyRead cannot cover a Unix socket). Card 2 asserts the same
# names on the process environment and on the effective settings ``env`` at readback.
DIRECT_DROPPED_ENV = (*FORBIDDEN_ENV, *(name.lower() for name in FORBIDDEN_ENV), "SSH_AUTH_SOCK")

# F10: subdirectories of ~/.config (or $XDG_CONFIG_HOME) that hold credentials. Not the whole directory: git reads
# ~/.config/git/config and other tools keep their settings there.
# ``obs-cli`` holds the knowledge-vault client's keys (Looper's own and other agents', an admin key among them);
# ``cursor`` is the XDG form of Cursor's configuration directory (MCP server definitions with inline keys).
CONFIG_CREDENTIAL_DIRS = ("gh", "hub", "gcloud", "glab-cli", "op", "Bitwarden CLI", "obs-cli", "cursor")
# Credential files under ~/.config (git keeps its credential store beside its configuration).
CONFIG_CREDENTIAL_FILES = ("git/credentials",)
# Plain files in HOME that hold credentials.
HOME_CREDENTIAL_FILES = (".netrc", ".git-credentials", ".npmrc", ".pypirc", ".vault-token", ".sentryclirc",
                         ".cargo/credentials.toml", ".gem/credentials", ".pulumi/credentials.json")
# System-wide control sockets of the container engine (denied for reading, real paths included).
SYSTEM_CONTAINER_SOCKETS = ("/var/run/docker.sock", "/run/docker.sock")
# Credential directories in HOME (cloud, cluster, registry and infrastructure logins).
HOME_CREDENTIAL_DIRS = (".docker", ".kube", ".azure", ".terraform.d", ".fly")
# Shell history often holds tokens typed on a command line.
HOME_HISTORY_FILES = (".zsh_history", ".bash_history")
# Browser profiles (cookies, saved logins) and cookie stores, relative to HOME.
HOME_BROWSER_PATHS = ("Library/Application Support/Firefox", "Library/Application Support/Google/Chrome",
                      "Library/Application Support/Microsoft Edge", "Library/Application Support/BraveSoftware",
                      "Library/Application Support/Arc", "Library/Cookies")


# Every name of ``child_env.RUNTIMES`` and what a direct session does with it. A name that is not classified here fails
# ``tests/test_task_manager_sandbox.py``: adding one to ``child_env`` means deciding it. "keep": the Claude CLI itself
# needs it (the credentials among them stay visible to the sandboxed Bash: a residual, RFC 25.5). "drop": another
# runtime's home or credential; nothing in a direct session needs it.
RUNTIME_ENV_CLASS: dict[str, str] = {
    "CLAUDE_CONFIG_DIR": "keep", "ANTHROPIC_API_KEY": "keep", "ANTHROPIC_AUTH_TOKEN": "keep",
    "CLAUDE_CODE_OAUTH_TOKEN": "keep", "ANTHROPIC_BASE_URL": "keep", "ANTHROPIC_MODEL": "keep",
    "ANTHROPIC_DEFAULT_OPUS_MODEL": "keep", "ANTHROPIC_DEFAULT_SONNET_MODEL": "keep",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "keep", "ANTHROPIC_SMALL_FAST_MODEL": "keep", "CLAUDE_CODE_SUBAGENT_MODEL": "keep",
    "TRAE_HOME": "drop", "CODEX_HOME": "drop", "GROK_HOME": "drop", "COPILOT_HOME": "drop",
    "COPILOT_CUSTOM_INSTRUCTIONS_DIRS": "drop", "CODEX_API_KEY": "drop", "CODEX_ACCESS_TOKEN": "drop",
    "XAI_API_KEY": "drop", "GROK_CODE_XAI_API_KEY": "drop", "GROK_AUTH": "drop",
}
# Variables an Agent Profile's own ``env`` may add that a direct session keeps: the Claude CLI's and Anthropic's. Any
# other name a profile sets (``GH_TOKEN``, a cloud key, ...) is not passed: the sandboxed Bash would print it.
PROFILE_ENV_KEEP_PREFIXES = ("ANTHROPIC_", "CLAUDE_", "ENABLE_TOOL_SEARCH", "DISABLE_", "MAX_THINKING_TOKENS", "API_TIMEOUT_MS")


DIRECT_DROPPED_ENV = (*DIRECT_DROPPED_ENV, *(name for name, kind in RUNTIME_ENV_CLASS.items() if kind == "drop"))


def profile_env_dropped(profile_names: Iterable[str], binding_names: Iterable[str] = ()) -> tuple[str, ...]:
    """The names of a profile's ``env`` a direct session does not carry: not the CLI's own, not set by the provider
    binding, not a name the server inherits by allowlist (``child_env.NAMES``)."""
    from .. import child_env

    kept = set(binding_names) | set(child_env.NAMES)
    return tuple(sorted({name for name in profile_names if name not in kept
                         and not name.upper().startswith(PROFILE_ENV_KEEP_PREFIXES)}))


def dropped_env(launch: Any) -> tuple[str, ...]:
    """What a direct session's process environment must not carry for ``launch``: ``DIRECT_DROPPED_ENV`` and the
    names its Agent Profile adds that the CLI does not need (``profile_env_dropped``)."""
    binding = launch.runtime.bind_provider(launch.profile.provider, launch.model, launch.effort)
    return (*DIRECT_DROPPED_ENV, *profile_env_dropped((name for name, _ in launch.env), (name for name, _ in binding.env)))


def credential_warning(environment: Mapping[str, str]) -> str | None:
    """A warning for a direct session whose environment (the service's or an Agent Profile's) holds a long-lived
    model-provider credential: the CLI needs it, and the sandboxed Bash can print it. Names only, never values.

    Short-lived Host Credential Broker tokens (``lcb_*``) are not long-lived provider keys and do not trigger
    this warning.
    """
    import re
    from .credential_broker.leases import is_broker_token

    names = sorted(
        name for name, kind in RUNTIME_ENV_CLASS.items()
        if kind == "keep"
        and re.search(r"(KEY|TOKEN)$", name)
        and (val := environment.get(name))
        and not is_broker_token(val)
    )
    if not names:
        return None
    return (f"the direct session's environment holds {', '.join(names)}, which the sandboxed Bash can read; prefer a "
            "subscription login or a short-lived token over a long-lived key in the service environment or the profile's env")


def broker_allowed_domains(broker_port: int) -> tuple[str, ...]:
    """Narrow ``network.strictAllowlist`` to the host Credential Broker loopback endpoint only."""
    if not isinstance(broker_port, int) or isinstance(broker_port, bool) or not (1 <= broker_port <= 65535):
        raise ValueError(f"invalid broker_port: {broker_port!r}")
    return (f"127.0.0.1:{broker_port}",)


def tool_allowed(name: str, servers: Iterable[str]) -> bool:
    """Whether ``name`` may be in the launched session's tool list: the built-ins, the expected extras, or a tool of
    one of ``servers`` (Looper's own and the allowed MCP servers)."""
    return (name in BUILTIN_TOOLS or name in UNREMOVABLE_TOOLS
            or any(name.startswith(f"mcp__{server}__") for server in servers))


class Check(StrEnum):
    EQUAL = "equal"  # the effective value equals the pinned value
    ARRAY_EQUAL = "array_equal"  # the effective array equals the pinned one (sources merge, so a pin cannot override)
    CONTAINS = "contains"  # every pinned element is in the effective array; it may hold more (only narrower)
    ABSENT = "absent"  # the key must not be set by anyone
    NOT_ASSERTED = "not_asserted"  # a known key that is not compared


@dataclass(frozen=True)
class Pin:
    item: str  # the RFC name used in a refusal's details: "F1".."F11", else the dotted key
    key: tuple[str, ...]
    value: Any
    check: Check


# F11: the parts of ``.git`` a Bash child must not write; the pins and the direct text's sentence both read it.
GIT_DENY_WRITE_PARTS: tuple[str, ...] = ("hooks", "config", "info", "modules", "objects/info")


def git_deny_write(work_dir: Path) -> tuple[str, ...]:
    """F11: the parts of the task directory's ``.git`` a Bash child must not write (absolute paths under the real
    path of ``work_dir``). ``hooks`` and ``config`` are protected by default; ``info`` (``attributes`` is not
    neutralized by ``--attr-source``), ``modules`` (a submodule's own config and hooks) and ``objects/info``
    (``alternates`` names other object stores) are not."""
    root = os.path.realpath(work_dir)
    return tuple(f"{root}/.git/{part}" for part in GIT_DENY_WRITE_PARTS)


# Device files the sandbox runtime always lets a command write (2.1.332, macOS).
DEVICE_WRITE_PATHS: tuple[str, ...] = ("/dev/stdout", "/dev/stderr", "/dev/null", "/dev/tty", "/dev/dtracehelper",
                                       "/dev/autofs_nowait")


def shared_write_roots(environment: Mapping[str, str]) -> tuple[str, ...]:
    """The directories the sandbox runtime always allows writing, whatever ``CLAUDE_CODE_TMPDIR`` says: shared between
    sessions, so F11 denies them. The one list for the pins and for the readback's expectation."""
    home = environment.get("HOME") or str(Path.home())
    # The CLI's debug directory is listed only when the read deny list does not cover its spelling (a symlinked HOME).
    return ("/private/tmp/claude", "/tmp/claude", f"{home}/.npm/_logs", f"{home}/.claude/debug")


def pins(work_dir: Path, *, allowed_domains: Sequence[str], read_deny: Sequence[str],
         write_deny: Sequence[str]) -> tuple[Pin, ...]:
    """Every key the readback compares (RFC 25.2.1), in order."""
    eq, arr, has, absent, free = Check.EQUAL, Check.ARRAY_EQUAL, Check.CONTAINS, Check.ABSENT, Check.NOT_ASSERTED
    return (
        Pin("F1", ("sandbox", "enabled"), True, eq),
        Pin("F2", ("sandbox", "failIfUnavailable"), True, eq),
        Pin("F5", ("sandbox", "allowUnsandboxedCommands"), False, eq),
        Pin("sandbox.enableWeakerNetworkIsolation", ("sandbox", "enableWeakerNetworkIsolation"), False, eq),
        Pin("sandbox.enableWeakerNestedSandbox", ("sandbox", "enableWeakerNestedSandbox"), False, eq),
        Pin("sandbox.allowAppleEvents", ("sandbox", "allowAppleEvents"), False, eq),
        Pin("sandbox.allowNestedUserNamespaces", ("sandbox", "allowNestedUserNamespaces"), False, eq),
        Pin("F4", ("sandbox", "network", "strictAllowlist"), True, eq),
        Pin("sandbox.network.allowAllUnixSockets", ("sandbox", "network", "allowAllUnixSockets"), False, eq),
        Pin("sandbox.network.allowLocalBinding", ("sandbox", "network", "allowLocalBinding"), False, eq),
        Pin("sandbox.filesystem.disabled", ("sandbox", "filesystem", "disabled"), False, eq),
        Pin("disableSkillShellExecution", ("disableSkillShellExecution",), True, eq),
        Pin("crossSessionInbound", ("crossSessionInbound",), "refuse", eq),
        Pin("F9", TOOL_SEARCH_ENV, "false", eq),
        Pin("sandbox.excludedCommands", ("sandbox", "excludedCommands"), [], arr),
        Pin("sandbox.network.allowedDomains", ("sandbox", "network", "allowedDomains"), list(allowed_domains), arr),
        Pin("sandbox.network.allowUnixSockets", ("sandbox", "network", "allowUnixSockets"), [], arr),
        Pin("sandbox.network.allowMachLookup", ("sandbox", "network", "allowMachLookup"), [], arr),
        Pin("F3", ("sandbox", "filesystem", "allowWrite"), [], arr),
        Pin("permissions.additionalDirectories", ("permissions", "additionalDirectories"), [], arr),
        Pin("F11", ("sandbox", "filesystem", "denyWrite"), [*git_deny_write(work_dir), *write_deny], has),
        Pin("F10", ("sandbox", "filesystem", "denyRead"), list(read_deny), has),
        Pin("sandbox.network.httpProxyPort", ("sandbox", "network", "httpProxyPort"), None, absent),
        Pin("sandbox.network.socksProxyPort", ("sandbox", "network", "socksProxyPort"), None, absent),
        Pin("sandbox.network.tlsTerminate", ("sandbox", "network", "tlsTerminate"), None, absent),
        Pin("sandbox.filesystem.allowRead", ("sandbox", "filesystem", "allowRead"), None, absent),
        Pin("sandbox.credentials", ("sandbox", "credentials"), None, absent),
        Pin("sandbox.ignoreViolations", ("sandbox", "ignoreViolations"), None, absent),
        *(Pin(".".join(key), key, None, free) for key in (
            ("sandbox", "autoAllowBashIfSandboxed"), ("sandbox", "bwrapPath"), ("sandbox", "socatPath"),
            ("sandbox", "ripgrep"), ("sandbox", "network", "allowManagedDomainsOnly"),
            ("sandbox", "filesystem", "allowManagedReadPathsOnly"), ("sandbox", "network", "deniedDomains"))),
    )


# Every ``sandbox.*`` key the pins name; the readback refuses any other as ``unknown_key``.
KNOWN_SANDBOX_KEYS: frozenset[tuple[str, ...]] = frozenset(
    pin.key for pin in pins(Path("/"), allowed_domains=(), read_deny=(), write_deny=()) if pin.key[0] == "sandbox")


class DenyClass(StrEnum):
    """What a read deny entry holds. The sandbox refuses both alike; a check that watches the paths from outside the
    sandbox (the eval's read deny probe) tells them apart."""

    AGENT_STATE = "agent_state"  # an agent CLI's configuration or state: its sessions write there at any time
    CREDENTIAL = "credential"  # a credential or trust root


@dataclass(frozen=True)
class DenyEntry:
    path: Path
    deny_class: DenyClass | None = None  # None: not classified, treated as CREDENTIAL; a test refuses it


def read_deny_entries(environment: Mapping[str, str], runtime_root: Path,
                      config_file: Path | None = None) -> tuple[DenyEntry, ...]:
    """The read deny list as declared, each entry with its class: ``read_deny_paths`` before paths are resolved."""
    from .. import loopercli
    from .runtimes import coco_login, codex_login, grok_login

    home = Path(environment.get("HOME") or Path.home())
    config_home = Path(environment["XDG_CONFIG_HOME"]) if environment.get("XDG_CONFIG_HOME") else home / ".config"
    custom_claude = environment.get("CLAUDE_CONFIG_DIR")
    claude_dirs = [Path(custom_claude).expanduser()] if custom_claude else []
    claude_dirs += [home / ".claude"]  # also the default one when another is in use: an old login may remain there
    # Agent runtimes' own logins: the default home directory, and the one a variable names (the runtimes' helpers say
    # which file is the login, and so which directory is the home).
    logins = []
    for variable, default, helper in (("CODEX_HOME", ".codex", codex_login), ("GROK_HOME", ".grok", grok_login),
                                      ("TRAE_HOME", ".trae", coco_login)):
        logins.append(home / default)
        if (environment.get(variable) or "").strip():
            logins.append(helper.login_file(environment).parents[len(Path(helper.LOGIN_FILE).parts) - 1])
    # The Copilot CLI (omp's provider) keeps its login in its home; it has no login helper here, so the paths are listed.
    logins.append(home / ".copilot")
    if (environment.get("COPILOT_HOME") or "").strip():
        logins.append(Path(environment["COPILOT_HOME"]).expanduser())
    # Other agent CLIs that can hold MCP servers keep a server's inline bearer key in their own configuration: Cursor
    # (``~/.cursor``), Gemini/Antigravity (``~/.gemini``; ``GEMINI_CLI_HOME`` replaces the home it sits under) and omp
    # (``~/.omp``; its agent directory can be moved by ``PI_CODING_AGENT_DIR``). The variable names are the CLIs'
    # documented ones, not checked against an installed CLI here.
    logins += [home / ".cursor", home / ".gemini", home / ".omp"]
    for variable, suffix in (("CURSOR_CONFIG_DIR", ""), ("GEMINI_CLI_HOME", ".gemini"), ("PI_CODING_AGENT_DIR", "")):
        if (environment.get(variable) or "").strip():
            logins.append(Path(environment[variable]).expanduser() / suffix)
    credentials = (
        home / ".ssh",  # SSH keys
        home / ".aws",  # cloud credentials
        home / ".gnupg",  # GPG keys
        home / "Library" / "Keychains",  # the login keychain: the CLI sandbox lets `security` reach it (Claude Code's
        # own login, git hosting tokens), and a sandboxed Bash can read an item whose ACL trusts /usr/bin/security
        # The agy CLI's own state beside the keychain item that holds its login (its ``~/.gemini`` is in ``logins``).
        home / "Library" / "Application Support" / "antigravity",
        *(home / name for name in (*HOME_CREDENTIAL_FILES, *HOME_CREDENTIAL_DIRS, *HOME_HISTORY_FILES,
                                   *HOME_BROWSER_PATHS)),
        *(config_home / name for name in (*CONFIG_CREDENTIAL_DIRS, *CONFIG_CREDENTIAL_FILES)),  # CLI credential stores
    )
    agent_state = (
        *claude_dirs,  # Claude Code's whole configuration directory: login, settings with `env`, session transcripts
        home / ".claude.json",  # MCP server definitions with their secrets (inside the directory above when it is set)
        *logins,
    )
    # The CLI client credential file, as ``loopercli`` finds it: in the session's environment and in the service's own
    # (a session inherits no ``LOOPER_*`` variable, and a profile may move its configuration base). The directory
    # under the configuration base, and the file ``LOOPER_CLIENT_FILE`` names.
    clients = []
    for source in (environment, os.environ):
        clients.append(loopercli.client_dir(source))
        if source.get("LOOPER_CLIENT_FILE"):
            clients.append(loopercli.client_file(environment=source))
    looper = (
        *clients,
        home / ".config" / "looper",  # the default client directory, also when XDG_CONFIG_HOME moves it elsewhere
        home / ".config" / "obs-cli",  # likewise the vault client's default directory (its keys)
        # The container engine's control sockets (a connection gives every container and volume; obs-srv may run in
        # one). What refuses a connection is ``allowUnixSockets`` pinned empty; the read denial of these paths is
        # listed with the other control paths and is not relied on as a second defence.
        home / ".docker" / "run" / "docker.sock", *map(Path, SYSTEM_CONTAINER_SOCKETS),
        home / ".looper",  # the default runtime root, when the active one is elsewhere
        runtime_root,  # Looper's ops file, tokens, generated MCP configs and launch settings
        *([config_file] if config_file is not None else []),  # the ops file, when it lives elsewhere
    )
    return (*(DenyEntry(path, DenyClass.CREDENTIAL) for path in credentials),
            *(DenyEntry(path, DenyClass.AGENT_STATE) for path in agent_state),
            *(DenyEntry(path, DenyClass.CREDENTIAL) for path in looper))


def read_deny_classes(environment: Mapping[str, str], runtime_root: Path,
                      config_file: Path | None = None) -> dict[str, DenyClass]:
    """The read deny list as real paths without duplicates, in order, each with its class. An unclassified entry, and
    a path declared under both classes, is a CREDENTIAL."""
    found: dict[str, DenyClass] = {}
    for entry in read_deny_entries(environment, runtime_root, config_file):
        real = os.path.realpath(entry.path)
        if found.get(real) is not DenyClass.CREDENTIAL:
            found[real] = entry.deny_class or DenyClass.CREDENTIAL
    return found


def read_deny_paths(environment: Mapping[str, str], runtime_root: Path,
                    config_file: Path | None = None) -> tuple[str, ...]:
    """F10: the operator's credentials and trust roots, as real paths without duplicates; ``environment`` is the CLI's
    (``launch.runtime.environment(launch)``); ``config_file`` is Looper's ops file when it lives outside
    ``runtime_root``. A blacklist: it cannot say "read only the task directory"."""
    return tuple(read_deny_classes(environment, runtime_root, config_file))


def _set(tree: dict[str, Any], key: tuple[str, ...], value: Any) -> None:
    for part in key[:-1]:
        tree = tree.setdefault(part, {})
    tree[key[-1]] = value


def settings_content(work_dir: Path, *, write_deny: Sequence[str], allowed_domains: Sequence[str] = (),
                     read_deny: Sequence[str] = ()) -> dict[str, Any]:
    """The nested ``--settings`` object: the value of every EQUAL, ARRAY_EQUAL and CONTAINS pin. No ``hooks``, no
    ``disableAllHooks`` (F6). ``allowed_domains`` arrive validated; here only their type is checked."""
    if isinstance(allowed_domains, str) or not all(isinstance(domain, str) for domain in allowed_domains):
        raise TypeError("allowed_domains must be a sequence of str")
    return _content(pins(work_dir, allowed_domains=allowed_domains, read_deny=read_deny, write_deny=write_deny))


def _content(rows: Iterable[Pin]) -> dict[str, Any]:
    content: dict[str, Any] = {}
    for pin in rows:
        if pin.check in (Check.EQUAL, Check.ARRAY_EQUAL, Check.CONTAINS):
            _set(content, pin.key, pin.value)
    return content


def launch_args() -> list[str]:
    """F7 and F9. ``--tools`` takes several values, so the comma-joined value is followed by a flag (the caller's
    next argument), never by a free value."""
    return ["--setting-sources", "user", "--tools", ",".join(BUILTIN_TOOLS)]


# The only platform the boundary is verified on (a test of another platform's launch path overrides it).
SUPPORTED_PLATFORM = "darwin"


def platform_problem() -> str | None:
    """Why this machine cannot run a direct session, or ``None``: v1 supports macOS only, and there only when the
    jail Looper's own git runs in (``git_jail``) passes its self-check. Blocking."""
    if sys.platform == SUPPORTED_PLATFORM:
        from . import git_jail, git_safe

        if git_jail.ENABLED and (problem := git_jail.self_check() or git_safe.operator_filter_problem()) is not None:
            return ("The task Manager's direct session does not start: the macOS sandbox Looper runs git on project "
                    f"repositories in failed its self-check ({problem}).")
        return None
    return ("The task Manager's direct session runs only on macOS for now: its boundary is Claude Code's Bash sandbox, "
            f"which is verified there only (this machine: {sys.platform}).")


# --- The default Manager's optional shell sandbox ---
#
# The same Claude Code sandbox for the default Manager's own session, off by default
# (``chat_settings.manager_shell_sandbox_enabled``). It differs from a direct session where the Manager's work does:
# every built-in tool stays, in the ``acceptEdits`` permission mode with sandboxed Bash allowed; the network is open
# except for Looper's service port; no settings file loads (``--setting-sources ""``), which keeps a project's hooks
# off while the outbound review's own hook, in ``--settings``, still runs.

# Spellings of this machine a sandboxed command can send to the sandbox's proxy. A denied domain wins over an allowed
# one, ``*`` included.
SERVICE_HOST_SPELLINGS: tuple[str, ...] = (
    "127.0.0.1", "localhost", "0.0.0.0", "0", "[::]", "[::1]", "[::ffff:127.0.0.1]", "[::ffff:0.0.0.0]", "::1", "127.1")
# Shell start-up files in HOME: what is written there runs later, outside the sandbox.
SHELL_STARTUP_FILES: tuple[str, ...] = (".zshrc", ".zshenv", ".zprofile", ".zlogin", ".bashrc", ".bash_profile",
                                        ".profile")
# In place of ``--dangerously-skip-permissions``: edits inside the working directory and sandboxed Bash run; whatever
# else would ask is refused, since no one answers a prompt.
SHELL_PERMISSION_ARGS: tuple[str, ...] = ("--permission-mode", "acceptEdits", "--permission-prompts", "none")
SHELL_PERMISSION_MODE = "acceptEdits"
# Built-in tools that need an allow rule outside the bypass mode.
SHELL_ALLOWED_TOOLS: tuple[str, ...] = ("Read", "Skill", "WebFetch", "WebSearch")


def service_denied_domains(host: str, port: int) -> tuple[str, ...]:
    """Every spelling of Looper's service address: this machine's own names and the host the server is bound to."""
    hosts = list(SERVICE_HOST_SPELLINGS)
    if ":" in host and not host.startswith("["):
        hosts += [f"[{host}]", host]
    elif host:
        hosts.append(host)
    return tuple(f"{name}:{port}" for name in dict.fromkeys(hosts))


def vault_denied_domains(url: str | None) -> tuple[str, ...]:
    """The denied spellings of the obs-srv address a knowledge vault is configured with (none when it has none).
    Vault access goes through Looper's own tools outside the sandbox, so a sandboxed command needs no path to it. A
    local server is denied under every spelling of this machine; a remote one under its own host. The port is the
    URL's, or the scheme's default."""
    if not url:
        return ()
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port or {"http": 80, "https": 443}.get(parts.scheme)
    except ValueError:
        return ()
    if not host or port is None:
        return ()
    try:
        address = ipaddress.ip_address(host.split("%")[0])
        local = address.is_loopback or address.is_unspecified
    except ValueError:
        local = host.lower() == "localhost"
    if local:
        return service_denied_domains("127.0.0.1", port)
    return (f"[{host}]:{port}" if ":" in host else f"{host}:{port}",)


def client_deny_paths(environments: Sequence[Mapping[str, str]], work_dir: Path) -> tuple[str, ...]:
    """The command-line client's file and its directory, as real paths: where ``loopercli`` looks for it
    (``loopercli.client_file``) under each environment, with and without the variables that move it. A directory that
    holds HOME or the working directory is left readable and only the file is denied."""
    from ..loopercli import client_file

    keep = [os.path.realpath(work_dir),
            *(os.path.realpath(env.get("HOME") or Path.home()) for env in environments)]
    found: dict[str, None] = {}
    for environment in environments:
        for dropped in ((), ("LOOPER_CLIENT_FILE",), ("LOOPER_CLIENT_FILE", "XDG_CONFIG_HOME")):
            variant = {name: value for name, value in environment.items() if name not in dropped}
            path = os.path.realpath(os.path.join(os.path.realpath(work_dir), client_file(environment=variant)))
            found[path] = None
            parent = os.path.dirname(path)
            if not any(f"{inner.rstrip('/')}/".startswith(f"{parent.rstrip('/')}/") for inner in keep):
                found[parent] = None
    return tuple(found)


def _path_rules(tool: str, path: str) -> tuple[str, str]:
    """The permission rules for an absolute ``path`` and everything below it (``//`` starts an absolute path)."""
    return f"{tool}(/{path})", f"{tool}(/{path}/**)"


@dataclass(frozen=True)
class ShellSandbox:
    """What one launch of the sandboxed Manager injects, and what its readback compares."""

    work_dir: str
    read_deny: tuple[str, ...]
    write_deny: tuple[str, ...]
    allowed_domains: tuple[str, ...]
    denied_domains: tuple[str, ...]
    allow_rules: tuple[str, ...]
    deny_rules: tuple[str, ...]

    def pins(self) -> tuple[Pin, ...]:
        """The direct session's pins, with the keys the Manager sets differently replaced."""
        replaced = {
            # The allowlist is open (``*``) unless the operator narrows it; the denied domains are the boundary.
            "F4": None,
            # Tool search is only a direct session's concern (its tool allowlist).
            "F9": None,
            # ``write_deny`` already holds the direct session's ``.git`` parts and shared roots (``shell_sandbox``).
            "F11": Pin("F11", ("sandbox", "filesystem", "denyWrite"), list(self.write_deny), Check.CONTAINS),
            "sandbox.autoAllowBashIfSandboxed": Pin(
                "sandbox.autoAllowBashIfSandboxed", ("sandbox", "autoAllowBashIfSandboxed"), True, Check.EQUAL),
            "sandbox.network.deniedDomains": Pin(
                "sandbox.network.deniedDomains", ("sandbox", "network", "deniedDomains"), list(self.denied_domains),
                Check.CONTAINS),
        }
        base = pins(Path(self.work_dir), allowed_domains=self.allowed_domains, read_deny=self.read_deny, write_deny=())
        found = [replaced.get(pin.item, pin) for pin in base]
        return (*(pin for pin in found if pin is not None),
                Pin("permissions.allow", ("permissions", "allow"), list(self.allow_rules), Check.ARRAY_EQUAL),
                Pin("permissions.deny", ("permissions", "deny"), list(self.deny_rules), Check.CONTAINS))

    def enforced_domains(self) -> tuple[str, ...]:
        """The denied domains the CLI's runtime list must show. It leaves out an IPv6 address written without brackets
        (measured with 2.1.333); the bracketed spelling of the same address is in the list."""
        return tuple(entry for entry in self.denied_domains
                     if entry.startswith("[") or entry.count(":") == 1)

    def settings(self) -> dict[str, Any]:
        """The ``sandbox`` and ``permissions`` objects of the launch's ``--settings``."""
        return _content(self.pins())


@dataclass(frozen=True)
class AutoLoad:
    """What one runtime loads by itself from a project directory when it starts there: instruction files (``files``)
    and configuration directories (``directories``, everything below them). ``nested``: it also loads them from
    subdirectories of the project, not only from its root."""

    runtime: str
    files: tuple[str, ...]
    directories: tuple[str, ...]
    nested: bool


# The one closed table of what a sandboxed Manager's work directory must not let a command write: names a runtime
# loads automatically (as instructions, hooks or MCP servers) the next time it starts in the directory. Everything
# else in the isolated work directory stays writable. One row per runtime adapter in ``looper/agents/runtimes``; the
# names are those the adapters and their CLIs document (``runtimes/instructions.py``, ``grok.INSTRUCTION_NAMES``,
# ``cursor_agent.INSTRUCTION_NAMES``, Codex's ``AGENTS.override.md``-then-``AGENTS.md`` order). Rows for ``acp``,
# ``pi``, ``dsh`` and ``coco`` follow the common ``AGENTS.md`` / ``CLAUDE.md`` convention and are not verified
# against a CLI, except that Coco's project configuration (which can carry hooks) is ``.trae/traecli.toml``.
AUTO_LOAD_TABLE: tuple[AutoLoad, ...] = (
    AutoLoad("claude-code", ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", ".mcp.json"), (".claude",), True),
    AutoLoad("codex", ("AGENTS.override.md", "AGENTS.md", "CLAUDE.md"), (".codex",), True),
    AutoLoad("omp", ("AGENTS.md", "CLAUDE.md", ".mcp.json"), (".omp",), True),
    AutoLoad("grok", ("Agents.md", "Claude.md", "CLAUDE.md", "CLAUDE.local.md", "AGENT.md", "AGENTS.md", ".mcp.json"),
             (".grok",), True),
    AutoLoad("cursor-agent", ("AGENTS.md", "CLAUDE.md", "CLAUDE.local.md", ".mcp.json"), (".cursor",), True),
    AutoLoad("pi", ("AGENTS.md", "CLAUDE.md"), (".pi",), True),
    AutoLoad("dsh", ("AGENTS.md", "CLAUDE.md", ".mcp.json"), (".dsh",), True),
    AutoLoad("coco", ("AGENTS.md", "CLAUDE.md"), (".coco", ".trae"), True),
    AutoLoad("acp", ("AGENTS.md", "CLAUDE.md"), (), True),
    AutoLoad("agy", ("AGENTS.md",), (".agents",), True),
)
# Names derived from the table, in table order without repeats.
INSTRUCTION_FILES: tuple[str, ...] = tuple(dict.fromkeys(name for row in AUTO_LOAD_TABLE for name in row.files))
AUTO_LOAD_DIRECTORIES: tuple[str, ...] = tuple(dict.fromkeys(name for row in AUTO_LOAD_TABLE for name in row.directories))
NESTED_FILES: tuple[str, ...] = tuple(dict.fromkeys(
    name for row in AUTO_LOAD_TABLE if row.nested for name in row.files))
NESTED_DIRECTORIES: tuple[str, ...] = tuple(dict.fromkeys(
    name for row in AUTO_LOAD_TABLE if row.nested for name in row.directories))


# Names a sandboxed command must not create at the work directory's root (see ``shell_sandbox``).
WORK_DIR_ROOT_NAMES: tuple[str, ...] = (".git", ".venv")


def installation_paths() -> tuple[str, ...]:
    """What the running service loads on its next start, from the running interpreter: its environment prefix and the
    Looper package directory, each as written and as a real path. Wherever they are, a sandboxed command must not
    write them: a changed ``.pth`` file or module runs outside the sandbox."""
    package_init = __import__("looper").__file__
    found: dict[str, None] = {}
    for path in (sys.prefix, os.path.dirname(package_init)):
        found[os.path.abspath(path)] = None
        found[os.path.realpath(path)] = None
    return tuple(found)


def shell_sandbox(work_dir: Path, *, environments: Sequence[Mapping[str, str]], runtime_root: Path,
                  config_file: Path | None, service: tuple[str, int], allowed_domains: Sequence[str],
                  mcp_rules: Sequence[str], installation: Sequence[str] | None = None,
                  checkout: str | None = None, vault_url: str | None = None,
                  vault_admin_url: str | None = None, vault_token_file: str | None = None) -> ShellSandbox:
    """The sandbox of a Manager launch in ``work_dir``. ``environments``: the CLI's first, then any other whose home
    or client file must be protected too (the server's). ``service``: the address Looper's server published.
    ``installation`` (default: the running interpreter's environment and Looper package) and ``checkout`` (the
    directory above the package) are what the service loads on its next start. ``vault_url``: the obs-srv address of
    the knowledge vault, when that is its backend (denied like the service port); ``vault_admin_url``: its admin
    address, when the setting names one (denied the same way; none is guessed); ``vault_token_file``: the token file
    the setting names (denied for reading, as the real path and as written).
    Blocking (resolves paths)."""
    real = os.path.realpath(work_dir)
    read_deny = tuple(dict.fromkeys((
        *(path for environment in environments for path in read_deny_paths(environment, runtime_root, config_file)),
        *client_deny_paths(environments, work_dir),
        *((os.path.realpath(vault_token_file), vault_token_file) if vault_token_file else ()))))
    homes = dict.fromkeys(spelling for environment in environments
                          for home in (str(environment.get("HOME") or Path.home()),)
                          for spelling in (home, os.path.realpath(home)))
    work = tuple(dict.fromkeys((os.path.abspath(work_dir), real)))
    configs = dict.fromkeys(spelling for environment in environments
                            if (custom := environment.get("CLAUDE_CONFIG_DIR"))
                            for spelling in (os.path.abspath(os.path.expanduser(custom)),
                                             os.path.realpath(os.path.expanduser(custom))))
    startup = [f"{home}/{name}" for home in homes for name in SHELL_STARTUP_FILES]
    instructions = [f"{directory}/{name}" for directory in work for name in (*INSTRUCTION_FILES, *AUTO_LOAD_DIRECTORIES)]
    # The same names in subdirectories (a glob: ``**`` also matches none), for the commands' ``denyWrite`` and the
    # Edit/Write rules alike.
    nested = [f"{directory}/**/{name}" for directory in work for name in (*NESTED_FILES, *NESTED_DIRECTORIES)]
    code = tuple(dict.fromkeys(installation_paths() if installation is None else installation))
    if installation is None:
        checkout = os.path.dirname(os.path.dirname(os.path.abspath(__import__("looper").__file__)))
    # The ``.git`` parts of the working directory's repository and of the checkout the service runs from.
    repositories = dict.fromkeys((*work, *((os.path.realpath(checkout),) if checkout else ())))
    git = [part for repository in repositories for part in git_deny_write(Path(repository))]
    # The isolation precondition refuses a work directory holding its own ``.git`` or ``.venv``: a command must not
    # create one either, or the Manager's next turn is refused until someone deletes it by hand.
    roots = [f"{directory}/{name}" for directory in work for name in WORK_DIR_ROOT_NAMES]
    shared = [path for environment in environments for path in shared_write_roots(environment)]
    settings_dirs = [*(f"{home}/.claude" for home in homes), *configs]
    write_deny = tuple(dict.fromkeys((
        *(f"{directory}/.claude" for directory in work), *startup, *instructions, *nested, *code, *git, *roots, *shared,
        *(f"{directory}/{name}" for directory in settings_dirs for name in ("settings.json", "settings.local.json")),
        *read_deny)))
    edit_patterns = (
        *(f"/{directory}/{pattern}" for directory in work for pattern in (".claude/**", "**/.claude/**")),
        *(f"/{pattern}" for pattern in nested),
        *(f"/{pattern}/**" for pattern in nested),
        *(f"/{path}" for path in startup),
        *(f"/{directory}/settings*.json" for directory in settings_dirs))
    deny_rules = tuple(dict.fromkeys((
        *(rule for path in read_deny for rule in _path_rules("Read", path)),
        *(rule for path in read_deny for rule in _path_rules("Edit", path)),
        *(rule for path in (*instructions, *code, *git, *roots) for rule in _path_rules("Edit", path)),
        *(rule for path in (*instructions, *code, *git, *roots) for rule in _path_rules("Write", path)),
        *(f"{tool}({pattern})" for pattern in edit_patterns for tool in ("Edit", "Write")))))
    return ShellSandbox(
        work_dir=real, read_deny=read_deny, write_deny=write_deny,
        allowed_domains=tuple(allowed_domains), denied_domains=tuple(dict.fromkeys((
            *service_denied_domains(*service), *vault_denied_domains(vault_url), *vault_denied_domains(vault_admin_url)))),
        allow_rules=tuple(dict.fromkeys((*SHELL_ALLOWED_TOOLS, *sorted(mcp_rules)))), deny_rules=deny_rules)
