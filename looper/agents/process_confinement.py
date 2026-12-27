"""Process confinement policy and profile builder.

The global mode defaults to off. Worker and Reviewer subprocess launchers
apply the plan for an enforced, non-exempt request.
"""

from __future__ import annotations

import errno
import inspect
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import urllib.parse
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from .runtimes.channel import RunStartError

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
MODE_KEY = "process_confinement.mode"
PROFILE_TEMPLATE_VERSION = 1
APPLIED_TO_LAUNCHES = True
LINUX_TCP_LIMIT = "TCP database ports are not blocked by the kernel"
_DEFAULT_PORT = 5432
_SOCKET_DIRS = ("/tmp", "/private/tmp", "/var/run/postgresql", "/private/var/run/postgresql")
_SUCCESS_CACHE: dict[tuple, bool] = {}


class ConfinementMode(str, Enum):
    ENFORCED = "enforced"
    OFF = "off"


# The only default. A missing system_settings row uses this value.
DEFAULT_MODE: ConfinementMode = ConfinementMode.OFF


class ConfinementReason(str, Enum):
    OK = "OK"
    EXEMPT = "EXEMPT"
    SANDBOX_UNAVAILABLE = "SANDBOX_UNAVAILABLE"
    PREFLIGHT_FAILED = "PREFLIGHT_FAILED"
    CONFIG_UNRESOLVABLE = "CONFIG_UNRESOLVABLE"
    PATH_OVERLAP_REFUSED = "PATH_OVERLAP_REFUSED"
    POLICY_UNREADABLE = "POLICY_UNREADABLE"
    CONFINEMENT_CONFLICT = "CONFINEMENT_CONFLICT"
    RUNNER_HANDSHAKE_MISMATCH = "RUNNER_HANDSHAKE_MISMATCH"


class KeychainPolicy(str, Enum):
    OAUTH_RUNTIMES_ONLY = "oauth_runtimes_only"


class LinuxStrategy(str, Enum):
    BWRAP_FILESYSTEM = "bwrap_filesystem"


class DockerSocketPolicy(str, Enum):
    REFUSE = "refuse"


class WorkDirOverlapPolicy(str, Enum):
    REFUSE = "refuse"


@dataclass(frozen=True)
class DevCredentialPolicy:
    """Whether a role keeps developer-tool credentials. High-risk personal credentials stay denied."""

    worker_keeps_dev_tools: bool
    reviewer_keeps_dev_tools: bool


KEYCHAIN_POLICY = KeychainPolicy.OAUTH_RUNTIMES_ONLY
DEV_CREDENTIAL_POLICY = DevCredentialPolicy(worker_keeps_dev_tools=True, reviewer_keeps_dev_tools=False)
LINUX_STRATEGY = LinuxStrategy.BWRAP_FILESYSTEM
DOCKER_SOCKET_POLICY = DockerSocketPolicy.REFUSE
WORK_DIR_OVERLAP_POLICY = WorkDirOverlapPolicy.REFUSE
# Keychain access when KEYCHAIN_POLICY is oauth runtimes only.
OAUTH_KEYCHAIN_AUTHS = frozenset({"claude-subscription", "cursor-login", "agy-login"})
# Relative to the home directory. Workers keep these when the dev-credential policy says so.
WORKER_DEV_CREDENTIALS = (
    ".config/gh", ".ssh", ".netrc", ".git-credentials", ".npmrc", ".pypirc", ".cargo/credentials.toml",
)
HIGH_RISK_CREDENTIALS = (
    ".aws", ".azure", ".config/gcloud", ".kube", ".gnupg", ".terraform.d", ".fly", ".config/op",
    ".config/bitwarden", ".vault-token", ".sentryclirc", ".pulumi", ".docker",
    ".bash_history", ".zsh_history", ".python_history",
    "Library/Cookies", "Library/Safari", "Library/Application Support/Google/Chrome",
)
AI_CREDENTIAL_DIRS = (
    ".claude", ".codex", ".grok", ".coco", ".cursor", ".gemini", ".config/cursor", ".copilot",
    ".codeium", ".continue", "Library/Application Support/Claude", "Library/Application Support/Cursor",
)
# Re-allowed after the cross-runtime deny, for that auth only. A login file is allowed separately, by its real path.
RUNTIME_ALLOW_DIRS = {
    "claude-subscription": (".claude",),
    "claude-api-key": (".claude",),
    "agy-login": (".gemini/antigravity",),
}
RUNTIME_ALLOW_FILES = {
    "claude-subscription": (".claude.json",),
    "claude-api-key": (".claude.json",),
    "agy-login": (
        ".gemini/antigravity-unified-session",
        ".gemini/antigravity-cli/antigravity-oauth-token",
        ".gemini/antigravity-cli/antigravity-oauth-token-unified",
        ".gemini/antigravity-cli/antigravity-oauth-token-unified-session",
        ".gemini/antigravity-cli/installation_id",
    ),
}
_PROCESS_RULES = (
    "(deny process-info*)",
    "(allow process-info* (target same-sandbox))",
    "(allow mach-priv-task-port (target same-sandbox))",
    '(deny sysctl-read (sysctl-name-prefix "kern.procargs"))',
    "(deny job-creation)",
)


class ConfinementError(RunStartError):
    """The host policy cannot be applied. Callers must not start the process unsandboxed."""

    def __init__(self, reason: ConfinementReason, detail: str = ""):
        self.reason = reason
        self.detail = detail
        super().__init__(detail or reason.value)


@dataclass(frozen=True)
class ConfinementRequest:
    mode: ConfinementMode
    runtime_root: Path
    work_dir: Path
    home: Path
    role: str = "worker"
    runtime_type: str = ""
    auth: str | None = None
    exempt: bool = False
    database_url: str | None = None
    ops_path: Path | None = None
    prompt_file: Path | None = None
    claude_settings_file: Path | None = None
    mcp_config: Path | None = None
    read_dirs: tuple[Path, ...] = ()
    runtime_home: Path | None = None
    login_file: Path | None = None
    vault_token_file: Path | None = None
    vault_admin_port: int | None = None
    looper_http_port: int | None = None
    client_file: Path | None = None
    xdg_config_home: Path | None = None
    broker_active: bool = False
    dotenv_path: Path | None = None
    shell_sandbox: bool = False
    docker_host: str | None = None
    runtime_homes: tuple[Path, ...] = ()
    library_read_dirs: tuple[Path, ...] = ()
    extra_read_files: tuple[Path, ...] = ()
    extra_denials: tuple[Path, ...] = ()
    auth_read_files: tuple[Path, ...] = ()


@dataclass(frozen=True)
class ConfinementPlan:
    reason: ConfinementReason
    applied: bool
    mechanism: str
    profile: str = ""
    bwrap_args: tuple[str, ...] = ()
    detail: str = ""
    tcp_ports: tuple[int, ...] = ()
    unix_sockets: tuple[str, ...] = ()
    launcher: str = ""


