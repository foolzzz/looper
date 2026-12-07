"""Who can reach the server, and whether it may start that way.

``decide`` is a pure function of the bind address, the dashboard credential's state and the public URL: a server
that listens beyond this machine never starts without a dashboard password, and one that listens only on this machine
says once that it has none. Unknown addresses count as exposed (fail closed).
"""

from __future__ import annotations

import enum
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import operator_auth
from .request_guard import is_loopback

SET_PASSWORD_COMMAND = "looper auth set-password --generate"
# v2.15.56/57 (which show the refusal through their upgrade check) have no --generate.
OLDER_CLI_SET_PASSWORD_COMMAND = "looper auth set-password"

NOTICE = ('Looper now creates a dashboard password on first install. This installation has none and keeps working as '
          'before: browsers on this machine sign in with "looper dashboard". To sign in from another machine, run '
          f'"{SET_PASSWORD_COMMAND}". A server listening on a non-loopback address will not start without a password.')


class BindClass(enum.Enum):
    LOOPBACK = "loopback"
    EXPOSED = "exposed"


class PasswordState(enum.Enum):
    NONE = "none"
    SET = "set"
    UNUSABLE = "unusable"  # The file exists but fails the file-safety or parse checks; counts as none.


class Kind(enum.Enum):
    START = "start"
    START_NOTICE_ONCE = "start_notice_once"
    START_WARN = "start_warn"
    REFUSE = "refuse"


@dataclass(frozen=True)
class Verdict:
    kind: Kind
    message: str = ""


def bind_class(host: str) -> BindClass:
    """Only 127/8, ``::1`` and ``localhost`` are loopback; ``0.0.0.0``, ``::``, ``""``, LAN or public addresses and
    every other name are exposed."""
    return BindClass.LOOPBACK if is_loopback(host.strip()) else BindClass.EXPOSED


def password_state(runtime_root: Path) -> tuple[PasswordState, str]:
    """The state of ``<runtime root>/operator-password`` and, for UNUSABLE, what is wrong with it."""
    if not os.path.lexists(runtime_root / operator_auth.PASSWORD_FILE):
        return PasswordState.NONE, ""
    try:
        record = operator_auth.load_password(runtime_root)
    except (operator_auth.OperatorTokenError, OSError) as exc:
        return PasswordState.UNUSABLE, str(exc)
    return (PasswordState.SET, "") if record is not None else (PasswordState.NONE, "")


def decide(ops: Any, state: PasswordState, detail: str = "", *,
           set_password_command: str = SET_PASSWORD_COMMAND) -> Verdict:
    """The verdict for ``ops`` (anything with ``host``, ``public_url`` and ``runtime_root``) and the password state."""
    host = str(ops.host)
    if state is PasswordState.SET:
        if bind_class(host) is BindClass.LOOPBACK or str(ops.public_url).startswith("https://"):
            return Verdict(Kind.START)
        return Verdict(Kind.START_WARN, (
            f'WARNING: [server] host = "{host}" serves plain http to other machines: passwords and session cookies '
            'cross the network unencrypted. Put an https reverse proxy in front and set [server] public_url = '
            '"https://…", or bind 127.0.0.1.'))
    if bind_class(host) is BindClass.LOOPBACK:
        return Verdict(Kind.START_NOTICE_ONCE, NOTICE)
    problem = f" ({detail})" if detail else ""
    return Verdict(Kind.REFUSE, (
        f'looper serve refused to start: [server] host = "{host}" accepts connections from other machines and no usable '
        f'dashboard password is set in {ops.runtime_root}{problem}. Run "{set_password_command}" on this machine '
        f'({"it asks for the new password" if set_password_command == OLDER_CLI_SET_PASSWORD_COMMAND else "it shows the new user name and password once"}), or set [server] host = "127.0.0.1". Nothing was started.'))


def preflight(ops: Any, *, set_password_command: str = SET_PASSWORD_COMMAND) -> Verdict:
    """The verdict a start would reach, for commands that run before the old service stops. A runtime root with no
    operator token has never started: its first start generates the dashboard credentials, so it is not refused."""
    state, detail = password_state(ops.runtime_root)
    if state is PasswordState.NONE and not os.path.lexists(operator_auth.token_path(ops.runtime_root)):
        return Verdict(Kind.START)
    return decide(ops, state, detail, set_password_command=set_password_command)
