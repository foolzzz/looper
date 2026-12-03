"""The operator's existing agy login (on macOS, a generic password item in the login keychain).

Looper never reads the keychain, a credential file or the token, and never opens a login page. It asks ``agy models``
(no model call; verified against agy 1.5.22: signed out it exits 1 within about a second with "Please sign in",
signed in it exits 0) with the executable the Agent Profile names, as an absolute path, never through ``PATH``
(another tool's wrapper of the same name can sit first there). The answer is cached for ``_PROBE_TTL_SEC``, like
``cursor_login``. A run whose ACP session fails with an authentication error reports it here too
(``note_run_signed_out``), so the notice does not wait for the next probe.

Three outcomes, each its own state: signed in, signed out (``SIGNED_OUT_NOTICE``: the operator signs in again in a
terminal) and not known (the probe timed out, did not run or answered something else): a timeout is never reported
as signed out.
"""
from __future__ import annotations

import asyncio
import enum
import subprocess
import threading
import time
from dataclasses import dataclass

SIGNED_OUT_NOTICE = "agy 登录失效，请在终端运行 agy 重新登录"
PROBE_TIMEOUT_SEC = 10.0
_PROBE_TTL_SEC = 30.0
# How long a run's authentication failure stands in for the probe before the probe is asked again.
_RUN_REPORT_HOLD_SEC = 600.0
_SIGN_IN_TEXT = "please sign in"


class LoginState(str, enum.Enum):
    LOGGED_IN = "logged_in"
    NOT_LOGGED_IN = "not_logged_in"
    TIMED_OUT = "timed_out"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class LoginStatus:
    state: LoginState
    detail: str


def parse_models(returncode: int, stdout: str, stderr: str) -> LoginStatus:
    """The meaning of ``agy models``: exit 0 is signed in; exit 1 with "Please sign in" in its output is signed out;
    anything else is not known (the output is not kept: it may name the account)."""
    if returncode == 0:
        return LoginStatus(LoginState.LOGGED_IN, "signed in")
    if returncode == 1 and _SIGN_IN_TEXT in f"{stdout}\n{stderr}".lower():
        return LoginStatus(LoginState.NOT_LOGGED_IN, SIGNED_OUT_NOTICE)
    return LoginStatus(LoginState.UNKNOWN, f"`agy models` exited {returncode}")


def probe_login(executable: str) -> LoginStatus:
    """Ask agy now. ``executable`` is the Agent Profile's agy (an absolute path)."""
    from .agy import _base_env

    try:
        done = subprocess.run([executable, "models"], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                              timeout=PROBE_TIMEOUT_SEC, check=False, env=_base_env())
        return parse_models(done.returncode, done.stdout or "", done.stderr or "")
    except subprocess.TimeoutExpired:
        return LoginStatus(LoginState.TIMED_OUT, f"`agy models` did not answer within {PROBE_TIMEOUT_SEC:g} s")
    except FileNotFoundError:
        return LoginStatus(LoginState.UNKNOWN, f"{executable!r} was not found")
    except (OSError, UnicodeError) as exc:
        return LoginStatus(LoginState.UNKNOWN, f"`agy models` did not run: {type(exc).__name__}")


_lock = threading.Lock()
_probed: dict[str, tuple[float, LoginStatus]] = {}
_run_reported: float | None = None


def _run_report_active(now: float) -> bool:
    return _run_reported is not None and now - _run_reported <= _RUN_REPORT_HOLD_SEC


def cached_probe(executable: str) -> LoginStatus:
    """The current answer for ``executable``, sharing at most one probe per cache interval; a recent authentication
    failure of a run stands in for it."""
    with _lock:
        now = time.monotonic()
        if _run_report_active(now):
            return LoginStatus(LoginState.NOT_LOGGED_IN, SIGNED_OUT_NOTICE)
        found = _probed.get(executable)
        if found is None or now - found[0] > _PROBE_TTL_SEC:
            found = (now, probe_login(executable))
            _probed[executable] = found
        return found[1]


def cached_status(executable: str) -> LoginStatus | None:
    """What is known without waiting: a run's reported failure or a fresh-enough probe; None when neither."""
    now = time.monotonic()
    if _run_report_active(now):
        return LoginStatus(LoginState.NOT_LOGGED_IN, SIGNED_OUT_NOTICE)
    found = _probed.get(executable)
    return found[1] if found is not None and now - found[0] <= _PROBE_TTL_SEC else None


def note_run_signed_out() -> None:
    """A run's ACP session failed with an authentication error: the login is gone whatever the probe last said."""
    global _run_reported
    with _lock:
        _run_reported = time.monotonic()


def note_run_succeeded() -> None:
    """A run got an answer, so the login works: the failure a run reported earlier no longer stands."""
    global _run_reported
    with _lock:
        _run_reported = None
        _probed.clear()


def forget_probe() -> None:
    global _run_reported
    with _lock:
        _probed.clear()
        _run_reported = None


def problem_text(status: LoginStatus) -> str | None:
    """The reason a run cannot start with ``status``; None when it can."""
    if status.state is LoginState.LOGGED_IN:
        return None
    if status.state is LoginState.NOT_LOGGED_IN:
        return SIGNED_OUT_NOTICE
    if status.state is LoginState.TIMED_OUT:
        return f"agy 登录状态检查超时（{status.detail}），登录状态未知"
    return f"agy 登录状态无法确认（{status.detail}），请在终端运行 agy models 检查"


async def launch_problem(executable: str, *, wait: bool = True) -> str | None:
    """Why a run with agy's own login cannot start now (``RuntimeAdapter.login_problem``). ``wait=False`` answers from
    what is known and starts no probe: unknown counts as no problem."""
    status = await asyncio.to_thread(cached_probe, executable) if wait else cached_status(executable)
    return None if status is None else problem_text(status)


async def login_view(executable: str | None = None) -> dict[str, str | bool]:
    """The state for the provider views, from what is known now (for the default executable unless one is named)."""
    from .agy import DEFAULT_EXECUTABLE

    status = cached_status(executable or DEFAULT_EXECUTABLE)
    if status is None:
        return {"state": "checking", "detail": "checking the agy login"}
    return {"state": status.state.value, "detail": status.detail}
