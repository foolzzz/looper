"""Process confinement policy and profile builder.

The global mode defaults to off. Worker and Reviewer subprocess launchers
apply the plan for an enforced, non-exempt request.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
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
}
_PROCESS_RULES = (
    "(deny process-info*)",
    "(allow process-info* (target same-sandbox))",
    "(allow mach-priv-task-port (target same-sandbox))",
    '(deny sysctl-read (sysctl-name-prefix "kern.procargs"))',
    "(deny job-creation)",
)
# /bin/ps is setuid. Seatbelt refuses that exec unless the child leaves the sandbox.
# A confined process identifies other processes with ps, so the profile allows this one binary out.
SETUID_PS_EXEC = '(allow process-exec (literal "/bin/ps") (with no-sandbox))'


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
    dotenv_path: Path | None = None
    shell_sandbox: bool = False
    runtime_homes: tuple[Path, ...] = ()
    extra_read_files: tuple[Path, ...] = ()
    extra_denials: tuple[Path, ...] = ()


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
    return [part for part in parts if part] or ([""] if text == "" else parts)


def _split_host_port(piece: str, default: int) -> tuple[str, int]:
    if piece == "::1":
        return piece, default
    if piece.startswith("["):
        end = piece.find("]")
        if end < 0:
            raise ConfinementError(ConfinementReason.CONFIG_UNRESOLVABLE, "database host is not a valid address")
        host = piece[1:end]
        rest = piece[end + 1:]
        if not rest:
            return host, default
        if rest.startswith(":") and rest.count(":") == 1:
            return host, _port(rest[1:])
        raise ConfinementError(ConfinementReason.CONFIG_UNRESOLVABLE, "database host is not a valid address")
    if piece.count(":") > 1:
        raise ConfinementError(ConfinementReason.CONFIG_UNRESOLVABLE, "database host is not a valid address")
    if ":" in piece:
        host, raw = piece.rsplit(":", 1)
        if host == "" or raw == "":
            raise ConfinementError(ConfinementReason.CONFIG_UNRESOLVABLE, "database host is not a valid address")
        return host, _port(raw)
    return piece, default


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
        port_values = params.get("port", [])
        if any(not item.strip() for item in port_values):
            raise ConfinementError(ConfinementReason.CONFIG_UNRESOLVABLE, "database port is empty")
        if len({_port(item) for item in port_values}) > 1:
            raise ConfinementError(ConfinementReason.CONFIG_UNRESOLVABLE, "database URL has conflicting ports")
        default = _port(port_values[0]) if port_values else _DEFAULT_PORT
        if "@" in net:
            net = net.rsplit("@", 1)[1]
        hosts = net.split("/", 1)[0]
        if params.get("host"):
            hosts = params["host"][0]
        if hosts is None:
            raise ConfinementError(ConfinementReason.CONFIG_UNRESOLVABLE, "database URL has no host")
        endpoints = [_split_host_port(piece, default) for piece in _split_hosts(hosts)]
        return _classify(endpoints)
    words = _keyword_map(text)
    raw_hosts = _split_hosts(words.get("host", ""))
    raw_ports = [part.strip() for part in words.get("port", str(_DEFAULT_PORT)).split(",")]
    if any(not part for part in raw_ports):
        raise ConfinementError(ConfinementReason.CONFIG_UNRESOLVABLE, "database port is empty")
    ports = [_port(part) for part in raw_ports]
    if len(ports) == 1:
        endpoints = [(host, ports[0]) for host in raw_hosts]
    elif len(ports) == len(raw_hosts):
        endpoints = list(zip(raw_hosts, ports, strict=True))
    else:
        raise ConfinementError(ConfinementReason.CONFIG_UNRESOLVABLE, "database hosts and ports do not match")
    return _classify(endpoints)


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


def _docker_sockets(home: Path) -> tuple[str, ...]:
    if DOCKER_SOCKET_POLICY is not DockerSocketPolicy.REFUSE:
        return ()
    names = (
        "/var/run/docker.sock", "/private/var/run/docker.sock",
        str(home / ".docker" / "run" / "docker.sock"),
        str(home / ".orbstack" / "run" / "docker.sock"),
        str(home / ".colima" / "default" / "docker.sock"),
        str(home / ".lima" / "default" / "sock" / "docker.sock"),
    )
    return tuple(_real(path) if os.path.exists(path) else path for path in names)


def _overlap(work: str, home: str, runtime: str, ops: str, blocked: Sequence[str]) -> str | None:
    if WORK_DIR_OVERLAP_POLICY is not WorkDirOverlapPolicy.REFUSE:
        return None
    if work in (home, runtime) or _within(work, runtime) or _within(work, ops) or _within(ops, work):
        return "the working directory overlaps the home directory, the runtime root, or operator state"
    for root in blocked:
        if _within(root, work) or _within(work, root):
            return "the working directory overlaps a credential path the policy denies"
    return None


def _rules(request: ConfinementRequest) -> _Rules:
    runtime = _real(request.runtime_root)
    home = _real(request.home)
    work = _real(request.work_dir)
    ops = _real(request.ops_path or (request.runtime_root / "ops"))
    read_denies: list[str] = []
    write_denies: list[str] = []
    read_allows: list[str] = []
    write_allows: list[str] = []
    literal_reads: list[str] = []
    if not _within(runtime, ops):
        read_denies.append(ops)
        write_denies.append(ops)
        parent = os.path.dirname(ops)
        if Path(parent).name == "ops" and not (_within(parent, home) or _within(parent, work)):
            read_denies.append(parent)
            write_denies.append(parent)
    for relative in (".looper", ".loopx"):
        path = _real(Path(home) / relative)
        if relative == ".looper" and path == runtime:
            continue
        read_denies.append(path)
        write_denies.append(path)
    if request.dotenv_path is not None:
        dotenv = _real(request.dotenv_path)
        if not _within(work, dotenv):
            read_denies.append(dotenv)
    secrets = [str(Path(home) / relative) for relative in (*HIGH_RISK_CREDENTIALS, *AI_CREDENTIAL_DIRS)]
    if not _keeps_dev_credentials(request.role):
        secrets.extend(str(Path(home) / relative) for relative in WORKER_DEV_CREDENTIALS)
    client_dirs = [str(Path(home) / ".config" / "looper"), str(Path(home) / ".config" / "obs-cli")]
    if request.xdg_config_home is not None:
        client_dirs.append(str(Path(request.xdg_config_home) / "looper"))
    secrets.extend(client_dirs)
    if KEYCHAIN_POLICY is KeychainPolicy.OAUTH_RUNTIMES_ONLY and request.auth not in OAUTH_KEYCHAIN_AUTHS:
        secrets.append(str(Path(home) / "Library" / "Keychains"))
    if request.client_file is not None:
        secrets.append(str(request.client_file))
    if request.vault_token_file is not None:
        secrets.append(str(request.vault_token_file))
        secrets.append(_real(request.vault_token_file))
    for path in request.extra_denials:
        secrets.extend((str(path), _real(path)))
    blocked = tuple(dict.fromkeys(path for value in secrets for path in (value, _real(value))))
    problem = _overlap(work, home, runtime, ops, blocked)
    for extra in request.read_dirs:
        problem = problem or _overlap(_real(extra), home, runtime, ops, blocked)
    runtime_homes = tuple(_real(path) for path in (request.runtime_home, *request.runtime_homes) if path is not None)
    for runtime_home in runtime_homes:
        if (runtime_home == runtime or not _within(runtime, runtime_home)
                or _within(ops, runtime_home) or _within(runtime_home, ops)):
            problem = problem or "the run directory overlaps operator state"
    if problem:
        return _Rules(ConfinementReason.PATH_OVERLAP_REFUSED, problem)
    if not request.database_url:
        return _Rules(ConfinementReason.CONFIG_UNRESOLVABLE, "database URL is not configured")
    try:
        ports, sockets = parse_database_endpoints(request.database_url)
    except ConfinementError as exc:
        return _Rules(exc.reason, exc.detail)
    extra_ports = list(ports)
    if (request.vault_admin_port is not None and request.vault_admin_port != request.looper_http_port
            and request.vault_admin_port not in extra_ports):
        try:
            extra_ports.append(_port(request.vault_admin_port))
        except ConfinementError as exc:
            return _Rules(exc.reason, exc.detail)
    read_denies.extend(blocked)
    write_denies.extend(blocked)
    read_allows.append(work)
    write_allows.append(work)
    read_allows.extend(runtime_homes)
    write_allows.extend(runtime_homes)
    for extra in request.read_dirs:
        read_allows.append(_real(extra))
    for path in (request.prompt_file, request.claude_settings_file, request.mcp_config, *request.extra_read_files):
        if path is not None:
            literal_reads.append(_real(path))
    if request.login_file is not None:
        literal_reads.append(str(request.login_file))
        literal_reads.append(_real(request.login_file))
    for relative in RUNTIME_ALLOW_DIRS.get(request.auth or "", ()):
        read_allows.append(str(Path(home) / relative))
    for relative in RUNTIME_ALLOW_FILES.get(request.auth or "", ()):
        literal_reads.append(str(Path(home) / relative))
    if request.auth in OAUTH_KEYCHAIN_AUTHS and KEYCHAIN_POLICY is KeychainPolicy.OAUTH_RUNTIMES_ONLY:
        read_allows.append(str(Path(home) / "Library" / "Keychains"))
    unix = tuple(dict.fromkeys((*sockets, *_docker_sockets(request.home))))
    return _Rules(
        ConfinementReason.OK, "", runtime, tuple(extra_ports), unix,
        tuple(dict.fromkeys(read_denies)), tuple(dict.fromkeys(write_denies)),
        tuple(dict.fromkeys(read_allows)), tuple(dict.fromkeys(write_allows)),
        tuple(dict.fromkeys(literal_reads)),
    )


def render_seatbelt(rules: _Rules) -> str:
    """Seatbelt text for ``rules``. Allows follow denies so the last match wins. Denies return EPERM."""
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
    lines.extend(database_tcp_denies(rules.tcp_ports))
    lines.extend(unix_socket_denies(rules.unix_sockets))
    lines.extend(_PROCESS_RULES)
    lines.append(SETUID_PS_EXEC)
    return "\n".join(lines) + "\n"


def render_bwrap(rules: _Rules) -> tuple[str, ...]:
    """Bubblewrap arguments that hide files and unix sockets. TCP ports are not kernel-blocked."""
    if rules.reason is not ConfinementReason.OK:
        raise ConfinementError(rules.reason, rules.detail)
    if LINUX_STRATEGY is not LinuxStrategy.BWRAP_FILESYSTEM:
        raise ConfinementError(ConfinementReason.SANDBOX_UNAVAILABLE, "linux confinement strategy is not bubblewrap")
    args = ["--dev-bind", "/", "/", "--unshare-pid", "--proc", "/proc", "--tmpfs", rules.runtime_root]
    masked = [rules.runtime_root, "/proc"]
    for path in sorted(set((*rules.read_denies, *rules.unix_sockets)), key=lambda path: (path.count("/"), path)):
        if any(_within(directory, path) for directory in masked):
            continue
        if Path(path).is_dir():
            args.extend(["--tmpfs", path])
            masked.append(path)
        elif os.path.lexists(path):
            args.extend(["--ro-bind", "/dev/null", path])
    for path in rules.write_allows:
        args.extend(["--bind", path, path])
    for path in rules.read_allows:
        if path not in rules.write_allows:
            args.extend(["--ro-bind", path, path])
    for path in rules.literal_reads:
        if Path(path).is_file():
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
    if not mechanism_available(mechanism):
        return ConfinementPlan(ConfinementReason.SANDBOX_UNAVAILABLE, False, mechanism,
                               detail="the host sandbox tool is not available",
                               tcp_ports=rules.tcp_ports, unix_sockets=rules.unix_sockets)
    detail = LINUX_TCP_LIMIT if mechanism == "linux-bwrap-fs" else ""
    profile = render_seatbelt(rules) if mechanism == "macos-seatbelt" else ""
    bwrap = render_bwrap(rules) if mechanism == "linux-bwrap-fs" else ()
    return ConfinementPlan(ConfinementReason.OK, True, mechanism, profile, bwrap, detail,
                           rules.tcp_ports, rules.unix_sockets)


def wrap(command: Sequence[str], plan: ConfinementPlan) -> list[str]:
    """``command`` under ``plan``, or unchanged when the mode is off or the project is exempt.

    Any other reason raises ``ConfinementError`` instead of starting the command unsandboxed.
    """
    if not plan.applied:
        if plan.reason in (ConfinementReason.OK, ConfinementReason.EXEMPT):
            return list(command)
        raise ConfinementError(plan.reason, plan.detail)
    if plan.mechanism == "macos-seatbelt":
        return [SANDBOX_EXEC, "-p", plan.profile, *command]
    if plan.mechanism == "linux-bwrap-fs":
        return ["bwrap", *plan.bwrap_args, "--", *command]
    raise ConfinementError(ConfinementReason.SANDBOX_UNAVAILABLE, plan.detail)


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
            root = Path(directory)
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
                    command = [executable, "--dev-bind", "/", "/", "--ro-bind", "/dev/null", str(denied),
                               "--ro-bind", "/dev/null", unix_path, "--", sys.executable, str(probe), str(report),
                               str(denied), str(allowed), str(denied_port), str(allowed_port), unix_path]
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
