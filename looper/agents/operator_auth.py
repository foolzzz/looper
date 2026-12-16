"""The operator's credential for ``looper serve``'s HTTP API. Operator routes require the token from the
runtime root as a Bearer header, or a browser's session cookie; dashboard files are public and agent tools keep
their own tokens. A browser gets a session with the password, or on the server's machine with a one-time
sign-in link that only the token's holder can ask for.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import enum
import fcntl
import hashlib
import json
import logging
import math
import errno
import hmac
import ipaddress
import os
import re
import secrets
import stat
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from .held_file import HeldFile, Unusable
from .request_guard import hostname, ip_address, is_loopback

logger = logging.getLogger(__name__)

TOKEN_FILE = "operator-token"
# Non-blocking, so a FIFO in the file's place can't hang the start before fstat refuses it.
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
TOKEN_COOKIE_PREFIX = "looper_operator_"  # Not accepted; the server removes it from browsers that still hold one.
PASSWORD_FILE = "operator-password"
# Keys the session digests. Apart from the operator token: a new token (or a leaked Bearer) does not end or forge
# browser sessions.
SESSION_KEY_FILE = "session-key"
# The generated password in the clear, until the operator changes it: it sits beside the operator token, which
# already opens everything this password does.
CREDENTIALS_FILE = "sign-in-credentials"
NOTICE_FILE = "auth-notice-v1"
USER_PATTERN = r"[A-Za-z0-9._-]{1,64}"
PASSWORD_MIN_CHARS = 8
SESSION_TTL_SECONDS = 7 * 24 * 3600
SESSIONS_FILE = "operator-sessions"
SESSION_LIMIT = 100
_SESSIONS_MAX_BYTES = 64 * 1024
SIGN_IN_PATHS = frozenset({"/login", "/logout"})
SIGN_IN_LINK_PATH = "/api/sign_in_link"
SIGN_IN_CODE_TTL_SECONDS = 60
# What a session made from a sign-in link is bound to, in the place of a password record's 32-byte hash.
LINK_SESSION = b"sign-in-link"
REFUSAL = ("this API answers the operator only: on the server's machine run looper dashboard to sign a browser in, "
           "or sign in at /login with the user name and password set by looper auth set-password; "
           "the looper CLI sends the token itself")
NOT_LOCAL = ("operator and agent tokens are accepted only from the server's own machine: sign in at /login from a "
             "browser instead")
WRONG = ("the operator credential does not match this server's: sign the browser in again, or read the token again")


class OperatorTokenError(RuntimeError):
    """A credential file is unusable; the message says what to do."""


def token_path(runtime_root: Path) -> Path:
    return runtime_root / TOKEN_FILE


def _remedy(path: Path) -> str:
    if path.name == SESSIONS_FILE:
        return f"delete it, or run looper auth sign-out-everywhere: {path}"
    if path.name == TOKEN_FILE:
        return f"delete it and start looper serve again to make a new one: {path}"
    if path.name == LOGIN_LIMITS_FILE:
        return f"delete it: {path}"
    if path.name == SESSION_KEY_FILE:
        return f"delete it and restart looper serve to make a new one (every browser signs in again): {path}"
    return f"delete it and run looper auth set-password to make a new one: {path}"


def _open_root(runtime_root: Path) -> int:
    try:
        os.makedirs(runtime_root, mode=0o700, exist_ok=True)
        fd = os.open(runtime_root, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as exc:
        raise OperatorTokenError(f"cannot open runtime root {runtime_root}: {exc}") from None
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid():
            raise OperatorTokenError(f"the runtime root {runtime_root} is owned by uid {info.st_uid}, not you")
        if info.st_mode & 0o022:
            raise OperatorTokenError(f"the runtime root {runtime_root} must be owned by you and not writable by "
                                     f"group or others (chmod go-w {runtime_root})")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _credential_file(info: os.stat_result) -> bool:
    return info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o600


def _root_trusted(runtime_root: Path) -> bool:
    """The checks of ``_open_root`` that a held read must repeat; False sends the caller to the ordinary read."""
    try:
        info = os.stat(runtime_root)
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o022


def _read_credential(runtime_root: Path, name: str, held: HeldFile | None, limit: int) -> bytes | None:
    """A credential file's current bytes; the held descriptor answers when it can, else the ordinary read."""
    if held is not None and _root_trusted(runtime_root):
        try:
            return held.read()
        except Unusable:
            pass
    fd = _open_root(runtime_root)
    try:
        return _read_private(fd, name, runtime_root / name, limit)
    finally:
        os.close(fd)


