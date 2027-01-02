"""``looper service``: run ``looper serve`` as a managed background service.

macOS gets a launchd LaunchAgent (``~/Library/LaunchAgents/<label>.plist``),
Linux a systemd user unit (``~/.config/systemd/user/<label>.service``). Either
way the service starts at login, is started again when it exits with a failure
(a crash or a kill), and writes its output to ``<runtime_root>/logs/serve.log``.

The unit runs the ``looper`` of the interpreter that ran ``install`` (a
checkout's ``.venv/bin/looper``) in the directory ``install`` ran in, as
``looper serve --config <ops file> --runtime-root <root>``, both absolute, and
``--port`` when explicitly selected or retained from an installed unit: the ops file
(``looper.ops_config``) holds the database URL and the other settings, so the
unit holds none of them. launchd and systemd start services with an almost
empty environment, so ``install`` copies the variables the service and its
agents need (``CAPTURED_NAMES``, and each ``--env NAME``) from its own
environment into the unit, which is why the unit file is written with mode
0600: they can hold API keys.

launchd: a job is reloaded with ``launchctl bootout`` then ``bootstrap``, never
``kickstart -k``, which can reuse the code-signing state of the binary it
started before. ``bootout`` returns before the job is gone, and a ``bootstrap``
issued meanwhile fails, so ``stop`` waits until ``launchctl print`` no longer
finds the job and ``bootstrap`` is retried a few times.

systemd units use ``KillMode=process``: serve ends the agents it started on
shutdown, and the next startup's ``sweep`` cleans up any left behind; command
schedule runners live in their own sessions and survive restarts.

When the ops file configures probe notifications, install also registers an
independent one-shot health check every 60 seconds. It writes logs/probe.log
and carries only PATH, locale, time zone and network settings, never runtime
API keys. Reinstalls synchronize it before starting the server. Restart repairs
missing units and stale targets; uninstall stops and removes them before the server.
"""

from __future__ import annotations

import csv
import fnmatch
import hashlib
import http.client
import inspect
import io
import json
import math
import os
import platform
import plistlib
import posixpath
import re
import shlex
import signal
import socket
import shutil
import ssl
import subprocess
import sys
import tarfile
import time
import tempfile
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from urllib.parse import urlsplit

from .. import child_env, ops_config
from ..ops_config import OpsConfig
from . import degraded, operator_auth, server_address
from .self_check import OK, SKIP, WARN, Check

DEFAULT_LABEL = "com.looper.serve"
DEFAULT_PORT = 8767
DEFAULT_TIMEOUT_SECONDS = 120.0
DEFAULT_START_TIMEOUT_SECONDS = 300.0
LOG_RELATIVE_PATH = Path("logs") / "serve.log"
PROBE_INTERVAL_SECONDS = 60
PROBE_LOG_RELATIVE_PATH = Path("logs") / "probe.log"
PROBE_ENV_NAMES = (
    "PATH", "TZ", *(name for name in child_env.SYSTEM if name.startswith(("LANG", "LC_"))),
    *child_env.NETWORK,
)

# Copied from the environment of `install` when set: what the server and the agents it starts read
# (``child_env``) but launchd and systemd do not set, and the Telegram channel's token variable.
# Not the session's own (HOME, SSH_AUTH_SOCK, TMPDIR: the service manager sets them), not CLAUDECODE
# or a Claude Code session's other markers, and no ops setting: the ops file holds those.
CAPTURED_NAMES = (
    "PATH", "TZ", *(name for name in child_env.SYSTEM if name.startswith(("LANG", "LC_"))),
    *child_env.NETWORK, *child_env.RUNTIMES, "LOOPER_TELEGRAM_BOT_TOKEN", "LOOPX_TELEGRAM_BOT_TOKEN",
)
# What `install` copied before the ops file, by prefix: a variable of these it no longer copies is named in its report.
FORMER_PREFIXES = ("LOOPER_", "LOOPX_", "ANTHROPIC_", "LARK_")

# What makes a Python process import from elsewhere than its own install: refused in the unit and in the caller's shell.
_PYTHON_IMPORT_OVERRIDES = ("PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE")
# What makes git act on another repository than the one `-C` names.
_GIT_REPOSITORY_OVERRIDES = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                             "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")

_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_STOP_WAIT_SECONDS = 30.0  # Also the explicit service-manager stop budget, above serve's 15 s deadline.
_POLL_SECONDS = 0.5
_PREFLIGHT_POLL_SECONDS = 15.0
_DRAIN_SUMMARY_SECONDS = 60.0
_BOOTSTRAP_ATTEMPTS = 10
_COMMAND_TIMEOUT_SECONDS = 30.0
_UPGRADE_READ_TIMEOUT_SECONDS = 15
_DOCKER_INFO_TIMEOUT_SECONDS = 3.0  # `docker info` against a stopped Docker Desktop fails fast; never wait longer.
_DOCKER_PS_TIMEOUT_SECONDS = 3.0  # `docker ps` is read-only and local; a hung daemon must not stall status for 30 s per call.
_LOCAL_DATABASE_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_DOCKER_START_AT_LOGIN = "Start Docker Desktop when you sign in"
_KILL_MODE_WARNING = ("the unit predates KillMode=process: restarting it ends running command schedules; "
                      "run `looper service install` again")


class ServiceError(RuntimeError):
    """A service command could not do its job; the message says why and what to do."""