@dataclass(frozen=True)
class _Rules:
    reason: ConfinementReason
    detail: str = ""
    runtime_root: str = ""
    tcp_ports: tuple[int, ...] = ()
    unix_sockets: tuple[str, ...] = ()
    read_denies: tuple[str, ...] = ()
    write_denies: tuple[str, ...] = ()
    read_allows: tuple[str, ...] = ()
    write_allows: tuple[str, ...] = ()
    literal_reads: tuple[str, ...] = ()
    exception_reads: tuple[str, ...] = ()
    exception_literals: tuple[str, ...] = ()


def _q(path: str) -> str:
    return json.dumps(path, ensure_ascii=False)


def _real(path: Path | str) -> str:
    return os.path.realpath(path)


def _within(parent: str, child: str) -> bool:
    parent = os.path.normpath(parent)
    child = os.path.normpath(child)
    return child == parent or child.startswith(parent + os.sep)


def _port(value: object) -> int:
    text = str(value).strip()
    if not text.isdigit():
        raise ConfinementError(ConfinementReason.CONFIG_UNRESOLVABLE, "database port is not a number")
    port = int(text)
    if port < 1 or port > 65535:
        raise ConfinementError(ConfinementReason.CONFIG_UNRESOLVABLE, "database port is out of range")
    return port


def _split_hosts(text: str) -> list[str]:
    """Split a host list. Empty positions are kept: libpq treats each one as the default socket host."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    for char in text:
        if char == "[":
            depth += 1
        elif char == "]":
            depth = max(0, depth - 1)
        if char == "," and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(char)
    parts.append("".join(buf).strip())
    return parts


def _port_list(value: str) -> list[int]:
    """Ports in a comma-separated list. An empty item is the client's default port."""
    parts = [part.strip() for part in value.split(",")]
    if not parts:
        raise ConfinementError(ConfinementReason.CONFIG_UNRESOLVABLE, "database port is empty")
    return [_DEFAULT_PORT if part == "" else _port(part) for part in parts]


def _optional_endpoint(piece: str) -> tuple[str, int | None]:
    """One URI host item. A missing port stays unset so a later list can fill it."""
    piece = urllib.parse.unquote(piece).strip()
    if piece == "" or piece == "::1":
        return piece, None
    if piece.startswith("["):
        end = piece.find("]")
        if end < 0:
            raise ConfinementError(ConfinementReason.CONFIG_UNRESOLVABLE, "database host is not a valid address")
        host = piece[1:end]
        rest = piece[end + 1:]
        if not rest or rest == ":":
            return host, None
        if rest.startswith(":") and rest.count(":") == 1:
            return host, _port(rest[1:])
        raise ConfinementError(ConfinementReason.CONFIG_UNRESOLVABLE, "database host is not a valid address")
    if piece.startswith("/"):
        if piece.count(":") == 1:
            host, raw = piece.rsplit(":", 1)
            return host, (_port(raw) if raw else None)
        if ":" not in piece:
            return piece, None
        raise ConfinementError(ConfinementReason.CONFIG_UNRESOLVABLE, "database host is not a valid address")
    if piece.count(":") > 1:
        raise ConfinementError(ConfinementReason.CONFIG_UNRESOLVABLE, "database host is not a valid address")
    if ":" in piece:
        host, raw = piece.rsplit(":", 1)
        return host, (_port(raw) if raw else None)
    return piece, None


def _finalize_endpoints(hosts: list[str], ports: list[int | None]) -> list[tuple[str, int]]:
    """Pair hosts with ports. One port applies to every host; otherwise the lists must match."""
    if not hosts:
        raise ConfinementError(ConfinementReason.CONFIG_UNRESOLVABLE, "database URL has no host")
    if len(ports) == 1:
        port = _DEFAULT_PORT if ports[0] is None else ports[0]
        return [(host, port) for host in hosts]
    if len(ports) != len(hosts):
        raise ConfinementError(ConfinementReason.CONFIG_UNRESOLVABLE, "database hosts and ports do not match")
    return [(host, _DEFAULT_PORT if port is None else port) for host, port in zip(hosts, ports, strict=True)]


def _local_host(host: str) -> bool:
    folded = host.strip().lower()
    return (folded in ("", "localhost", "::1") or folded.startswith("127.") or folded.startswith("/"))


def _socket_dirs(host: str) -> tuple[str, ...]:
    if host.startswith("/"):
        return (_real(host),)
    return _SOCKET_DIRS


def _classify(endpoints: Sequence[tuple[str, int]]) -> tuple[tuple[int, ...], tuple[str, ...]]:
    if not endpoints:
        raise ConfinementError(ConfinementReason.CONFIG_UNRESOLVABLE, "database URL has no host")
    ports: list[int] = []
    sockets: list[str] = []
    for host, port in endpoints:
        if port not in ports:
            ports.append(port)
        if _local_host(host):
            for directory in _socket_dirs(host):
                sockets.append(os.path.join(directory, f".s.PGSQL.{port}"))
    return tuple(ports), tuple(sockets)


