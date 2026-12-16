"""Looper's deployment settings: the ops file, ``<runtime root>/ops/server.toml``, read once when a command starts.

::

    [database]
    url = "postgresql://looper:secret@127.0.0.1:5432/looper"

    [server]
    host = "127.0.0.1"
    port = 8767
    public_url = "https://looper.example.com"   # the dashboard's address in chat links
    log_level = "info"                          # debug, info, warning or error
    # loop_stack_seconds = 1.0                  # an event-loop block this long logs the loop thread's stack
    # loop_count_seconds = 0.25                 # a block this long is counted; one summary line a minute

    [runtimes]
    # Pi and DSH profiles default to their SDK runners. Set "cli" to opt out.
    # The setting is read once at startup; restart required.
    # pi = "runner"
    # dsh = "runner"

    [agent_host]
    keeper = "off"                             # "on" requires one control plane per database

    [backup]                                    # how the database is backed up before a schema change
    pg_dump = "/usr/lib/postgresql/17/bin/pg_dump"
    command = ["docker", "exec", "pg", "pg_dump", "--format=custom", "-U", "{user}", "{dbname}"]
    verify_command = ["docker", "exec", "-i", "pg", "pg_restore", "--list"]   # reads the dump on stdin

    [operator_notes]
    root = "/home/me/.claude/projects"          # where the operator's Claude Code keeps its project notes

    [projects]
    root = "/home/me/looper-projects"            # default parent directory for newly created projects; file only

``looper serve``, ``doctor`` and ``service install`` read it with ``load`` before they
connect to the database or start anything. Each setting comes from the first of: an explicit command-line flag;
the file; then the environment (``LOOPER_X``, else ``LOOPX_X``); then the checkout's ``.env``; then the built-in
default. The database URL has no default: a command that needs it does not start without one.
``looper config init-ops`` writes the file from the values in effect, so an installation moves to it in one step.

The file is ``--config`` when given, else under the runtime root (``--runtime-root``, else ``LOOPER_RUNTIME_ROOT``
or ``LOOPX_RUNTIME_ROOT``, else ``~/.looper``), which the file itself never names. It holds the database password, so it
must be a regular file (never a symbolic link) owned by the user running Looper and private to them, in a directory
of theirs that no one else can enter (``ops/`` is 0700). An unknown key, a value of the wrong type or a bad value
stops the command with a message that names the key and never shows the value. Nothing is expanded: no variable,
no ``~``, no include.

Environment and ``.env`` settings remain readable until the ops file names them. Only deployment settings are
read from ``.env``; its contents are never added to the process environment. ``runtimes.pi`` and ``runtimes.dsh`` are file-only and default to ``runner`` (``cli`` is the opt-out). ``runtimes.dsh`` also accepts ``sdk``: one stdio process per session for a plain prompt, which does not run profiles on the runner or the CLI. ``runtimes.dsh_sdk_worker`` (experimental, file-only, default ``off``) matters only with ``dsh = "sdk"``: when ``on``, the Worker role runs on the sdk entry and every other role stays on the runner. ``agent_host.keeper`` is file-only and defaults to ``off``. The ``probe`` settings are file-only too.
"""

from __future__ import annotations

import os
import re
import shlex
import stat
import sys
import tempfile
import tomllib
import types
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .agents.channels import lark_cli
from .agents.loop_watch import MAX_STACK_SECONDS, MIN_COUNT_SECONDS, LoopWatchConfig
from .paths import home_runtime_root

FILE = Path("ops") / "server.toml"
DOTENV = Path(__file__).resolve().parents[1] / ".env"
SAMPLE_DATABASE_URL = "postgresql://localhost:5432/loopx"
_LEGACY_PREFIX = ("LOOPER_", "LOOPX_")
LOG_LEVELS = ("debug", "info", "warning", "error")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8767
MIN_LOOP_SECONDS = MIN_COUNT_SECONDS
MAX_LOOP_SECONDS = MAX_STACK_SECONDS


class OpsConfigError(ValueError):
    """The ops settings cannot be used; the message says why and what to do, and never shows a value."""


