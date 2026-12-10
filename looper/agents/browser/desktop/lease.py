"""Cross-process machine-wide exclusive lease for the resident desktop service.

At most one session holds desktop control across all Looper processes, roles,
runtimes, and runtime roots. Contention is serialized with an in-process lock
paired with POSIX ``fcntl.flock`` on ``<state_dir>/machine.lease`` (directory
mode ``0o700``, file mode ``0o600``). The lease file is truncated rather than
unlinked on release so concurrent processes always contend on the same inode.
"""

from __future__ import annotations

import contextlib
import fcntl
import hmac
import json
import math
import os
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .contract import ContractError, in_use_code

LEASE_FILENAME = "machine.lease"
DEFAULT_LEASE_TTL_S = 1800.0
MAX_LEASE_TTL_S = 86400.0

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[Path, threading.Lock] = {}


def _thread_lock_for(path: Path) -> threading.Lock:
    resolved = path.resolve()
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(resolved)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[resolved] = lock
        return lock


class LeaseError(RuntimeError):
    """Base error for machine-wide desktop lease operations."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class LeaseHeldError(LeaseError):
    """Another active session currently holds the machine-wide lease."""

    def __init__(self, holder_session_id: str) -> None:
        code = in_use_code(holder_session_id)
        super().__init__(code, code)
        self.holder_session_id = holder_session_id


class LeaseNotHeldError(LeaseError):
    """The caller does not hold the lease or supplied an invalid lease token."""

    def __init__(self, message: str = "lease is not held by this session") -> None:
        super().__init__("forbidden", message)


class LeaseExpiredError(LeaseError):
    """The session's lease has expired."""

    def __init__(self, message: str = "machine lease expired") -> None:
        super().__init__("capability_expired", message)