def _keyword_map(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for part in text.split():
        if "=" not in part:
            raise ConfinementError(ConfinementReason.CONFIG_UNRESOLVABLE, "database URL is not a connection string")
        key, value = part.split("=", 1)
        values[key.strip().lower()] = value.strip().strip("'\"")
    return values


def parse_database_endpoints(dsn: str) -> tuple[tuple[int, ...], tuple[str, ...]]:
    """TCP ports and PostgreSQL unix-socket paths a connection string can reach.

    Raises ``ConfinementError`` with ``CONFIG_UNRESOLVABLE`` when a port is missing,
    not a number, or outside 1–65535.
    """
    if not isinstance(dsn, str) or not dsn.strip():
        raise ConfinementError(ConfinementReason.CONFIG_UNRESOLVABLE, "database URL is empty")
    text = dsn.strip()
    if "://" in text:
        scheme, rest = text.split("://", 1)
        if scheme not in ("postgresql", "postgres"):
            raise ConfinementError(ConfinementReason.CONFIG_UNRESOLVABLE, "database URL scheme is not PostgreSQL")
        net, _, query = rest.partition("?")
        params = urllib.parse.parse_qs(query, keep_blank_values=True)
        authority = net.split("/", 1)[0]
        if "@" in authority:
            authority = authority.rsplit("@", 1)[1]
        parsed = [_optional_endpoint(piece) for piece in _split_hosts(authority)]
        hosts = [host for host, _item in parsed]
        ports: list[int | None] = [item for _host, item in parsed]
        host_values = params.get("host") or []
        port_values = params.get("port") or []
        # libpq stores the authority host and port as separate keywords, then
        # applies each query key on its own. A host query must not drop the
        # authority port, and a port query must not drop the authority hosts.
        if host_values:
            hosts = [urllib.parse.unquote(piece).strip() for piece in _split_hosts(host_values[-1])]
        if port_values:
            ports = _port_list(port_values[-1])
        return _classify(_finalize_endpoints(hosts, ports))
    words = _keyword_map(text)
    hosts = _split_hosts(words.get("host", ""))
    ports = _port_list(words.get("port", str(_DEFAULT_PORT)))
    return _classify(_finalize_endpoints(hosts, ports))


def runtime_root_read_denies(root: str) -> tuple[str, ...]:
    """Deny reading the whole runtime root. A later allow names only this run's paths."""
    return (f"(deny file-read* (subpath {_q(root)}))",)


def runtime_root_write_denies(root: str) -> tuple[str, ...]:
    return (f"(deny file-write* (subpath {_q(root)}))",)


def database_tcp_denies(ports: Iterable[int]) -> tuple[str, ...]:
    """Deny outbound TCP to the database port on every address, not only localhost."""
    return tuple(f'(deny network-outbound (remote tcp "*:{port}"))' for port in ports)


def unix_socket_denies(paths: Iterable[str]) -> tuple[str, ...]:
    """Deny outbound connections to PostgreSQL and container sockets."""
    return tuple(
        f"(deny network-outbound (remote unix-socket (literal {_q(path)})))" for path in paths)


def current_mechanism() -> str:
    if sys.platform == "darwin":
        return "macos-seatbelt"
    if sys.platform.startswith("linux"):
        return "linux-bwrap-fs" if LINUX_STRATEGY is LinuxStrategy.BWRAP_FILESYSTEM else "unsupported"
    return "unsupported"


def mechanism_available(mechanism: str | None = None) -> bool:
    mechanism = mechanism or current_mechanism()
    if mechanism == "macos-seatbelt":
        return os.access(SANDBOX_EXEC, os.X_OK)
    if mechanism == "linux-bwrap-fs":
        return shutil.which("bwrap") is not None
    return False


def _keeps_dev_credentials(role: str) -> bool:
    if role == "reviewer":
        return DEV_CREDENTIAL_POLICY.reviewer_keeps_dev_tools
    return DEV_CREDENTIAL_POLICY.worker_keeps_dev_tools


def _spellings(path: str, cache: dict[str, tuple[str, ...]]) -> tuple[str, ...]:
    """Absolute, resolved, and platform alias spellings. macOS matches /tmp and /var literally."""
    key = os.path.abspath(path)
    cached = cache.get(key)
    if cached is not None:
        return cached
    found = {os.path.normpath(key)}
    try:
        found.add(os.path.normpath(os.path.realpath(key)))
    except OSError:
        pass
    pairs = (("/tmp", "/private/tmp"), ("/var", "/private/var"), ("/etc", "/private/etc"))
    extra: set[str] = set()
    for item in found:
        for left, right in pairs:
            if item == left or item.startswith(left + os.sep):
                extra.add(right + item[len(left):])
            elif item == right or item.startswith(right + os.sep):
                extra.add(left + item[len(right):])
    result = tuple(dict.fromkeys(os.path.normpath(item) for item in (*found, *extra)))
    cache[key] = result
    return result


def _contains(parent: str, child: str, cache: dict[str, tuple[str, ...]]) -> bool:
    return any(_within(outer, inner) for outer in _spellings(parent, cache) for inner in _spellings(child, cache))


def _same_path(left: str, right: str, cache: dict[str, tuple[str, ...]]) -> bool:
    return bool(set(_spellings(left, cache)) & set(_spellings(right, cache)))


def _under_exception(allow: str, exceptions: Sequence[str], cache: dict[str, tuple[str, ...]]) -> bool:
    return any(_contains(exc, allow, cache) for exc in exceptions)


def _reopens(allow: str, protected: Sequence[str], exceptions: Sequence[str],
             cache: dict[str, tuple[str, ...]]) -> bool:
    """True when an allow equals or covers a protected path, or sits inside one without a narrow hole."""
    for secret in protected:
        if _contains(allow, secret, cache):
            return True
    for secret in protected:
        if _contains(secret, allow, cache) and not _same_path(secret, allow, cache):
            if not _under_exception(allow, exceptions, cache):
                return True
    return False


def _docker_host_path(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text.startswith("unix://"):
        return None
    path = text[len("unix://"):]
    return path if path.startswith("/") else None


def _docker_sockets(home: Path, docker_host: str | None, cache: dict[str, tuple[str, ...]]) -> tuple[str, ...]:
    if DOCKER_SOCKET_POLICY is not DockerSocketPolicy.REFUSE:
        return ()
    names = [
        "/var/run/docker.sock", "/private/var/run/docker.sock", "/run/docker.sock",
        str(home / ".docker" / "run" / "docker.sock"),
        str(home / ".orbstack" / "run" / "docker.sock"),
        str(home / ".colima" / "default" / "docker.sock"),
        str(home / ".lima" / "default" / "sock" / "docker.sock"),
    ]
    colima = home / ".colima"
    if colima.is_dir():
        names.extend(str(path) for path in colima.glob("*/docker.sock"))
    lima = home / ".lima"
    if lima.is_dir():
        names.extend(str(path) for path in lima.glob("*/sock/docker.sock"))
    custom = _docker_host_path(docker_host)
    if custom:
        names.append(custom)
    spelled: list[str] = []
    for name in names:
        spelled.extend(_spellings(name, cache))
    return tuple(dict.fromkeys(spelled))


def _looks_like_file(path: str) -> bool:
    name = os.path.basename(path)
    return (name in {".netrc", ".git-credentials", ".npmrc", ".pypirc", ".vault-token", ".sentryclirc",
                     ".bash_history", ".zsh_history", ".python_history", ".claude.json", "credentials.toml",
                     "credentials.json"}
            or name.endswith(".sock") or ".s.PGSQL." in name or name.endswith(".json") or name.endswith(".toml"))


def _verified_launcher(mechanism: str) -> str:
    """Absolute sandbox tool checked now. ``wrap`` must not search PATH again."""
    if mechanism == "macos-seatbelt":
        return SANDBOX_EXEC if os.path.isabs(SANDBOX_EXEC) and os.access(SANDBOX_EXEC, os.X_OK) else ""
    if mechanism == "linux-bwrap-fs":
        found = shutil.which("bwrap")
        if not found:
            return ""
        resolved = os.path.realpath(found)
        if os.path.isabs(resolved) and os.access(resolved, os.X_OK):
            return resolved
    return ""


def _seed(path: Path | str) -> str:
    return os.path.normpath(os.fspath(path))


def _expand(paths: Iterable[str], cache: dict[str, tuple[str, ...]]) -> tuple[str, ...]:
    spelled: list[str] = []
    for path in paths:
        spelled.extend(_spellings(path, cache))
    return tuple(dict.fromkeys(spelled))


# Directories under the runtime root that one run may use. Anything else inside
# that tree stays denied, including an ancestor allow and a file allow.
_PER_RUN_WORK_PREFIXES = (
    "worktrees/",
    "task-worktrees/",
    ".local/consults/",
    ".local/explorers/",
    ".local/verification/",
)
_PER_RUN_HOME_RUNTIMES = frozenset({"codex", "grok", "coco", "cursor", "cursor-agent", "agy", "omp", "pi", "dsh"})


def _has_dotdot(path: str) -> bool:
    return ".." in Path(path).parts


def _runtime_rel(path: str, runtime: str) -> str | None:
    """Relative path inside the runtime root, ``""`` at the root, or None when outside."""
    try:
        real_runtime = os.path.realpath(runtime)
        real_path = os.path.realpath(path)
    except OSError:
        return ""
    if real_path == real_runtime:
        return ""
    if _within(real_runtime, real_path):
        return os.path.relpath(real_path, real_runtime)
    return None


def _is_per_run_work_dir(rel: str) -> bool:
    return any(rel.startswith(prefix) for prefix in _PER_RUN_WORK_PREFIXES)


def _is_per_run_file(rel: str, directory: str) -> bool:
    parent, name = os.path.split(rel)
    return bool(name) and name not in (".", "..") and parent == directory


def _directory_target(path: str) -> bool | None:
    """Whether the resolved path is a directory.

    False when it is not a directory, including when the target is not there.
    None when the target cannot be classified: permission, a symlink loop, or
    another stat error. Callers refuse None instead of treating it as a file.
    """
    try:
        resolved = os.path.realpath(path, strict=True)
    except FileNotFoundError:
        return False
    except NotADirectoryError:
        return False
    except OSError:
        return None
    try:
        info = os.stat(resolved)
    except FileNotFoundError:
        return False
    except NotADirectoryError:
        return False
    except OSError:
        return None
    return stat.S_ISDIR(info.st_mode)


def _is_per_run_home(rel: str) -> bool:
    parts = [part for part in rel.split("/") if part not in ("", ".", "..")]
    if len(parts) >= 4 and parts[0] == ".local":
        if parts[1] in ("omp", "pi") and parts[2] == "homes":
            return True
        if parts[1:3] == ["pi", "sessions"]:
            return True
    if (len(parts) >= 4 and parts[0] == ".local" and parts[1] in _PER_RUN_HOME_RUNTIMES
            and parts[2] == "runs"):
        return True
    if (len(parts) >= 5 and parts[0] == ".local" and parts[1] in _PER_RUN_HOME_RUNTIMES
            and parts[2] == "run-sessions"):
        return True
    if (len(parts) >= 3 and parts[0] == ".local" and parts[1] in _PER_RUN_HOME_RUNTIMES
            and parts[2] == "shell-home"):
        return True
    if (len(parts) >= 5 and parts[0] == "runners" and parts[1].startswith("dsh-")
            and len(parts[1]) > 4 and parts[2] == "sessions" and parts[-1] == "home"):
        return True
    # This session only: dsh-sdk/sessions/<id>, not the sessions parent or another tree.
    return len(parts) >= 3 and parts[0] == "dsh-sdk" and parts[1] == "sessions"


def _symlink_inside_escapes(path: str, runtime: str, also_allowed: Sequence[str] = ()) -> bool:
    """True when a symlink inside ``path`` resolves into the runtime root outside ``path``."""
    try:
        real_dir = os.path.realpath(path)
        real_runtime = os.path.realpath(runtime)
    except OSError:
        return True
    if not os.path.isdir(real_dir):
        return False
    try:
        walked = os.walk(real_dir, followlinks=False)
    except OSError:
        return True
    for dirpath, dirnames, filenames in walked:
        for name in (*dirnames, *filenames):
            item = os.path.join(dirpath, name)
            if not os.path.islink(item):
                continue
            try:
                target = os.path.realpath(item)
            except OSError:
                return True
            inside_runtime = target == real_runtime or _within(real_runtime, target)
            inside_grant = target == real_dir or _within(real_dir, target)
            if inside_runtime and not inside_grant and not any(
                    target == other or _within(other, target) for other in also_allowed):
                return True
    return False


def _named_grant_problem(path: str, runtime: str, kind: str) -> str | None:
    """None when ``path`` is a per-run grant that can be rendered. Otherwise a refusal detail.

    The path is resolved before rendering. ``..`` and a symlink that leaves the grant
    for another part of the runtime root are refused. A named single-file field
    (prompt, Claude settings, mcp) refuses a directory, including one reached by a symlink.
    The same field refuses a target whose type cannot be classified. A target that
    is not there stays a shape check, not a classification failure.
    """
    if kind in ("prompt", "claude_settings", "mcp", "launch_file"):
        directory = _directory_target(path)
        if directory is None:
            return "a single-file grant cannot be classified"
        if directory:
            return "a single-file grant is a directory"
    if _has_dotdot(path):
        return "a per-run path contains .."
    rel = _runtime_rel(path, runtime)
    if rel is None:
        try:
            real_path = os.path.realpath(path)
            real_runtime = os.path.realpath(runtime)
        except OSError:
            return "a per-run path cannot be resolved"
        if real_path == real_runtime or _within(real_path, real_runtime) or _within(real_runtime, real_path):
            return "a per-run path resolves into the runtime root"
        return None
    if kind == "work":
        accepted = _is_per_run_work_dir(rel)
    elif kind == "prompt":
        accepted = _is_per_run_file(rel, ".local/prompts")
    elif kind == "claude_settings":
        accepted = _is_per_run_file(rel, ".local/prompts/claude-settings")
    elif kind == "mcp":
        accepted = _is_per_run_file(rel, ".local/mcp")
    elif kind == "runtime_home":
        accepted = _is_per_run_home(rel)
    elif kind == "launch_file":
        accepted = (rel == ".local/cursor-agent/ttadk-bin/agent"
                    or any(_is_per_run_file(rel, directory) for directory in (
                        ".local/outbound-hook", ".local/codex/instructions",
                        ".local/coco/instructions", ".local/dsh/acp/patches",
                    )))
    elif kind == "library":
        parts = rel.split("/")
        accepted = (len(parts) >= 3 and parts[:2] == [".local", "library"]
                    and len(parts[2]) == 64 and all(char in "0123456789abcdef" for char in parts[2]))
    else:
        accepted = False
    if not accepted:
        return "an allow is inside the runtime root and is not a per-run path"
    if kind in ("work", "runtime_home") and _symlink_inside_escapes(path, runtime):
        return "a symlink inside the per-run directory points into the runtime root"
    return None


def _ordinary_read_hits_runtime(path: str, runtime: str, cache: dict[str, tuple[str, ...]]) -> bool:
    """True when a read allow is the runtime root, an ancestor of it, or anything inside it."""
    if _same_path(path, runtime, cache) or _contains(path, runtime, cache) or _contains(runtime, path, cache):
        return True
    try:
        real_path = os.path.realpath(path)
        real_runtime = os.path.realpath(runtime)
    except OSError:
        return True
    return real_path == real_runtime or _within(real_path, real_runtime) or _within(real_runtime, real_path)


def _rules(request: ConfinementRequest) -> _Rules:
    cache: dict[str, tuple[str, ...]] = {}
    runtime = _real(request.runtime_root)
    home = _seed(request.home)
    work = _seed(request.work_dir)
    ops = _seed(request.ops_path or (request.runtime_root / "ops"))
    auth = request.auth or ""
    # When the Host Credential Broker is active, OAuth credentials stay on the host
    # and the child process no longer needs Keychain or OAuth credential file holes.
    oauth_keychain = (
        not request.broker_active
        and KEYCHAIN_POLICY is KeychainPolicy.OAUTH_RUNTIMES_ONLY
        and auth in OAUTH_KEYCHAIN_AUTHS
    )
    holes = set() if request.broker_active else set(RUNTIME_ALLOW_DIRS.get(auth, ()))
    if oauth_keychain:
        holes.add("Library/Keychains")
    protected: list[str] = [ops]
    read_only: list[str] = []
    parent = os.path.dirname(ops)
    if (Path(parent).name == "ops" and not _contains(runtime, ops, cache)
            and not (_contains(parent, home, cache) or _contains(parent, work, cache))):
        protected.append(parent)
    for relative in (".looper", ".loopx"):
        path = _seed(Path(home) / relative)
        if relative == ".looper" and _same_path(path, runtime, cache):
            continue
        protected.append(path)
    if request.dotenv_path is not None and not _contains(work, _seed(request.dotenv_path), cache):
        read_only.append(_seed(request.dotenv_path))
    relatives = [item for item in (*HIGH_RISK_CREDENTIALS, *AI_CREDENTIAL_DIRS) if item not in holes]
    if not _keeps_dev_credentials(request.role):
        relatives.extend(WORKER_DEV_CREDENTIALS)
    protected.extend(_seed(Path(home) / relative) for relative in relatives)
    protected.append(_seed(Path(home) / ".config" / "looper"))
    protected.append(_seed(Path(home) / ".config" / "obs-cli"))
    if request.xdg_config_home is not None:
        protected.append(_seed(Path(request.xdg_config_home) / "looper"))
        protected.append(_seed(Path(request.xdg_config_home) / "obs-cli"))
    if KEYCHAIN_POLICY is KeychainPolicy.OAUTH_RUNTIMES_ONLY and not oauth_keychain:
        protected.append(_seed(Path(home) / "Library" / "Keychains"))
    if request.client_file is not None:
        protected.append(_seed(request.client_file))
    if request.vault_token_file is not None:
        protected.append(_seed(request.vault_token_file))
    protected.extend(_seed(path) for path in request.extra_denials)
    auth_files = [_seed(path) for path in request.auth_read_files]
    if not request.broker_active:
        if request.login_file is not None:
            auth_files.append(_seed(request.login_file))
        auth_files.extend(_seed(Path(home) / relative) for relative in RUNTIME_ALLOW_FILES.get(auth, ()))
    auth_dirs = [] if request.broker_active else [_seed(Path(home) / relative) for relative in RUNTIME_ALLOW_DIRS.get(auth, ())]
    if oauth_keychain:
        auth_dirs.append(_seed(Path(home) / "Library" / "Keychains"))
    exceptions = (*auth_dirs, *auth_files)
    runtime_homes = tuple(_seed(path) for path in (request.runtime_home, *request.runtime_homes)
                          if path is not None)
    read_dirs = [_seed(path) for path in (*request.read_dirs, *request.library_read_dirs)]
    library_dirs = tuple(_real(path) for path in request.library_read_dirs)
    literal_reads = [_seed(path) for path in
                     (request.prompt_file, request.claude_settings_file, request.mcp_config, *request.extra_read_files)
                     if path is not None]
    allows = (*runtime_homes, *read_dirs, *literal_reads, *exceptions)

    def overlap(extra: Sequence[str] = ()) -> str | None:
        if WORK_DIR_OVERLAP_POLICY is not WorkDirOverlapPolicy.REFUSE:
            return None
        # Ordinary read allows are checked against the whole runtime-root deny tree,
        # not only the listed credential entries. Named per-run paths are the exception.
        grant = _named_grant_problem(os.fspath(request.work_dir), runtime, "work")
        if grant:
            return grant
        for path in request.read_dirs:
            if _ordinary_read_hits_runtime(os.fspath(path), runtime, cache):
                return "an allow reopens the runtime root"
        for path, kind in (
            (request.prompt_file, "prompt"),
            (request.claude_settings_file, "claude_settings"),
            (request.mcp_config, "mcp"),
            *((path, "runtime_home") for path in (request.runtime_home, *request.runtime_homes)),
            *((path, "launch_file") for path in request.extra_read_files),
            *((path, "library") for path in request.library_read_dirs),
        ):
            if path is None:
                continue
            grant = _named_grant_problem(os.fspath(path), runtime, kind)
            if grant:
                return grant
        for directory in library_dirs:
            if _symlink_inside_escapes(directory, runtime, library_dirs):
                return "a library symlink points into protected runtime state"
        # Built-in auth directories, login files (the request's and the built-in ones)
        # and the Keychain exception are ordinary grants. Check each resolved path.
        for path in exceptions:
            if _ordinary_read_hits_runtime(path, runtime, cache):
                return "an allow reopens the runtime root"
        if (_same_path(work, home, cache) or _same_path(work, runtime, cache) or _contains(work, runtime, cache)
                or _contains(work, ops, cache) or _contains(ops, work, cache)):
            return "the working directory overlaps the home directory, the runtime root, or operator state"
        covered = (*protected, *read_only, *extra)
        if _reopens(work, covered, exceptions, cache):
            return "the working directory overlaps a credential path the policy denies"
        for path in allows:
            if _reopens(path, covered, exceptions, cache):
                return "an allow reopens a path the policy denies"
        for runtime_home in runtime_homes:
            if (_same_path(runtime, runtime_home, cache) or not _contains(runtime, runtime_home, cache)
                    or _contains(ops, runtime_home, cache)
                    or _contains(runtime_home, ops, cache)):
                return "the run directory overlaps operator state"
        return None

    problem = overlap()
    if problem:
        return _Rules(ConfinementReason.PATH_OVERLAP_REFUSED, problem)
    if not request.database_url:
        return _Rules(ConfinementReason.CONFIG_UNRESOLVABLE, "database URL is not configured")
    try:
        ports, sockets = parse_database_endpoints(request.database_url)
    except ConfinementError as exc:
        return _Rules(exc.reason, exc.detail)
    socket_paths = list(sockets)
    socket_paths.extend(_docker_sockets(request.home, request.docker_host, cache))
    problem = overlap(socket_paths)
    if problem:
        return _Rules(ConfinementReason.PATH_OVERLAP_REFUSED, problem)
    extra_ports = list(ports)
    if (request.vault_admin_port is not None and request.vault_admin_port != request.looper_http_port
            and request.vault_admin_port not in extra_ports):
        try:
            extra_ports.append(_port(request.vault_admin_port))
        except ConfinementError as exc:
            return _Rules(exc.reason, exc.detail)
    read_denies = list(_expand((*protected, *read_only), cache))
    write_denies = list(_expand(protected, cache))
    # A directory hole is an allow. A file hole stays a literal so it does not reopen the parent.
    write_allows = [work, *runtime_homes]
    read_allows = [*write_allows, *read_dirs, *auth_dirs]
    literal_reads.extend(auth_files)
    unix = tuple(dict.fromkeys(socket_paths))
    return _Rules(
        ConfinementReason.OK, "", runtime, tuple(extra_ports), unix,
        tuple(dict.fromkeys(read_denies)), tuple(dict.fromkeys(write_denies)),
        tuple(dict.fromkeys(_expand(read_allows, cache))), tuple(dict.fromkeys(_expand(write_allows, cache))),
        tuple(dict.fromkeys(_expand(literal_reads, cache))),
        _expand(auth_dirs, cache),
        _expand(auth_files, cache),
    )


def render_seatbelt(rules: _Rules) -> str:
    """Seatbelt text for ``rules``. The last match wins, so protected paths are denied again after allows."""
    if rules.reason is not ConfinementReason.OK:
        raise ConfinementError(rules.reason, rules.detail)
    lines = ["(version 1)", "(allow default)", *runtime_root_read_denies(rules.runtime_root),
             *runtime_root_write_denies(rules.runtime_root)]
    for path in rules.read_denies:
        lines.append(f"(deny file-read* (subpath {_q(path)}))")
    lines.append("(allow file-read-metadata (vnode-type DIRECTORY))")
    for path in rules.write_denies:
        lines.append(f"(deny file-write* (subpath {_q(path)}))")
    for path in rules.read_allows:
        lines.append(f"(allow file-read* (subpath {_q(path)}))")
    for path in rules.write_allows:
        lines.append(f"(allow file-write* (subpath {_q(path)}))")
    for path in rules.literal_reads:
        lines.append(f"(allow file-read* (literal {_q(path)}))")
    for path in rules.read_denies:
        lines.append(f"(deny file-read* (subpath {_q(path)}))")
    for path in rules.write_denies:
        lines.append(f"(deny file-write* (subpath {_q(path)}))")
    for path in rules.exception_reads:
        lines.append(f"(allow file-read* (subpath {_q(path)}))")
    for path in rules.exception_literals:
        lines.append(f"(allow file-read* (literal {_q(path)}))")
    lines.extend(database_tcp_denies(rules.tcp_ports))
    lines.extend(unix_socket_denies(rules.unix_sockets))
    lines.extend(_PROCESS_RULES)
    return "\n".join(lines) + "\n"


def _under(parent: str, path: str) -> bool:
    try:
        real = os.path.realpath(path)
    except OSError:
        real = os.path.normpath(path)
    return real == parent or _within(parent, real)


def _mask_bwrap(args: list[str], rules: _Rules) -> None:
    """Hide existing directories with tmpfs and files or sockets with a null file. Skip paths already covered."""
    runtime = rules.runtime_root
    exceptions = (*rules.exception_reads, *rules.exception_literals)
    tmpfs: set[str] = set()
    files: set[str] = set()

    def covered(path: str) -> bool:
        if _under(runtime, path):
            return True
        return any(_under(parent, path) for parent in tmpfs)

    def parent_ok(path: str) -> bool:
        parent = os.path.dirname(os.path.normpath(path))
        return bool(parent) and os.path.isdir(parent)

    def hole_inside(directory: str) -> bool:
        for exc in exceptions:
            try:
                exc_real = os.path.realpath(exc)
            except OSError:
                continue
            if _within(directory, exc_real) and exc_real != directory:
                return True
        return False

    def mask_file(path: str) -> None:
        if covered(path) or not parent_ok(path) or os.path.isdir(path):
            return
        if not os.path.lexists(path) and not _looks_like_file(path):
            return
        dest = os.path.normpath(path)
        if dest in files or covered(dest) or os.path.isdir(dest) or not parent_ok(dest):
            return
        files.add(dest)
        args.extend(["--ro-bind", "/dev/null", dest])

    visited: set[str] = set()

    def mask_dir(real: str) -> None:
        if real in visited or real in tmpfs or covered(real) or not parent_ok(real):
            return
        visited.add(real)
        if any(_under(os.path.realpath(exc), real) or _same_inode(real, exc) for exc in exceptions):
            return
        if hole_inside(real):
            try:
                children = list(Path(real).iterdir())
            except OSError:
                return
            for child in children:
                child_path = str(child)
                if any(_under(os.path.realpath(exc), child_path) or _same_inode(child_path, exc)
                       for exc in exceptions):
                    continue
                if child.is_dir():
                    child_real = os.path.realpath(child_path)
                    if not child.is_symlink() or hole_inside(child_real):
                        mask_dir(child_real)
                    elif child_real not in tmpfs and parent_ok(child_real):
                        tmpfs.add(child_real)
                        args.extend(["--tmpfs", child_real])
                else:
                    mask_file(child_path)
            return
        tmpfs.add(real)
        args.extend(["--tmpfs", real])

    for path in rules.read_denies:
        if covered(path) or not os.path.isdir(path):
            continue
        mask_dir(os.path.realpath(path))
    for path in (*rules.read_denies, *rules.unix_sockets):
        mask_file(path)


def _same_inode(path: str, other: str) -> bool:
    try:
        return os.path.realpath(path) == os.path.realpath(other)
    except OSError:
        return os.path.normpath(path) == os.path.normpath(other)


def render_bwrap(rules: _Rules) -> tuple[str, ...]:
    """Bubblewrap arguments that hide files and unix sockets. TCP ports are not kernel-blocked.

    Directories are masked with tmpfs. Files and sockets are masked with ``--ro-bind /dev/null``.
    A missing directory is skipped: binding a file onto it would make the mount a file.
    """
    if rules.reason is not ConfinementReason.OK:
        raise ConfinementError(rules.reason, rules.detail)
    if LINUX_STRATEGY is not LinuxStrategy.BWRAP_FILESYSTEM:
        raise ConfinementError(ConfinementReason.SANDBOX_UNAVAILABLE, "linux confinement strategy is not bubblewrap")
    args = ["--dev-bind", "/", "/", "--unshare-pid", "--proc", "/proc", "--tmpfs", rules.runtime_root]
    for path in rules.write_allows:
        if os.path.exists(path):
            args.extend(["--bind", path, path])
    for path in rules.read_allows:
        if path not in rules.write_allows and os.path.exists(path):
            args.extend(["--ro-bind", path, path])
    for path in rules.literal_reads:
        if os.path.isfile(path):
            args.extend(["--ro-bind", path, path])
    _mask_bwrap(args, rules)
    for path in rules.exception_reads:
        if os.path.isdir(path) and not _under(rules.runtime_root, path):
            args.extend(["--ro-bind", path, path])
    for path in rules.literal_reads:
        if path in rules.exception_literals and os.path.isfile(path) and not _under(rules.runtime_root, path):
            args.extend(["--ro-bind", path, path])
    return tuple(args)


def seatbelt_profile(request: ConfinementRequest) -> str:
    """The Seatbelt profile ``request`` would use when the mode is enforced."""
    return render_seatbelt(_rules(request))


def plan_for(request: ConfinementRequest) -> ConfinementPlan:
    """Decide whether ``request`` would be confined. Does not launch a process and does not run preflight."""
    mechanism = current_mechanism()
    if request.mode is not ConfinementMode.ENFORCED:
        return ConfinementPlan(ConfinementReason.OK, False, mechanism, detail="the switch is off")
    if request.exempt:
        return ConfinementPlan(ConfinementReason.EXEMPT, False, mechanism, detail="the project is exempt")
    if request.shell_sandbox:
        return ConfinementPlan(ConfinementReason.CONFINEMENT_CONFLICT, False, mechanism,
                               detail="an inner shell sandbox cannot be combined with process confinement")
    rules = _rules(request)
    if rules.reason is not ConfinementReason.OK:
        return ConfinementPlan(rules.reason, False, mechanism, detail=rules.detail)
    launcher = _verified_launcher(mechanism)
    if not mechanism_available(mechanism) or not launcher:
        return ConfinementPlan(ConfinementReason.SANDBOX_UNAVAILABLE, False, mechanism,
                               detail="the host sandbox tool is not available",
                               tcp_ports=rules.tcp_ports, unix_sockets=rules.unix_sockets)
    detail = LINUX_TCP_LIMIT if mechanism == "linux-bwrap-fs" else ""
    profile = render_seatbelt(rules) if mechanism == "macos-seatbelt" else ""
    bwrap = render_bwrap(rules) if mechanism == "linux-bwrap-fs" else ()
    return ConfinementPlan(ConfinementReason.OK, True, mechanism, profile, bwrap, detail,
                           rules.tcp_ports, rules.unix_sockets, launcher)


def wrap(command: Sequence[str], plan: ConfinementPlan) -> list[str]:
    """``command`` under ``plan``, or unchanged when the mode is off or the project is exempt.

    Any other reason raises ``ConfinementError`` instead of starting the command unsandboxed.
    The Linux launcher is the absolute bubblewrap path stored on the plan.
    """
    if not plan.applied:
        if plan.reason in (ConfinementReason.OK, ConfinementReason.EXEMPT):
            return list(command)
        raise ConfinementError(plan.reason, plan.detail)
    if plan.mechanism == "macos-seatbelt":
        return [SANDBOX_EXEC, "-p", plan.profile, *command]
    if plan.mechanism == "linux-bwrap-fs":
        if not plan.launcher or not os.path.isabs(plan.launcher):
            raise ConfinementError(ConfinementReason.SANDBOX_UNAVAILABLE, "bubblewrap path is not verified")
        return [plan.launcher, *plan.bwrap_args, "--", *command]
    raise ConfinementError(ConfinementReason.SANDBOX_UNAVAILABLE, plan.detail)


# Launch preparation runs this under the generated profile. Process identity queries
# remain on the host, so the probe only checks the child's protected reads and process-info boundary.
_GENERATED_POLICY_PROBE = """
import json, os, sys
allowed, denied, report = sys.argv[1:4]
def readable(path):
    try:
        if os.path.isdir(path):
            with os.scandir(path) as entries:
                next(entries, None)
        else:
            with open(path, "rb") as source:
                source.read(1)
        return True
    except OSError:
        return False
procargs_status = "skipped"
if sys.platform == "darwin":
    try:
        rc, err = read_kern_procargs2(os.getppid())
        procargs_status = procargs_observation(rc, err, False)
    except Exception:
        procargs_status = "failed"
with open(report, "w") as result:
    json.dump({"allowed_read": readable(allowed), "denied_read": readable(denied),
               "procargs_denied": procargs_status == "denied", "procargs_status": procargs_status}, result)
"""


def procargs_observation(rc: int | None, err: int | None, failed: bool) -> str:
    """Classify one KERN_PROCARGS2 probe.

    Only ``EPERM`` or ``EACCES`` is a denial. A successful read is open. Any other
    errno, or an exception while probing, is a failed probe.
    """
    if failed or rc is None:
        return "failed"
    if rc == 0:
        return "open"
    if err in (errno.EPERM, errno.EACCES):
        return "denied"
    return "failed"


def read_kern_procargs2(pid: int) -> tuple[int, int]:
    """Query KERN_PROCARGS2 for ``pid``. Returns ``(rc, errno)`` and discards the bytes.

    The buffer is 1 MiB so a short buffer is not reported as a denial. The generated
    probe and the unsandboxed control call this same function.
    """
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    mib = (ctypes.c_int * 3)(1, 49, int(pid))
    size = ctypes.c_size_t(1 << 20)
    buf = ctypes.create_string_buffer(1 << 20)
    rc = int(libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0))
    if rc == 0:
        return 0, 0
    return rc, int(ctypes.get_errno())


def _probe_command(plan: ConfinementPlan, allowed: str, denied: str, report: str) -> list[str]:
    # Share the control's query and classifier without importing application dependencies in the child.
    script = "\n".join(("import errno", inspect.getsource(read_kern_procargs2),
                        inspect.getsource(procargs_observation), _GENERATED_POLICY_PROBE))
    payload = [sys.executable, "-I", "-S", "-c", script, allowed, denied, report]
    if plan.mechanism == "macos-seatbelt":
        return [plan.launcher or SANDBOX_EXEC, "-p", plan.profile, *payload]
    if plan.mechanism == "linux-bwrap-fs":
        if not plan.launcher or not os.path.isabs(plan.launcher):
            raise ConfinementError(ConfinementReason.SANDBOX_UNAVAILABLE, "bubblewrap path is not verified")
        return [plan.launcher, *plan.bwrap_args, "--", *payload]
    raise ConfinementError(ConfinementReason.SANDBOX_UNAVAILABLE, plan.detail)


def _probe_passed(mechanism: str, observed: object) -> bool:
    if not isinstance(observed, dict):
        return False
    if observed.get("allowed_read") is not True or observed.get("denied_read") is not False:
        return False
    if mechanism != "macos-seatbelt":
        return True
    return observed.get("procargs_denied") is True and observed.get("procargs_status") == "denied"


def prepare_launch(request: ConfinementRequest) -> ConfinementPlan:
    """Apply the generated profile to a trivial command before a launch.

    Off and exempt plans are returned unchanged. Every other non-applied plan raises.
    A launcher refusal or a failed control is ``PREFLIGHT_FAILED``, never a bare child exit.
    """
    plan = plan_for(request)
    if request.mode is not ConfinementMode.ENFORCED or request.exempt:
        return plan
    if not plan.applied:
        raise ConfinementError(plan.reason, plan.detail)
    allowed = os.fspath(request.prompt_file or request.work_dir)
    try:
        with (tempfile.TemporaryDirectory(prefix="looper-confinement-") as directory,
              tempfile.TemporaryDirectory(prefix=".confinement-check-", dir=request.runtime_root) as protected):
            denied = Path(protected).resolve() / "read-check"
            denied.write_text("confinement probe", encoding="utf-8")
            report = os.path.join(directory, "report.json")
            command = _probe_command(plan, allowed, str(denied), report)
            done = subprocess.run(command, capture_output=True, timeout=20, stdin=subprocess.DEVNULL)
            if done.returncode != 0 or not os.path.isfile(report):
                raise ConfinementError(ConfinementReason.PREFLIGHT_FAILED,
                                       f"the generated profile was refused (exit {done.returncode})")
            observed = json.loads(Path(report).read_text(encoding="utf-8"))
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise ConfinementError(ConfinementReason.PREFLIGHT_FAILED,
                               "the generated profile failed its controls") from exc
    if not _probe_passed(plan.mechanism, observed):
        raise ConfinementError(ConfinementReason.PREFLIGHT_FAILED, "the generated profile failed its controls")
    return plan


def import_refusal(kind: str, value: object) -> str | None:
    """Why an imported value must not be applied. None when the value strengthens confinement or is unrelated."""
    if kind == "mode" and (value == ConfinementMode.OFF.value or (value is None and DEFAULT_MODE is ConfinementMode.OFF)):
        return "import refuses to turn process confinement off"
    if kind == "exemption" and value == "exempt":
        return "import refuses a project sandbox exemption"
    return None


def policy_view() -> dict[str, object]:
    dev = "worker_keeps_dev_tools" if DEV_CREDENTIAL_POLICY.worker_keeps_dev_tools else "worker_denies_dev_tools"
    return {"keychain": KEYCHAIN_POLICY.value, "dev_credentials": dev, "linux": LINUX_STRATEGY.value,
            "docker_socket": DOCKER_SOCKET_POLICY.value, "work_dir_overlap": WORK_DIR_OVERLAP_POLICY.value,
            "applied_to_launches": APPLIED_TO_LAUNCHES}


def _preflight_key(mechanism: str, executable: str) -> tuple:
    try:
        info = os.stat(executable)
        marker = (info.st_mtime_ns, info.st_size)
    except OSError:
        marker = (0, 0)
    return (sys.platform, mechanism, executable, marker, PROFILE_TEMPLATE_VERSION)


_PROBE = """
import json, socket, sys
out, denied, allowed, denied_port, allowed_port, unix_path = sys.argv[1:7]
def readable(path):
    try:
        open(path, "rb").read(32)
        return True
    except OSError:
        return False
def connect(port):
    try:
        sock = socket.create_connection(("127.0.0.1", int(port)), 2)
        sock.close()
        return True
    except OSError:
        return False
def unix_connect(path):
    try:
        sock = socket.socket(socket.AF_UNIX)
        sock.settimeout(2)
        sock.connect(path)
        sock.close()
        return True
    except OSError:
        return False
try:
    bound = socket.socket()
    bound.bind(("127.0.0.1", 0))
    bound.listen(1)
    bound.close()
    can_bind = True
except OSError:
    can_bind = False
open(out, "w").write(json.dumps({
    "denied_read": readable(denied), "allowed_read": readable(allowed),
    "denied_connect": connect(denied_port), "allowed_connect": connect(allowed_port),
    "denied_unix": unix_connect(unix_path), "bind": can_bind}))
"""


def _listen(family: int, address: str | tuple) -> socket.socket:
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.bind(address)
    sock.listen(1)
    return sock


def _run_preflight(mechanism: str, executable: str) -> bool:
    try:
        with tempfile.TemporaryDirectory(prefix="looper-confinement-") as directory:
            # Seatbelt matches the resolved path. On macOS, temp dirs live under /var, a symlink to /private/var.
            root = Path(directory).resolve()
            denied_dir = root / "denied"
            denied_dir.mkdir()
            denied = denied_dir / "secret"
            denied.write_text("secret\n", encoding="utf-8")
            allowed = root / "allowed"
            allowed.write_text("allowed\n", encoding="utf-8")
            report = root / "report.json"
            probe = root / "probe.py"
            probe.write_text(_PROBE, encoding="utf-8")
            tcp_denied = _listen(socket.AF_INET, ("127.0.0.1", 0))
            tcp_allowed = _listen(socket.AF_INET, ("127.0.0.1", 0))
            unix_path = str(root / "denied.sock")
            unix_sock = _listen(socket.AF_UNIX, unix_path)
            try:
                denied_port = tcp_denied.getsockname()[1]
                allowed_port = tcp_allowed.getsockname()[1]
                if mechanism == "macos-seatbelt":
                    profile = "\n".join((
                        "(version 1)", "(allow default)",
                        *runtime_root_read_denies(str(denied_dir)),
                        *database_tcp_denies((denied_port,)),
                        *unix_socket_denies((unix_path,)),
                    )) + "\n"
                    command = [executable, "-p", profile, sys.executable, str(probe), str(report), str(denied),
                               str(allowed), str(denied_port), str(allowed_port), unix_path]
                elif mechanism == "linux-bwrap-fs":
                    command = [executable, "--dev-bind", "/", "/", "--tmpfs", str(denied_dir),
                               "--ro-bind", "/dev/null", str(denied), "--ro-bind", "/dev/null", unix_path,
                               "--", sys.executable, str(probe), str(report), str(denied), str(allowed),
                               str(denied_port), str(allowed_port), unix_path]
                else:
                    return False
                done = subprocess.run(command, capture_output=True, timeout=20, stdin=subprocess.DEVNULL)
            finally:
                tcp_denied.close()
                tcp_allowed.close()
                unix_sock.close()
            if not report.is_file():
                return False
            observed = json.loads(report.read_text(encoding="utf-8"))
            # Linux filesystem confinement does not kernel-block the TCP port, so that connection still succeeds.
            denied_connect = False if mechanism == "macos-seatbelt" else True
            return done.returncode == 0 and observed == {
                "denied_read": False, "allowed_read": True, "denied_connect": denied_connect,
                "allowed_connect": True, "denied_unix": False, "bind": True}
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError, ValueError):
        return False