class Origin(StrEnum):
    """Where a setting in effect came from."""

    FLAG = "flag"
    FILE = "file"
    ENVIRONMENT = "environment"
    DOTENV = ".env"


class KeeperMode(StrEnum):
    OFF = "off"
    ON = "on"


@dataclass(frozen=True)
class Source:
    origin: Origin
    label: str  # what to call it: --port, database.url in <file>

    def __str__(self) -> str:
        return self.label


@dataclass(frozen=True)
class Flags:
    """What the command line gave; None for a flag it did not."""

    runtime_root: str | Path | None = None
    config: str | Path | None = None
    host: str | None = None
    port: int | None = None
    log_level: str | None = None
    tls_self_signed: bool | None = None


@dataclass(frozen=True)
class OpsConfig:
    """The settings in effect, and where each came from (``sources``; a setting at its default has none)."""

    runtime_root: Path
    path: Path  # the ops file, whether or not it exists
    database_url: str = field(default="", repr=False)  # "" only when the command does not need one
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    public_url: str = ""
    allowed_hosts: tuple[str, ...] = ()  # names besides IP addresses, localhost and public_url that may reach a non-loopback bind
    trusted_proxy: bool = False  # a reverse proxy on this machine sets X-Forwarded-For itself: count its client addresses
    tls_self_signed: bool = False  # generate and serve a local ECDSA P-256 self-signed cert under <runtime_root>/tls/
    log_level: str = "info"
    loop_stack_seconds: float = LoopWatchConfig.stack_seconds
    loop_count_seconds: float = LoopWatchConfig.count_seconds
    pg_dump: str = ""
    backup_command: tuple[str, ...] = ()
    backup_verify_command: tuple[str, ...] = ()
    message_backups: str = "off"  # "daily" dumps source_events once a day; omitted from the file until then
    # How many daily message backups are kept; db_backup.MESSAGE_KEEP is the same default. Omitted until not 7.
    messages_keep: int = 7
    operator_notes_root: str = ""
    projects_root: str = ""
    manager_work_dir: str = ""  # base directory of the Managers' own work directories; "" keeps the process cwd
    pi_runtime: str = "runner"
    dsh_runtime: str = "runner"
    dsh_sdk_worker: str = "off"  # "on": with dsh = "sdk", Worker steps run on the sdk entry (experimental)
    keeper_mode: KeeperMode = KeeperMode.OFF
    probe_notify_channel: str = ""
    probe_notify_chat: str = ""
    probe_after_minutes: int = 5
    probe_lark_profile: str = ""
    sources: Mapping[str, Source] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()


# --- The settings --------------------------------------------------------------