@dataclass(frozen=True)
class LeaseRecord:
    """Serialized holder metadata persisted in ``machine.lease``."""

    session_id: str
    owner: str
    pid: int
    token: str
    acquired_at: float
    expires_at: float
    ttl_s: float

    def to_public_dict(self) -> dict[str, Any]:
        """Metadata safe to return to callers (omits the secret lease token)."""
        return {
            "session_id": self.session_id,
            "owner": self.owner,
            "pid": self.pid,
            "acquired_at": self.acquired_at,
            "expires_at": self.expires_at,
            "ttl_s": self.ttl_s,
        }

    def _to_storage_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "owner": self.owner,
            "pid": self.pid,
            "token": self.token,
            "acquired_at": self.acquired_at,
            "expires_at": self.expires_at,
            "ttl_s": self.ttl_s,
        }

    @classmethod
    def _from_storage(cls, raw: bytes) -> LeaseRecord | None:
        text = raw.strip()
        if not text:
            return None
        try:
            data = json.loads(text.decode("utf-8"))
        except (UnicodeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        session_id = data.get("session_id")
        owner = data.get("owner")
        pid = data.get("pid")
        token = data.get("token")
        acquired_at = data.get("acquired_at")
        expires_at = data.get("expires_at")
        ttl_s = data.get("ttl_s")
        if (
            not isinstance(session_id, str)
            or not isinstance(owner, str)
            or not isinstance(pid, int)
            or isinstance(pid, bool)
            or not isinstance(token, str)
            or not token
            or not isinstance(acquired_at, (int, float))
            or isinstance(acquired_at, bool)
            or not isinstance(expires_at, (int, float))
            or isinstance(expires_at, bool)
            or not isinstance(ttl_s, (int, float))
            or isinstance(ttl_s, bool)
        ):
            return None
        try:
            in_use_code(session_id)
        except ContractError:
            return None
        return cls(
            session_id=session_id,
            owner=owner,
            pid=pid,
            token=token,
            acquired_at=float(acquired_at),
            expires_at=float(expires_at),
            ttl_s=float(ttl_s),
        )


def _validate_session_id(session_id: str) -> None:
    in_use_code(session_id)


def _validate_owner(owner: str) -> None:
    if not isinstance(owner, str) or not owner.strip() or len(owner) > 256:
        raise ContractError("bad_request", "lease owner")


def _validate_ttl(ttl_s: float) -> float:
    if (
        isinstance(ttl_s, bool)
        or not isinstance(ttl_s, (int, float))
        or not math.isfinite(ttl_s)
        or ttl_s <= 0
        or ttl_s > MAX_LEASE_TTL_S
    ):
        raise ContractError("bad_request", "lease ttl")
    return float(ttl_s)


def _is_pid_dead(pid: int) -> bool:
    """Return True only when the OS confirms ``pid`` no longer exists (ESRCH)."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    except OSError:
        return False
    return False


class MachineLease:
    """Atomic file-backed machine-wide exclusive lease."""

    def __init__(
        self,
        state_dir: str | Path,
        *,
        clock: Callable[[], float] | None = None,
        pid: int | None = None,
        reclaim_dead_pid: bool = True,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.path = self.state_dir / LEASE_FILENAME
        self._clock = time.time if clock is None else clock
        self._pid = os.getpid() if pid is None else pid
        self._reclaim_dead_pid = reclaim_dead_pid

    def _is_stale(self, record: LeaseRecord, now: float) -> bool:
        if record.expires_at <= now:
            return True
        if self._reclaim_dead_pid and _is_pid_dead(record.pid):
            return True
        return False

    def clear_if_dead_pid(self) -> bool:
        """Clear an existing lease if its owning service PID is no longer alive."""
        if not self.path.exists():
            return False
        with self._locked() as fd:
            existing = self._read_fd(fd)
            if existing is None:
                return False
            if _is_pid_dead(existing.pid):
                self._write_fd(fd, None)
                return True
            return False

    @contextlib.contextmanager
    def _locked(self) -> Iterator[int]:
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.state_dir, 0o700)
        thread_lock = _thread_lock_for(self.path)
        with thread_lock:
            flags = os.O_CREAT | os.O_RDWR
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(self.path, flags, 0o600)
            try:
                os.fchmod(fd, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX)
                try:
                    yield fd
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _read_fd(self, fd: int) -> LeaseRecord | None:
        os.lseek(fd, 0, os.SEEK_SET)
        chunks: list[bytes] = []
        while True:
            part = os.read(fd, 8192)
            if not part:
                break
            chunks.append(part)
        return LeaseRecord._from_storage(b"".join(chunks))

    def _write_fd(self, fd: int, record: LeaseRecord | None) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        if record is not None:
            raw = json.dumps(
                record._to_storage_dict(),
                ensure_ascii=True,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("ascii")
            written = 0
            while written < len(raw):
                written += os.write(fd, raw[written:])
        os.fsync(fd)

    def acquire(self, session_id: str, owner: str, ttl_s: float = DEFAULT_LEASE_TTL_S) -> str:
        """Atomically acquire the exclusive lease or raise ``LeaseHeldError``."""
        _validate_session_id(session_id)
        _validate_owner(owner)
        ttl = _validate_ttl(ttl_s)
        with self._locked() as fd:
            now = float(self._clock())
            existing = self._read_fd(fd)
            if existing is not None and not self._is_stale(existing, now):
                raise LeaseHeldError(existing.session_id)
            token = secrets.token_urlsafe(32)
            record = LeaseRecord(
                session_id=session_id,
                owner=owner,
                pid=self._pid,
                token=token,
                acquired_at=now,
                expires_at=now + ttl,
                ttl_s=ttl,
            )
            self._write_fd(fd, record)
            return token

    def renew(self, session_id: str, token: str, ttl_s: float = DEFAULT_LEASE_TTL_S) -> LeaseRecord:
        """Extend the lease TTL if ``session_id`` and ``token`` match the active holder."""
        _validate_session_id(session_id)
        ttl = _validate_ttl(ttl_s)
        if not isinstance(token, str) or not token:
            raise LeaseNotHeldError("lease token is required")
        with self._locked() as fd:
            now = float(self._clock())
            existing = self._read_fd(fd)
            if existing is None:
                raise LeaseNotHeldError()
            if existing.expires_at <= now:
                self._write_fd(fd, None)
                raise LeaseExpiredError()
            if existing.session_id != session_id:
                raise LeaseHeldError(existing.session_id)
            if not hmac.compare_digest(existing.token, token):
                raise LeaseNotHeldError("lease token mismatch")
            updated = LeaseRecord(
                session_id=existing.session_id,
                owner=existing.owner,
                pid=existing.pid,
                token=existing.token,
                acquired_at=existing.acquired_at,
                expires_at=now + ttl,
                ttl_s=ttl,
            )
            self._write_fd(fd, updated)
            return updated

    def release(self, session_id: str, token: str | None = None) -> bool:
        """Release the lease held by ``session_id``. Raises on explicit token mismatch."""
        _validate_session_id(session_id)
        with self._locked() as fd:
            now = float(self._clock())
            existing = self._read_fd(fd)
            if existing is None:
                return False
            if existing.expires_at <= now:
                self._write_fd(fd, None)
                return False
            if existing.session_id != session_id:
                return False
            if token is not None and (not isinstance(token, str) or not hmac.compare_digest(existing.token, token)):
                raise LeaseNotHeldError("lease token mismatch")
            self._write_fd(fd, None)
            return True

    def force_revoke(self, session_id: str | None = None) -> bool:
        """Unconditionally clear the active lease (optionally scoped to ``session_id``)."""
        if session_id is not None:
            _validate_session_id(session_id)
        with self._locked() as fd:
            existing = self._read_fd(fd)
            if existing is None:
                return False
            if session_id is not None and existing.session_id != session_id:
                return False
            self._write_fd(fd, None)
            return True

    def current(self) -> LeaseRecord | None:
        """Return the active unexpired lease record, or ``None`` if idle."""
        if not self.path.exists():
            return None
        with self._locked() as fd:
            now = float(self._clock())
            existing = self._read_fd(fd)
            if existing is None:
                return None
            if self._is_stale(existing, now):
                self._write_fd(fd, None)
                return None
            return existing

    def is_held_by(self, session_id: str, token: str | None = None) -> bool:
        record = self.current()
        if record is None or record.session_id != session_id:
            return False
        if token is not None:
            return hmac.compare_digest(record.token, token)
        return True