def _run(argv: Sequence[str], *, timeout: float = _COMMAND_TIMEOUT_SECONDS,
         env: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(list(argv), capture_output=True, text=True, stdin=subprocess.DEVNULL,
                              timeout=timeout, env=env)
    except FileNotFoundError as exc:
        raise ServiceError(f"`{argv[0]}` is not on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise ServiceError(f"`{' '.join(argv)}` did not finish in {timeout:.0f} s") from exc


def _loopback_ssl_context(runtime_root: Path | None = None) -> ssl.SSLContext:
    """SSLContext for local loopback health probes against a TLS-enabled Looper listener."""
    cert_path = (runtime_root / "tls" / "cert.pem") if runtime_root is not None else None
    if cert_path is not None and cert_path.is_file():
        try:
            ctx = ssl.create_default_context(cafile=str(cert_path))
            ctx.check_hostname = False
            return ctx
        except (OSError, ssl.SSLError):
            pass
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _build_opener(*, tls: bool = False, runtime_root: Path | None = None) -> urllib.request.OpenerDirector:
    handlers: list[object] = [urllib.request.ProxyHandler({})]
    if tls:
        handlers.append(urllib.request.HTTPSHandler(context=_loopback_ssl_context(runtime_root)))
    return urllib.request.build_opener(*handlers)


def _server_tls(runtime_root: Path | None, ops: OpsConfig | None = None, argv: Sequence[str] = ()) -> bool:
    """Whether the service listener speaks TLS (from live server-address.json, else ops/unit config)."""
    if runtime_root is not None:
        try:
            _host, _port, tls = server_address.read_with_tls(runtime_root)
            return tls
        except ValueError:
            pass
    if ops is not None and bool(getattr(ops, "tls_self_signed", False)):
        return True
    return "--tls-self-signed" in argv or "--tls-cert" in argv


def _tls_kwargs(fn: Callable[..., object], *, tls: bool, runtime_root: Path | None) -> dict[str, object]:
    if not tls:
        return {}
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return {}
    has_varkw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs: dict[str, object] = {}
    if has_varkw or "tls" in params:
        kwargs["tls"] = True
    if runtime_root is not None and (has_varkw or "runtime_root" in params):
        kwargs["runtime_root"] = runtime_root
    return kwargs


def _get_status(port: int, token: str | None, address: str = "127.0.0.1", *, timeout: float = 3,
                tls: bool = False, runtime_root: Path | None = None) -> dict | None:
    """``POST /api/v1/system/status``, bypassing any proxy; None when nothing answers with JSON."""
    opener = _build_opener(tls=tls, runtime_root=runtime_root)
    request = urllib.request.Request(f"{_base_url(address, port, tls=tls)}/api/v1/system/status",
                                    data=b"{}", headers={"Content-Type": "application/json",
                                                           **({"Authorization": f"Bearer {token}"} if token else {})})
    try:
        with opener.open(request, timeout=timeout) as response:
            payload = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return {"status": "unauthorized"} if exc.code == 401 else None
    except (OSError, ValueError, http.client.HTTPException):
        return None
    return (payload["result"] if isinstance(payload, dict) and payload.get("status") == "ok"
            and isinstance(payload.get("result"), dict) else None)


def _get_degraded_health(port: int, *, address: str = "127.0.0.1", timeout: float = 3,
                         tls: bool = False, runtime_root: Path | None = None) -> dict | None:
    """The unauthenticated liveness body when serve is degraded, or None for any other answer.

    The degraded liveness route needs no credential (its body carries no private data), so this works even
    when the operator token file is unavailable; a healthy server's 401 or full projection is not a degraded body.
    """
    opener = _build_opener(tls=tls, runtime_root=runtime_root)
    request = urllib.request.Request(f"{_base_url(address, port, tls=tls)}{degraded.HEALTH_PATH}",
                                     data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
    try:
        with opener.open(request, timeout=timeout) as response:
            payload = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        exc.close()
        return None
    except (OSError, ValueError, http.client.HTTPException):
        return None
    return payload if degraded.is_degraded_health(payload) else None


def _get_components(port: int, token: str | None, *, address: str = "127.0.0.1", timeout: float = 3,
                    tls: bool = False, runtime_root: Path | None = None) -> dict | None:
    """Read the startup snapshot through the operator-authenticated v1 API."""
    opener = _build_opener(tls=tls, runtime_root=runtime_root)
    request = urllib.request.Request(f"{_base_url(address, port, tls=tls)}/api/v1/system/components",
                                    headers={"Authorization": f"Bearer {token}"} if token else {}, method="POST")
    try:
        with opener.open(request, timeout=timeout) as response:
            payload = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        raise ServiceError(f"components endpoint returned HTTP {exc.code}; check the running version and operator token") from exc
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise ServiceError("cannot read running component fingerprints") from exc
    if not isinstance(payload, dict) or payload.get("status") != "ok" or not isinstance(payload.get("result"), dict):
        raise ServiceError("invalid response from components endpoint")
    return payload["result"]


def _port_in_use(port: int, address: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1.0)
        return sock.connect_ex((address, port)) == 0


def _connect_address(host: str) -> str:
    return "127.0.0.1" if host in ("", "localhost", "0.0.0.0") else "::1" if host == "::" else host


def _base_url(address: str, port: int, *, tls: bool = False) -> str:
    authority = f"[{address}]" if ":" in address else address
    scheme = "https" if tls else "http"
    return f"{scheme}://{authority}:{port}"


def _system_operation(port: int, token: str, name: str, arguments: dict, *,
                      address: str = "127.0.0.1", timeout: float = 3,
                      tls: bool = False, runtime_root: Path | None = None) -> dict:
    return _request_json(port, token, f"/api/v1/system/{name}", arguments,
                         address=address, timeout=timeout, tls=tls, runtime_root=runtime_root)


def _request_json(port: int, token: str, path: str, arguments: dict | None = None, *,
                  address: str = "127.0.0.1", timeout: float = 3,
                  tls: bool = False, runtime_root: Path | None = None) -> dict:
    request = urllib.request.Request(f"{_base_url(address, port, tls=tls)}{path}",
        data=json.dumps(arguments).encode() if arguments is not None else None,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        opener = _build_opener(tls=tls, runtime_root=runtime_root)
        with opener.open(request, timeout=timeout) as response:
            payload = json.loads(response.read())
        if isinstance(payload, dict) and payload.get("status") == "ok" and isinstance(payload.get("result"), dict):
            return payload["result"]
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise ServiceError(f"{path} failed: {exc}") from exc
    raise ServiceError(f"invalid response from {path}")


def _get_whoami(port: int, token: str, *, address: str = "127.0.0.1", timeout: float = 3,
                tls: bool = False, runtime_root: Path | None = None) -> dict:
    return _request_json(port, token, "/api/v1/whoami", address=address, timeout=timeout,
                         tls=tls, runtime_root=runtime_root)


def _get_index(port: int, token: str, *, address: str = "127.0.0.1", timeout: float = 3,
               tls: bool = False, runtime_root: Path | None = None) -> bytes:
    try:
        opener = _build_opener(tls=tls, runtime_root=runtime_root)
        request = urllib.request.Request(f"{_base_url(address, port, tls=tls)}/index.html",
                                         headers={"Authorization": f"Bearer {token}"})
        with opener.open(request, timeout=timeout) as response:
            return response.read()
    except (OSError, http.client.HTTPException) as exc:
        raise ServiceError("the installed dashboard index.html is not served") from exc


def _pid_alive(pid: int) -> bool:
    """Whether the service process we started (same user) still runs. A pid we may not signal belongs to
    another user's process: ours exited and the pid was reused, which is common on a busy machine."""
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


@dataclass
class Host:
    """What the service commands read and run, replaceable in tests."""

    system: str  # platform.system()
    home: Path
    uid: int
    environ: Mapping[str, str]
    executable: str  # the interpreter running looper
    cwd: Path
    run: Callable[..., subprocess.CompletedProcess[str]]
    package_root: Path = Path(__file__).resolve().parents[2]
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    get_status: Callable[..., dict | None] = _get_status
    get_degraded_health: Callable[..., dict | None] = _get_degraded_health
    port_in_use: Callable[[int, str], bool] = _port_in_use
    get_components: Callable[..., dict | None] = _get_components
    system_operation: Callable[..., dict] = _system_operation
    get_whoami: Callable[..., dict] = _get_whoami
    get_index: Callable[..., bytes] = _get_index
    pid_alive: Callable[[int], bool] = _pid_alive

    @classmethod
    def current(cls) -> Host:
        return cls(system=platform.system(), home=Path.home(), uid=os.getuid() if hasattr(os, "getuid") else 0,
                   environ=dict(os.environ), executable=sys.executable, cwd=Path.cwd(), run=_run)


# --- What the unit runs ---------------------------------------------------------


@dataclass(frozen=True)
class ServiceSpec:
    label: str
    argv: tuple[str, ...]
    working_dir: Path
    env: tuple[tuple[str, str], ...]
    log_path: Path


@dataclass(frozen=True)
class ProbeSpec:
    label: str
    argv: tuple[str, ...]
    working_dir: Path
    env: tuple[tuple[str, str], ...]
    log_path: Path


def build_probe_spec(host: Host, *, label: str, runtime_root: Path, config: Path, port: int | None) -> ProbeSpec:
    check_label(label)
    root = _absolute_root(host, runtime_root)
    return ProbeSpec(label=label,
                     argv=(*looper_command(host.executable), "service", "probe", "--config", str(config),
                           "--runtime-root", str(root), *(("--port", str(port)) if port is not None else ())),
                     working_dir=host.cwd,
                     env=tuple((name, host.environ[name]) for name in PROBE_ENV_NAMES if name in host.environ),
                     log_path=root / PROBE_LOG_RELATIVE_PATH)


def render_probe_plist(spec: ProbeSpec) -> bytes:
    return plistlib.dumps({
        "Label": f"{spec.label}.probe",
        "ProgramArguments": list(spec.argv),
        "WorkingDirectory": str(spec.working_dir),
        "EnvironmentVariables": dict(spec.env),
        "StartInterval": PROBE_INTERVAL_SECONDS,
        "RunAtLoad": True,
        "StandardOutPath": str(spec.log_path),
        "StandardErrorPath": str(spec.log_path),
    })


def render_probe_systemd(spec: ProbeSpec) -> tuple[str, str]:
    exec_start = " ".join(_systemd_quote(word.replace("$", "$$")) for word in spec.argv)
    log = str(spec.log_path).replace("%", "%%")
    service = "\n".join([
        "[Unit]", f"Description=Looper health probe ({spec.label})", "", "[Service]", "Type=oneshot",
        f"ExecStart={exec_start}", f"WorkingDirectory={str(spec.working_dir).replace('%', '%%')}",
        *(f"Environment={_systemd_quote(f'{name}={value}')}" for name, value in spec.env),
        f"StandardOutput=append:{log}", f"StandardError=append:{log}", "",
    ])
    timer = "\n".join([
        "[Unit]", f"Description=Looper health probe timer ({spec.label})", "", "[Timer]",
        f"OnBootSec={PROBE_INTERVAL_SECONDS}", f"OnUnitActiveSec={PROBE_INTERVAL_SECONDS}",
        f"Unit={spec.label}-probe.service", "", "[Install]", "WantedBy=timers.target", "",
    ])
    return service, timer


def looper_command(executable: str) -> list[str]:
    """The current ``looper``: the console script next to the interpreter, else ``python -m looper.cli``."""
    script = Path(os.path.abspath(executable)).parent / "looper"
    if script.is_file() and os.access(script, os.X_OK):
        return [str(script)]
    return [os.path.abspath(executable), "-m", "looper.cli"]


def captured_env(environ: Mapping[str, str], extra: Sequence[str] = ()) -> dict[str, str]:
    """The variables of ``environ`` the unit carries: the fixed names and ``extra``."""
    wanted = set(CAPTURED_NAMES) | set(extra)
    return {name: environ[name] for name in sorted(environ) if name in wanted}


def build_spec(host: Host, *, label: str, port: int | None, runtime_root: Path, config: Path,
               extra_env: Sequence[str] = (), tls_self_signed: bool = False) -> ServiceSpec:
    """The unit: ``looper serve`` with the ops file ``config`` and ``runtime_root``, and ``--port`` when given."""
    check_label(label)
    if port is not None and not 0 < port < 65536:
        raise ServiceError(f"--port {port} is not a TCP port")
    missing = [name for name in extra_env if name not in host.environ]
    if missing:
        raise ServiceError(f"--env {', '.join(missing)}: not set in this environment")
    if settings := sorted(set(extra_env) & ops_config.VARIABLES):
        raise ServiceError(f"--env {', '.join(settings)}: an ops setting, which the unit does not carry; set it in "
                           f"{config} instead")
    root = _absolute_root(host, runtime_root)
    argv = (*looper_command(host.executable), "serve", "--config", str(config), "--runtime-root", str(root),
            *(("--port", str(port)) if port is not None else ()),
            *(("--tls-self-signed",) if tls_self_signed else ()))
    return ServiceSpec(label=label, argv=argv, working_dir=host.cwd,
                       env=tuple(captured_env(host.environ, extra_env).items()), log_path=root / LOG_RELATIVE_PATH)


def _absolute_root(host: Host, runtime_root: Path) -> Path:
    return Path(os.path.abspath(os.path.join(host.cwd, os.path.expanduser(str(runtime_root)))))


def check_label(label: str) -> None:
    if not _LABEL.fullmatch(label):
        raise ServiceError(f"--label {label!r}: use letters, digits, '.', '_' and '-', starting with a letter or digit")


def render_plist(spec: ServiceSpec) -> bytes:
    return plistlib.dumps({
        "Label": spec.label,
        "ProgramArguments": list(spec.argv),
        "WorkingDirectory": str(spec.working_dir),
        "EnvironmentVariables": dict(spec.env),
        "RunAtLoad": True,
        "ExitTimeOut": int(_STOP_WAIT_SECONDS),
        # Started again after a failure (a non-zero exit or a signal), as
        # systemd's Restart=on-failure; a clean exit after SIGTERM stays down.
        "KeepAlive": {"SuccessfulExit": False},
        "StandardOutPath": str(spec.log_path),
        "StandardErrorPath": str(spec.log_path),
    })


def _systemd_quote(word: str) -> str:
    """One ExecStart word or Environment assignment: quoted and C-escaped, with ``%`` kept literal."""
    escaped = word.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("%", "%%")
    return f'"{escaped}"'


def render_systemd_unit(spec: ServiceSpec) -> str:
    exec_start = " ".join(_systemd_quote(word.replace("$", "$$")) for word in spec.argv)
    log = str(spec.log_path).replace("%", "%%")
    lines = [
        "[Unit]",
        f"Description=Looper agent system (looper serve, {spec.label})",
        "",
        "[Service]",
        "Type=simple",
        f"ExecStart={exec_start}",
        f"WorkingDirectory={str(spec.working_dir).replace('%', '%%')}",
        *(f"Environment={_systemd_quote(f'{name}={value}')}" for name, value in spec.env),
        "Restart=on-failure",
        "RestartSec=5",
        "KillMode=process",
        f"TimeoutStopSec={int(_STOP_WAIT_SECONDS)}",
        f"StandardOutput=append:{log}",
        f"StandardError=append:{log}",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines)


def _systemd_words(value: str) -> list[str]:
    """The words of an ExecStart value as render_systemd_unit wrote them."""
    words, current, quoted, chars = [], [], False, iter(value)
    for char in chars:
        if char == "\\":
            escaped = next(chars, "")
            current.append({"n": "\n"}.get(escaped, escaped))
        elif char == '"':
            quoted = not quoted
        elif char.isspace() and not quoted:
            if current:
                words.append("".join(current))
            current = []
        else:
            current.append(char)
    if current:
        words.append("".join(current))
    return [word.replace("%%", "%").replace("$$", "$") for word in words]


def write_private(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` with mode 0600, replacing the file in one step."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, data)
    finally:
        os.close(fd)
    os.replace(tmp, path)


# --- The service managers -----------------------------------------------------------


@dataclass
class State:
    """What the service manager knows about the service right now."""

    installed: bool  # the unit file exists
    loaded: bool
    running: bool
    pid: int | None = None
    last_exit: str = ""
    port: int | None = None
    log_path: Path | None = None
    runtime_root: Path | None = None


class _Manager:
    kind = ""

    def __init__(self, host: Host, label: str) -> None:
        check_label(label)
        self.host, self.label = host, label

    @property
    def unit_path(self) -> Path:
        raise NotImplementedError

    def render(self, spec: ServiceSpec) -> bytes:
        raise NotImplementedError

    def unit_settings(self, *, explicit_port: bool = False) -> tuple[int | None, Path | None, Path | None]:
        """The unit's port, log path and root; ``explicit_port`` ignores a port read from its ops file."""
        raise NotImplementedError

    def unit_argv(self) -> Sequence[str]:
        raise NotImplementedError

    def ops(self) -> OpsConfig | None:
        argv = list(self.unit_argv())
        if "--config" not in argv[:-1]:
            return None
        path = Path(argv[argv.index("--config") + 1])
        root = _runtime_root_of(argv) or self.host.cwd
        try:
            return OpsConfig(runtime_root=root, path=path, **ops_config.read_file(path))
        except ops_config.OpsConfigError as exc:
            raise ServiceError(str(exc)) from exc

    def state(self) -> State:
        raise NotImplementedError

    def stop(self) -> None:
        raise NotImplementedError

    def start(self) -> None:
        raise NotImplementedError

    def remove(self) -> None:
        raise NotImplementedError

    def _call(self, *argv: str) -> subprocess.CompletedProcess[str]:
        return self.host.run(list(argv))


class Launchd(_Manager):
    kind = "launchd LaunchAgent"

    @property
    def unit_path(self) -> Path:
        return self.host.home / "Library" / "LaunchAgents" / f"{self.label}.plist"

    @property
    def target(self) -> str:
        return f"gui/{self.host.uid}/{self.label}"

    def render(self, spec: ServiceSpec) -> bytes:
        return render_plist(spec)

    def unit_argv(self) -> Sequence[str]:
        return plistlib.loads(self.unit_path.read_bytes()).get("ProgramArguments") or []

    def unit_settings(self, *, explicit_port: bool = False) -> tuple[int | None, Path | None, Path | None]:
        try:
            unit = plistlib.loads(self.unit_path.read_bytes())
        except (OSError, plistlib.InvalidFileException, ValueError):
            return None, None, None
        log = unit.get("StandardOutPath")
        argv = unit.get("ProgramArguments") or []
        port = _given_port(argv) if explicit_port else _port_of(argv)
        return port, Path(log) if log else None, _runtime_root_of(argv)

    def _print(self) -> subprocess.CompletedProcess[str]:
        return self._call("launchctl", "print", self.target)

    def state(self) -> State:
        printed = self._print()
        # Top-level fields only: one tab deep; nested blocks are indented further.
        found = re.findall(r"^\t([a-z][a-z ]*?) = (.*)$", printed.stdout, re.M) if printed.returncode == 0 else []
        fields = dict(found)
        pid = int(fields["pid"]) if fields.get("pid", "").isdigit() else None
        last_exit = fields.get("last terminating signal") or fields.get("last exit code", "")
        port, log, runtime_root = self.unit_settings()
        return State(installed=self.unit_path.is_file(), loaded=printed.returncode == 0,
                     running=fields.get("state") == "running" and pid is not None, pid=pid,
                     last_exit=last_exit, port=port, log_path=log, runtime_root=runtime_root)

    def stop(self) -> None:
        if self._print().returncode != 0:
            return
        self._call("launchctl", "bootout", self.target)
        deadline = self.host.clock() + _STOP_WAIT_SECONDS
        while self._print().returncode == 0:
            if self.host.clock() >= deadline:
                raise ServiceError(f"launchd still lists {self.target} {_STOP_WAIT_SECONDS:.0f} s after "
                                   "`launchctl bootout`")
            self.host.sleep(_POLL_SECONDS)

    def start(self) -> None:
        for attempt in range(1, _BOOTSTRAP_ATTEMPTS + 1):
            result = self._call("launchctl", "bootstrap", f"gui/{self.host.uid}", str(self.unit_path))
            if result.returncode == 0:
                return
            if attempt < _BOOTSTRAP_ATTEMPTS:
                self.host.sleep(1.0)
        reason = (result.stderr or result.stdout).strip()
        raise ServiceError(f"`launchctl bootstrap gui/{self.host.uid} {self.unit_path}` failed "
                           f"{_BOOTSTRAP_ATTEMPTS} times: {reason}")

    def remove(self) -> None:
        self.stop()
        self.unit_path.unlink(missing_ok=True)


class Systemd(_Manager):
    kind = "systemd user unit"

    @property
    def unit(self) -> str:
        return f"{self.label}.service"

    @property
    def unit_path(self) -> Path:
        config = self.host.environ.get("XDG_CONFIG_HOME") or str(self.host.home / ".config")
        return Path(config) / "systemd" / "user" / self.unit

    def render(self, spec: ServiceSpec) -> bytes:
        return render_systemd_unit(spec).encode()

    def unit_argv(self) -> Sequence[str]:
        command = next((line.removeprefix("ExecStart=") for line in self.unit_path.read_text().splitlines()
                        if line.startswith("ExecStart=")), "")
        return _systemd_words(command)

    def kill_mode_ok(self) -> bool:
        if not self.unit_path.is_file():
            return True
        shown = self._systemctl("show", self.unit, "-p", "KillMode", check=False)
        return shown.returncode == 0 and "KillMode=process" in shown.stdout.splitlines()

    def unit_settings(self, *, explicit_port: bool = False) -> tuple[int | None, Path | None, Path | None]:
        try:
            lines = self.unit_path.read_text().splitlines()
        except OSError:
            return None, None, None
        values = dict(line.split("=", 1) for line in lines if "=" in line)
        log = values.get("StandardOutput", "")
        argv = _systemd_words(values.get("ExecStart", ""))
        port = _given_port(argv) if explicit_port else _port_of(argv)
        return (port,
                Path(log.removeprefix("append:").replace("%%", "%")) if log.startswith("append:") else None,
                _runtime_root_of(argv))

    def _systemctl(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        result = self._call("systemctl", "--user", *args)
        if check and result.returncode != 0:
            reason = (result.stderr or result.stdout).strip()
            raise ServiceError(f"`systemctl --user {' '.join(args)}` failed: {reason}")
        return result

    def state(self) -> State:
        installed = self.unit_path.is_file()
        port, log, runtime_root = self.unit_settings()
        if not installed:
            return State(installed=False, loaded=False, running=False, port=port, log_path=log, runtime_root=runtime_root)
        shown = self._systemctl("show", self.unit, "--property=LoadState,ActiveState,SubState,MainPID,"
                                "ExecMainCode,ExecMainStatus", check=False)
        fields = dict(line.split("=", 1) for line in shown.stdout.splitlines() if "=" in line)
        pid = int(fields["MainPID"]) if fields.get("MainPID", "0").isdigit() and fields.get("MainPID") != "0" else None
        last_exit = f"status {fields['ExecMainStatus']}" if fields.get("ExecMainCode", "0") != "0" else ""
        return State(installed=True, loaded=fields.get("LoadState") == "loaded",
                     running=fields.get("ActiveState") == "active" and pid is not None, pid=pid,
                     last_exit=last_exit, port=port, log_path=log, runtime_root=runtime_root)

    def stop(self) -> None:
        if self.unit_path.is_file():
            self._systemctl("daemon-reload")
            self._systemctl("stop", self.unit)

    def start(self) -> None:
        self._systemctl("enable", "--now", self.unit)

    def remove(self) -> None:
        if self.unit_path.is_file():
            self._systemctl("disable", "--now", self.unit)
            self.unit_path.unlink()
            self._systemctl("daemon-reload")


def _given_port(argv: Sequence[str]) -> int | None:
    """A unit's ``--port``; None without one."""
    argv = list(argv)
    if "--port" in argv[:-1] and argv[argv.index("--port") + 1].isdigit():
        return int(argv[argv.index("--port") + 1])
    return None


def _port_of(argv: Sequence[str]) -> int | None:
    """The port a unit's ``looper serve`` listens on: its ``--port``, else its ops file's (``--config``); None when
    neither can be read."""
    argv = list(argv)
    if (port := _given_port(argv)) is not None:
        return port
    if "--config" in argv[:-1]:
        try:
            return ops_config.read_file(Path(argv[argv.index("--config") + 1])).get("port", ops_config.DEFAULT_PORT)
        except ops_config.OpsConfigError:
            return None
    return None


def _runtime_root_of(argv: Sequence[str]) -> Path | None:
    argv = list(argv)
    if "--runtime-root" in argv[:-1]:
        return Path(argv[argv.index("--runtime-root") + 1])
    return None


def manager(host: Host, label: str) -> _Manager:
    if host.system == "Darwin":
        return Launchd(host, label)
    if host.system == "Linux":
        return Systemd(host, label)
    raise ServiceError(f"`looper service` supports macOS (launchd) and Linux (systemd), "
                       f"not {host.system or 'this system'}")


def install_probe_units(host: Host, label: str, service_text: str, timer_text: str) -> None:
    mgr = Systemd(host, f"{label}-probe")
    timer = mgr.unit_path.with_suffix(".timer")
    if mgr.unit_path.is_file() or timer.is_file():
        _stop_probe_units(host, mgr, timer)
    write_private(mgr.unit_path, service_text.encode())
    write_private(timer, timer_text.encode())
    mgr._systemctl("daemon-reload")
    mgr._systemctl("enable", "--now", f"{label}-probe.timer")


def _stop_probe_units(host: Host, mgr: Systemd, timer: Path) -> None:
    mgr._systemctl("disable", "--now", timer.name, check=False)
    mgr._systemctl("stop", timer.name, check=False)
    mgr._systemctl("stop", mgr.unit, check=False)
    mgr._systemctl("daemon-reload")
    deadline = host.clock() + _STOP_WAIT_SECONDS
    for unit in (timer.name, mgr.unit):
        while True:
            shown = mgr._systemctl("show", unit, "--property=LoadState,ActiveState,MainPID", check=False)
            fields = dict(line.split("=", 1) for line in shown.stdout.splitlines() if "=" in line)
            if ((shown.returncode == 0 or fields.get("LoadState") == "not-found")
                and fields.get("ActiveState") in ("inactive", "failed")
                and fields.get("MainPID", "0") == "0"
            ):
                break
            if host.clock() >= deadline:
                raise ServiceError(f"cannot confirm {unit} stopped within {_STOP_WAIT_SECONDS:.0f} s; "
                                   "probe units were kept")
            host.sleep(_POLL_SECONDS)


def remove_probe_units(host: Host, label: str) -> None:
    if host.system == "Darwin":
        Launchd(host, f"{label}.probe").remove()
    else:
        mgr = Systemd(host, f"{label}-probe")
        timer = mgr.unit_path.with_suffix(".timer")
        _stop_probe_units(host, mgr, timer)
        mgr.unit_path.unlink(missing_ok=True)
        timer.unlink(missing_ok=True)
        mgr._systemctl("daemon-reload")


def _probe_unit_path(host: Host, label: str) -> Path:
    return (Launchd(host, f"{label}.probe").unit_path if host.system == "Darwin"
            else Systemd(host, f"{label}-probe").unit_path.with_suffix(".timer"))


def _install_probe(host: Host, ops: OpsConfig, label: str, runtime_root: Path, port: int | None) -> str:
    path = _probe_unit_path(host, label)
    paths = (path,) if host.system == "Darwin" else (path.with_suffix(".service"), path)
    try:
        previous = {p: p.read_bytes() for p in paths if p.is_file()}
    except OSError as exc:
        # No changes are safe without a complete snapshot.
        return f"probe      failed to update: {exc}; kept the previous probe"
    if not ops.probe_notify_chat:
        remove_probe_units(host, label)
        return (f"probe      not configured: add [probe] to {ops.path} "
                "to be alerted when this service stops answering")
    try:
        spec = build_probe_spec(host, label=label, runtime_root=runtime_root, config=ops.path, port=port)
        if host.system == "Darwin":
            mgr = Launchd(host, f"{label}.probe")
            mgr.stop()
            write_private(mgr.unit_path, render_probe_plist(spec))
            mgr.start()
        else:
            install_probe_units(host, label, *render_probe_systemd(spec))
    except (OSError, ServiceError) as exc:
        # A probe failure must not turn a successfully started server into a failed install.
        reason = str(exc)
        if previous:
            try:
                for new_path in paths:
                    if new_path not in previous:
                        new_path.unlink(missing_ok=True)
                for old_path, data in previous.items():
                    # Atomic replacement may have failed without changing the old file.
                    if not old_path.is_file() or old_path.read_bytes() != data:
                        write_private(old_path, data)
                if host.system == "Darwin":
                    Launchd(host, f"{label}.probe").start()
                else:
                    mgr = Systemd(host, f"{label}-probe")
                    results = [mgr._systemctl("daemon-reload", check=False),
                               mgr._systemctl("enable", "--now", path.name, check=False)]
                    if errors := [(r.stderr or r.stdout).strip() for r in results if r.returncode]:
                        raise ServiceError("; ".join(errors))
            except (OSError, ServiceError) as restore:
                return f"probe      failed to update: {reason}; restoring it failed: {restore}"
            return f"probe      failed to update: {reason}; kept the previous probe"
        try:
            remove_probe_units(host, label)
        except (OSError, ServiceError) as cleanup:
            reason += f"; cleanup failed: {cleanup}"
        return f"probe      failed to load: {reason}"
    return f"probe      {path} every {PROBE_INTERVAL_SECONDS} s → {ops.probe_notify_channel} {ops.probe_notify_chat[:6]}…"


def _probe_matches(host: Host, label: str, ops: OpsConfig, port: int | None) -> bool:
    """An installed probe must use serve's config, operator token root and port source."""
    mgr = manager(host, f"{label}.probe" if host.system == "Darwin" else f"{label}-probe")
    if not mgr.unit_path.is_file() or not _probe_unit_path(host, label).is_file():
        return False
    argv = list(mgr.unit_argv())
    return ("--config" in argv[:-1] and Path(argv[argv.index("--config") + 1]) == ops.path
            and _runtime_root_of(argv) == ops.runtime_root and _given_port(argv) == port)


def _probe_status(host: Host, label: str, runtime_root: Path | None) -> list[str]:
    from .probe import _read_state

    installed = _probe_unit_path(host, label).is_file()
    if host.system == "Linux":
        installed = installed and _probe_unit_path(host, label).with_suffix(".service").is_file()
    state = _read_state(runtime_root / ".local/probe/state.json") if runtime_root else None
    last = (f"{state.last_sample_at.isoformat()} {state.last_verdict or 'unknown'}"
            if state and state.last_sample_at else "no check yet")
    if state and state.alert_started_at:
        last += f"; alert since {state.alert_started_at.isoformat()}"
    if state and state.last_send_error:
        last += f"; {state.last_send_error}"
    return [f"probe      {'installed' if installed else 'not installed'}", f"last check {last}"]


# --- The commands ------------------------------------------------------------------


@dataclass
class Serving:
    pid: int | None
    status: dict


class ServiceStarting(ServiceError):
    """The readiness deadline passed without evidence that the new process exited."""

    def __init__(self, message: str, last_startup_step: str | None) -> None:
        super().__init__(message)
        self.last_startup_step = last_startup_step


def _last_startup_step(log_path: Path | None, offset: int) -> str | None:
    step = None
    if log_path is None:
        return step
    try:
        with log_path.open("rb") as source:
            # Only this start's entries count; tolerate a truncated log.
            source.seek(offset if log_path.stat().st_size >= offset else 0)
            for line in source:
                if b"startup step: " in line:
                    step = line.split(b"startup step: ", 1)[1].decode(errors="replace").strip()
    except OSError:
        pass
    return step


def _start_and_wait(mgr: _Manager, port: int, log_path: Path | None, timeout: float,
                    runtime_root: Path | None, address: str = "127.0.0.1", *, tls: bool = False) -> Serving:
    """Start the stopped service on a free ``port`` and wait until it answers ``POST /api/v1/system/status``."""
    host = mgr.host
    if host.port_in_use(port, address):
        raise ServiceError(f"port {port} is in use by another process, so the service is installed but not "
                           "started; stop that process (or install again with another --port), then run "
                           "`looper service restart`")
    try:
        log_offset = log_path.stat().st_size if log_path else 0
    except OSError:
        log_offset = 0
    mgr.start()
    deadline = host.clock() + timeout
    seen_running = False
    pid = None
    while True:
        token = operator_auth.read_token(runtime_root) if runtime_root is not None else None
        effective_tls = tls or _server_tls(runtime_root)
        status = host.get_status(port, token, address, **_tls_kwargs(host.get_status, tls=effective_tls, runtime_root=runtime_root))
        if status is not None:
            return Serving(pid=mgr.state().pid, status=status)
        state = mgr.state()
        pid = state.pid or pid
        alive = state.running or (pid is not None and host.pid_alive(pid))
        seen_running = seen_running or alive
        if not alive and (seen_running or not state.loaded
                          or state.last_exit not in ("", "(never exited)")):
            raise ServiceError(f"the service exited before answering on port {port} "
                               f"({_describe(state)}); see {log_path}{_log_tail(log_path)}")
        if host.clock() >= deadline:
            if alive:
                step = _last_startup_step(log_path, log_offset)
                progress = f"; last startup step: {step}" if step else "; no startup step logged yet"
                raise ServiceStarting(
                    f"the service did not answer on port {port} within {timeout:.0f} s "
                    f"({_describe(state)}); it is still starting; do not restart it{progress}; "
                    f"see {log_path}{_log_tail(log_path)}", step)
            raise ServiceError(f"the service did not answer on port {port} within {timeout:.0f} s "
                               f"({_describe(state)}); see {log_path}{_log_tail(log_path)}")
        host.sleep(min(1.0, max(0.0, deadline - host.clock())))


def _log_tail(log_path: Path | None, lines: int = 15) -> str:
    try:
        tail = log_path.read_text(errors="replace").splitlines()[-lines:] if log_path else []
    except OSError:
        return ""
    return ("\n  " + "\n  ".join(tail)) if tail else ""


def _describe(state: State) -> str:
    if state.running:
        text = f"running, pid {state.pid}"
    elif state.loaded:
        text = "loaded, not running"
    else:
        text = "not loaded"
    return f"{text}, last exit {state.last_exit}" if state.last_exit and state.last_exit != "(never exited)" else text


def _refuse_exposed(ops: OpsConfig | None) -> None:
    """Refuse, before anything stops, a start that ``looper serve`` would refuse for its bind address and password."""
    from . import exposure

    if ops is not None and (verdict := exposure.preflight(ops)).kind is exposure.Kind.REFUSE:
        raise ServiceError(f"{verdict.message} The installed service was not stopped or changed.")


# --- A database that runs in Docker ------------------------------------------------------
#
# A Mac whose PostgreSQL runs in a Docker container loses the database when Docker Desktop does
# not start after a reboot. The service then fails without saying why. These helpers detect that
# case with read-only Docker CLI calls; they never start Docker or a container.


class DockerState(StrEnum):
    """What a side-effect-free probe found about the Docker that hosts the local database."""

    NOT_APPLICABLE = "not_applicable"  # the database is remote, or nothing says it runs in Docker
    DOCKER_NOT_RUNNING = "docker_not_running"  # a Docker-hosted database, but `docker info` cannot reach a daemon
    CONTAINER_NOT_RUNNING = "container_not_running"  # Docker is up, but the database container is not
    RUNNING = "running"  # the database container shows up in `docker ps`


def _docker_container_name(backup_command: Sequence[str]) -> str | None:
    """The container named by ``docker exec [flags] <container> ...`` in the backup command, else None."""
    if not backup_command or Path(backup_command[0]).name != "docker":
        return None
    words = list(backup_command[1:])
    if not words or words[0] != "exec":
        return None
    return next((word for word in words[1:] if not word.startswith("-")), None)


def _docker_database(ops: OpsConfig, path: str) -> tuple[str | None, int | None] | None:
    """The ``(container name, published port)`` of a Docker-hosted local database, read from config only.

    None when the database is not on a loopback host, or neither the backup command nor a Docker CLI on
    PATH says it runs in Docker. Never runs Docker.
    """
    if not ops.database_url:
        return None
    try:
        parts = urlsplit(ops.database_url)
    except ValueError:
        return None
    if parts.hostname not in _LOCAL_DATABASE_HOSTS:
        return None
    name = _docker_container_name(ops.backup_command)
    if name is None and shutil.which("docker", path=path) is None:
        return None
    return name, parts.port


def _docker_env(host: Host) -> dict[str, str]:
    """Only what locating and talking to the daemon needs: PATH, HOME and Docker's own settings; no service secrets."""
    env = {"PATH": host.environ.get("PATH", "")}
    for name in ("HOME", *child_env.BACKUP_NAMES):
        if host.environ.get(name):
            env[name] = host.environ[name]
    return env


def _docker(host: Host, argv: Sequence[str], *, timeout: float) -> subprocess.CompletedProcess[str] | None:
    """Run a read-only Docker CLI call. None when there is no ``docker`` on PATH or it cannot complete in time;
    a non-zero exit is returned, so the caller can tell a stopped daemon from a missing CLI."""
    if shutil.which("docker", path=host.environ.get("PATH", "")) is None:
        return None
    try:
        return subprocess.run(["docker", *argv], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                              timeout=timeout, env=_docker_env(host))
    except (OSError, subprocess.SubprocessError):
        return None


def _docker_ps_names(host: Host, *filters: str) -> list[str]:
    """The names of the running containers ``docker ps`` lists for the given filters; [] on any failure."""
    result = _docker(host, ["ps", "--format", "{{.Names}}", *filters], timeout=_DOCKER_PS_TIMEOUT_SECONDS)
    if result is None or result.returncode != 0:
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def _docker_container_running(host: Host, name: str | None, port: int | None) -> bool:
    # `name=` matches as a substring, so require the exact name; the published-port filter is non-empty on a match.
    if name is not None and name in _docker_ps_names(host, "--filter", f"name={name}"):
        return True
    return port is not None and bool(_docker_ps_names(host, "--filter", f"publish={port}"))


def docker_state(host: Host, ops: OpsConfig) -> DockerState:
    """The state of the Docker that hosts the local database, without starting anything.

    Not applicable for a remote database or one that is not Docker-hosted, so the common case makes no
    Docker call at all. Otherwise ``docker info`` decides whether the daemon is up (a 3 s timeout at most),
    and ``docker ps`` whether the named container or the one publishing the database port is running.
    """
    target = _docker_database(ops, host.environ.get("PATH", ""))
    if target is None:
        return DockerState.NOT_APPLICABLE
    name, port = target
    info = _docker(host, ["info"], timeout=_DOCKER_INFO_TIMEOUT_SECONDS)
    if info is None or info.returncode != 0:
        return DockerState.DOCKER_NOT_RUNNING
    if _docker_container_running(host, name, port):
        return DockerState.RUNNING
    return DockerState.CONTAINER_NOT_RUNNING


def docker_status_line(host: Host, ops: OpsConfig) -> str | None:
    """The one-line hint ``service status`` adds when the database's Docker is down while the service is down or
    degraded, else None (including a healthy answer whose database container is running)."""
    state = docker_state(host, ops)
    if state is DockerState.NOT_APPLICABLE or state is DockerState.RUNNING:
        return None
    if state is DockerState.DOCKER_NOT_RUNNING:
        return ("the database runs in Docker and Docker is not running — start Docker Desktop "
                f"(and enable '{_DOCKER_START_AT_LOGIN}')")
    if (name := _docker_container_name(ops.backup_command)):
        return (f"the database runs in Docker container {name!r} and it is not running — start it in Docker Desktop "
                f"(and enable '{_DOCKER_START_AT_LOGIN}')")
    return ("the database's Docker container is not running — start it in Docker Desktop "
            f"(and enable '{_DOCKER_START_AT_LOGIN}')")


def docker_install_note(host: Host, ops: OpsConfig) -> str | None:
    """The one-time macOS install recommendation for a Docker-hosted database; None otherwise. Changes no setting."""
    if host.system != "Darwin" or _docker_database(ops, host.environ.get("PATH", "")) is None:
        return None
    return (f"the database runs in Docker: enable Docker Desktop's '{_DOCKER_START_AT_LOGIN}' "
            "so it is running again after a restart")


def install(host: Host, ops: OpsConfig, *, label: str = DEFAULT_LABEL, port: int | None = None,
            extra_env: Sequence[str] = (), timeout: float = DEFAULT_TIMEOUT_SECONDS) -> str:
    """Write the unit for ``ops``, reload it and wait until it serves. Keep an installed unit's explicit port
    unless a new flag selects one; otherwise the service reads its port from the ops file.
    """
    mgr = manager(host, label)
    if not os.path.lexists(ops.path):
        raise ServiceError(f"no ops file at {ops.path}: run `looper config init-ops` first, which writes it from the "
                           "settings in effect")
    if transient := [str(source) for source in ops.sources.values()
                     if source.origin is ops_config.Origin.ENVIRONMENT]:
        raise ServiceError(f"{', '.join(transient)} still comes from the environment, which the unit does not carry; "
                           f"set these settings in {ops.path} before installing (the existing service is unchanged)")
    _refuse_exposed(ops)
    if port is None:
        port, _, _ = mgr.unit_settings(explicit_port=True)
    runtime_root = _absolute_root(host, ops.runtime_root)
    spec = build_spec(host, label=label, port=port, runtime_root=runtime_root, config=ops.path,
                      extra_env=extra_env, tls_self_signed=ops.tls_self_signed)
    runtime_root.mkdir(mode=0o700, parents=True, exist_ok=True)  # private before logs/ under it (operator_auth)
    spec.log_path.parent.mkdir(parents=True, exist_ok=True)
    first_start = not os.path.lexists(operator_auth.token_path(runtime_root))
    write_private(mgr.unit_path, mgr.render(spec))
    mgr.stop()
    serving_port = port if port is not None else ops.port
    address = _connect_address(ops.host)
    # The new unit can start later even if this attempt fails. Synchronize its probe first.
    # Persist only serve's explicit override; otherwise each probe reads the current ops port.
    probe_report = _install_probe(host, ops, label, runtime_root, port)
    serving = _start_and_wait(mgr, serving_port, spec.log_path, timeout, runtime_root, address, tls=ops.tls_self_signed)
    tls_active = _server_tls(runtime_root, ops, spec.argv)
    names = [name for name, _ in spec.env]
    dropped = sorted(name for name in host.environ if name.startswith(FORMER_PREFIXES) and name not in names
                     and name not in ops_config.VARIABLES and name not in ("LOOPER_RUNTIME_ROOT", "LOOPX_RUNTIME_ROOT"))
    lines = [
        f"installed {label} ({mgr.kind}); it starts at login and again after a crash",
        f"  unit       {mgr.unit_path}",
        "             mode 0600: it holds the captured environment, which can hold API keys",
        f"  command    {shlex.join(spec.argv)}",
        f"  directory  {spec.working_dir}",
        f"  ops file   {ops.path} (the database URL and the other settings; no database URL is in the unit)",
        f"  env        {', '.join(names) if names else '(none)'}",
        f"  log        {spec.log_path}",
        f"  serving    {_base_url(address, serving_port, tls=tls_active)} (pid {serving.pid or 'unknown'})",
        f"  {probe_report}",
    ]
    lines += _sign_in_lines(host, runtime_root, first_start)
    lines += [f"  not copied {', '.join(dropped)}: install no longer copies every LOOPER_*, ANTHROPIC_* and LARK_* "
              "variable; add --env NAME for one the service needs"] if dropped else []
    lines += [f"  warning    {warning}" for warning in ops.warnings]
    if host.system == "Linux":
        lines.append("  note       to run it without a login session too: loginctl enable-linger $USER")
    if (docker_note := docker_install_note(host, ops)) is not None:
        lines.append(f"  note       {docker_note}")
    return "\n".join(lines)


def _sign_in_lines(host: Host, runtime_root: Path, first_start: bool) -> list[str]:
    """What a new installation shows once: the dashboard sign-in that its first start generated (on a terminal only;
    anywhere else just the command that shows it), and a client file for ``loopercli`` made from the same root."""
    from .. import loopercli

    lines: list[str] = []
    if first_start:
        try:
            credentials = operator_auth.read_credentials(runtime_root)
        except (operator_auth.OperatorTokenError, OSError):
            credentials = None
        if credentials is not None and sys.stdout.isatty():
            lines += ["  sign-in    shown once; the dashboard password is kept in "
                      f"{runtime_root / operator_auth.CREDENTIALS_FILE} (mode 0600) until you change it with "
                      "looper auth set-password, which deletes it; looper auth show-password shows it again",
                      f"             user      {credentials.user}", f"             password  {credentials.password}"]
        elif credentials is not None:
            lines.append("  sign-in    a dashboard user name and password were generated; run looper auth "
                         "show-password in a terminal to read them")
    client_path = loopercli.client_file(None, host.environ)
    try:
        lines.append(f"  loopercli  {loopercli.login_local(runtime_root, client_path)}")
    except (loopercli.CliError, OSError) as exc:
        lines.append(f"  loopercli  not set up ({exc}); run loopercli login --local when the service is up")
    return lines


def restart(host: Host, *, label: str = DEFAULT_LABEL, timeout: float = DEFAULT_TIMEOUT_SECONDS,
            drain: bool = False, drain_timeout: float = 1200, no_force: bool = False) -> str:
    if drain:
        return _planned_restart(host, label=label, timeout=timeout, drain_timeout=drain_timeout,
                                no_force=no_force)
    mgr = manager(host, label)
    if not mgr.unit_path.is_file():
        raise ServiceError(f"{label} is not installed; run `looper service install`")
    port, log_path, runtime_root = mgr.unit_settings()
    if port is None:
        raise ServiceError(f"{mgr.unit_path} names no --port; run `looper service install` again")
    ops = mgr.ops()
    _refuse_exposed(ops)
    address = _connect_address(ops.host if ops else "127.0.0.1")
    before = mgr.state().pid
    mgr.stop()
    probe_report = ""
    explicit_port = mgr.unit_settings(explicit_port=True)[0]
    if ops and ops.probe_notify_chat and not _probe_matches(host, label, ops, explicit_port):
        probe_report = "\n  " + _install_probe(host, ops, label, ops.runtime_root, explicit_port)
    argv = list(mgr.unit_argv()) if mgr.unit_path.is_file() else []
    tls_hint = _server_tls(None, ops, argv)
    serving = _start_and_wait(mgr, port, log_path, timeout, runtime_root, address, tls=tls_hint)
    tls_active = _server_tls(runtime_root, ops, argv)
    return (f"restarted {label}: pid {before or 'none'} -> {serving.pid or 'unknown'}, "
            f"serving {_base_url(address, port, tls=tls_active)}{probe_report}")


def uninstall(host: Host, *, label: str = DEFAULT_LABEL) -> str:
    mgr = manager(host, label)
    probe_error = None
    try:
        remove_probe_units(host, label)
    except (ServiceError, OSError) as exc:
        probe_error = exc
    try:
        state = mgr.state()
    finally:
        mgr.remove()
    if not state.installed and not state.loaded and probe_error is None:
        return f"{label} is not installed"
    if probe_error is not None:
        raise ServiceError(f"uninstalled {label}; probe cleanup failed: {probe_error}; run uninstall again")
    kept = f"; the log stays at {state.log_path}" if state.log_path else ""
    return f"uninstalled {label}: stopped it and removed {mgr.unit_path}{kept}"


def status(host: Host, *, label: str = DEFAULT_LABEL) -> tuple[int, str]:
    """The status report, and 0 when the service runs and answers on its port, else 1."""
    mgr = manager(host, label)
    state = mgr.state()
    if not state.installed and not state.loaded:
        return 1, "\n".join([
            f"{label}: not installed (`looper service install` runs looper serve in the background)",
            *_probe_status(host, label, state.runtime_root),
        ])
    lines = [
        f"service    {label} ({mgr.kind})",
        f"unit       {mgr.unit_path}" + ("" if state.installed else " (missing; the service is still loaded)"),
        f"state      {_describe(state)}",
        f"log        {state.log_path or 'unknown'}",
    ]
    if isinstance(mgr, Systemd) and not mgr.kill_mode_ok():
        lines.append(f"warning    {_KILL_MODE_WARNING}")
    try:
        ops = mgr.ops()
    except (ServiceError, OSError):
        ops = None
    try:
        argv = list(mgr.unit_argv()) if state.installed else []
    except (ServiceError, OSError, ValueError):
        argv = []
    address = _connect_address(ops.host if ops else "127.0.0.1")
    tls_active = _server_tls(state.runtime_root, ops, argv)
    token = operator_auth.read_token(state.runtime_root) if state.runtime_root is not None else None
    answer = (host.get_status(state.port, token, address,
                              **_tls_kwargs(host.get_status, tls=tls_active, runtime_root=state.runtime_root))
              if state.port else None)
    # The database-backed status API answers 503 (no JSON status) while serve is degraded; the unauthenticated
    # liveness route then carries the typed degraded body instead.
    degraded_body = (host.get_degraded_health(
        state.port, address=address,
        **_tls_kwargs(host.get_degraded_health, tls=tls_active, runtime_root=state.runtime_root))
        if state.port and answer is None else None)
    # Failed checks can indicate a Docker database problem even when the API still answers (exit 0).
    checks_degraded = False
    if state.port is None:
        lines.append("api        unknown port")
    elif degraded_body is not None:
        degraded_lines = degraded.describe_degraded_health(degraded_body)
        lines.append(f"api        {_base_url(address, state.port, tls=tls_active)}{degraded.HEALTH_PATH}: {degraded_lines[0]}")
        lines.extend(f"           {line}" for line in degraded_lines[1:])
    elif answer is None:
        lines.append(f"api        {_base_url(address, state.port, tls=tls_active)}/api/v1/system/status: no answer")
    elif answer.get("status") == "unauthorized":
        path = operator_auth.token_path(state.runtime_root) if state.runtime_root is not None else "unknown"
        lines.append(f"api        {_base_url(address, state.port, tls=tls_active)}/api/v1/system/status: unauthorized "
                     f"(the operator token in {path} was refused)")
    else:
        tasks = answer.get("tasks") or {}
        checks = [check for check in answer.get("checks") or [] if isinstance(check, dict)]
        failing = [check.get("label", "?") for check in checks if check.get("status") == "fail"]
        warnings = [check.get("label", "?") for check in checks if check.get("status") == "warn"]
        checks_degraded = bool(failing)
        lines.append(f"api        {_base_url(address, state.port, tls=tls_active)}/api/v1/system/status: {answer.get('status', '?')}, "
                     f"{tasks.get('total', '?')} task(s), {tasks.get('running', '?')} running"
                     + (f"; check problems: {', '.join(failing)}" if failing else "")
                     + (f"; check warnings: {', '.join(warnings)}" if warnings else ""))
    lines.extend(_probe_status(host, label, state.runtime_root))
    # Degraded is the process answering, not a healthy service: keep the non-zero exit so monitors notice.
    code = 0 if state.running and answer is not None and degraded_body is None else 1
    if ops is not None and (code == 1 or checks_degraded) and (docker_line := docker_status_line(host, ops)) is not None:
        lines.append(f"docker     {docker_line}")
    return code, "\n".join(lines)


def doctor_check(host: Host | None = None, label: str = DEFAULT_LABEL) -> Check:
    """The ``looper doctor`` line: is the background service installed and running? Never a failure."""
    host = host or Host.current()
    try:
        mgr = manager(host, label)
        state = mgr.state()
    except ServiceError as exc:
        return Check("service", "Service", SKIP, f"not checked: {exc}")
    if not state.installed and not state.loaded:
        return Check("service", "Service", SKIP, f"{label} not installed (optional: `looper service install`)")
    if isinstance(mgr, Systemd) and not mgr.kill_mode_ok():
        return Check("service", "Service", WARN, _KILL_MODE_WARNING, "looper service install")
    if state.running:
        return Check("service", "Service", OK, f"{label} running (pid {state.pid})")
    return Check("service", "Service", WARN, f"{label} installed but not running ({_describe(state)})",
                 f"run `looper service restart`; the log is {state.log_path or 'under the runtime root'}")


def _checked(host: Host, argv: Sequence[str], *, installing: bool = False,
             env: Mapping[str, str] | None = None) -> str:
    kwargs = {"env": env} if env is not None else {}
    result = (_run(argv, timeout=600, **kwargs) if installing and host.run is _run else host.run(argv, **kwargs))
    if result.returncode:
        raise ServiceError(f"`{shlex.join(argv)}` failed: {(result.stderr or result.stdout).strip()}")
    return result.stdout.strip()


def _swap_directory(staged: Path, destination: Path) -> None:
    """Publish a complete build with one rename, including an existing nonempty dist."""
    # mkdtemp is private; published assets must remain readable by the server.
    staged.chmod(0o755)
    for path in staged.rglob("*"):
        if not path.is_symlink():
            path.chmod(0o755 if path.is_dir() else 0o644)
    if not destination.exists():
        os.replace(staged, destination)
        return
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename = libc.renamex_np
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        result = rename(os.fsencode(staged), os.fsencode(destination), 2)  # RENAME_SWAP
    elif sys.platform == "linux":
        rename = libc.renameat2
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        result = rename(-100, os.fsencode(staged), -100, os.fsencode(destination), 2)  # RENAME_EXCHANGE
    else:
        raise ServiceError("atomic dashboard replacement requires macOS or Linux")
    if result != 0:
        error = ctypes.get_errno()
        raise ServiceError(f"cannot atomically publish the dashboard: {os.strerror(error)}")


@contextmanager
def _dashboard_safe_wheel(source: str, directory: Path):
    """Keep installers from deleting or overwriting assets served by the live process."""
    prefix = "looper/web/dashboard/"
    package_root = Path(__file__).resolve().parents[2]
    protected = {}
    dashboard_rows = []
    target_record = None
    with tempfile.TemporaryDirectory(prefix=".wheel-upgrade-", dir=directory) as temporary:
        filtered = Path(temporary) / Path(source).name
        with zipfile.ZipFile(source) as original, zipfile.ZipFile(filtered, "w") as output:
            for entry in original.infolist():
                if entry.filename.startswith(prefix):
                    continue
                data = original.read(entry)
                if entry.filename.endswith(".dist-info/RECORD"):
                    parts = Path(entry.filename).parts
                    if len(parts) != 2 or not parts[0].startswith("looper-"):
                        raise ServiceError("wheel contains an unsafe package record path")
                    target_record = package_root / entry.filename
                    rows = list(csv.reader(io.StringIO(data.decode())))
                    dashboard_rows = [row for row in rows if row and row[0].startswith(prefix)]
                    record = io.StringIO()
                    csv.writer(record).writerows(row for row in rows if not row or not row[0].startswith(prefix))
                    data = record.getvalue().encode()
                output.writestr(entry, data)
        try:
            # Uninstall follows the old RECORD; excluding assets only from the
            # incoming wheel would still leave the live directory empty.
            for record in package_root.glob("looper-*.dist-info/RECORD"):
                data = record.read_bytes()
                rows = list(csv.reader(io.StringIO(data.decode())))
                protected[record] = data
                with record.open("w", newline="") as output:
                    csv.writer(output).writerows(row for row in rows if not row or not row[0].startswith(prefix))
            yield str(filtered)
        except BaseException:
            for record, data in protected.items():
                if record.is_file():
                    record.write_bytes(data)
            raise
        else:
            # Preserve ownership for a later full reinstall/uninstall, including
            # pip/uv's generated console scripts and installation metadata.
            if target_record is not None and target_record.is_file():
                with target_record.open("a", newline="") as output:
                    csv.writer(output).writerows(dashboard_rows)


def _tool_environment(host: Host) -> dict[str, str]:
    """The caller's environment for the upgrade's uv, npm and installers, without what makes a Python child import
    from, or a tool target, another environment: every PYTHON* variable and an active virtual environment.
    Package sources, proxies, certificates and caches stay."""
    return {name: value for name, value in host.environ.items()
            if not name.startswith("PYTHON") and name != "VIRTUAL_ENV"}


def _wheel_install_environment(host: Host, package_root: Path) -> dict[str, str]:
    # Inspect the interpreter's prefix scheme, then use that same prefix for both
    # installers. An editable checkout or a user/target install is not this scheme.
    output = _checked(host, [host.executable, "-I", "-c",
        "import json, sys, sysconfig; "
        "paths = sysconfig.get_paths(scheme=sysconfig.get_preferred_scheme('prefix')); "
        "print(json.dumps([sys.prefix, paths['purelib'], paths['platlib']]))"])
    prefix, purelib, platlib = map(Path, json.loads(output))
    if not all(path.is_absolute() for path in (prefix, purelib, platlib)):
        raise ServiceError("cannot resolve the service interpreter's installation paths")
    if package_root.resolve() not in (purelib.resolve(), platlib.resolve()):
        raise ServiceError(f"the service package in {package_root} is outside the interpreter's installation "
                           f"paths {purelib} and {platlib}; refusing to install a wheel")
    redirects = {"PIP_TARGET", "PIP_PREFIX", "PIP_ROOT", "PIP_USER", "PIP_PYTHON",
                 "UV_TARGET", "UV_PREFIX", "UV_PYTHON", "UV_PROJECT_ENVIRONMENT", "UV_SYSTEM_PYTHON",
                 "UV_CONFIG_FILE"}
    # PIP_CONFIG_FILE=/dev/null disables global, user and venv-local pip config;
    # uv's no-config mode likewise prevents project/user config from retargeting.
    return {**{name: value for name, value in _tool_environment(host).items() if name not in redirects},
            "PIP_CONFIG_FILE": os.devnull, "PIP_PREFIX": str(prefix), "UV_NO_CONFIG": "true"}


def _install_wheel(host: Host, source: str, *, dependencies: bool, environment: Mapping[str, str]) -> None:
    # uv tool environments omit pip; target that same interpreter with uv's pip interface.
    has_pip = host.run([host.executable, "-I", "-m", "pip", "--version"], env=environment).returncode == 0
    command = ([host.executable, "-I", "-m", "pip", "install", "--force-reinstall"] if has_pip else
               ["uv", "pip", "install", "--python", host.executable, "--reinstall"])
    _checked(host, [*command, "--prefix", environment["PIP_PREFIX"],
                   *([] if dependencies else ["--no-deps"]), source], installing=True, env=environment)


class _InstallFailed(ServiceError):
    """The target's dependencies failed to install after the stop; the checkout was put back
    unless ``keep_stopped`` says it could not be, in which case the service must stay stopped."""

    keep_stopped = False


def _sync_command(host: Host, project: Path) -> list[str]:
    # Keep deploy's test extra and any other packages already in the venv.
    return ["uv", "sync", "--project", str(project), "--python", host.executable, "--extra", "test", "--inexact"]


class TargetOpsFileError(ServiceError):
    """The upgrade target cannot read (or cannot check) the service's ops file; nothing was stopped or installed."""


# Runs in a child interpreter started with -I against a private copy of the target's looper sources:
# the target's own ``ops_config.read_file`` decides whether the target can start on this ops file.
_TARGET_OPS_CHECK = r"""
import importlib, json, sys, types
from pathlib import Path
sources, ops_file, runtime_root = sys.argv[1], sys.argv[2], sys.argv[3]
def done(**answer):
    print(json.dumps(answer))
    raise SystemExit(0)
sys.path.insert(0, sources)
try:
    module = importlib.import_module("looper.ops_config")
except BaseException as exc:
    done(status="load-failed", message=f"{type(exc).__name__}: {exc}")
if not str(getattr(module, "__file__", "")).startswith(sources):
    done(status="load-failed", message="the target's ops_config did not load from its own sources")
read_file = getattr(module, "read_file", None)
if not callable(read_file):
    done(status="no-read-file", message="ops_config has no read_file")
try:
    values = read_file(Path(ops_file))
except BaseException as exc:
    if type(exc).__name__ == "OpsConfigError":
        done(status="refused", message=str(exc))
    done(status="load-failed", message=f"{type(exc).__name__}: {exc}")
# A target that checks who may reach it before it starts says so here, before anything is stopped.
if not runtime_root:
    done(status="ok", message="")
try:
    exposure = importlib.import_module("looper.agents.exposure")
except ModuleNotFoundError as exc:
    if exc.name != "looper.agents.exposure":
        done(status="load-failed", message=f"{type(exc).__name__}: {exc}")
    done(status="ok", message="")
except BaseException as exc:
    done(status="load-failed", message=f"{type(exc).__name__}: {exc}")
try:
    verdict = exposure.preflight(types.SimpleNamespace(host=values.get("host", "127.0.0.1"),
                                                        public_url=values.get("public_url", ""),
                                                        runtime_root=Path(runtime_root)))
except BaseException as exc:
    done(status="load-failed", message=f"{type(exc).__name__}: {exc}")
if verdict.kind.value == "refuse":
    done(status="exposure-refused", message=verdict.message)
done(status="ok", message="")
"""


def _check_target_ops_file(host: Host, source: str, *, wheel: bool, ops_path: Path | None, version: str,
                           runtime_root: Path | None = None, skip: bool = False) -> None:
    """Refuse, before anything stops, a target whose own ops-file reader rejects the service's ops file.

    A rollback to a version older than the ops file (a newer section or key) would otherwise install,
    stop the service and only then fail to start. Without an ops file (no ``--config``) there is nothing to check."""
    if ops_path is None or skip:
        return
    cannot = (f"the target {version} cannot check the ops file {ops_path} (add --skip-ops-check to upgrade "
              "without this check; nothing was stopped or installed)")
    with tempfile.TemporaryDirectory(prefix="looper-ops-check-") as directory:
        sources = Path(directory) / "sources"
        sources.mkdir()
        try:
            if wheel:
                with zipfile.ZipFile(source) as archive:
                    members = [entry for entry in archive.infolist()
                               if entry.filename.startswith("looper/") and entry.filename.endswith(".py")
                               and not entry.is_dir()]
                    for entry in members:
                        relative = Path(entry.filename)
                        if relative.is_absolute() or ".." in relative.parts:
                            raise TargetOpsFileError(f"{cannot}: the wheel contains an unsafe path")
                        (sources / relative).parent.mkdir(parents=True, exist_ok=True)
                        (sources / relative).write_bytes(archive.read(entry))
            else:
                archive_path = Path(directory) / "looper.tar"
                _checked(host, ["git", "-C", str(host.cwd), "archive", "--format=tar", "--output", str(archive_path),
                                source, "--", "looper"])
                with tarfile.open(archive_path) as bundle:
                    members = [m for m in bundle.getmembers() if m.isfile() and m.name.endswith(".py")]
                    bundle.extractall(sources, members=members, filter="data")
        except ServiceError as exc:
            if isinstance(exc, TargetOpsFileError):
                raise
            raise TargetOpsFileError(f"{cannot}: {exc}") from None
        except (OSError, tarfile.TarError, zipfile.BadZipFile) as exc:
            raise TargetOpsFileError(f"{cannot}: {exc}") from None
        if not (sources / "looper/ops_config.py").is_file():
            raise TargetOpsFileError(f"{cannot}: it has no looper/ops_config.py")
        result = host.run([host.executable, "-I", "-c", _TARGET_OPS_CHECK, str(sources), str(ops_path),
                           str(runtime_root or "")])
        try:
            answer = json.loads(result.stdout.strip().splitlines()[-1]) if result.returncode == 0 else {}
        except (ValueError, IndexError):
            answer = {}
        status, message = answer.get("status"), str(answer.get("message", ""))
        if status == "ok":
            return
        if status == "exposure-refused":
            raise TargetOpsFileError(f"the target {version} would refuse to start this server. {message} "
                                     "The installed service was not stopped or changed.")
        if status == "refused":
            hint = ""
            found = re.search(r"unknown section \[([^\]]+)\]", message)
            if found:
                hint = f"remove [{found.group(1)}] from {ops_path} (it is not known to {version}), then run the command again"
            else:
                found = re.search(r"unknown key (\S+?);", message)
                if found:
                    hint = f"remove {found.group(1)} from {ops_path} (it is not known to {version}), then run the command again"
                else:
                    hint = f"change {ops_path} so {version} accepts it, then run the command again"
            raise TargetOpsFileError(f"the target {version} cannot read the service's ops file; its own message: "
                                     f"{message}. Nothing was stopped or installed. Next step: {hint}")
        detail = message or (result.stderr or result.stdout).strip() or "its ops-file reader did not answer"
        raise TargetOpsFileError(f"{cannot}: {detail}")


def _sync_check_command(host: Host, project: Path) -> list[str]:
    """uv's own verdict on the sync, without the project itself: exit 0 only when the environment already holds
    the lock's dependencies; it changes nothing and, with the lock frozen, needs no network."""
    return [*_sync_command(host, project), "--no-install-project", "--frozen", "--check", "--dry-run"]


def _site_packages(environment: Path) -> list[Path]:
    return sorted([*environment.glob("lib*/python*/site-packages"), *environment.glob("Lib/site-packages")])


def _environment_snapshot(environment: Path) -> frozenset[tuple[str, int, int]] | None:
    """Every distribution record of a virtual environment as (path, inode, modification time): any install, removal
    or reinstall changes it. One listing per site-packages and one stat per record, no file opened; None: unreadable."""
    records: set[tuple[str, int, int]] = set()
    try:
        for site in _site_packages(environment):
            with os.scandir(site) as entries:
                for entry in entries:
                    if entry.name.endswith(".dist-info"):
                        status = entry.stat(follow_symlinks=False)
                        records.add((f"{site}/{entry.name}", status.st_ino, status.st_mtime_ns))
    except OSError:
        return None
    return frozenset(records) or None


def _lock_resolution(text: str) -> dict | None:
    """A uv lock as the exact resolution of every dependency (version, source, hashes, markers, extras), with only
    looper's own version left out. None when it is unreadable, has no single editable looper root, or holds a
    dependency from anything but a package index: the lock does not pin a path, directory or editable's content."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return None
    packages = data.get("package")
    if not isinstance(packages, list) or not all(isinstance(package, dict) for package in packages):
        return None
    roots = [package for package in packages if package.get("source") == {"editable": "."}]
    if len(roots) != 1 or roots[0].get("name") != "looper":
        return None
    if any(not isinstance(package.get("source"), dict) or set(package["source"]) != {"registry"}
           for package in packages if package is not roots[0]):
        return None
    roots[0].pop("version", None)
    return data


def _editable_checkout(environment: Path, checkout: Path) -> bool:
    """True when the environment's only looper distribution is the editable install of ``checkout`` (its PEP 610
    direct_url.json), the install the full sync would rebuild in place."""
    records = [record for site in _site_packages(environment) for record in site.glob("looper-*.dist-info")]
    if len(records) != 1:
        return False
    try:
        origin = json.loads((records[0] / "direct_url.json").read_text())
        url = urllib.parse.urlparse(origin["url"])
        return (url.scheme == "file" and origin["dir_info"].get("editable") is True
                and Path(urllib.request.url2pathname(url.path)).resolve() == checkout.resolve())
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def _pyproject_fingerprint(text: str) -> str | None:
    """Everything the editable install is built from, except the version line."""
    try:
        data = tomllib.loads(text)
        data.get("project", {}).pop("version", None)
        return json.dumps(data, sort_keys=True)
    except (tomllib.TOMLDecodeError, AttributeError, TypeError):
        return None


# Build inputs besides pyproject.toml, compared by content.
_BUILD_FILES = ("setup.py", "setup.cfg", "MANIFEST.in")
_SETUPTOOLS_KEYS = frozenset({"packages", "package-data", "include-package-data", "exclude-package-data"})


def _discovered_directories(pyproject: str, directories: Iterable[str]) -> frozenset[str] | None:
    """The tracked directories the build's package discovery can install, derived from the pyproject's
    ``[tool.setuptools.packages.find]``: under each ``where`` root, every directory whose dotted name matches an
    ``include`` pattern and no ``exclude`` pattern, as setuptools matches them (with namespaces every directory is a
    candidate, so this is the discovered set or a superset of it). None for any other configuration (automatic
    discovery, an explicit list, package-dir, py-modules): the decision does not derive those."""
    try:
        config = json.loads(pyproject).get("tool", {}).get("setuptools", {})
        find = config["packages"]["find"]
        if set(config) - _SETUPTOOLS_KEYS or set(config["packages"]) != {"find"} \
                or set(find) - {"where", "include", "exclude", "namespaces"}:
            return None
        where, include, exclude = find.get("where", ["."]), find.get("include", ["*"]), find.get("exclude", [])
        if not all(isinstance(value, list) and all(isinstance(item, str) for item in value)
                   for value in (where, include, exclude)):
            return None
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    found = set()
    for root in where:
        root = posixpath.normpath(root)
        if root.startswith(("/", "..")):
            return None
        prefix = "" if root == "." else root + "/"
        for directory in directories:
            if directory.startswith(prefix) and directory != root:
                dotted = directory[len(prefix):].replace("/", ".")
                if (any(fnmatch.fnmatchcase(dotted, pattern) for pattern in include)
                        and not any(fnmatch.fnmatchcase(dotted, pattern) for pattern in exclude)):
                    found.add(directory)
    return frozenset(found)


def _editable_inputs(host: Host, revision: str) -> tuple | None:
    """What the editable install is built from at ``revision``: the pyproject apart from its version, the other
    build files by content, every top-level directory and module of the tree (setup.py may discover packages
    itself) and every directory the pyproject's package discovery installs. None: not derivable."""
    pyproject = _pyproject_fingerprint(_checked(host, ["git", "-C", str(host.cwd), "show", f"{revision}:pyproject.toml"]))
    if pyproject is None:
        return None
    entries = [line.split("\t", 1) for line in _checked(host, ["git", "-C", str(host.cwd), "ls-tree", revision]
                                                         ).splitlines()]
    if not all(len(entry) == 2 and len(entry[0].split()) == 3 for entry in entries):
        return None
    build_files = sorted((name, header) for header, name in entries if name in _BUILD_FILES)
    top_level = frozenset(name for header, name in entries if header.split()[1] == "tree" or name.endswith(".py"))
    directories = _checked(host, ["git", "-C", str(host.cwd), "ls-tree", "-r", "-d", "--name-only", revision])
    discovered = _discovered_directories(pyproject, directories.splitlines())
    if not discovered:
        return None
    return pyproject, tuple(build_files), top_level, discovered


def _editable_inputs_unchanged(host: Host, running: str, target: str) -> bool:
    """True only when the editable install's inputs at the target equal the running checkout's: the editable finder
    and the entry points are generated from exactly these, so a version-only change leaves them valid."""
    try:
        before = _editable_inputs(host, running)
        return before is not None and before == _editable_inputs(host, target)
    except ServiceError:
        return False


def _lock_digest(lock: bytes | None) -> str | None:
    return None if lock is None else hashlib.sha256(lock).hexdigest()


@dataclass(frozen=True)
class _PreparedDependencies:
    """The pre-drain verdict on the sync after the stop. ``snapshot`` is the live environment as it was when nothing
    but looper's own install would change (None: run the full sync); ``lock`` (the digest of the checkout's uv.lock)
    and ``head`` are the other inputs the verdict was taken on; ``reason`` says why, either way."""
    reason: str
    snapshot: frozenset[tuple[str, int, int]] | None = None
    lock: str | None = None
    head: str | None = None

    def changed(self, environment: Path, lock: bytes | None, head: str | None = None) -> str | None:
        """What differs from the verdict's inputs now, or None when the environment, the local lock and (when given)
        the checkout's HEAD are the ones it was taken on."""
        if _lock_digest(lock) != self.lock:
            return "the checkout's uv.lock"
        if head is not None and head != self.head:
            return "the checkout's HEAD"
        if _environment_snapshot(environment) != self.snapshot:
            return "the installed packages"
        return None


def _dependency_verdict(host: Host, source: str, sources: Path, running_lock: bytes | None,
                        environment: Path) -> _PreparedDependencies:
    """Decide before the drain whether the sync after the stop would change anything but looper's own editable
    install. Only an exact match leaves it out: the target's lock equals the running one apart from looper's version,
    the editable install's inputs are unchanged, looper is the editable install of this checkout, and uv itself
    reports the environment in sync with the target's lock. Anything else, or any error, keeps the full sync."""
    def full(reason: str) -> _PreparedDependencies:
        return _PreparedDependencies(reason)

    try:
        # First, before any other read of the environment: a change after it shows in the comparisons below.
        snapshot = _environment_snapshot(environment)
        if running_lock is None:
            return full("the running checkout has no uv.lock to compare with")
        running, target = _lock_resolution(running_lock.decode()), _lock_resolution((sources / "uv.lock").read_text())
        if running is None or target is None:
            return full("a lock is unreadable or holds a dependency whose content it does not pin")
        if running != target:
            return full("the target's lock resolves the dependencies differently (versions, sources, hashes, "
                        "markers or extras)")
        head = _checked(host, ["git", "-C", str(host.cwd), "rev-parse", "--verify", "HEAD"])
        if not _editable_inputs_unchanged(host, head, source):
            return full("the editable install's inputs (pyproject outside the version, setup.py, setup.cfg, "
                        "MANIFEST.in, top-level entries, discovered package directories) changed or are unreadable")
        if not _editable_checkout(environment, host.cwd):
            return full(f"looper in {environment} is not the editable install of {host.cwd}")
        check = host.run(_sync_check_command(host, sources),
                         env={**_tool_environment(host), "UV_PROJECT_ENVIRONMENT": str(environment), "UV_OFFLINE": "1"})
        if check.returncode:
            detail = " / ".join(line.strip() for line in (check.stderr or check.stdout).splitlines() if line.strip())
            return full(f"uv reports the environment out of sync with the target's lock ({detail[:300]})")
        if snapshot is None or _environment_snapshot(environment) != snapshot:
            return full("the installed packages could not be read or changed during the check")
    except (ServiceError, OSError, UnicodeDecodeError) as exc:
        return full(f"the dependency check failed ({exc})")
    return _PreparedDependencies("the target's lock equals the running one apart from looper's version and uv reports "
                                 "the environment in sync with it", snapshot, _lock_digest(running_lock), head)


def _prepare_checkout_dependencies(host: Host, source: str,
                                  environment: Path | None = None) -> _PreparedDependencies | None:
    """Install the target's dependency set into a throwaway environment before the drain.

    The target must install (including building the package itself) while the old version still
    serves, and every wheel it needs must be in the uv cache for the offline sync after the stop.
    Returns the verdict on that sync for the live ``environment`` (None without one), so the stop window can
    leave out a sync that would change nothing."""
    with tempfile.TemporaryDirectory(prefix="looper-deps-upgrade-") as directory:
        scratch = Path(directory)
        archive = scratch / "sources.tar"
        _checked(host, ["git", "-C", str(host.cwd), "archive", "--format=tar", "--output", str(archive), source,
                        "--", ".", ":(exclude)web", ":(exclude)docs", ":(exclude)tests", ":(exclude)evals"],
                 installing=True)
        sources = scratch / "sources"
        with tarfile.open(archive) as bundle:
            bundle.extractall(sources, filter="data")
        lock, running_lock = host.cwd / "uv.lock", None
        if lock.is_file():
            # Resolve from the same starting point as the real sync.
            shutil.copyfile(lock, sources / "uv.lock")
            running_lock = (sources / "uv.lock").read_bytes()
        _checked(host, _sync_command(host, sources), installing=True,
                 env={**_tool_environment(host), "UV_PROJECT_ENVIRONMENT": str(scratch / "venv")})
        if environment is None:
            return None
        return _dependency_verdict(host, source, sources, running_lock, environment)


def _sync_skip_reason(prepared: _PreparedDependencies | None, environment: Path, lock: bytes | None,
                      head: str) -> tuple[bool, str]:
    """Decide, right after the stop, whether the offline sync can be left out of the outage: only when the local
    lock, the checkout's HEAD and the installed packages are still the ones the verdict was taken on. Any doubt: run
    it."""
    if prepared is None:
        return False, "the dependency check before the drain did not run"
    if prepared.snapshot is None:
        return False, prepared.reason
    changed = prepared.changed(environment, lock, head)
    if changed is not None:
        return False, f"{changed} changed after the check before the drain"
    return True, prepared.reason


@dataclass
class _DeferredInstall:
    """Facts the installer reports to the plan, and the work it moved out of the outage. ``recheck`` names what
    changed since the pre-drain verdict (None: nothing), right before the refresh. ``rollback`` restores the
    checkout the outage merged, and is set only when the sync was left out."""
    report: dict
    refresh: Callable[[], None] | None = None
    recheck: Callable[[], str | None] | None = None
    repair_hint: str = ""
    force_full: bool = False
    previous: str | None = None
    rollback: Callable[[ServiceError], ServiceError] | None = None


def _read_lock(path: Path) -> bytes | None:
    """The local lock's bytes; None when it is missing or unreadable (never equal to a verdict taken on a lock)."""
    try:
        return path.read_bytes()
    except OSError:
        return None


@dataclass(frozen=True)
class _PreparedDashboard:
    directory: Path
    expected: tuple[bytes, str]


@contextmanager
def _prepare_checkout_dashboard(host: Host, source: str):
    from ..components import record_web_source, web_fingerprints

    # Keep the staged assets on the destination's filesystem for atomic publication.
    # Export the target's fingerprint hook too: Vite calls it during the build.
    with tempfile.TemporaryDirectory(prefix=".web-upgrade-", dir=host.cwd / "web") as directory:
        scratch = Path(directory)
        archive = scratch / "sources.tar"
        _checked(host, ["git", "-C", str(host.cwd), "archive", "--format=tar", "--output", str(archive),
                        source, "web", "looper/components.py", "looper/components.toml"], installing=True)
        sources = scratch / "sources"
        with tarfile.open(archive) as bundle:
            bundle.extractall(sources, filter="data")
        web, staged = sources / "web", scratch / "dist"
        staged.mkdir()
        _checked(host, ["npm", "ci", "--prefix", str(web)], installing=True, env=_tool_environment(host))
        _checked(host, ["env", f"PYTHON={host.executable}", "npm", "run", "build", "--prefix", str(web),
                        "--", "--outDir", str(staged)], installing=True, env=_tool_environment(host))
        if not (staged / "index.html").is_file():
            raise ServiceError("the dashboard build did not produce index.html")
        record_web_source(sources, staged)
        yield _PreparedDashboard(staged, ((staged / "index.html").read_bytes(), web_fingerprints(staged)[1]))


def _restore_checkout(host: Host, previous: str, saved_lock: bytes | None, command: list[str],
                      environment: Mapping[str, str], failure: ServiceError, *,
                      cause: str | None = None) -> ServiceError:
    """Put the checkout back on the commit it had before the merge so the old version can restart."""
    why = cause or f"installing the target's dependencies failed after the stop ({failure})"
    closing = ("run `looper service upgrade --full-sync`" if cause
               else "fix the cause and run looper service upgrade again")
    try:
        _checked(host, ["git", "-C", str(host.cwd), "reset", "--hard", previous], installing=True)
        lock = host.cwd / "uv.lock"
        if saved_lock is not None:
            lock.write_bytes(saved_lock)
        elif lock.exists():
            lock.unlink()
    except (ServiceError, OSError) as exc:
        stuck = _InstallFailed(
            f"{why} and the checkout could not be "
            f"reset to {previous} ({exc}); the service is stopped and was NOT restarted, because the checkout is on "
            f"the target commit with the old environment. Next step: run `git -C {host.cwd} reset --hard {previous}`, "
            "then `looper service restart`")
        stuck.keep_stopped = True
        return stuck
    # A failed sync may have changed packages before failing: put the old set back from the cache.
    try:
        _checked(host, command, installing=True, env={**environment, "UV_OFFLINE": "1"})
        environment_state = "the previous environment was re-synced"
    except ServiceError as exc:
        environment_state = f"re-syncing the previous environment failed too ({exc}); its packages are unverified"
    return _InstallFailed(f"{why}; the target was "
                          f"not installed, the checkout was reset to {previous} and {environment_state}; the previous "
                          f"version is being restarted; {closing}")


def _install_target(host: Host, source: str, *, wheel: bool, build_web: bool,
                    dependencies: bool = True, sync_environment: Path | None = None,
                    wheel_environment: Mapping[str, str] | None = None,
                    prepared_web: _PreparedDashboard | None = None,
                    prepared_dependencies: _PreparedDependencies | None = None,
                    deferred: _DeferredInstall | None = None) -> tuple[bytes, str] | None:
    from ..components import web_fingerprints

    if wheel:
        if wheel_environment is None:
            wheel_environment = _wheel_install_environment(host, host.package_root)
        if not dependencies:
            from .http_server import default_static_dir

            # Retain the live interpreter, but install CLI/service fixes and
            # package metadata too. Only the dashboard needs atomic publication.
            destination = default_static_dir()
            staged = Path(tempfile.mkdtemp(prefix=".dist-upgrade-", dir=destination.parent))
            try:
                prefix = "looper/web/dashboard/"
                with zipfile.ZipFile(source) as archive:
                    for entry in archive.infolist():
                        if not entry.filename.startswith(prefix) or entry.is_dir():
                            continue
                        relative = Path(entry.filename[len(prefix):])
                        if relative.is_absolute() or ".." in relative.parts:
                            raise ServiceError("wheel contains an unsafe dashboard path")
                        path = staged / relative
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(archive.read(entry))
                if not (staged / "index.html").is_file():
                    raise ServiceError("the wheel dashboard did not contain index.html")
                expected = ((staged / "index.html").read_bytes(), web_fingerprints(staged)[1])
                with _dashboard_safe_wheel(source, destination.parent) as filtered:
                    _install_wheel(host, filtered, dependencies=False, environment=wheel_environment)
                _swap_directory(staged, destination)
                return expected
            finally:
                shutil.rmtree(staged, ignore_errors=True)
        _install_wheel(host, source, dependencies=dependencies, environment=wheel_environment)
        return None
    if build_web and prepared_web is None:
        raise ServiceError("the dashboard must be prepared before installing the checkout")
    if dependencies and sync_environment is None:
        sync_environment = _checkout_sync_environment(host)
    if dependencies:
        previous = _checked(host, ["git", "-C", str(host.cwd), "rev-parse", "--verify", "HEAD"])
        lock = host.cwd / "uv.lock"
        saved_lock = lock.read_bytes() if lock.is_file() else None
    _checked(host, ["git", "-C", str(host.cwd), "merge", "--ff-only", source], installing=True)
    if dependencies:
        # The pre-drain sync cached everything the target needs: the real one must not need the network.
        # Pin the preflight result even if the caller's environment changes while draining.
        environment = {**_tool_environment(host), "UV_PROJECT_ENVIRONMENT": str(sync_environment)}
        command = _sync_command(host, host.cwd)
        # The lock the real sync would start from (after the merge, in case the repository tracks it) and the HEAD
        # the target was merged onto must be the ones the verdict was taken on.
        if deferred is not None and deferred.force_full:
            skip, reason = False, "--full-sync forces the sync inside the outage"
        elif deferred is not None:
            skip, reason = _sync_skip_reason(prepared_dependencies, sync_environment, _read_lock(lock), previous)
        else:
            skip, reason = False, "no verdict was passed to the installer"
        if deferred is not None:
            deferred.previous = previous
            deferred.report["dependency_sync"] = ("skipped: " if skip else "full: ") + reason
        print(f"dependency sync {'skipped' if skip else 'running'} after the stop: {reason}", file=sys.stderr, flush=True)
        if skip:
            # Nothing is installed or removed. Only the editable install's metadata (the version in its dist-info,
            # the local lock) is stale, and the running code does not read it: the version comes from
            # looper/__init__.py and the code from the merged checkout. Rebuilding that metadata needs a fresh
            # build environment (thousands of new files), so it runs once the service listens again.
            deferred.refresh = lambda: _checked(host, command, installing=True, env={**environment, "UV_OFFLINE": "1"})
            deferred.recheck = lambda: prepared_dependencies.changed(sync_environment, _read_lock(lock))
            deferred.repair_hint = f"UV_PROJECT_ENVIRONMENT={shlex.quote(str(sync_environment))} {shlex.join(command)}"
            deferred.rollback = lambda failure: _restore_checkout(
                host, previous, saved_lock, command, environment, failure,
                cause="the target failed to start after the dependency sync was left out of the outage "
                      f"({failure})")
        else:
            try:
                _checked(host, command, installing=True, env={**environment, "UV_OFFLINE": "1"})
            except ServiceError as exc:
                raise _restore_checkout(host, previous, saved_lock, command, environment, exc) from exc
    if not build_web:
        return None
    _swap_directory(prepared_web.directory, host.cwd / "web/dist")
    return prepared_web.expected


def _dependency_sync_line(report: dict) -> str:
    """The deploy readback line. The same text is ``dependency_sync`` in the JSON log line."""
    if "dependency_sync" not in report:
        return ""
    return f"dependency sync {report['dependency_sync']}\n"


def _sync_preview_line(host: Host, source: str, environment: Path, *, full_sync: bool) -> str:
    """What the outage will do with the dependency sync, computed without stopping the service."""
    if full_sync:
        return "dependency sync would run: --full-sync forces the sync inside the outage"
    try:
        prepared = _prepare_checkout_dependencies(host, source, environment)
        head = _checked(host, ["git", "-C", str(host.cwd), "rev-parse", "--verify", "HEAD"])
        skip, reason = _sync_skip_reason(prepared, environment, _read_lock(host.cwd / "uv.lock"), head)
    except (ServiceError, OSError) as exc:
        skip, reason = False, f"the dependency check failed ({exc})"
    return f"dependency sync would {'skip' if skip else 'run'}: {reason}"


def _deploy_report(report: dict, log_path: Path | None) -> str:
    line = json.dumps({"event": "service_upgrade", **report}, sort_keys=True)
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a") as output:
            output.write(line + "\n")
    return line


def _upgrade_drain_status(host: Host, port: int, token: str, address: str = "127.0.0.1", *,
                          tls: bool = False, runtime_root: Path | None = None) -> dict:
    # Retry reads only; callers still check the phase in case the controller lease expired.
    for attempt in range(3):
        try:
            return host.system_operation(port, token, "drain_status", {}, address=address,
                                         timeout=_UPGRADE_READ_TIMEOUT_SECONDS,
                                         **_tls_kwargs(host.system_operation, tls=tls, runtime_root=runtime_root))
        except (ServiceError, OSError) as exc:
            cause = exc.__cause__ if isinstance(exc, ServiceError) else exc
            if isinstance(cause, urllib.error.URLError):
                cause = cause.reason
            if not isinstance(cause, TimeoutError) or attempt == 2:
                raise


def _drain_blockers(status: dict, *, include_keepable: bool = False) -> dict:
    waiting = status.get("waiting", {})
    runs = []
    for row in waiting.get("runs", []):
        if row.get("keepable") is not False:
            continue
        run = dict(row)
        try:
            since = datetime.fromisoformat(row["since"])
            run["age_seconds"] = round(max(0, (datetime.now(timezone.utc) - since).total_seconds()), 1)
        except (KeyError, TypeError, ValueError):
            run["age_seconds"] = None
        runs.append(run)
    known_keys = {"runs", "manager_turns", "planner_turns", "gates", "waits", "consults", "starting"}
    blockers = {"non_keepable_runs": runs,
                **{key: waiting.get(key, []) for key in ("manager_turns", "planner_turns")},
                **{key: waiting.get(key, 0) for key in ("gates", "waits", "consults", "starting")}}
    for key, value in waiting.items():
        if key not in known_keys and value:
            blockers[key] = value
    if include_keepable:
        blockers["keepable_runs"] = [row for row in waiting.get("runs", []) if row.get("keepable") is True]
    return blockers


def _drain_summary(blockers: dict) -> str:
    return "; ".join(f"{key}={json.dumps(value, sort_keys=True)}" for key, value in blockers.items())


def _run_started(row: dict) -> datetime | None:
    raw = row.get("since")
    if not isinstance(raw, str):
        return None
    try:
        started = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return started if started.tzinfo is not None else started.replace(tzinfo=timezone.utc)


def _full_dry_run_ended_run_lines(status: dict) -> list[str]:
    # A FULL upgrade ends every run still active at the deadline, keepable or not.
    runs = ((status.get("drain") or {}).get("waiting") or {}).get("runs") or []
    if not runs:
        return []
    now = datetime.now(timezone.utc)
    distant = datetime.max.replace(tzinfo=timezone.utc)
    lines = []
    for row in sorted(runs, key=lambda row: (_run_started(row) is None, _run_started(row) or distant,
                                              str(row.get("worker_id") or ""))):
        started = _run_started(row)
        running = "?" if started is None else str(int(max(0, (now - started).total_seconds())))
        lines.append("run        task={task} step={step} role={role} running={running}".format(
            task=json.dumps(str(row.get("task_id") or ""), ensure_ascii=False),
            step=json.dumps(str(row.get("step") or ""), ensure_ascii=False),
            role=json.dumps(str(row.get("role") or ""), ensure_ascii=False),
            running=running))
    lines.append(f"total      {len(lines)}")
    lines.append("Runs still active at the deadline are ended and dispatched again as the same attempt after the restart.")
    return lines


def _stop_with_renewal(mgr: _Manager, renew: Callable[[], None] | None) -> None:
    # Both systemctl stop and launchd's unload wait can outlast the drain lease.
    with ThreadPoolExecutor(max_workers=1) as executor:
        stopping = executor.submit(mgr.stop)
        while not wait([stopping], timeout=5).done:
            if renew is not None:
                renew()
        stopping.result()


def _stop_for_install(mgr: _Manager, before: int | None, renew: Callable[[], None] | None = None) -> None:
    _stop_with_renewal(mgr, renew)
    deadline = mgr.host.clock() + _STOP_WAIT_SECONDS
    while mgr.state().running or (before is not None and mgr.host.pid_alive(before)):
        if renew is not None:
            renew()
        if mgr.host.clock() >= deadline:
            raise ServiceError("old service process is still running; refusing to install")
        mgr.host.sleep(_POLL_SECONDS)


@contextmanager
def _deployment_signals():
    """Unwind through deployment recovery when the foreground CLI loses its terminal."""
    previous = {}
    interrupted = False

    def terminate(signum, frame):
        nonlocal interrupted
        if not interrupted:
            interrupted = True  # A second hangup must not interrupt recovery.
            raise SystemExit(128 + signum)

    try:
        for sig in (signal.SIGHUP, signal.SIGTERM):
            previous[sig] = signal.signal(sig, terminate)
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _refresh_editable_install(host: Host, mgr: _Manager, deferred: _DeferredInstall, report: dict) -> None:
    """Run the sync the outage left out, now that the verified target serves. Nothing but looper's own editable
    install differs, so it never fails the upgrade. It runs only while the local lock and the installed packages are
    still the ones the pre-drain verdict was taken on; otherwise it would add or remove dependencies under the
    serving service, so it is left out and alerted. What has to hold afterwards is that the service's interpreter
    still imports looper from the checkout (new hooks and MCP servers, and the next restart, need it): that is
    checked, also when the refresh is interrupted, and a sync that broke it (stopped between removing the old install
    and writing the new one) runs once more. A failure is a report field, an alert in the upgrade's output and a
    warning on stderr."""
    def imports_checkout() -> bool:
        try:
            return _unit_package_root(host, mgr) == host.cwd.resolve()
        except ServiceError:
            return False

    def sync() -> str:
        try:
            deferred.refresh()
            return "ok"
        except (ServiceError, OSError) as exc:
            return f"failed: {exc}"

    def alert(level: str, message: str, outcome: str) -> None:
        report.setdefault("alerts", []).append({"level": level, "message": message})
        print(f"warning: {message} ({outcome})", file=sys.stderr, flush=True)

    changed = deferred.recheck() if deferred.recheck is not None else None
    if changed is not None:
        report["editable_refresh"] = f"not run: {changed} changed after the check before the drain"
        alert("P2", f"looper's editable install was not refreshed: {changed} changed after the check before the drain, "
                    "so a sync now could add or remove dependencies under the serving service, which runs on the "
                    f"checked set; review the change, then run `{deferred.repair_hint}`", report["editable_refresh"])
        return
    print("refreshing the editable install's metadata (the service is already serving)", file=sys.stderr, flush=True)
    started = host.clock()
    outcome, broke, finished = "interrupted", False, False
    try:
        outcome = sync()
        broke = not imports_checkout()
        if broke:
            outcome += "; looper stopped importing from the checkout; second sync: "
            outcome += sync()
        finished = True
    finally:
        if not finished and outcome != "interrupted":
            outcome += "interrupted" if outcome.endswith(": ") else "; interrupted"
        # An interrupted sync, too, may have stopped between removing the old install and writing the new one.
        intact = imports_checkout() if broke or not finished else True
        report["editable_refresh"] = outcome
        report["editable_refresh_seconds"] = round(host.clock() - started, 3)
        if not intact:
            alert("P1", f"the service's environment no longer imports looper from {host.cwd}: new looper processes "
                        "(hooks, MCP servers) and the next restart fail until it is repaired; run "
                        f"`{deferred.repair_hint}` now", outcome)
        elif broke:
            alert("P2", "the editable install's refresh after the start left the service's environment unable to "
                        "import looper until a second sync repaired it", outcome)
        elif outcome != "ok":
            alert("P3", "looper's editable install keeps the previous version's metadata (its refresh after the start "
                        "failed or was interrupted); the service and its next restart are unaffected, and the next "
                        "dependency sync refreshes it", outcome)


@_deployment_signals()
def _execute_plan(host: Host, mgr: _Manager, *, port: int, root: Path, log_path: Path | None,
                  plan, running, target, installer, timeout: float, drain_timeout: float,
                  no_force: bool, turns_timeout: float = 180, preflight_wait: float = 0,
                  prepare: Callable[[], None] | None = None, address: str = "127.0.0.1",
                  online_backup: Callable[[], Path] | None = None,
                  deferred: _DeferredInstall | None = None,
                  drain_runs: bool = False,
                  tls: bool = False) -> str:
    from ..components import Manifest
    from ..upgrade import UpgradeKind

    if not all(math.isfinite(value) and value > 0 for value in (timeout, drain_timeout, turns_timeout)):
        raise ServiceError("--start-timeout (--timeout), --drain-timeout and --turns-timeout "
                           "must be positive finite numbers")
    if not math.isfinite(preflight_wait) or preflight_wait < 0:
        raise ServiceError("--preflight-wait must be a non-negative finite number")
    control_plane = plan.kind == UpgradeKind.CONTROL_PLANE
    drain_scope = "turns" if (control_plane and not drain_runs) else "runs"
    turns_drain = drain_scope == "turns"
    token = operator_auth.read_token(root)
    if not token:
        raise ServiceError("the service operator token is missing")

    def _tls_active() -> bool:
        return tls or _server_tls(root)

    def renew() -> None:
        try:
            _upgrade_drain_status(host, port, token, address, tls=_tls_active(), runtime_root=root)
        except (ServiceError, OSError):
            pass  # The old process may already have closed its listener.

    def port_conflict() -> ServiceError:
        use_tls = _tls_active()
        answer = host.get_status(port, token, address, **_tls_kwargs(host.get_status, tls=use_tls, runtime_root=root)) or {}
        if "pid" not in answer:
            try:
                answer = host.system_operation(
                    port, token, "health", {}, address=address,
                    **_tls_kwargs(host.system_operation, tls=use_tls, runtime_root=root),
                )
            except (ServiceError, OSError):
                pass
        owner = f" (pid {answer['pid']})" if answer.get("pid") is not None else ""
        return ServiceError(f"port {port} is served by another process{owner}; not starting a second server")

    report = {"plan": plan.kind.value, "reasons": list(plan.reasons), "drain_seconds": 0.0, "turns_wait_seconds": 0.0,
              "prepare_seconds": 0.0, "preflight_wait_seconds": 0.0, "gap_seconds": 0.0,
              "stop_seconds": 0.0, "install_seconds": 0.0, "relaunch_seconds": 0.0, "startup_total": None,
              "interrupted": [], "kept_before": 0, "adopted": 0,
              "running_code_fingerprint": running.components["control_plane"],
              "installed_package_version": running.version, "status": "failed"}
    if control_plane:
        report["cut_turns"] = []
    if deferred is not None:
        deferred.report = report  # What the installer decides reaches a failure report too.
    draining, stopped, stop_attempted, start_attempted, restart_started = False, False, False, False, False
    state = mgr.state()
    before = state.pid
    if plan.kind in (UpgradeKind.FULL, UpgradeKind.CONTROL_PLANE) and (not state.running or before is None):
        raise ServiceError("the service manager has no running PID; cannot confirm exit before installing or restarting")
    try:
        expected = None
        if prepare is not None:
            started = host.clock()
            try:
                prepare()
            finally:
                report["prepare_seconds"] = round(host.clock() - started, 3)
        if plan.kind in (UpgradeKind.FULL, UpgradeKind.CONTROL_PLANE):
            report["drain_scope"] = drain_scope
            if turns_drain and no_force and preflight_wait > 0:
                preflight_started = host.clock()
                while True:
                    status = _upgrade_drain_status(host, port, token, address, tls=_tls_active(), runtime_root=root)
                    report["preflight_wait_seconds"] = round(host.clock() - preflight_started, 3)
                    if status.get("phase") != "serving":
                        raise ServiceError("the service is already draining; deployment stopped")
                    blockers = _drain_blockers(status)
                    if not blockers["non_keepable_runs"]:
                        break
                    remaining = preflight_wait - (host.clock() - preflight_started)
                    if remaining <= 0:
                        report["blockers"] = blockers
                        raise ServiceError(f"{len(blockers['non_keepable_runs'])} non-keepable runs are in flight "
                                           f"({_drain_summary(blockers)}); nothing was drained; deploy again later")
                    host.sleep(min(_PREFLIGHT_POLL_SECONDS, remaining))
            if online_backup is not None:
                backup_started = host.clock()
                path = online_backup()
                report["online_backup"] = str(path)
                report["online_backup_seconds"] = round(host.clock() - backup_started, 3)
            started = host.clock()
            turns_started = None
            next_summary = started + _DRAIN_SUMMARY_SECONDS
            # Mark the attempt first: a lost response may still have begun draining.
            draining = True
            status = host.system_operation(port, token, "drain", {
                "scope": drain_scope,
                "timeout_seconds": drain_timeout}, address=address,
                **_tls_kwargs(host.system_operation, tls=_tls_active(), runtime_root=root))
            while True:
                phase = status.get("phase")
                if phase not in ("draining", "drained"):
                    raise ServiceError("drain was cancelled; deployment stopped")
                runs = status.get("waiting", {}).get("runs", [])
                now = host.clock()
                passed = now - started >= drain_timeout or (not turns_drain and status.get("deadline_passed"))
                if turns_drain:
                    report["kept_before"] = sum(row.get("keepable") is True for row in runs)
                    if any(row.get("keepable") is False for row in runs):
                        turns_started = None
                    elif turns_started is None:
                        turns_started = now
                    turns_wait = now - turns_started if turns_started is not None else 0.0
                    report["turns_wait_seconds"] = round(turns_wait, 3)
                    passed = passed or (turns_started is not None and turns_wait >= turns_timeout)
                report["drain_seconds"] = round(now - started, 3)
                if phase != "drained" and now >= next_summary:
                    blockers = _drain_blockers(status, include_keepable=not turns_drain)
                    print(f"drain waiting ({report['drain_seconds']:.0f}s): {_drain_summary(blockers)}",
                          file=sys.stderr, flush=True)
                    next_summary = now + _DRAIN_SUMMARY_SECONDS
                if passed and phase != "drained":
                    if no_force:
                        report["blockers"] = _drain_blockers(status, include_keepable=not turns_drain)
                        raise ServiceError("drain deadline passed; --no-force cancelled deployment; "
                                           + _drain_summary(report["blockers"]))
                    report["interrupted"] = [
                        {"worker_id": row.get("worker_id", ""), "role": row.get("role", ""),
                         "reason": "not_keepable" if turns_drain else "deadline"}
                        for row in runs if not turns_drain or row.get("keepable") is False]
                    if control_plane:
                        report["cut_turns"] = [
                            {"agent_id": agent_id, "role": role}
                            for role in ("manager", "planner")
                            for agent_id in status.get("waiting", {}).get(f"{role}_turns", [])]
                if phase == "drained" or passed:
                    break
                host.sleep(_POLL_SECONDS)
                status = _upgrade_drain_status(host, port, token, address, tls=_tls_active(), runtime_root=root)
            if turns_drain:
                from . import kept_dirs
                kept_dirs.clear_handoff(root)
            gap_started = host.clock()
            stop_attempted = True
            _stop_for_install(mgr, before, renew)
            stop_finished = host.clock()
            report["stop_seconds"] = round(stop_finished - gap_started, 3)
            stopped = True
            handoff_reconciled = False
            persisted_receipts_before_stop = 0
            if turns_drain:
                handoff = kept_dirs.read_handoff(root)
                kept_dirs.clear_handoff(root)
                if handoff is not None:
                    detached_runs = list(handoff.get("detached") or ())
                    finishing_runs = list(handoff.get("finishing") or ())
                    persisted_runs = list(handoff.get("persisted_receipts") or ())
                    detached_count = len(detached_runs)
                    finishing_set = set(finishing_runs) | set(persisted_runs)
                    finishing_set -= set(detached_runs)
                    finishing_count = len(finishing_set)
                    persisted_receipts_before_stop = len(set(persisted_runs) - set(detached_runs))
                    unkept_other = sum(len(v) for v in (handoff.get("other") or {}).values())
                    if persisted_receipts_before_stop > 0:
                        report["persisted_receipts_before_stop"] = persisted_receipts_before_stop
                    if unkept_other == 0:
                        finished_before_stop = max(finishing_count, max(0, report["kept_before"] - detached_count))
                        if finished_before_stop > 0:
                            report["finished_before_stop"] = finished_before_stop
                        report["kept_before"] = detached_count
                        handoff_reconciled = True
                    else:
                        report["kept_before"] = max(report["kept_before"], detached_count + unkept_other)
            install_started = host.clock()
            if installer:
                expected = installer()
                report["installed_package_version"] = target.version
            install_finished = host.clock()
            report["install_seconds"] = round(install_finished - install_started, 3)
            start_attempted = True
            serving = _start_and_wait(mgr, port, log_path, timeout, root, address, tls=tls)
            restart_started = True
            serving_at = host.clock()
            start_wait_seconds = max(0.0, serving_at - install_finished)
            startup_total: float | None = None
            if isinstance(serving.status.get("startup_steps"), dict):
                report["startup_steps"] = serving.status["startup_steps"]
                raw_total = serving.status["startup_steps"].get("total")
                if (isinstance(raw_total, (int, float)) and not isinstance(raw_total, bool)
                        and math.isfinite(raw_total) and raw_total >= 0):
                    startup_total = round(float(raw_total), 3)
            report["startup_total"] = startup_total
            report["relaunch_seconds"] = round(
                max(0.0, start_wait_seconds - startup_total) if startup_total is not None else start_wait_seconds,
                3,
            )
            report["gap_seconds"] = round(serving_at - gap_started, 3)
            if turns_drain:
                adoption_deadline = host.clock() + 330
                while True:
                    keepers = ((host.get_status(
                        port, token, address,
                        **_tls_kwargs(host.get_status, tls=_tls_active(), runtime_root=root),
                    ) or {}).get("keepers") or {})
                    if keepers.get("pending") == 0 or host.clock() >= adoption_deadline:
                        break
                    host.sleep(min(_POLL_SECONDS, adoption_deadline - host.clock()))
                report["adopted"] = keepers.get("adopted_at_start", 0)
                report["failed_after_start"] = keepers.get("failed_after_start", {})
                report["ended_at_start"] = keepers.get("ended_at_start", {})
                finished_before_start = keepers.get("finished_before_start", 0)
                replayed_receipts = keepers.get("replayed_receipts_at_start", 0)
                if finished_before_start:
                    report["finished_before_start"] = finished_before_start
                if replayed_receipts:
                    report["replayed_receipts"] = replayed_receipts
                # When handoff already reconciled kept_before down to detached_count, do not subtract
                # finished_before_start a second time (a finishing run that left a completed dir was already excluded).
                expected_adopted = (
                    report["kept_before"] if handoff_reconciled
                    else max(0, report["kept_before"] - finished_before_start - persisted_receipts_before_stop)
                )
                accounted = report["adopted"] + replayed_receipts
                if (accounted < expected_adopted or any(report["failed_after_start"].values())
                        or any(report["ended_at_start"].values())):
                    report["alerts"] = [{"level": "P1", "message":
                        f"adopted {report['adopted']} of {report['kept_before']} kept runs"}]
        elif installer:
            expected = installer()
            report["installed_package_version"] = target.version

        actual = Manifest.from_dict(host.get_components(
            port, token, address=address, timeout=_UPGRADE_READ_TIMEOUT_SECONDS,
            **_tls_kwargs(host.get_components, tls=_tls_active(), runtime_root=root),
        ))
        if target is not None:
            if actual.components != target.components or actual.adoption != target.adoption:
                raise ServiceError("running system.components does not match the target")
            if plan.kind == UpgradeKind.WEB_ONLY:
                index = host.get_index(
                    port, token, address=address, timeout=_UPGRADE_READ_TIMEOUT_SECONDS,
                    **_tls_kwargs(host.get_index, tls=_tls_active(), runtime_root=root),
                )
                if not index or (expected and (index != expected[0] or actual.verification.get("web") != expected[1])):
                    raise ServiceError("the served dashboard does not match the installed build")
                if expected is None and actual.verification.get("web") != target.verification.get("web"):
                    raise ServiceError("the served dashboard does not match the target wheel")
        if deferred is not None and deferred.refresh is not None:
            _refresh_editable_install(host, mgr, deferred, report)
        whoami = host.get_whoami(
            port, token, address=address, timeout=_UPGRADE_READ_TIMEOUT_SECONDS,
            **_tls_kwargs(host.get_whoami, tls=_tls_active(), runtime_root=root),
        )
        report.update(status="ok", serving=True, running_code_fingerprint=actual.components["control_plane"],
                      running_version=whoami["looper_version"], web_fingerprint=actual.components["web"])
    except BaseException as exc:
        report["error"] = str(exc)
        starting = exc if isinstance(exc, ServiceStarting) else None
        if draining and not restart_started and starting is None:
            try:
                # bootout/stop can take effect and then report an error. Check
                # exit evidence before deciding that only drain_cancel is needed.
                if stop_attempted and not stopped and before is not None:
                    deadline = host.clock() + _STOP_WAIT_SECONDS
                    while host.pid_alive(before):
                        renew()
                        if host.clock() >= deadline:
                            report["recovery_error"] = (f"the old service process {before} is still running; "
                                                        "start it with `looper service restart` once it exits")
                            break
                        host.sleep(_POLL_SECONDS)
                    else:
                        stopped = True
                elif not stop_attempted and before is not None:
                    # Shutdown closes HTTP before the process exits, and a failed poll can still find the
                    # listener open: wait while the old process lives and does not answer as itself,
                    # without renewing the drain.
                    deadline = host.clock() + _STOP_WAIT_SECONDS
                    while host.pid_alive(before):
                        try:
                            serving_pid = host.system_operation(
                                port, token, "health", {}, address=address,
                                **_tls_kwargs(host.system_operation, tls=_tls_active(), runtime_root=root),
                            ).get("pid")
                        except (ServiceError, OSError):
                            serving_pid = None
                        if serving_pid == before:
                            break  # It still serves: cancelling the drain below is the whole recovery.
                        if host.clock() >= deadline:
                            report["recovery_error"] = (f"the old service process {before} is still running; "
                                                        "start it with `looper service restart` once it exits")
                            break
                        host.sleep(_POLL_SECONDS)
                    # Decide at the end of the wait, whatever the first probe found.
                    if not host.pid_alive(before) and not mgr.state().running:
                        if host.port_in_use(port, address):
                            raise port_conflict()
                        stopped = True
                # Retry an exited or failed start from a stopped unit before cancelling.
                if stopped and not getattr(exc, "keep_stopped", False):
                    pid = None
                    if start_attempted:
                        pid = mgr.state().pid
                    if pid is not None and host.pid_alive(pid):
                        _stop_for_install(mgr, pid, renew)
                    else:
                        # An exited launchd job can remain loaded forever;
                        # bootstrap needs a completed bootout even without a PID.
                        _stop_with_renewal(mgr, renew)
                    if host.port_in_use(port, address):
                        raise port_conflict()
                    if deferred is not None and deferred.rollback is not None and deferred.refresh is not None:
                        # The outage left the sync out and the target did not come up. Do not sync the new lock
                        # under a version that has not served: put the old checkout back and start that.
                        deferred.refresh = None
                        failure = exc if isinstance(exc, ServiceError) else ServiceError(str(exc))
                        restored = deferred.rollback(failure)
                        report["rollback"] = "failed" if restored.keep_stopped else "old version restored"
                        report["rollback_detail"] = str(restored)
                        if not restored.keep_stopped:
                            report["rolled_back_to"] = deferred.previous
                        if restored.keep_stopped:
                            raise restored
                    _start_and_wait(mgr, port, log_path, timeout, root, address, tls=tls)
            except Exception as cancel_error:
                report["recovery_error"] = str(cancel_error)
                if isinstance(cancel_error, ServiceStarting):
                    starting = cancel_error
            if starting is None and not getattr(exc, "keep_stopped", False):
                try:
                    host.system_operation(
                        port, token, "drain_cancel", {}, address=address,
                        **_tls_kwargs(host.system_operation, tls=_tls_active(), runtime_root=root),
                    )
                except (ServiceError, OSError) as cancel_error:
                    report["recovery_error"] = "; ".join(filter(None, (report.get("recovery_error"), str(cancel_error))))
        try:
            answer = host.get_status(
                port, token, address, timeout=_UPGRADE_READ_TIMEOUT_SECONDS,
                **_tls_kwargs(host.get_status, tls=_tls_active(), runtime_root=root),
            )
            if answer is None and draining and not stop_attempted and before is not None:
                state = mgr.state()
                if state.running and ((state.pid is not None and state.pid != before) or not host.pid_alive(before)):
                    # KeepAlive may have respawned the unit before it opens HTTP.
                    deadline = host.clock() + timeout
                    while answer is None and host.clock() < deadline:
                        host.sleep(min(1.0, deadline - host.clock()))
                        answer = host.get_status(
                            port, token, address, timeout=_UPGRADE_READ_TIMEOUT_SECONDS,
                            **_tls_kwargs(host.get_status, tls=_tls_active(), runtime_root=root),
                        )
                    if answer is None and mgr.state().running and host.clock() >= deadline:
                        starting = ServiceStarting(
                            f"the service is still starting after {timeout:.0f} s; do not restart it",
                            _last_startup_step(log_path, 0))
            report["serving"] = answer is not None and answer.get("status") != "unauthorized"
        except Exception:
            report["serving"] = False
        report["running_code_fingerprint"] = None
        if report["serving"]:
            try:
                actual = Manifest.from_dict(host.get_components(
                    port, token, address=address, timeout=_UPGRADE_READ_TIMEOUT_SECONDS,
                    **_tls_kwargs(host.get_components, tls=_tls_active(), runtime_root=root),
                ))
                report["running_code_fingerprint"] = actual.components["control_plane"]
            except Exception as fingerprint_error:
                report["running_code_fingerprint_error"] = str(fingerprint_error)
        elif starting is not None:
            report.update(status="starting", starting=True, last_startup_step=starting.last_startup_step)
            report["running_code_fingerprint_error"] = "the service is still starting"
        else:
            report["running_code_fingerprint_error"] = "the service is not serving"
            if not isinstance(exc, _InstallFailed):
                report["restart_hint"] = "looper service restart"
        line = _deploy_report(report, log_path)
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        serving = "yes" if report["serving"] else "no"
        readiness = "starting: yes; still starting; do not restart it" if report.get("starting") else f"serving: {serving}"
        hint = f"; run `{report['restart_hint']}`" if "restart_hint" in report else ""
        error, separator, detail = str(exc).partition("\n")
        raise ServiceError(f"{error}; {readiness}{hint}{separator}{detail}\n{_dependency_sync_line(report)}{line}") from exc
    return (f"plan       {plan.kind.value}\n"
            + "\n".join("reason     " + reason for reason in plan.reasons)
            + f"\nrunning code fingerprint {report['running_code_fingerprint']}, "
              f"installed package version {report['installed_package_version']}\n"
            + "".join(f"warning    {alert['level']}: {alert['message']}\n" for alert in report.get("alerts", []))
            + _dependency_sync_line(report)
            + _deploy_report(report, log_path))


def _planned_restart(host: Host, *, label: str, timeout: float, drain_timeout: float, no_force: bool) -> str:
    from ..components import Manifest
    from ..upgrade import UpgradeKind, UpgradePlan
    mgr = manager(host, label)
    port, log_path, root = mgr.unit_settings()
    if port is None or root is None or not mgr.state().running:
        raise ServiceError("cannot locate a running installed service to drain")
    ops = mgr.ops()
    _refuse_exposed(ops)
    address = _connect_address(ops.host if ops else "127.0.0.1")
    argv = list(mgr.unit_argv()) if mgr.unit_path.is_file() else []
    tls_active = _server_tls(root, ops, argv)
    token = operator_auth.read_token(root)
    try:
        running = Manifest.from_dict(host.get_components(
            port, token, address=address,
            **_tls_kwargs(host.get_components, tls=tls_active, runtime_root=root),
        ))
    except (ValueError, KeyError) as exc:
        raise ServiceError(str(exc)) from exc
    plan = UpgradePlan(UpgradeKind.FULL, ("Planned restart requested; no package installation.",), ())
    return _execute_plan(host, mgr, port=port, root=root, log_path=log_path, plan=plan,
        address=address, running=running, target=None, installer=None, timeout=timeout, drain_timeout=drain_timeout,
        no_force=no_force, tls=tls_active)


def _unit_package_root(host: Host, mgr: _Manager) -> Path:
    try:
        if host.system == "Darwin":
            environment = dict(plistlib.loads(mgr.unit_path.read_bytes()).get("EnvironmentVariables", {}))
        else:
            # Environment values keep literal dollars; ExecStart's parser expands $$.
            environment = dict(word.split("=", 1)
                for line in mgr.unit_path.read_text().splitlines() if line.startswith("Environment=")
                for word in _systemd_words(line.removeprefix("Environment=").replace("$$", "$$$$")) if "=" in word)
        overrides = [name for name in _PYTHON_IMPORT_OVERRIDES if environment.get(name)]
        if overrides:
            raise ServiceError("the service unit overrides Python imports with " + ", ".join(overrides)
                               + "; reinstall the unit without these overrides before upgrading")
        environment.setdefault("HOME", str(host.home))
        result = host.run([host.executable, "-I", "-c",
            "import looper, pathlib; print(pathlib.Path(looper.__file__).resolve().parent.parent)"], env=environment)
    except (OSError, ValueError):
        raise ServiceError(f"cannot resolve the service's package root with {host.executable}") from None
    path = Path(result.stdout.strip())
    if result.returncode or not path.is_absolute():
        raise ServiceError(f"cannot resolve the service's package root with {host.executable}")
    return path.resolve()


def _checkout_sync_environment(host: Host) -> Path:
    prefix = _checked(host, [host.executable, "-I", "-c",
        "import sys; print(sys.prefix if sys.prefix != sys.base_prefix else '')"])
    if not prefix or not Path(prefix).is_absolute():
        raise ServiceError("checkout upgrades require the service interpreter to use a virtual environment")
    environment = Path(prefix).resolve()
    configured = Path(host.environ.get("UV_PROJECT_ENVIRONMENT") or ".venv")
    destination = (host.cwd / configured).resolve()
    if destination != environment:
        raise ServiceError(f"UV_PROJECT_ENVIRONMENT selects {destination}, not the service's environment {environment}; "
                           f"set UV_PROJECT_ENVIRONMENT={shlex.quote(str(environment))} before upgrading")
    return environment


def upgrade(host: Host, *, label: str = DEFAULT_LABEL, to: str | None = None, dry_run: bool = False,
            timeout: float = DEFAULT_START_TIMEOUT_SECONDS, drain_timeout: float = 1200, turns_timeout: float = 180,
            no_force: bool = False, preflight_wait: float = 0, backup_before_stop: bool = False,
            skip_ops_check: bool = False, full_sync: bool = False, drain_runs: bool = False) -> str:
    """Compute a plan before mutating files; stop the old interpreter before a full install."""
    from .. import components
    from ..upgrade import UpgradeKind, UpgradePlan, decide, scan_keepers

    try:
        # Python ignores empty import overrides (including an exported PYTHONPATH=""); git's empty overrides still act.
        overrides = [name for name in _PYTHON_IMPORT_OVERRIDES if host.environ.get(name)]
        overrides += [name for name in _GIT_REPOSITORY_OVERRIDES if name in host.environ]
        if overrides:
            raise ServiceError(f"{', '.join(overrides)} set in this shell can make the upgrade run other code or act on "
                               f"another repository than the service's; unset {'it' if len(overrides) == 1 else 'them'} "
                               "and run looper service upgrade again")
        wheel = bool(to and to.endswith(".whl"))
        source = str(Path(to).resolve()) if wheel else to or "origin/main"
        mgr = manager(host, label)
        port, log_path, root = mgr.unit_settings()
        if port is None or root is None:
            raise ServiceError("cannot locate the service port and runtime root; install the service first")
        ops = mgr.ops()
        _refuse_exposed(ops)
        address = _connect_address(ops.host if ops else "127.0.0.1")
        expected = looper_command(host.executable)
        try:
            argv = list(mgr.unit_argv())
        except OSError as exc:
            raise ServiceError("cannot read the service unit") from exc
        if argv[:len(expected)] != expected:
            raise ServiceError(f"the service runs {shlex.join(argv[:len(expected) or 1])}; "
                               "run looper service upgrade with that looper")
        package_root = _unit_package_root(host, mgr)
        if not wheel and host.cwd.resolve() != package_root:
            raise ServiceError(f"{host.cwd.resolve()} is not the service's checkout {package_root}")
        if host.package_root.resolve() != package_root:
            raise ServiceError(f"this looper runs the code in {host.package_root.resolve()}, not the service's "
                               f"{package_root}; run looper service upgrade with the service's own looper")
        if not dry_run and not wheel:
            if _checked(host, ["git", "-C", str(host.cwd), "status", "--porcelain", "--untracked-files=no"]):
                raise ServiceError("the installed checkout has tracked changes; refusing to upgrade")
            untracked = _checked(host, ["git", "-C", str(host.cwd), "ls-files", "--others", "--exclude-standard", "-z"])
            specs = tomllib.loads(components.CONFIG.read_text())["components"]
            # Match the directory/build inputs, including the exception for a
            # locally generated lock that runtime_fingerprint does not hash.
            fingerprinted = [path for path in untracked.split("\0")
                if path and path != "uv.lock" and not {"__pycache__", "node_modules"}.intersection(Path(path).parts)
                and any(((name == "web" or not path.endswith(".pyc") or (host.cwd / path).is_symlink())
                         and components._matches(path, spec["include"])
                         and not components._matches(path, spec.get("exclude", ())))
                        or components._matches(path, spec.get("verify", ())) for name, spec in specs.items())]
            if fingerprinted:
                raise ServiceError("the installed checkout has untracked component files; refusing to upgrade: "
                                   + ", ".join(sorted(fingerprinted)))
            source = _checked(host, ["git", "-C", str(host.cwd), "rev-parse", "--verify",
                                     "--end-of-options", source + "^{commit}"])
        target = (components.manifest_from_wheel(Path(source)) if wheel
                  else components.manifest_from_git(host.cwd, source))
        # Before anything is drained, stopped or installed (and in --dry-run too).
        _check_target_ops_file(host, source, wheel=wheel, ops_path=ops.path if ops else None,
                               version=target.version, runtime_root=root, skip=skip_ops_check)
        token = operator_auth.read_token(root)
        if not token:
            raise ServiceError("the service operator token is missing")
        tls_active = _server_tls(root, ops, argv)
        running = components.Manifest.from_dict(host.get_components(
            port, token, address=address, timeout=_UPGRADE_READ_TIMEOUT_SECONDS,
            **_tls_kwargs(host.get_components, tls=tls_active, runtime_root=root),
        ))
        status = host.get_status(
            port, token, address, timeout=_UPGRADE_READ_TIMEOUT_SECONDS,
            **_tls_kwargs(host.get_status, tls=tls_active, runtime_root=root),
        )
        if status is None:
            raise ServiceError("cannot read the running service's status (keeper mode unknown); "
                               "nothing was drained, run looper service upgrade again")
        keeper_on = (status.get("keepers") or {}).get("mode") == "on"
        preserves = not isinstance(mgr, Systemd) or mgr.kill_mode_ok()
        keepers = scan_keepers(root)
        plan = decide(target, running, keepers, keeper_mode=keeper_on)
        if keeper_on and not preserves and plan.kind in (UpgradeKind.CONTROL_PLANE, UpgradeKind.FULL):
            plan = UpgradePlan(UpgradeKind.FULL, (
                "the systemd unit predates KillMode=process: reinstall the service so runs are kept across restarts",),
                plan.changed_components)
        dependencies = plan.kind in (UpgradeKind.FULL, UpgradeKind.CONTROL_PLANE)
        sync_environment = _checkout_sync_environment(host) if not wheel and dependencies else None
        if wheel and plan.kind in (UpgradeKind.WEB_ONLY, UpgradeKind.NOOP):
            from .http_server import default_static_dir

            destination = default_static_dir().resolve()
            if destination not in (package_root / "web/dist", package_root / "looper/web/dashboard"):
                raise ServiceError(f"{destination} is not the service's dashboard in {package_root}")
        wheel_environment = _wheel_install_environment(host, package_root) if wheel else None
        if dry_run:
            lines = [f"plan       {plan.kind.value}", f"target     {target.version}",
                f"running    {running.version} (loaded {running.loaded_at})",
                "changed    " + (", ".join(plan.changed_components) or "none"),
                *((f"keepers    on ({len(keepers)} live)",) if keeper_on else ()),
                *(("drain      runs (wait for all active runs before stopping)",)
                  if drain_runs and plan.kind == UpgradeKind.CONTROL_PLANE else ()),
                *("reason     " + reason for reason in plan.reasons)]
            if not wheel and dependencies and sync_environment is not None:
                lines.append(_sync_preview_line(host, source, sync_environment, full_sync=full_sync))
            if plan.kind == UpgradeKind.FULL or (drain_runs and plan.kind == UpgradeKind.CONTROL_PLANE):
                lines.extend(_full_dry_run_ended_run_lines(status))
            return "\n".join(lines)
        with ExitStack() as preparation:
            prepared_web, prepared_dependencies = None, None
            deferred = _DeferredInstall({}, force_full=full_sync)

            def prepare() -> None:
                nonlocal prepared_web, prepared_dependencies
                if dependencies:
                    prepared_dependencies = _prepare_checkout_dependencies(host, source, sync_environment)
                if build_web:
                    prepared_web = preparation.enter_context(_prepare_checkout_dashboard(host, source))

            def online_backup() -> Path:
                import asyncio
                from . import db_backup

                if ops is None or not ops.database_url:
                    raise ServiceError("--backup-before-stop requires the service's database and backup settings "
                                       "in its ops file; nothing was drained")
                print("Taking an online upgrade backup; writes after its snapshot (including dump, drain and stop "
                      "time) will not be in the backup.", file=sys.stderr, flush=True)
                try:
                    return asyncio.run(db_backup.online_upgrade_backup(ops, root, target))
                except (db_backup.NoDumper, db_backup.BackupFailed, OSError) as exc:
                    raise ServiceError(f"online upgrade backup failed: {exc}; nothing was drained") from None

            build_web = "web" in plan.changed_components
            return _execute_plan(host, mgr, port=port, root=root, log_path=log_path, plan=plan,
                address=address, running=running, target=target, prepare=prepare if (build_web or dependencies) and not wheel else None,
                installer=lambda: _install_target(host, source, wheel=wheel, build_web=build_web,
                    dependencies=dependencies, sync_environment=sync_environment, wheel_environment=wheel_environment,
                    prepared_web=prepared_web, prepared_dependencies=prepared_dependencies, deferred=deferred),
                deferred=deferred, timeout=timeout, drain_timeout=drain_timeout, turns_timeout=turns_timeout,
                no_force=no_force, preflight_wait=preflight_wait,
                online_backup=online_backup if backup_before_stop else None,
                drain_runs=drain_runs, tls=tls_active)
    except (ValueError, KeyError, zipfile.BadZipFile) as exc:
        raise ServiceError(str(exc)) from exc
