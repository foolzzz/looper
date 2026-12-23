"""Agy login status observed during ACP runs. Looper starts no separate login subprocess."""
from __future__ import annotations

import enum
import shutil
from dataclasses import dataclass

SIGNED_OUT_NOTICE = "agy 登录失效，请在终端运行 agy 重新登录"
POOLED_SIGNED_OUT_NOTICE = "agy 账号池凭据登录失效，请在供应商登录池重新授权或移除失效账号"
UNCHECKED_DETAIL = "Checked during an Agy run"
# Models listed by `agy models` in agy 1.5.27; no built-in prices (runs record tokens only).
SUGGESTED_MODELS: tuple[str, ...] = (
    "gemini-4-neon-xhigh",
    "gemini-4-neon-high",
    "gemini-4-neon-medium",
    "gemini-4-neon-low",
    "gemini-4-carbon-high",
    "gemini-4-carbon-medium",
    "gemini-4-hydrogen-high",
    "gemini-4-hydrogen-medium",
    "gemini-4-hydrogen-low",
    "claude-opus-5-5-high",
    "claude-sonnet-5-5-high",
)


class LoginState(str, enum.Enum):
    LOGGED_IN = "logged_in"
    NOT_LOGGED_IN = "not_logged_in"


@dataclass(frozen=True)
class LoginStatus:
    state: LoginState
    detail: str


_status: LoginStatus | None = None


def observed_status() -> LoginStatus | None:
    return _status


def note_run_signed_out() -> None:
    global _status
    _status = LoginStatus(LoginState.NOT_LOGGED_IN, SIGNED_OUT_NOTICE)


def note_run_succeeded() -> None:
    global _status
    _status = LoginStatus(LoginState.LOGGED_IN, "signed in")


def reset_observed_status() -> None:
    global _status
    _status = None


async def login_view(executable: str | None = None) -> dict[str, str | bool]:
    """Server-side view of the most recent definitive outcome for the shared Agy login."""
    from .agy import DEFAULT_EXECUTABLE

    if shutil.which(executable or DEFAULT_EXECUTABLE) is None:
        return {"state": "unknown", "detail": "Agy is not installed"}
    try:
        from ..self_check import _pooled_oauth_coverage

        all_pooled, active_count = await _pooled_oauth_coverage("agy")
    except Exception:
        all_pooled, active_count = False, 0
    if all_pooled and active_count > 0:
        return {
            "state": LoginState.LOGGED_IN.value,
            "detail": f"managed by account pool ({active_count} active)",
        }
    status = observed_status()
    if status is None:
        return {"state": "unknown", "detail": UNCHECKED_DETAIL}
    return {"state": status.state.value, "detail": status.detail}
