"""The operator's existing agy login (on macOS, a generic password item in the login keychain).

Looper never reads the keychain, a credential file or the token, and never opens a login page. It asks ``agy models``
(no model call; verified against agy 1.5.22: signed out it exits 1 within about a second with "Please sign in",
signed in it exits 0) with the executable the Agent Profile names, as an absolute path, never through ``PATH``
(another tool's wrapper of the same name can sit first there). The answer is cached for ``_PROBE_TTL_SEC``, like
``cursor_login``. A run whose ACP session fails with an authentication error reports it here too
(``note_run_signed_out``): the notice shows at once, the cache is dropped and the next launch probes again, so the probe
decides (the report alone never refuses a launch). The probe never runs under a lock the event loop takes; one probe is shared per executable, and a launch that began
after a run's failure report never takes the answer of a probe that started before it.

Three outcomes, each its own state: signed in, signed out (``SIGNED_OUT_NOTICE``: the operator signs in again in a
terminal) and not known (the probe timed out, did not run or answered something else): a timeout is never reported
as signed out.
"""
from __future__ import annotations

import asyncio
import enum
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass

SIGNED_OUT_NOTICE = "agy 登录失效，请在终端运行 agy 重新登录"
PROBE_TIMEOUT_SEC = 10.0
_PROBE_TTL_SEC = 30.0
# The probe and the usage poll run here, not in the server's directory: nothing of a workspace (hooks, agent
# definitions) sits at the filesystem root.
NEUTRAL_CWD = os.path.abspath(os.sep)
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

    if not os.path.isabs(executable):
        return LoginStatus(LoginState.UNKNOWN, f"{executable!r} is not an absolute path")
    try:
        done = subprocess.run([executable, "models"], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                              timeout=PROBE_TIMEOUT_SEC, check=False, env=_base_env(), cwd=NEUTRAL_CWD)
        return parse_models(done.returncode, done.stdout or "", done.stderr or "")
    except subprocess.TimeoutExpired:
        return LoginStatus(LoginState.TIMED_OUT, f"`agy models` did not answer within {PROBE_TIMEOUT_SEC:g} s")
    except FileNotFoundError:
        return LoginStatus(LoginState.UNKNOWN, f"{executable!r} was not found")
    except (OSError, UnicodeError) as exc:
        return LoginStatus(LoginState.UNKNOWN, f"`agy models` did not run: {type(exc).__name__}")


_lock = threading.Lock()  # guards the bookkeeping below only, never a probe
_probed: dict[str, tuple[float, LoginStatus]] = {}
_inflight: dict[str, "_Flight"] = {}
# Bumped whenever a run reports an authentication failure: a probe that started before it never publishes.
_generation = 0
# Monotonic time of a run's authentication failure that no later probe has answered; None when there is none.
_reported: float | None = None


class _Flight:
    """One probe in progress for an executable; later callers wait for its answer instead of starting another."""

    def __init__(self, generation: int) -> None:
        # The generation current when the probe started: a launch that began after a later mark never joins it.
        self.generation = generation
        self.done = threading.Event()
        self.status = LoginStatus(LoginState.UNKNOWN, "the login check did not finish")


def cached_probe(executable: str) -> LoginStatus:
    """The current answer for ``executable``: a fresh-enough cached probe, else one probe shared by every caller (runs
    in a worker thread). The subprocess runs outside ``_lock``, so ``note_run_*`` on the event loop never wait for it. A
    run's authentication failure drops the cache, so the next call asks agy again and the probe decides."""
    global _reported
    with _lock:
        found = _probed.get(executable)
        if found is not None and time.monotonic() - found[0] <= _PROBE_TTL_SEC:
            return found[1]
        flight = _inflight.get(executable)
        if flight is not None and flight.generation != _generation:
            flight = None  # started before the latest mark: its answer is stale for this launch, probe again
        leader = flight is None
        if leader:
            flight = _inflight[executable] = _Flight(_generation)
        generation = flight.generation
    assert flight is not None
    if not leader:
        flight.done.wait(PROBE_TIMEOUT_SEC + 5.0)
        return flight.status
    status = LoginStatus(LoginState.UNKNOWN, "the login check did not run")
    try:
        status = probe_login(executable)
    finally:
        with _lock:
            if generation == _generation:
                _probed[executable] = (time.monotonic(), status)
                _reported = None
            flight.status = status
            if _inflight.get(executable) is flight:  # a newer probe may have taken the slot: leave it
                del _inflight[executable]
        flight.done.set()
    return status


def cached_status(executable: str) -> LoginStatus | None:
    """What is known without waiting: a run's unanswered authentication failure or a fresh-enough probe; None when
    neither. Only for views: a launch asks ``cached_probe``."""
    if _reported is not None:
        return LoginStatus(LoginState.NOT_LOGGED_IN, SIGNED_OUT_NOTICE)
    found = _probed.get(executable)
    return found[1] if found is not None and time.monotonic() - found[0] <= _PROBE_TTL_SEC else None


def note_run_signed_out() -> None:
    """A run's ACP session failed with an authentication error: the login is suspect. The notice shows at once, and the
    next launch asks agy again whatever the cache holds (it does not refuse on the run's word: the operator may
    have signed in again). Called on the event loop: it starts no probe and takes ``_lock`` only for the instant of the
    update (no one holds it across a probe), which makes a probe's compare-and-publish atomic against it."""
    global _generation, _reported
    with _lock:
        _generation += 1
        _reported = time.monotonic()
        _probed.clear()


def note_run_succeeded() -> None:
    """A run got an answer, so the login works: the suspicion ends and a cached "not signed in" answer is dropped (a
    signed-in answer stays, so successful runs do not multiply probes). Locks like ``note_run_signed_out``."""
    global _reported
    with _lock:
        _reported = None
        for key, (_, status) in list(_probed.items()):
            if status.state is not LoginState.LOGGED_IN:
                _probed.pop(key, None)


def forget_probe() -> None:
    global _generation, _reported
    with _lock:
        _generation += 1
        _reported = None
        _probed.clear()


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

    command = executable or DEFAULT_EXECUTABLE
    if shutil.which(command) is None:
        return {"state": "unknown", "detail": "Agy is not installed"}
    status = cached_status(command)
    if status is None:
        status = await asyncio.to_thread(cached_probe, command)
    return {"state": status.state.value, "detail": status.detail}