def _read_private(dir_fd: int, name: str, path: Path, limit: int = 4096) -> bytes | None:
    remedy = _remedy(path)
    kind = {TOKEN_FILE: "token", SESSIONS_FILE: "session store", SESSION_KEY_FILE: "session key",
            LOGIN_LIMITS_FILE: "sign-in limit store",
            CREDENTIALS_FILE: "sign-in record"}.get(name, "password record")
    fd = None
    try:
        try:
            fd = os.open(name, _READ_FLAGS, dir_fd=dir_fd)
        except FileNotFoundError:
            return None
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OperatorTokenError(f"operator credential {path} is not a regular file; {remedy}")
        if info.st_uid != os.getuid():
            raise OperatorTokenError(f"operator credential {path} is owned by uid {info.st_uid}, not you; {remedy}")
        if stat.S_IMODE(info.st_mode) != 0o600:
            raise OperatorTokenError(f"operator credential {path} must have mode 0600 (chmod 600 {path})")
        if info.st_size > limit:
            raise OperatorTokenError(f"operator credential is not a {kind}; {remedy}")
        data = b""
        while len(data) <= limit:
            chunk = os.read(fd, limit + 1 - len(data))
            if not chunk:
                return data
            data += chunk
        raise OperatorTokenError(f"operator credential is not a {kind}; {remedy}")
    except OSError as exc:
        reason = "is a symbolic link" if exc.errno == errno.ELOOP else str(exc)
        raise OperatorTokenError(f"cannot use operator credential {path}: {reason}; {remedy}") from None
    finally:
        if fd is not None:
            os.close(fd)


