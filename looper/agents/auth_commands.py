"""Manage the password used to sign in from another browser, and sign every browser out."""

from __future__ import annotations

import getpass
import sys
from collections.abc import Callable
from pathlib import Path

from . import operator_auth


def set_password(runtime_root: Path, user: str = "admin", *,
                 read_password: Callable[[str], str] = getpass.getpass) -> int:
    try:
        password = read_password("New password: ")
        if read_password("Repeat it: ") != password:
            print("error: the passwords differ; nothing changed", file=sys.stderr)
            return 1
        operator_auth.set_password(runtime_root, user, password)
    except (ValueError, operator_auth.OperatorTokenError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"password set for {user} in {runtime_root / operator_auth.PASSWORD_FILE}; "
          "browsers that are not on this machine sign in with it at /login")
    return 0


def _show(runtime_root: Path, credentials: operator_auth.Credentials) -> None:
    # The only place a generated password is printed; callers decide whether this is its one display.
    print(f"dashboard sign-in\n  user      {credentials.user}\n  password  {credentials.password}\n"
          f"kept in {runtime_root / operator_auth.CREDENTIALS_FILE} (mode 0600) until you change the password with "
          "looper auth set-password, which deletes it; show it again with looper auth show-password")


def generate_password(runtime_root: Path, user: str | None = None) -> int:
    try:
        credentials = operator_auth.generate_password(runtime_root, user)
    except (ValueError, operator_auth.OperatorTokenError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if sys.stdout.isatty():
        _show(runtime_root, credentials)
    else:
        print("a new dashboard sign-in was generated; run looper auth show-password in a terminal to read it")
    return 0


def show_password(runtime_root: Path) -> int:
    try:
        credentials = operator_auth.read_credentials(runtime_root)
    except (operator_auth.OperatorTokenError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if credentials is None:
        print("the sign-in is not stored (a password set by hand is never kept); run "
              "looper auth set-password --generate for a new one", file=sys.stderr)
        return 1
    _show(runtime_root, credentials)
    return 0


def clear_password(runtime_root: Path) -> int:
    try:
        removed = operator_auth.clear_password(runtime_root)
    except (operator_auth.OperatorTokenError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    path = runtime_root / operator_auth.PASSWORD_FILE
    print(f"password removed from {path}" if removed else f"no password was set in {path}")
    return 0


def sign_out_everywhere(runtime_root: Path) -> int:
    try:
        operator_auth.Sessions(runtime_root).clear()
    except (operator_auth.OperatorTokenError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"signed every browser out of the Looper in {runtime_root}")
    return 0
