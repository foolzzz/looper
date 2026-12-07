"""The operator's existing Cursor login (on macOS, in the login keychain).

Looper never reads the keychain or a credential file. On macOS a run's HOME is
a private directory that links only the login keychain (and, for TTADK, its two
sign-in files), so the operator's own Cursor configuration, MCP servers
included, is not loaded; elsewhere Cursor keeps the operator's HOME. The status
JSON shape from Cursor CLI 2026.10.22 was verified on 2026-11-04.
"""
from __future__ import annotations

import asyncio
import enum
import json
import os
import shutil
import sys
import subprocess
import tempfile
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ... import child_env
from . import linked_login

ENV_UNSET = ("CURSOR_API_KEY", "CURSOR_AUTH_TOKEN", "CURSOR_API_ENDPOINT", "AGENT_CLI_CREDENTIAL_STORE")
DIRECTORY_VARS = ("CURSOR_CONFIG_DIR", "CURSOR_DATA_DIR")
FIXED_ENV = (("NO_OPEN_BROWSER", "1"),)
# A run's private HOME (under the run directory) and the operator files it links. Measured with Cursor CLI
# 2026.12.02: the login is looked up in HOME's login keychain, so an empty HOME is signed out and one that links
# only ``Library/Keychains`` is signed in and loads none of ``~/.cursor``. TTADK also needs its own sign-in files.
HOME_DIR = "home"
TTADK_HOME_DIR = "home-ttadk"  # a TTADK run's own HOME, so a run directory shared with a native run never mixes them
LOGIN_LINKS = ("Library/Keychains",)
TTADK_LINKS = (".ttadk/auth.json", ".ttadk/setting.json")


def home_dir(ttadk: bool) -> str:
    return TTADK_HOME_DIR if ttadk else HOME_DIR


def isolates_home() -> bool:
    """Whether a run gets a private HOME. Only the macOS login keychain is verified to work that way."""
    return sys.platform == "darwin"


def operator_home() -> Path:
    return Path(child_env.inherited().get("HOME") or Path.home())


# Where Cursor Agent reads the operator's own MCP servers (relative to HOME).
USER_MCP_FILE = ".cursor/mcp.json"