def _write_private(dir_fd: int, name: str, data: bytes) -> None:
    tmp = f".{name}-{secrets.token_hex(16)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
    try:
        try:
            while data:
                data = data[os.write(fd, data):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    finally:
        try:
            os.unlink(tmp, dir_fd=dir_fd)
        except FileNotFoundError:
            pass


@contextlib.contextmanager
def _locked_root(runtime_root: Path) -> Iterator[int]:
    """The runtime root, locked against another writer of the sessions or the password (the CLI beside a server)."""
    fd = _open_root(runtime_root)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError as exc:
            raise OperatorTokenError(f"cannot lock runtime root {runtime_root}: {exc}") from None
        yield fd
    finally:
        os.close(fd)


def _drop_sessions(dir_fd: int, runtime_root: Path) -> None:
    """Remove the session store: every browser session ends. The caller holds the lock."""
    try:
        os.unlink(SESSIONS_FILE, dir_fd=dir_fd)
    except FileNotFoundError:
        pass
    except OSError as exc:
        path = runtime_root / SESSIONS_FILE
        raise OperatorTokenError(f"cannot end the browser sessions in {path}: {exc}") from None


def ensure_token(runtime_root: Path) -> str:
    """Read the private token, creating it without replacing a concurrent server's token."""
    path = token_path(runtime_root)
    dir_fd = _open_root(runtime_root)
    try:
        data = _read_private(dir_fd, TOKEN_FILE, path)
        if data is None:
            tmp = f".{TOKEN_FILE}-{secrets.token_hex(16)}.tmp"
            try:
                _write_private(dir_fd, tmp, (secrets.token_urlsafe(32) + "\n").encode())
                try:
                    os.link(tmp, TOKEN_FILE, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
                except FileExistsError:
                    pass
            finally:
                try:
                    os.unlink(tmp, dir_fd=dir_fd)
                except FileNotFoundError:
                    pass
            data = _read_private(dir_fd, TOKEN_FILE, path)
        try:
            token = data.decode("utf-8").strip() if data is not None else ""
        except UnicodeError:
            token = ""
        if not re.fullmatch(r"[A-Za-z0-9_-]{32,}", token):
            raise OperatorTokenError(f"operator credential is not a token; {_remedy(path)}")
        return token
    except OSError as exc:
        raise OperatorTokenError(f"cannot use operator credential {path}: {exc}; {_remedy(path)}") from None
    finally:
        os.close(dir_fd)


def ensure_session_key(runtime_root: Path) -> bytes:
    """The 32-byte key of the session digests, made once (like the token, without replacing a concurrent one)."""
    path = runtime_root / SESSION_KEY_FILE
    dir_fd = _open_root(runtime_root)
    try:
        data = _read_private(dir_fd, SESSION_KEY_FILE, path)
        if data is None:
            tmp = f".{SESSION_KEY_FILE}-{secrets.token_hex(16)}.tmp"
            try:
                _write_private(dir_fd, tmp, (secrets.token_hex(32) + "\n").encode())
                try:
                    os.link(tmp, SESSION_KEY_FILE, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
                except FileExistsError:
                    pass
            finally:
                try:
                    os.unlink(tmp, dir_fd=dir_fd)
                except FileNotFoundError:
                    pass
            data = _read_private(dir_fd, SESSION_KEY_FILE, path)
        text = data.decode("ascii", "replace").strip() if data is not None else ""
        if not re.fullmatch(r"[0-9a-f]{64}", text):
            raise OperatorTokenError(f"operator credential {path} is not a session key; {_remedy(path)}")
        return bytes.fromhex(text)
    except OSError as exc:
        raise OperatorTokenError(f"cannot use operator credential {path}: {exc}; {_remedy(path)}") from None
    finally:
        os.close(dir_fd)


@dataclass(frozen=True)
class PasswordRecord:
    user: str
    n: int
    r: int
    p: int
    salt: bytes
    hash: bytes


def _hash(password: str, *, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, maxmem=64 * 1024 * 1024, dklen=32)


def _check_input(user: str, password: str) -> None:
    if not re.fullmatch(USER_PATTERN, user):
        raise ValueError("user name must contain 1 to 64 letters, digits, dots, underscores or hyphens")
    if len(password) < PASSWORD_MIN_CHARS:
        raise ValueError(f"password must contain at least {PASSWORD_MIN_CHARS} characters")


def _write_password(fd: int, runtime_root: Path, user: str, password: str) -> None:
    """Replace the password record and end every session. The caller holds the lock."""
    _check_input(user, password)
    salt = secrets.token_bytes(16)
    record = {"user": user, "scheme": "scrypt", "n": 32768, "r": 8, "p": 1,
              "salt": base64.urlsafe_b64encode(salt).decode(),
              "hash": base64.urlsafe_b64encode(_hash(password, salt=salt, n=32768, r=8, p=1)).decode()}
    # First, so no session outlives the change.
    _drop_sessions(fd, runtime_root)
    try:
        _write_private(fd, PASSWORD_FILE, (json.dumps(record) + "\n").encode())
    except OSError as exc:
        path = runtime_root / PASSWORD_FILE
        raise OperatorTokenError(f"cannot write operator credential {path}: {exc}; {_remedy(path)}") from None


def _drop_credentials(dir_fd: int, runtime_root: Path) -> None:
    """Remove the stored clear-text sign-in: a changed password is the operator's own. The caller holds the lock."""
    try:
        os.unlink(CREDENTIALS_FILE, dir_fd=dir_fd)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise OperatorTokenError(f"cannot remove {runtime_root / CREDENTIALS_FILE}: {exc}") from None


def set_password(runtime_root: Path, user: str, password: str) -> None:
    _check_input(user, password)  # Before anything is removed.
    with _locked_root(runtime_root) as fd:
        _drop_credentials(fd, runtime_root)
        _write_password(fd, runtime_root, user, password)


def clear_password(runtime_root: Path) -> bool:
    """Remove the password and end every browser session; False when no password was set."""
    with _locked_root(runtime_root) as fd:
        _drop_sessions(fd, runtime_root)
        _drop_credentials(fd, runtime_root)
        try:
            os.unlink(PASSWORD_FILE, dir_fd=fd)
        except FileNotFoundError:
            return False
        return True


@dataclass(frozen=True)
class Credentials:
    user: str
    password: str = field(repr=False)


def _generate(fd: int, runtime_root: Path, user: str | None, *, clear_text_first: bool = False) -> Credentials:
    """``clear_text_first`` is for a root with no password yet: a crash between the two writes then leaves a
    clear-text sign-in nobody can use, which the next start replaces, instead of a password nobody was shown."""
    credentials = Credentials(user or f"looper-{secrets.token_hex(4)}", secrets.token_urlsafe(18))
    if clear_text_first:
        _check_input(credentials.user, credentials.password)
        _write_clear_text(fd, runtime_root, credentials)
    _write_password(fd, runtime_root, credentials.user, credentials.password)
    if not clear_text_first:
        _write_clear_text(fd, runtime_root, credentials)
    return credentials


def _write_clear_text(fd: int, runtime_root: Path, credentials: Credentials) -> None:
    try:
        _write_private(fd, CREDENTIALS_FILE, (json.dumps({"user": credentials.user,
                                                          "password": credentials.password}) + "\n").encode())
    except OSError as exc:
        raise OperatorTokenError(f"cannot write {runtime_root / CREDENTIALS_FILE}: {exc}") from None


def generate_password(runtime_root: Path, user: str | None = None) -> Credentials:
    """Replace the password with a random one (and a random user name unless given), kept in the clear in
    ``CREDENTIALS_FILE`` until the operator changes it."""
    if user is not None:
        _check_input(user, "x" * PASSWORD_MIN_CHARS)
    with _locked_root(runtime_root) as fd:
        _drop_credentials(fd, runtime_root)
        return _generate(fd, runtime_root, user)


def read_credentials(runtime_root: Path) -> Credentials | None:
    """The generated sign-in still on disk, or None once the password was changed by hand."""
    path = runtime_root / CREDENTIALS_FILE
    data = _read_credential(runtime_root, CREDENTIALS_FILE, None, 4096)
    if data is None:
        return None
    try:
        value = json.loads(data)
        user, password = value["user"], value["password"]
        if not isinstance(user, str) or not isinstance(password, str) or set(value) != {"user", "password"}:
            raise ValueError
    except (ValueError, TypeError, KeyError, UnicodeError):
        raise OperatorTokenError(f"operator credential {path} is not a sign-in record; delete it and run "
                                 "looper auth set-password --generate") from None
    return Credentials(user, password)


def bootstrap(runtime_root: Path) -> bool:
    """The first start of a runtime root: make its token and, unless a password is already there, a generated
    sign-in. True only for the process that did it; concurrent starts wait on the root lock and see False. A root
    that has a token is never touched, so an existing installation keeps what it has."""
    with _locked_root(runtime_root) as fd:
        if os.path.lexists(runtime_root / TOKEN_FILE):
            return False
        generated = not os.path.lexists(runtime_root / PASSWORD_FILE)
        if generated:
            # Before the token: a crash leaves a root that is still "new".
            _generate(fd, runtime_root, None, clear_text_first=True)
        ensure_token(runtime_root)
        return generated


def take_notice(runtime_root: Path) -> bool:
    """True once per runtime root: the first caller creates the marker of the one-time notice."""
    with _locked_root(runtime_root) as fd:
        try:
            marker = os.open(NOTICE_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        except FileExistsError:
            return False
        os.close(marker)
        return True


def load_password(runtime_root: Path) -> PasswordRecord | None:
    path = runtime_root / PASSWORD_FILE
    return _parse_password(_read_credential(runtime_root, PASSWORD_FILE, None, 4096), path)


def _parse_password(data: bytes | None, path: Path) -> PasswordRecord | None:
    if data is None:
        return None
    try:
        value = json.loads(data)
        user, n, r, p = (value[key] for key in ("user", "n", "r", "p"))
        if (value["scheme"] != "scrypt" or not isinstance(user, str) or not re.fullmatch(USER_PATTERN, user)
                or any(type(v) is not int for v in (n, r, p)) or not 2**14 <= n <= 2**20 or n & (n - 1)
                or not 1 <= r <= 32 or not 1 <= p <= 32):
            raise ValueError
        salt, digest = (base64.b64decode(value[key], altchars=b"-_", validate=True) for key in ("salt", "hash"))
        if len(salt) != 16 or len(digest) != 32:
            raise ValueError
        return PasswordRecord(user, n, r, p, salt, digest)
    except (ValueError, TypeError, KeyError, UnicodeError, binascii.Error):
        raise OperatorTokenError(f"operator credential {path} is not a password record; {_remedy(path)}") from None


def verify(record: PasswordRecord, user: str, password: str) -> bool:
    digest = _hash(password, salt=record.salt, n=record.n, r=record.r, p=record.p)
    user_matches = hmac.compare_digest(user.encode(), record.user.encode())
    hash_matches = hmac.compare_digest(digest, record.hash)
    return user_matches and hash_matches


class SessionSource(enum.Enum):
    LINK = "link"
    PASSWORD = "password"


@dataclass(frozen=True)
class _Session:
    digest: str
    source: SessionSource
    created: int
    expires: int


def _parse_sessions(data: bytes) -> list[_Session]:
    value = json.loads(data)
    if set(value) != {"version", "sessions"} or value["version"] != 1 or not isinstance(value["sessions"], list):
        raise ValueError
    sessions = []
    for item in value["sessions"]:
        if set(item) != {"digest", "source", "created", "expires"}:
            raise ValueError
        digest, created, expires = item["digest"], item["created"], item["expires"]
        if (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or type(created) is not int or type(expires) is not int
                or not 0 < expires - created <= SESSION_TTL_SECONDS):
            raise ValueError
        sessions.append(_Session(digest, SessionSource(item["source"]), created, expires))
    if len(sessions) > SESSION_LIMIT:
        raise ValueError
    return sessions


class Sessions:
    """Browser sessions, kept in a 0600 file of the runtime root so that they last across restarts (in memory
    without a runtime root). The file never holds a session id or a key: an entry's digest is keyed with the root's
    ``session-key`` (not the operator token, so a new token leaves the sessions alone) and bound to what signed in
    (``LINK_SESSION`` or the password record's hash), so a new key or password matches nothing. Every check reads the file, so a sign-out or a change made by the CLI counts at
    once. A file that can't be trusted means no session.
    """

    def __init__(self, runtime_root: Path | None = None, *, token: str | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self._root = runtime_root
        # With a runtime root the key is its session-key file (read on first use, so that signing everyone out
        # needs none); without one, only this process's memory holds sessions and the token keys them.
        self._key: bytes | None = None if runtime_root is not None else (token or "").encode()
        self._clock = clock
        self._memory: list[_Session] = []
        self._reported: str | None = None
        self._held = None if runtime_root is None else HeldFile(
            runtime_root / SESSIONS_FILE, limit=_SESSIONS_MAX_BYTES, accept=_credential_file)
        self._parsed: tuple[bytes, list[_Session]] | None = None
        self._parsed_lock = threading.Lock()

    def _forget(self) -> None:
        """This process changed the store: the next read starts from the file."""
        if self._held is not None:
            with self._parsed_lock:
                self._parsed = None
            self._held.drop()

    def _session_key(self) -> bytes:
        if self._key is None:
            self._key = ensure_session_key(self._root)
        return self._key

    def _digest(self, session_id: str, binding: bytes) -> str:
        message = b"looper-session-v1\0" + binding + b"\0" + session_id.encode("utf-8", "surrogatepass")
        return hmac.new(self._session_key(), message, hashlib.sha256).hexdigest()

    @contextlib.contextmanager
    def _locked(self) -> Iterator[int | None]:
        if self._root is None:
            yield None
        else:
            with _locked_root(self._root) as fd:
                yield fd

    def _read(self) -> list[_Session] | None:
        """The stored sessions, or None when the store can't be trusted (logged once per reason)."""
        if self._root is None:
            return list(self._memory)
        path = self._root / SESSIONS_FILE
        try:
            data = _read_credential(self._root, SESSIONS_FILE, self._held, _SESSIONS_MAX_BYTES)
            sessions = [] if data is None else self._parse_cached(data)
        except (OperatorTokenError, OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
            reason = str(exc) if isinstance(exc, (OperatorTokenError, OSError)) else (
                f"operator credential {path} is not a session store; {_remedy(path)}")
            if reason != self._reported:
                logger.error("no browser session is accepted until this is fixed or someone signs in again: %s",
                             reason)
                self._reported = reason
            return None
        self._reported = None
        return sessions

    def _parse_cached(self, data: bytes) -> list[_Session]:
        """Parsed once per distinct content: the bytes are compared in full, never a timestamp or a size."""
        with self._parsed_lock:
            if self._parsed is not None and self._parsed[0] == data:
                return list(self._parsed[1])
            self._parsed = None
        sessions = _parse_sessions(data)
        with self._parsed_lock:
            self._parsed = (data, sessions)
        return list(sessions)

    def _write(self, dir_fd: int | None, sessions: list[_Session]) -> None:
        if dir_fd is None:
            self._memory = sessions
            return
        value = {"version": 1, "sessions": [{"digest": s.digest, "source": s.source.value, "created": s.created,
                                             "expires": s.expires} for s in sessions]}
        try:
            _write_private(dir_fd, SESSIONS_FILE, (json.dumps(value) + "\n").encode())
        except OSError as exc:
            raise OperatorTokenError(f"cannot write {self._root / SESSIONS_FILE}: {exc}") from None
        finally:
            self._forget()

    def _live(self, sessions: list[_Session]) -> list[_Session]:
        now = self._clock()
        return [s for s in sessions if s.expires > now]

    def create(self, binding: bytes) -> str:
        session_id = secrets.token_urlsafe(32)
        source = SessionSource.LINK if binding == LINK_SESSION else SessionSource.PASSWORD
        with self._locked() as fd:
            # An untrusted store is replaced; nothing in it comes back.
            kept = self._live(self._read() or [])[-(SESSION_LIMIT - 1):]
            created = int(self._clock())
            self._write(fd, [*kept, _Session(self._digest(session_id, binding), source, created,
                                             created + SESSION_TTL_SECONDS)])
        return session_id

    def valid(self, session_id: str, binding: bytes) -> bool:
        try:
            digest = self._digest(session_id, binding)
        except OperatorTokenError as exc:
            logger.error("no browser session is accepted until this is fixed: %s", exc)
            return False
        return any(hmac.compare_digest(s.digest, digest) for s in self._live(self._read() or []))

    def end(self, session_id: str, record_hash: bytes | None = None) -> None:
        """Sign one session out. Without the password record to match, every password session ends."""
        if not session_id:
            return
        try:
            digests = {self._digest(session_id, binding) for binding in (LINK_SESSION, record_hash) if binding}
        except OperatorTokenError as exc:
            logger.error("%s; ending every browser session instead", exc)
            self.clear()
            return
        with self._locked() as fd:
            stored = self._read()
            if stored is not None:
                kept = [s for s in self._live(stored) if s.digest not in digests
                        and (record_hash is not None or s.source is not SessionSource.PASSWORD)]
                if kept == stored:
                    return
                try:
                    self._write(fd, kept)
                    return
                except OperatorTokenError as exc:
                    logger.error("%s; ending every browser session instead", exc)
            # What can't be read or rewritten is removed, so a signed-out session never comes back.
            if fd is not None:
                try:
                    _drop_sessions(fd, self._root)
                finally:
                    self._forget()

    def prune(self) -> None:
        """Drop expired entries, and say at start when the store is unusable. Never raises."""
        try:
            with self._locked() as fd:
                stored = self._read()
                if stored is not None and (kept := self._live(stored)) != stored:
                    self._write(fd, kept)
        except OperatorTokenError as exc:
            logger.error("cannot prune the browser sessions: %s", exc)

    def clear(self) -> None:
        """Sign every browser out."""
        with self._locked() as fd:
            if fd is None:
                self._memory = []
            else:
                try:
                    _drop_sessions(fd, self._root)
                finally:
                    self._forget()


class SignInCodes:
    """One-time codes of sign-in links, held in memory as digests."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._codes: dict[bytes, float] = {}

    def create(self) -> str:
        now = self._clock()
        self._codes = {key: expires for key, expires in self._codes.items() if expires > now}
        if len(self._codes) >= 20:
            del self._codes[next(iter(self._codes))]
        code = secrets.token_urlsafe(32)
        self._codes[hashlib.sha256(code.encode()).digest()] = now + SIGN_IN_CODE_TTL_SECONDS
        return code

    def redeem(self, code: str) -> bool:
        """True once for a code that has not expired."""
        expires = self._codes.pop(hashlib.sha256(code.encode()).digest(), None)
        return expires is not None and expires > self._clock()


LOGIN_LIMITS_FILE = "login-limits"
_LIMITS_MAX_BYTES = 256 * 1024
LIMITS_ENTRIES = 1024
LIMITS_IDLE_SECONDS = 24 * 3600
# Failures from all sources within this window that make the server say so (nobody is locked for it).
ATTEMPT_ALERT_FAILURES = 30
ATTEMPT_ALERT_WINDOW_SECONDS = 600


def _first_address(value: str) -> str | None:
    """An address from one ``for=`` / ``X-Forwarded-For`` item: quotes, brackets and a port removed."""
    value = value.strip().strip('"')
    if value.startswith("["):
        value = value[1:].partition("]")[0]
    elif value.count(":") == 1:
        value = value.partition(":")[0]
    return value if ip_address(value) is not None else None


def _proxied_address(headers: Mapping[str, str]) -> str | None:
    """The client a same-machine proxy reports: the rightmost ``X-Forwarded-For`` entry (the one the proxy itself
    appended), else the rightmost ``for=`` of ``Forwarded``. None when there is none or it is not an address."""
    if "x-forwarded-for" in headers:
        return _first_address(headers["x-forwarded-for"].rsplit(",", 1)[-1])
    if "forwarded" in headers:
        for item in reversed(headers["forwarded"].split(",")):
            for part in item.split(";"):
                name, _, value = part.strip().partition("=")
                if name.lower() == "for":
                    return _first_address(value)
    return None


def source_key(peer_host: str | None, headers: Mapping[str, str], *, trusted_proxy: bool = False) -> str:
    """Who a sign-in attempt counts against. A direct peer is its own address (an IPv6 one as its /64); a header
    from any peer is never trusted for that, because anyone can write one. A request that arrives through a proxy on
    this machine (a loopback peer with any header `direct_local` treats as a proxy's) never shares the owner's direct loopback count: with
    ``trusted_proxy`` it counts against ``fwd:`` plus the client the proxy reports, otherwise (or when the proxy
    reports nothing usable) all of them share ``fwd:unknown``. So a remote client can neither pick its own count nor
    lock the owner's sign-in at this machine."""
    address = ip_address(peer_host)
    if address is None:
        return "unknown"
    prefix = ""
    if address.is_loopback and _proxied(headers):
        reported = ip_address(_proxied_address(headers)) if trusted_proxy else None
        if reported is None:
            return "fwd:unknown"
        address, prefix = reported, "fwd:"
    if address.version == 6:
        return prefix + str(ipaddress.ip_network(f"{address}/64", strict=False))
    return prefix + str(address)


def _parse_limits(data: bytes) -> dict[str, tuple[int, float, float]]:
    value = json.loads(data)
    if set(value) != {"version", "sources"} or value["version"] != 1 or not isinstance(value["sources"], dict):
        raise ValueError
    sources = {}
    for key, item in value["sources"].items():
        failures, until, last = item["failures"], item["until"], item["last"]
        if (not isinstance(key, str) or set(item) != {"failures", "until", "last"} or type(failures) is not int
                or failures < 1 or any(isinstance(n, bool) or not isinstance(n, (int, float)) for n in (until, last))):
            raise ValueError
        sources[key] = (failures, float(until), float(last))
    if len(sources) > LIMITS_ENTRIES:
        raise ValueError
    return sources


class LoginLimiter:
    """Failed password sign-ins per source: five failures lock that source for 60 seconds, then twice as long up to
    900. With a runtime root the counts are a 0600 file (under the root's lock, like the sessions), so a restart
    does not clear them; without one they are kept in memory. A source is ``source_key``; the loopback sources
    (the owner at this machine) have their own counts, which nobody else's failures change. No source's failures
    lock another, and there is no global lock: many failures in ``ATTEMPT_ALERT_WINDOW_SECONDS`` only log and show
    in ``recent_failures``."""

    def __init__(self, runtime_root: Path | None = None, clock: Callable[[], float] = time.time) -> None:
        self._root = runtime_root
        self._clock = clock
        self._memory: dict[str, tuple[int, float, float]] = {}
        self._failures: deque[float] = deque()
        self._failures_lock = threading.Lock()  # failure() runs on a worker thread, recent_failures() on the loop
        self._reported: str | None = None
        self._alerted_at = -math.inf

    @contextlib.contextmanager
    def _locked(self) -> Iterator[int | None]:
        if self._root is None:
            yield None
        else:
            with _locked_root(self._root) as fd:
                yield fd

    def _read(self, fd: int | None) -> dict[str, tuple[int, float, float]]:
        """The stored counts, pruned of idle sources. A store that can't be trusted counts as empty (and is
        replaced by the next failure): the file is the server's own, so a bad one is a fault, not an attacker."""
        if fd is None:
            sources = dict(self._memory)
        else:
            path = self._root / LOGIN_LIMITS_FILE
            try:
                data = _read_private(fd, LOGIN_LIMITS_FILE, path, _LIMITS_MAX_BYTES)
                sources = {} if data is None else _parse_limits(data)
            except (OperatorTokenError, ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
                reason = str(exc) if isinstance(exc, OperatorTokenError) else f"{path} is not a sign-in limit store"
                if reason != self._reported:
                    logger.error("sign-in limits start again from nothing: %s", reason)
                    self._reported = reason
                sources = {}
            else:
                self._reported = None
        now = self._clock()
        return {key: item for key, item in sources.items() if item[2] > now - LIMITS_IDLE_SECONDS}

    def _write(self, fd: int | None, sources: dict[str, tuple[int, float, float]]) -> None:
        if len(sources) > LIMITS_ENTRIES:
            # Sources that are locked now, then those with more failures, then the more recent, are kept: a client
            # that cycles through many sources only evicts counts below the lock, never its own locked count.
            now = self._clock()
            sources = dict(sorted(sources.items(), key=lambda kv: (kv[1][1] > now, kv[1][0], kv[1][2]))[-LIMITS_ENTRIES:])
        if fd is None:
            self._memory = sources
            return
        value = {"version": 1, "sources": {key: {"failures": f, "until": u, "last": last}
                                           for key, (f, u, last) in sources.items()}}
        try:
            _write_private(fd, LOGIN_LIMITS_FILE, (json.dumps(value) + "\n").encode())
        except OSError as exc:
            # The count is lost, not the sign-in: it is a limit, and the failure itself is already refused.
            logger.error("cannot write %s: %s", self._root / LOGIN_LIMITS_FILE, exc)

    def retry_after(self, client: str | None) -> int:
        with self._locked() as fd:
            until = self._read(fd).get(client or "unknown", (0, 0.0, 0.0))[1]
        return max(0, math.ceil(until - self._clock()))

    def failure(self, client: str | None) -> None:
        now = self._clock()
        key = client or "unknown"
        with self._locked() as fd:
            sources = self._read(fd)
            failures = sources.get(key, (0, 0.0, 0.0))[0] + 1
            delay = min(900, 60 * 2 ** min(failures - 5, 4)) if failures >= 5 else 0
            sources[key] = (failures, now + delay, now)
            self._write(fd, sources)
        with self._failures_lock:
            self._failures.append(now)
        recent = self.recent_failures()
        if recent > ATTEMPT_ALERT_FAILURES and now - self._alerted_at >= ATTEMPT_ALERT_WINDOW_SECONDS:
            self._alerted_at = now
            logger.warning("%d failed sign-ins in %d minutes (nobody is locked for the total; each source "
                           "has its own limit)", recent, ATTEMPT_ALERT_WINDOW_SECONDS // 60)

    def success(self, client: str | None) -> None:
        key = client or "unknown"
        with self._locked() as fd:
            sources = self._read(fd)
            if sources.pop(key, None) is not None:
                self._write(fd, sources)

    def recent_failures(self) -> int:
        """Failed sign-ins of every source in the last ``ATTEMPT_ALERT_WINDOW_SECONDS``, since this server started."""
        horizon = self._clock() - ATTEMPT_ALERT_WINDOW_SECONDS
        with self._failures_lock:
            while self._failures and self._failures[0] <= horizon:
                self._failures.popleft()
            return len(self._failures)


def load_token(runtime_root: Path) -> str:
    """The existing token, from a private file only; never creates one."""
    path = token_path(runtime_root)
    if not path.exists():
        raise OperatorTokenError(f"no operator token in {runtime_root}: start Looper once (looper serve)")
    return ensure_token(runtime_root)


def write_private_file(runtime_root: Path, name: str, data: bytes) -> Path:
    """Replace ``<runtime root>/<name>`` with a mode-0600 file."""
    dir_fd = _open_root(runtime_root)
    try:
        _write_private(dir_fd, name, data)
    except OSError as exc:
        raise OperatorTokenError(f"cannot write {runtime_root / name}: {exc}") from None
    finally:
        os.close(dir_fd)
    return runtime_root / name


def read_token(runtime_root: Path) -> str | None:
    """Read a client's token without creating or validating it."""
    try:
        return token_path(runtime_root).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None


class Access(enum.Enum):
    DASHBOARD = "dashboard"
    AGENT = "agent"
    CLIENT = "client"
    MOBILE = "mobile"
    WEBHOOK = "webhook"
    OPERATOR = "operator"
    SIGN_IN = "sign_in"


@dataclass(frozen=True)
class Area:
    prefix: str
    access: Access


AREAS: tuple[Area, ...] = (
    Area("/api/agent/v1/", Access.AGENT),
    Area("/api/mobile/", Access.MOBILE),
    Area("/api/webhooks/", Access.WEBHOOK),
    # Before /api/v1/: artifact bytes stay on the operator gate, not the JSON client API.
    Area("/api/v1/evidence/", Access.OPERATOR),
    Area("/api/v1/", Access.CLIENT), Area("/api/", Access.OPERATOR))


def access(path: str) -> Access:
    if path in SIGN_IN_PATHS:
        return Access.SIGN_IN
    if path == "/ios/udid" or path.startswith("/ios/udid/"):
        return Access.MOBILE
    return next((area.access for area in AREAS if path.startswith(area.prefix)), Access.DASHBOARD)


def token_cookie_name(port: int) -> str:
    return f"{TOKEN_COOKIE_PREFIX}{port}"


def session_cookie_name(port: int) -> str:
    return f"looper_session_{port}"


def _bearer(headers: Mapping[str, str]) -> str | None:
    parts = headers.get("authorization", "").split(None, 1)
    return parts[1] if len(parts) == 2 and parts[0].lower() == "bearer" else None


def bearer(headers: Mapping[str, str]) -> str | None:
    """The ``Authorization: Bearer`` credential only, never a cookie."""
    return _bearer(headers)


# A domain-separated credential: it cannot recover the operator token and rotates with it.
RETRIEVAL_READS = frozenset(("POST", f"/api/v1/manager_retrieval/{name}")
                          for name in ("vault_search", "vault_read", "leads_search"))


def retrieval_token(token: str) -> str:
    """Derive the memory entry's read-only credential without storing another secret."""
    return "lmr_" + hmac.new(token.encode(), b"looper-memory-retrieval-v1", hashlib.sha256).hexdigest()


def is_retrieval(headers: Mapping[str, str], *, token: str | None, peer_host: str | None,
                 listen_host: str | None = None, bind_host: str | None = None) -> bool:
    """A memory credential is accepted only as a bearer on a direct local connection."""
    credential = bearer(headers)
    return bool(token and credential and direct_local(headers, peer_host=peer_host, listen_host=listen_host,
                                                  bind_host=bind_host)
                and hmac.compare_digest(credential.encode(), retrieval_token(token).encode()))


def cookie(headers: Mapping[str, str], name: str) -> str | None:
    for item in headers.get("cookie", "").split(";"):
        key, separator, value = item.partition("=")
        if separator and key.strip() == name:
            return value.strip()
    return None


def presented(headers: Mapping[str, str], *, port: int) -> str | None:
    credential = _bearer(headers)
    if credential is not None:
        return credential
    session = cookie(headers, session_cookie_name(port))
    return session if session is not None else cookie(headers, token_cookie_name(port))


def is_operator(headers: Mapping[str, str], *, token: str | None) -> bool:
    """The operator token as a Bearer credential. A browser's session cookie is the server's to check."""
    credential = _bearer(headers)
    return bool(token and credential is not None and hmac.compare_digest(credential.encode(), token.encode()))


def _same_address(a: str | None, b: str | None) -> bool:
    left, right = ip_address(a), ip_address(b)
    return left is not None and left == right


# Headers a reverse proxy adds; any of them means the request did not come straight from a local caller.
PROXY_HEADERS = ("forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-real-ip", "via")


def _proxied(headers: Mapping[str, str]) -> bool:
    return any(name in headers for name in PROXY_HEADERS)


def direct_local(headers: Mapping[str, str], *, peer_host: str | None, listen_host: str | None = None,
                 bind_host: str | None = None) -> bool:
    """A request from this machine itself, with no sign of a proxy in between: the peer is loopback or the very
    address it connected to (``listen_host``, the listener's own address; an exposed server's own agents, whose
    ``_local_url`` is that address, come from it), and the Host names loopback, that address or the name the server
    was told to bind."""
    if peer_host is None or _proxied(headers):
        return False
    host = hostname(headers.get("host", ""))
    own = listen_host if ip_address(listen_host) is not None and not ip_address(listen_host).is_unspecified else None
    bound = (bind_host or "").strip().lower()
    return ((is_loopback(peer_host) or _same_address(peer_host, own))
            and (is_loopback(host) or _same_address(host, own) or bool(bound and host == bound)))


def direct_loopback(headers: Mapping[str, str], *, peer_host: str | None) -> bool:
    """A loopback peer and Host, with no sign of a proxy in between."""
    return bool(peer_host is not None and is_loopback(peer_host)
                and is_loopback(hostname(headers.get("host", "")))
                and not _proxied(headers))


def expired_cookie(name: str) -> str:
    return f"{name}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"


class PasswordCache:
    """The password record for the server's checks. Each call re-reads the file's whole current content through a
    held descriptor and parses again only when the bytes differ from the ones parsed last; a record that does not
    parse is never kept. Memory only."""

    def __init__(self, runtime_root: Path) -> None:
        self._root = runtime_root
        self._held = HeldFile(runtime_root / PASSWORD_FILE, limit=4096, accept=_credential_file)
        self._lock = threading.Lock()
        self._parsed: tuple[bytes, PasswordRecord] | None = None

    def get(self) -> PasswordRecord | None:
        with self._lock:
            previous, self._parsed = self._parsed, None  # Kept again only after a good read and parse.
            data = _read_credential(self._root, PASSWORD_FILE, self._held, 4096)
            if data is None:
                return None
            if previous is not None and previous[0] == data:
                self._parsed = previous
                return previous[1]
            record = _parse_password(data, self._root / PASSWORD_FILE)
            if record is not None:
                self._parsed = (data, record)
            return record

    def drop(self) -> None:
        with self._lock:
            self._parsed = None
            self._held.drop()