def _text(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise OpsConfigError(f"{where} must be a non-empty string")
    return value.strip()


def _database_url(value: Any, where: str) -> str:
    value = _text(value, where)
    try:
        scheme = urlsplit(value).scheme
    except ValueError:
        scheme = ""
    if scheme not in ("postgresql", "postgres"):
        raise OpsConfigError(f"{where} must be a postgresql:// URL")
    return value


def _port(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value < 65536:
        raise OpsConfigError(f"{where} must be a TCP port, an integer from 1 to 65535")
    return value


def _public_url(value: Any, where: str) -> str:
    value = _text(value, where)
    try:
        parts = urlsplit(value)
        valid = (parts.scheme in ("http", "https") and bool(parts.hostname) and parts.port != 0
                 and not (parts.username or parts.password or parts.query or parts.fragment))
    except ValueError:  # a port that is not a number up to 65535
        valid = False
    if not valid:
        raise OpsConfigError(f"{where} must be the dashboard's http:// or https:// address, without a user, query or "
                             "fragment, such as https://looper.example.com")
    return value.rstrip("/")


def _host_names(value: Any, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
        raise OpsConfigError(f"{where} must be an array of host names, such as [\"mac.local\"]")
    names = []
    for name in value:
        name = name.strip().lower().rstrip(".")
        if not re.fullmatch(r"[a-z0-9]([a-z0-9._-]*[a-z0-9])?", name) or ".." in name:
            raise OpsConfigError(f"{where} holds {name!r}, which is not a host name without a port or scheme")
        names.append(name)
    return tuple(dict.fromkeys(names))


def _true_or_false(value: Any, where: str) -> bool:
    if not isinstance(value, bool):
        raise OpsConfigError(f"{where} must be true or false")
    return value


def _log_level(value: Any, where: str) -> str:
    if value not in LOG_LEVELS:
        raise OpsConfigError(f"{where} must be one of {', '.join(LOG_LEVELS)}")
    return value


def _loop_seconds(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise OpsConfigError(f"{where} must be a number of seconds")
    try:
        LoopWatchConfig(stack_seconds=value, count_seconds=value)  # the range of one threshold; the pair is checked later
    except ValueError:
        raise OpsConfigError(f"{where} must be from {MIN_LOOP_SECONDS} to {MAX_LOOP_SECONDS} seconds") from None
    return float(value)


def _runtime_choice(value: Any, where: str) -> str:
    if value not in ("cli", "runner"):
        raise OpsConfigError(f"{where} must be cli or runner")
    return value


def _dsh_runtime_choice(value: Any, where: str) -> str:
    """``runner`` (default), ``cli``, or ``sdk``. ``sdk`` is the stdio transport and is off unless set."""
    if value not in ("cli", "runner", "sdk"):
        raise OpsConfigError(f"{where} must be cli, runner or sdk")
    return value


def _off_or_on(value: Any, where: str) -> str:
    if value not in ("off", "on"):
        raise OpsConfigError(f"{where} must be off or on")
    return value


def _keeper_mode(value: Any, where: str) -> KeeperMode:
    if not isinstance(value, str) or value not in ("off", "on"):
        raise OpsConfigError(f"{where} must be off or on")
    return KeeperMode(value)


def _probe_channel(value: Any, where: str) -> str:
    if value not in ("lark", "lark_bot"):
        raise OpsConfigError(f"{where} must be lark or lark_bot")
    return value


def _probe_chat(value: Any, where: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"(ou|oc)_[A-Za-z0-9_-]{4,128}", value):
        raise OpsConfigError(f"{where} must be a Lark open_id (ou_) or chat_id (oc_)")
    return value


def _probe_after_minutes(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 120:
        raise OpsConfigError(f"{where} must be an integer from 1 to 120")
    return value


def _probe_profile(value: Any, where: str) -> str:
    if not isinstance(value, str) or (value and not lark_cli.PROFILE_PATTERN.fullmatch(value)):
        raise OpsConfigError(f"{where} must be a lark-cli profile name or an empty string")
    return value


def _message_backups(value: Any, where: str) -> str:
    if not isinstance(value, str) or value not in ("off", "daily"):
        raise OpsConfigError(f"{where} must be off or daily")
    return value


def _messages_keep(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 60:
        raise OpsConfigError(f"{where} must be an integer from 1 to 60")
    return value


def _command(value: Any, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value or not all(isinstance(word, str) and word for word in value):
        raise OpsConfigError(f"{where} must be a non-empty array of non-empty strings, the program first")
    return tuple(value)


def _split(value: str, where: str) -> list[str]:
    """``LOOPER_BACKUP_CMD`` and ``LOOPER_BACKUP_VERIFY_CMD``: one string, split into words as a shell would."""
    try:
        return shlex.split(value)
    except ValueError as exc:
        raise OpsConfigError(f"{where} cannot be split into words: {exc}") from None


def _absolute_path(value: Any, where: str) -> str:
    value = _text(value, where)
    if not os.path.isabs(value):
        raise OpsConfigError(f"{where} must be an absolute path")
    return value


@dataclass(frozen=True)
class _Setting:
    name: str  # the OpsConfig field
    section: str
    key: str
    check: Callable[[Any, str], Any]
    variable: str | None = None  # the LOOPER_* variable it came from before the file
    legacy_prefix: bool = True  # whether LOOPX_* of that variable is read too
    flag: str | None = None  # the Flags field
    # What a variable's text becomes before ``check`` (the file's values are checked as they are).
    from_variable: Callable[[str, str], Any] = lambda value, where: value

    @property
    def dotted(self) -> str:
        return f"{self.section}.{self.key}"

    @property
    def variables(self) -> tuple[str, ...]:
        if self.variable is None:
            return ()
        legacy = self.variable.replace(_LEGACY_PREFIX[0], _LEGACY_PREFIX[1], 1)
        return (self.variable, legacy) if self.legacy_prefix else (self.variable,)


SETTINGS = (
    _Setting("pi_runtime", "runtimes", "pi", _runtime_choice),
    _Setting("dsh_runtime", "runtimes", "dsh", _dsh_runtime_choice),
    _Setting("dsh_sdk_worker", "runtimes", "dsh_sdk_worker", _off_or_on),
    _Setting("keeper_mode", "agent_host", "keeper", _keeper_mode),
    _Setting("projects_root", "projects", "root", _absolute_path),
    _Setting("manager_work_dir", "manager", "work_dir", _absolute_path),
    _Setting("probe_notify_channel", "probe", "notify_channel", _probe_channel),
    _Setting("probe_notify_chat", "probe", "notify_chat", _probe_chat),
    _Setting("probe_after_minutes", "probe", "after_minutes", _probe_after_minutes),
    _Setting("probe_lark_profile", "probe", "lark_profile", _probe_profile),
    _Setting("database_url", "database", "url", _database_url, variable="LOOPER_DATABASE_URL"),
    _Setting("host", "server", "host", _text, flag="host"),
    _Setting("port", "server", "port", _port, flag="port"),
    _Setting("public_url", "server", "public_url", _public_url, variable="LOOPER_PUBLIC_URL"),
    _Setting("allowed_hosts", "server", "allowed_hosts", _host_names),
    _Setting("trusted_proxy", "server", "trusted_proxy", _true_or_false),
    _Setting("tls_self_signed", "server", "tls_self_signed", _true_or_false, flag="tls_self_signed"),
    _Setting("log_level", "server", "log_level", _log_level, flag="log_level"),
    _Setting("loop_stack_seconds", "server", "loop_stack_seconds", _loop_seconds),
    _Setting("loop_count_seconds", "server", "loop_count_seconds", _loop_seconds),
    _Setting("pg_dump", "backup", "pg_dump", _text, variable="LOOPER_PG_DUMP"),
    _Setting("backup_command", "backup", "command", _command, variable="LOOPER_BACKUP_CMD", from_variable=_split),
    _Setting("backup_verify_command", "backup", "verify_command", _command, variable="LOOPER_BACKUP_VERIFY_CMD",
             legacy_prefix=False, from_variable=_split),
    _Setting("message_backups", "backup", "messages", _message_backups),
    _Setting("messages_keep", "backup", "messages_keep", _messages_keep),
    _Setting("operator_notes_root", "operator_notes", "root", _absolute_path, variable="LOOPER_OPERATOR_NOTES_ROOT",
             legacy_prefix=False, from_variable=lambda value, where: os.path.expanduser(value.strip())),
)
_SECTIONS: dict[str, dict[str, _Setting]] = {}
for _setting in SETTINGS:
    _SECTIONS.setdefault(_setting.section, {})[_setting.key] = _setting
# The variables an ops setting came from, as ``service install --env`` must not copy them.
VARIABLES = frozenset(name for setting in SETTINGS for name in setting.variables)


# --- Where the file is -----------------------------------------------------------


def runtime_root(flag: str | Path | None = None, environ: Mapping[str, str] | None = None) -> tuple[Path, str]:
    """The runtime root, made absolute, and a deprecation warning when a variable named it (else "").

    ``--runtime-root``, else ``LOOPER_RUNTIME_ROOT`` (``LOOPX_RUNTIME_ROOT``), else ``~/.looper``.
    A blank variable names nothing.
    """
    environ = os.environ if environ is None else environ
    if flag is not None and str(flag).strip():
        return _absolute(flag), ""
    for name in ("LOOPER_RUNTIME_ROOT", "LOOPX_RUNTIME_ROOT"):
        if (value := (environ.get(name) or "").strip()):
            return _absolute(value), (f"{name} is deprecated: pass --runtime-root instead (`looper service install` "
                                      "writes it into the service)")
    return home_runtime_root(), ""


def _absolute(path: str | Path) -> Path:
    return Path(os.path.abspath(os.path.expanduser(str(path))))


def config_path(flag: str | Path | None, root: Path) -> Path:
    """``--config`` made absolute, else the file under ``root``."""
    return _absolute(flag) if flag is not None and str(flag).strip() else root / FILE


# --- Reading ----------------------------------------------------------------------


def read_file(path: Path, *, required: bool = False) -> dict[str, Any]:
    """The settings ``path`` holds, by ``OpsConfig`` field, checked; {} when there is no file and none is required."""
    values = _read_file(path, required=required)
    _refuse_for_older_upgrade_check(path, values)
    return values


def _refuse_for_older_upgrade_check(path: Path, values: dict[str, Any]) -> None:
    """Make an upgrade driven by v2.15.56/57 refuse, before it stops anything, an exposed install with no password.

    Those releases' ``looper service upgrade`` imports this module in a private ``-I`` child, calls ``read_file`` on
    the service's ops file from the top level of a ``-c`` script and aborts on ``OpsConfigError``; they know nothing
    of passwords. Only that script is recognised: its top level defines ``done`` and ``sources``, holds this very
    path as ``ops_file`` and has no ``runtime_root`` (newer scripts do the exposure check themselves). Every other
    caller (``looper serve``, ``auth``, ``service status``/``stop``, tests) is unaffected, so the refusal never
    blocks the fix: ``looper auth set-password`` does not read the ops file this way.
    """
    caller = sys._getframe(2).f_globals  # read_file's caller
    if (caller.get("__name__") != "__main__" or not callable(caller.get("done"))
            or not isinstance(caller.get("sources"), str) or Path(caller.get("ops_file") or "") != path
            or "runtime_root" in caller):
        return
    from .agents import exposure

    if not (path.parent.name == "ops" and path.name == "server.toml"):
        return  # a --config outside <root>/ops: the unit's runtime root is unknown here, so the release notes cover it
    verdict = exposure.preflight(types.SimpleNamespace(host=values.get("host", DEFAULT_HOST),
                                                       public_url=values.get("public_url", ""),
                                                       runtime_root=path.parent.parent),
                                 set_password_command=exposure.OLDER_CLI_SET_PASSWORD_COMMAND)
    if verdict.kind is exposure.Kind.REFUSE:
        raise OpsConfigError(verdict.message)


def _read_file(path: Path, *, required: bool = False) -> dict[str, Any]:
    try:
        found = os.lstat(path)
    except FileNotFoundError:
        if required:
            raise OpsConfigError(f"--config {path}: no such file (`looper config init-ops --config {path}` writes "
                                 "one)") from None
        return {}
    except OSError as exc:
        raise OpsConfigError(f"cannot read {path}: {exc.strerror}") from None
    if stat.S_ISLNK(found.st_mode):
        raise OpsConfigError(f"{path} is a symbolic link; the ops file must be the file itself")
    if not stat.S_ISREG(found.st_mode):
        raise OpsConfigError(f"{path} is not a regular file")
    _check_directory(path.parent)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise OpsConfigError(f"cannot read {path}: {exc.strerror}") from None
    with os.fdopen(fd, "rb") as handle:
        opened = os.fstat(handle.fileno())
        if not stat.S_ISREG(opened.st_mode):
            raise OpsConfigError(f"{path} is not a regular file")
        _check_owner(path, opened)
        if opened.st_mode & 0o077:
            raise OpsConfigError(f"{path} has mode {stat.S_IMODE(opened.st_mode):04o}: others can read it, and it can "
                                 f"hold the database password; run `chmod 600 {path}`")
        data = handle.read()
    try:
        table = tomllib.loads(data.decode("utf-8"))
    except UnicodeDecodeError:
        raise OpsConfigError(f"{path} is not UTF-8 text") from None
    except tomllib.TOMLDecodeError as exc:
        raise OpsConfigError(f"{path} is not valid TOML: {exc}") from None
    values: dict[str, Any] = {}
    for section, body in table.items():
        settings = _SECTIONS.get(section)
        if settings is None:
            raise OpsConfigError(f"{path}: unknown section [{section}]; the sections are "
                                 f"{', '.join(f'[{name}]' for name in _SECTIONS)}")
        if not isinstance(body, dict):
            raise OpsConfigError(f"{path}: {section} must be a table, [{section}]")
        for key, value in body.items():
            setting = settings.get(key)
            if setting is None:
                raise OpsConfigError(f"{path}: unknown key {section}.{key}; [{section}] takes "
                                     f"{', '.join(settings)}")
            values[setting.name] = setting.check(value, f"{setting.dotted} in {path}")
    if "loop_stack_seconds" in values or "loop_count_seconds" in values:
        try:
            LoopWatchConfig(values.get("loop_stack_seconds", LoopWatchConfig.stack_seconds),
                            values.get("loop_count_seconds", LoopWatchConfig.count_seconds))
        except ValueError:
            raise OpsConfigError(f"{path}: server.loop_count_seconds must not exceed server.loop_stack_seconds") from None
    if ("probe_notify_channel" in values) != ("probe_notify_chat" in values):
        raise OpsConfigError(f"{path}: probe.notify_channel and probe.notify_chat must be configured together")
    return values


def _check_owner(path: Path, found: os.stat_result) -> None:
    if found.st_uid != os.geteuid():
        raise OpsConfigError(f"{path} belongs to uid {found.st_uid}, not to the user running Looper "
                             f"(uid {os.geteuid()})")


def _check_directory(directory: Path) -> None:
    try:
        found = os.lstat(directory)
    except OSError as exc:
        raise OpsConfigError(f"cannot read {directory}: {exc.strerror}") from None
    if stat.S_ISLNK(found.st_mode):
        raise OpsConfigError(f"{directory} is a symbolic link; keep the ops file in a real directory")
    if not stat.S_ISDIR(found.st_mode):
        raise OpsConfigError(f"{directory} is not a directory")
    _check_owner(directory, found)
    if found.st_mode & 0o077:
        raise OpsConfigError(f"{directory} has mode {stat.S_IMODE(found.st_mode):04o}: others can enter it; keep the "
                             f"ops file in a directory only you can enter (`chmod 700 {directory}`, or move the file)")


def read_dotenv(path: Path) -> dict[str, str]:
    """``KEY=VALUE`` lines of ``path`` (blank lines and ``#`` comments skipped, the first of a key kept); {} without
    the file. Nothing is unquoted or expanded."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        raise OpsConfigError(f"cannot read {path}: {exc}") from None
    values: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, _, value = line.partition("=")
        if key.strip():
            values.setdefault(key.strip(), value.strip())
    return values


def load(flags: Flags = Flags(), *, environ: Mapping[str, str] | None = None, dotenv: Path | None = None,
         require_database: bool = True, require_file: bool = True) -> OpsConfig:
    """The settings in effect for a command with ``flags``; ``OpsConfigError`` when they cannot be used, or when
    ``require_database`` and nothing names a database. A ``--config`` file must exist unless not ``require_file``
    (``init-ops``, about to write it)."""
    environ = os.environ if environ is None else environ
    root, root_warning = runtime_root(flags.runtime_root, environ)
    path = config_path(flags.config, root)
    in_file = read_file(path, required=require_file and flags.config is not None and bool(str(flags.config).strip()))
    dotenv = DOTENV if dotenv is None else dotenv
    legacy = read_dotenv(dotenv)
    warnings = [root_warning] if root_warning else []
    values: dict[str, Any] = {}
    sources: dict[str, Source] = {}
    for setting in SETTINGS:
        flag = getattr(flags, setting.flag) if setting.flag else None
        if flag is not None:
            values[setting.name] = setting.check(flag, f"--{setting.key.replace('_', '-')}")
            sources[setting.name] = Source(Origin.FLAG, f"--{setting.key.replace('_', '-')}")
            continue
        if setting.name in in_file:
            values[setting.name] = in_file[setting.name]
            sources[setting.name] = Source(Origin.FILE, f"{setting.dotted} in {path}")
            continue
        for origin, where, found in ((Origin.ENVIRONMENT, "the environment", environ),
                                     (Origin.DOTENV, str(dotenv), legacy)):
            name = next((name for name in setting.variables if (found.get(name) or "").strip()), None)
            if name is None:
                continue
            label = name if origin is Origin.ENVIRONMENT else f"{name} in {dotenv}"
            values[setting.name] = setting.check(setting.from_variable(found[name], label), label)
            sources[setting.name] = Source(origin, label)
            warnings.append(f"{name} in {where} is deprecated: set {setting.dotted} in {path} instead (`looper "
                            "config init-ops` writes the file from the values in effect)")
            break
    if ignored := sorted(set(legacy) - VARIABLES):
        warnings.append(f"{dotenv}: not read: {', '.join(ignored)}. Looper reads only its old settings from .env "
                        "and no longer puts the file's variables into its environment: give a channel's secret its "
                        "Settings field, or set the variable in the server's environment (`looper service install "
                        "--env NAME`)")
    if require_database and "database_url" not in values:
        raise OpsConfigError(f"no database configured: set [database] url in {path} (`looper config init-ops` "
                             "writes the file; edit its url)")
    return OpsConfig(runtime_root=root, path=path, sources=sources, warnings=tuple(warnings), **values)


# --- Writing ---------------------------------------------------------------------


def _toml_string(value: str) -> str:
    """``value`` as a TOML basic string: quotes, backslashes and control characters escaped, every other character
    as it is (a JSON escape of a character outside the BMP is a surrogate pair, which TOML refuses)."""
    if any(0xD800 <= ord(char) <= 0xDFFF for char in value):
        raise OpsConfigError("a setting holds a byte that is not text (an undecodable variable?); fix where it comes "
                             "from")
    return '"' + "".join(_toml_char(char) for char in value) + '"'


def _toml_char(char: str) -> str:
    if char in '"\\':
        return "\\" + char
    return f"\\u{ord(char):04X}" if ord(char) < 0x20 or ord(char) == 0x7F else char


def render(config: OpsConfig) -> str:
    """The ops file holding ``config``'s settings that are not defaults (and the database URL), the others as
    comments."""
    database_url = config.database_url or SAMPLE_DATABASE_URL
    probe_configured = bool(config.probe_notify_channel or config.probe_after_minutes != 5 or config.probe_lark_profile)
    lines = [
        "# Looper's deployment settings, read when `looper serve` starts: restart it after a change.",
        "# It holds the database password: keep it mode 0600, in a directory only you can enter.",
        "# Optional [projects] root = \"/absolute/path/to/projects\" gives new projects their own directories (file only).",
        "",
        "[database]",
        f"url = {_toml_string(database_url)}",
        "",
        "[server]",
        f"host = {_toml_string(config.host)}" if config.host != DEFAULT_HOST else f'# host = "{DEFAULT_HOST}"',
        f"port = {config.port}" if config.port != DEFAULT_PORT else f"# port = {DEFAULT_PORT}",
        f"public_url = {_toml_string(config.public_url)}" if config.public_url
        else '# public_url = "https://looper.example.com"',
        (f"allowed_hosts = [{', '.join(_toml_string(name) for name in config.allowed_hosts)}]" if config.allowed_hosts
         else '# allowed_hosts = ["mac.local"]  # more names that may reach a non-loopback host (file only)'),
        "trusted_proxy = true" if config.trusted_proxy
        else "# trusted_proxy = true  # a reverse proxy on this machine appends X-Forwarded-For: sign-in limits count its clients (file only)",
        *(["tls_self_signed = true"] if config.tls_self_signed else []),
        f"log_level = {_toml_string(config.log_level)}" if config.log_level != "info" else '# log_level = "info"',
        (f"loop_stack_seconds = {config.loop_stack_seconds}"
         if config.loop_stack_seconds != LoopWatchConfig.stack_seconds else "# loop_stack_seconds = 1.0"),
        (f"loop_count_seconds = {config.loop_count_seconds}"
         if config.loop_count_seconds != LoopWatchConfig.count_seconds else "# loop_count_seconds = 0.25"),
        "",
        '# Pi and DSH profiles default to their SDK runners. Set "cli" to opt out. '
        'The setting is read once at startup; restart required.',
        "[runtimes]",
        'pi = "cli"' if config.pi_runtime == "cli" else '# pi = "runner"',
        ('dsh = "sdk"' if config.dsh_runtime == "sdk"
         else 'dsh = "cli"' if config.dsh_runtime == "cli" else '# dsh = "runner"'),
        *(['dsh_sdk_worker = "on"'] if config.dsh_sdk_worker == "on" else []),  # off: the file stays as before
        *(["", "[agent_host]", 'keeper = "on"'] if config.keeper_mode is KeeperMode.ON else []),
        "",
        "[backup]",
        f"pg_dump = {_toml_string(config.pg_dump)}" if config.pg_dump else '# pg_dump = "/path/to/pg_dump"',
        (f"command = [{', '.join(_toml_string(word) for word in config.backup_command)}]" if config.backup_command
         else '# command = ["docker", "exec", "<container>", "pg_dump", "--format=custom", "-U", "{user}", '
              '"{dbname}"]'),
        (f"verify_command = [{', '.join(_toml_string(word) for word in config.backup_verify_command)}]"
         if config.backup_verify_command
         else '# verify_command = ["docker", "exec", "-i", "<container>", "pg_restore", "--list"]'),
        *(['messages = "daily"'] if config.message_backups == "daily" else []),
        *([f"messages_keep = {config.messages_keep}"] if config.messages_keep != 7 else []),
        "",
        "[operator_notes]",
        f"root = {_toml_string(config.operator_notes_root)}" if config.operator_notes_root
        else '# root = "/absolute/path/to/claude/projects"',
        *(["", "[projects]", f"root = {_toml_string(config.projects_root)}"] if config.projects_root else []),
        *(["", "[manager]", f"work_dir = {_toml_string(config.manager_work_dir)}"] if config.manager_work_dir else []),
        "",
        "# Check the service every minute and alert through Lark after a sustained failure.",
        "[probe]" if probe_configured else "# [probe]",
        (f"notify_channel = {_toml_string(config.probe_notify_channel)}" if config.probe_notify_channel
         else '# notify_channel = "lark"'),
        (f"notify_chat = {_toml_string(config.probe_notify_chat)}" if config.probe_notify_chat
         else '# notify_chat = "ou_..."'),
        (f"after_minutes = {config.probe_after_minutes}" if probe_configured
         else "# after_minutes = 5"),
        (f"lark_profile = {_toml_string(config.probe_lark_profile)}" if probe_configured
         else '# lark_profile = ""'),
        "",
    ]
    return "\n".join(lines)


def write_private(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` (mode 0600, in a 0700 directory of its own when Looper makes it), replacing any
    file in one step: a reader sees the old file or the new one, never part of one."""
    directory = path.parent
    if not os.path.lexists(directory):
        os.makedirs(directory, mode=0o700)
        os.chmod(directory, 0o700)  # makedirs' mode is masked by the umask
    _check_directory(directory)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=f".{path.name}.")  # O_EXCL, mode 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    dir_fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def init_file(flags: Flags = Flags()) -> tuple[OpsConfig, list[str]]:
    """Write a new private ops file and read it back; refuse an existing file."""
    config = load(flags, require_database=False, require_file=False)
    path = config.path
    if os.path.lexists(path):
        raise OpsConfigError(f"{path} exists already: edit it (`looper serve` reads it at every start)")
    write_private(path, render(config))
    written = load(Flags(runtime_root=config.runtime_root, config=path))
    if written.database_url != (config.database_url or SAMPLE_DATABASE_URL):
        raise OpsConfigError(f"{path} was written but does not read back as written; remove it and try again")
    notes = [f"{setting.dotted} from {config.sources[setting.name]}" for setting in SETTINGS
             if setting.name in config.sources]
    if "database_url" not in config.sources:
        notes.append(f"database.url: sample DSN {SAMPLE_DATABASE_URL}; edit it for your database")
    return written, notes