def user_mcp_servers(home: str | Path) -> tuple[str, ...]:
    """The names of the MCP servers the operator configured for Cursor Agent in ``home``. A missing or unreadable
    file, or one that is not a JSON object with an ``mcpServers`` object, configures none (Cursor loads none from it
    either)."""
    try:
        raw = json.loads((Path(home) / USER_MCP_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    servers = raw.get("mcpServers") if isinstance(raw, dict) else None
    return tuple(sorted(servers)) if isinstance(servers, dict) else ()


def user_mcp_refusal(home: str | Path | None = None) -> str | None:
    """Why a Cursor Agent run cannot start where HOME stays the operator's (not macOS): its runs load the MCP
    servers of the operator's own configuration, so a server set up for their own use (the knowledge vault's among
    them) would be in an agent's tools, with the operator's key, outside Looper's tools and records. A private HOME
    (macOS) loads none of them, so there is nothing to refuse. None when the run can start."""
    if isolates_home():
        return None
    names = user_mcp_servers(home or operator_home())
    if not names:
        return None
    return (f"Cursor Agent runs on this system load the MCP servers of the operator's own Cursor configuration "
            f"({USER_MCP_FILE}: {', '.join(names)}) and Looper does not let agents load them, so private tools "
            "(such as the knowledge vault's) never reach a task agent: remove the servers from that file, or use "
            "another runtime for this Agent Profile")


def link_file(link: Path, target: Path) -> None:
    """Make ``link`` a symlink to ``target``; a real file or directory already there is left alone."""
    link.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if link.is_symlink():
        if os.readlink(link) == str(target):
            return
        link.unlink()
    elif link.exists():
        return
    link.symlink_to(target)


def link_login(home: Path, *, ttadk: bool = False, source: Path | None = None) -> Path:
    """Create ``home`` with links to the operator's login files that exist (nothing else of the operator's HOME)."""
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    operator = source if source is not None else operator_home()
    for relative in (*LOGIN_LINKS, *(TTADK_LINKS if ttadk else ())):
        if (operator / relative).exists():
            link_file(home / relative, (operator / relative).absolute())
    return home


def copy_links(source_home: Path, home: Path) -> None:
    """Replicate the login links of a run's private HOME into another (a session's): the links the source has."""
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    for relative in (*LOGIN_LINKS, *TTADK_LINKS):
        link = source_home / relative
        if link.is_symlink():
            link_file(home / relative, Path(os.readlink(link)))
TTADK_AUTH_FILE = ".ttadk/auth.json"


def ttadk_target(source: Path | None = None) -> Path:
    return ((source if source is not None else operator_home()) / TTADK_AUTH_FILE).absolute()


def inspect_ttadk_homes(run: Path, *, source: Path | None = None) -> list[linked_login.LinkProblem]:
    """Every home in the run directory ``run`` whose TTADK ``auth.json`` is a copy of the operator's file or another
    entry in place of the link (``linked_login.inspect_homes``): a copy would fork the sign-in's refresh token. Each
    is put right (the entry removed, the link put back), so it is reported once. A missing link is not a problem:
    only a TTADK run's home is given one, and only when the operator's file exists."""
    if not Path(run).is_dir():
        return []
    return linked_login.inspect_homes((Path(run),), {TTADK_AUTH_FILE: ttadk_target(source)},
                                      is_login_home=lambda _: False, login="TTADK sign-in",
                                      removed="as a TTADK sign-out would")


# From cursor-agent --list-models on 2026-10-30; no built-in prices.
SUGGESTED_MODELS = ("auto", "gpt-5.3-codex", "gpt-5.6-sol-high", "composer-2.5", "gemini-3.7-flash-high")
_STATUS_TIMEOUT_SEC = 20.0
_PROBE_TTL_SEC = 30.0


def environment(base: Mapping[str, str]) -> dict[str, str]:
    """Keep the operator's HOME, without authentication overrides or inherited Cursor directories."""
    return {**{key: value for key, value in base.items() if key not in (*ENV_UNSET, *DIRECTORY_VARS)},
            **dict(FIXED_ENV)}


class LoginState(str, enum.Enum):
    LOGGED_IN = "logged_in"
    NOT_LOGGED_IN = "not_logged_in"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class LoginStatus:
    state: LoginState
    detail: str


def parse_status(returncode: int, stdout: str) -> LoginStatus:
    """Read the status contract without retaining account information."""
    try:
        value = json.loads(stdout)
    except (ValueError, TypeError):
        value = None
    if not isinstance(value, dict):
        value = {}
    if returncode == 0:
        if value.get("status") == "authenticated" and value.get("isAuthenticated") is True:
            user = value.get("userInfo")
            team = isinstance(user, dict) and user.get("teamId") is not None
            return LoginStatus(LoginState.LOGGED_IN, "signed in" + (" (team account)" if team else ""))
        if value.get("status") == "unauthenticated":
            return LoginStatus(LoginState.NOT_LOGGED_IN, "not signed in")
        if value.get("status") == "partially-authenticated":
            return LoginStatus(LoginState.NOT_LOGGED_IN, "partly signed in (no refresh token)")
    message = value.get("message")
    detail = f"`cursor-agent status` exited {returncode}"
    if isinstance(message, str):
        detail += ": " + message[:200]
    return LoginStatus(LoginState.UNKNOWN, detail)


def probe_login(executable: str = "cursor-agent") -> LoginStatus:
    """Ask Cursor with the HOME a run gets (private, login linked) and temporary configuration and data directories."""
    directory = Path(tempfile.mkdtemp(prefix="looper-cursor-status-"))
    try:
        for name in ("config", "data"):
            (directory / name).mkdir()
        env = {**environment(child_env.inherited()), "CURSOR_CONFIG_DIR": str(directory / "config"),
               "CURSOR_DATA_DIR": str(directory / "data")}
        if isolates_home():
            env["HOME"] = str(link_login(directory / HOME_DIR))
        done = subprocess.run([executable, "status", "--format", "json"], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=_STATUS_TIMEOUT_SEC, check=False, env=env)
        return parse_status(done.returncode, done.stdout)
    except FileNotFoundError:
        return LoginStatus(LoginState.UNKNOWN, "`cursor-agent` is not on the server's PATH")
    except subprocess.TimeoutExpired:
        return LoginStatus(LoginState.UNKNOWN, "`cursor-agent status` did not answer within 20 s")
    except (OSError, UnicodeError) as exc:
        return LoginStatus(LoginState.UNKNOWN, f"`cursor-agent status` did not run: {type(exc).__name__}")
    finally:
        shutil.rmtree(directory, ignore_errors=True)


_probed: tuple[float, LoginStatus] | None = None
_probe_lock = threading.Lock()


def _refresh_probe() -> LoginStatus:
    global _probed
    if _probed is None or time.monotonic() - _probed[0] > _PROBE_TTL_SEC:
        status = probe_login()
        _probed = (time.monotonic(), status)
    return _probed[1]


def cached_probe() -> LoginStatus:
    """Wait for a current answer, sharing at most one probe per cache interval."""
    with _probe_lock:
        return _refresh_probe()


def forget_probe() -> None:
    global _probed
    with _probe_lock:
        _probed = None


def _background_probe() -> None:
    try:
        _refresh_probe()
    finally:
        _probe_lock.release()


async def launch_problem(*, wait: bool = True) -> str | None:
    status = await asyncio.to_thread(cached_probe) if wait else cached_status()
    if status is None:
        return None
    if status.state is LoginState.LOGGED_IN:
        return None
    if status.state is LoginState.NOT_LOGGED_IN:
        return "Cursor is not signed in on this machine: run `cursor-agent login`"
    return (f"the Cursor login could not be checked ({status.detail}): "
            "run `cursor-agent status` on this machine")


def cached_status() -> LoginStatus | None:
    """Return the last answer without waiting; at most one thread refreshes stale state."""
    probed = _probed
    stale = probed is None or time.monotonic() - probed[0] > _PROBE_TTL_SEC
    if stale and _probe_lock.acquire(blocking=False):
        try:
            threading.Thread(target=_background_probe, name="cursor-login-status", daemon=True).start()
        except BaseException:
            _probe_lock.release()
            raise
    return probed[1] if probed else None


async def login_view() -> dict[str, str | bool]:
    """Return the last answer immediately and refresh it in one background probe when needed."""
    probed = _probed
    refreshing = probed is None or time.monotonic() - probed[0] > _PROBE_TTL_SEC or _probe_lock.locked()
    status = cached_status()
    view: dict[str, str | bool] = ({"state": "checking", "detail": "checking the Cursor login"} if status is None
                                  else {"state": status.state.value, "detail": status.detail})
    if refreshing:
        view["refreshing"] = True
    return view