def preflight(*, mechanism: str | None = None, executable: str | None = None) -> bool:
    """Whether a synthetic file, TCP port and unix socket are actually confined.

    Success is cached. A failure is not, so a repaired host is noticed on the next check.
    The probe uses only files and ports created for the check.
    """
    mechanism = mechanism or current_mechanism()
    if executable is None:
        executable = SANDBOX_EXEC if mechanism == "macos-seatbelt" else (shutil.which("bwrap") or "")
    if not executable or not os.access(executable, os.X_OK):
        return False
    key = _preflight_key(mechanism, executable)
    if _SUCCESS_CACHE.get(key) is True:
        return True
    ok = _run_preflight(mechanism, executable)
    if ok:
        _SUCCESS_CACHE[key] = True
    return ok


def host_status(*, enforced: bool) -> dict[str, str]:
    mechanism = current_mechanism()
    if not enforced:
        return {"platform": sys.platform, "mechanism": mechanism, "self_check": "skipped",
                "detail": "the switch is off"}
    ok = preflight() if mechanism_available(mechanism) else False
    detail = "the host can build a process confinement policy" if ok else "the host cannot enforce process confinement"
    if mechanism == "linux-bwrap-fs":
        detail = f"{detail}. {LINUX_TCP_LIMIT}"
    return {"platform": sys.platform, "mechanism": mechanism, "self_check": "ok" if ok else "fail", "detail": detail}


def parse_mode(value: object) -> ConfinementMode | None:
    """``enforced``, ``off``, or None (restore the built-in default)."""
    if value is None:
        return None
    try:
        return ConfinementMode(value)
    except ValueError:
        raise ConfinementError(ConfinementReason.CONFIG_UNRESOLVABLE,
                               "mode must be enforced, off, or null") from None
