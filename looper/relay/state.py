"""Relay state management: zero-config Docker Volume mode and read-only static YAML mode.

Two mutually exclusive operating modes:
1. Volume mode (``--data-dir /data``):
   - Stores ``<data_dir>/relay-state.json`` atomically with ``0600`` permissions under an
     inter-process file lock so ``looper relay serve`` and ``looper relay list|revoke|...``
     can safely share the same Docker volume.
   - Persists only SHA-256 digests (``join_secret_sha256`` and per-slug ``token_sha256``),
     never plaintext credentials.
   - Supports atomic first-come ``enroll(slug, join_secret)`` (returning ``SlugTakenError`` on
     collision), ``revoke(slug)``, ``list_tunnels()``, and ``rotate_join_secret()``.
2. Static YAML mode (``--config /etc/looper-relay/relay.yaml``):
   - Read-only declarative configuration; dynamic ``/v1/enroll`` and mutating operations are
     disabled (``ReadOnlyStateError``).
   - Supports atomic ``reload()`` (e.g. on ``SIGHUP``), preserving the last valid snapshot if
     the file has syntax or validation errors.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import os
import secrets
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .protocol import (
    DEFAULT_MAX_BODY_BYTES,
    DEFAULT_MAX_STREAMS_PER_TUNNEL,
    DEFAULT_STREAM_WINDOW_BYTES,
    generate_join_secret,
    generate_relay_token,
    hash_secret,
    is_valid_secret_hash,
    is_valid_slug,
    normalize_base_path,
    normalize_endpoint_path,
    validate_slug,
    verify_secret_hash,
)

STATE_FILE_NAME = "relay-state.json"
LOCK_FILE_NAME = ".relay-state.lock"
MIN_JOIN_SECRET_CHARS = 16


class RelayStateError(RuntimeError):
    """Base error for relay state loading, parsing or persistence."""


class ReadOnlyStateError(RelayStateError):
    """Raised when a mutating operation is requested on a static YAML state store."""


class InvalidJoinSecretError(RelayStateError):
    """Raised when ``POST /v1/enroll`` presents a wrong join secret."""


class SlugTakenError(RelayStateError):
    """Raised when ``POST /v1/enroll`` attempts to claim an already-registered slug."""

    def __init__(self, slug: str) -> None:
        self.slug = slug
        super().__init__(f"slug {slug!r} is already registered")


class SlugNotFoundError(RelayStateError):
    """Raised when an operation references a slug that does not exist."""

    def __init__(self, slug: str) -> None:
        self.slug = slug
        super().__init__(f"slug {slug!r} is not registered")


@dataclass(frozen=True)
class TunnelRecord:
    """Stored metadata for a single registered tunnel slug."""

    slug: str
    token_sha256: str
    enabled: bool = True
    created_at: str = ""
    last_seen_at: str | None = None

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "enabled": self.enabled,
            "created_at": self.created_at,
            "last_seen_at": self.last_seen_at,
        }


@dataclass(frozen=True)
class StaticRelayConfig:
    """Declarative settings parsed from a static ``relay.yaml`` file."""

    domain: str | None = None
    control_host: str | None = None
    listen: str | None = None
    base_path: str = ""
    tunnel_path: str | None = None
    enroll_path: str | None = None
    default_slug: str | None = None
    tls_cert: str | None = None
    tls_key: str | None = None
    tls_self_signed: bool = False
    trust_proxy_headers: bool | None = None
    max_streams_per_tunnel: int = DEFAULT_MAX_STREAMS_PER_TUNNEL
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES
    stream_window_bytes: int = DEFAULT_STREAM_WINDOW_BYTES


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _normalize_domain(value: str) -> str:
    return value.strip().lower().strip(".")


def _atomic_write_private(path: Path, data: bytes) -> None:
    """Atomically write ``data`` to ``path`` with mode ``0600`` and fsync."""
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    tmp_name = f".{path.name}.{secrets.token_hex(12)}.tmp"
    tmp_path = parent / tmp_name
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        try:
            view = memoryview(data)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_path, path)
    finally:
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass


def _stat_signature(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


class RelayStateStore:
    """Thread-safe and process-safe relay state store supporting volume and static YAML modes."""

    def __init__(
        self,
        *,
        mode: str,
        state_path: Path,
        lock_path: Path | None,
        join_secret_sha256: str | None,
        tunnels: dict[str, TunnelRecord],
        initial_join_secret: str | None = None,
        static_config: StaticRelayConfig | None = None,
        file_sig: tuple[int, int, int] | None = None,
    ) -> None:
        self._mode = mode
        self._state_path = state_path
        self._lock_path = lock_path
        self._join_secret_sha256 = join_secret_sha256
        self._tunnels: dict[str, TunnelRecord] = dict(tunnels)
        self._initial_join_secret = initial_join_secret
        self._static_config = static_config
        self._file_sig = file_sig
        self._lock = threading.RLock()

    @classmethod
    def open_volume(
        cls,
        data_dir: str | Path,
        *,
        initial_join_secret_env: str | None = None,
        create_if_missing: bool = True,
    ) -> RelayStateStore:
        """Open (or initialize) a zero-config volume store at ``<data_dir>/relay-state.json``."""
        root = Path(data_dir)
        state_path = root / STATE_FILE_NAME
        lock_path = root / LOCK_FILE_NAME

        if not create_if_missing and not state_path.exists():
            raise RelayStateError(f"relay state file not found: {state_path}")

        root.mkdir(parents=True, exist_ok=True)
        with cls._file_lock(lock_path):
            if state_path.exists():
                join_hash, tunnels = cls._parse_volume_file(state_path)
                return cls(
                    mode="volume",
                    state_path=state_path,
                    lock_path=lock_path,
                    join_secret_sha256=join_hash,
                    tunnels=tunnels,
                    initial_join_secret=None,
                    file_sig=_stat_signature(state_path),
                )

            env_secret = (initial_join_secret_env or "").strip()
            if env_secret:
                if len(env_secret) < MIN_JOIN_SECRET_CHARS:
                    raise RelayStateError(
                        f"RELAY_JOIN_SECRET must be at least {MIN_JOIN_SECRET_CHARS} characters"
                    )
                plaintext_secret = env_secret
            else:
                plaintext_secret = generate_join_secret()

            join_hash = hash_secret(plaintext_secret)
            payload = {
                "version": 1,
                "join_secret_sha256": join_hash,
                "tunnels": {},
            }
            _atomic_write_private(state_path, (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8"))
            return cls(
                mode="volume",
                state_path=state_path,
                lock_path=lock_path,
                join_secret_sha256=join_hash,
                tunnels={},
                initial_join_secret=plaintext_secret,
                file_sig=_stat_signature(state_path),
            )

    @classmethod
    def open_static_yaml(cls, config_path: str | Path) -> RelayStateStore:
        """Open a read-only declarative ``relay.yaml`` configuration."""
        path = Path(config_path)
        static_cfg, tunnels = cls._parse_static_yaml(path)
        return cls(
            mode="static",
            state_path=path,
            lock_path=None,
            join_secret_sha256=None,
            tunnels=tunnels,
            static_config=static_cfg,
            file_sig=_stat_signature(path),
        )

    @staticmethod
    @contextlib.contextmanager
    def _file_lock(lock_path: Path | None) -> Iterator[None]:
        if lock_path is None:
            yield
            return
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    @staticmethod
    def _parse_volume_file(path: Path) -> tuple[str, dict[str, TunnelRecord]]:
        try:
            raw = path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RelayStateError(f"cannot read relay state {path}: {exc}") from None
        if not isinstance(data, dict):
            raise RelayStateError(f"relay state {path} must be a JSON object")
        join_hash = data.get("join_secret_sha256")
        if not isinstance(join_hash, str) or not is_valid_secret_hash(join_hash):
            raise RelayStateError(f"relay state {path} has invalid join_secret_sha256")
        raw_tunnels = data.get("tunnels", {})
        if not isinstance(raw_tunnels, dict):
            raise RelayStateError(f"relay state {path} has invalid tunnels mapping")
        tunnels: dict[str, TunnelRecord] = {}
        for slug, item in raw_tunnels.items():
            try:
                validate_slug(slug)
            except ValueError as exc:
                raise RelayStateError(f"relay state {path} contains {exc}") from None
            if not isinstance(item, dict):
                raise RelayStateError(f"relay state {path} tunnel {slug!r} must be an object")
            token_hash = item.get("token_sha256")
            if not isinstance(token_hash, str) or not is_valid_secret_hash(token_hash):
                raise RelayStateError(f"relay state {path} tunnel {slug!r} has invalid token_sha256")
            enabled = item.get("enabled", True)
            if not isinstance(enabled, bool):
                raise RelayStateError(f"relay state {path} tunnel {slug!r} enabled must be boolean")
            created_at = str(item.get("created_at") or "")
            last_seen = item.get("last_seen_at")
            if last_seen is not None:
                last_seen = str(last_seen)
            tunnels[slug] = TunnelRecord(
                slug=slug,
                token_sha256=token_hash.strip().lower(),
                enabled=enabled,
                created_at=created_at,
                last_seen_at=last_seen,
            )
        return join_hash.strip().lower(), tunnels

    @staticmethod
    def _parse_static_yaml(path: Path) -> tuple[StaticRelayConfig, dict[str, TunnelRecord]]:
        try:
            raw = path.read_text(encoding="utf-8")
            data = yaml.safe_load(raw)
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            raise RelayStateError(f"cannot read relay YAML {path}: {exc}") from None
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise RelayStateError(f"relay YAML {path} must be a mapping")

        domain = _normalize_domain(str(data["domain"])) if data.get("domain") else None
        control_host = _normalize_domain(str(data["control_host"])) if data.get("control_host") else None
        listen = str(data["listen"]).strip() if data.get("listen") else None
        try:
            base_path = normalize_base_path(str(data["base_path"])) if data.get("base_path") else ""
            tunnel_path = (
                normalize_endpoint_path(str(data["tunnel_path"]), default=f"{base_path}/v1/tunnel")
                if data.get("tunnel_path")
                else None
            )
            enroll_path = (
                normalize_endpoint_path(str(data["enroll_path"]), default=f"{base_path}/v1/enroll")
                if data.get("enroll_path")
                else None
            )
            default_slug = validate_slug(str(data["default_slug"]).strip().lower()) if data.get("default_slug") else None
        except ValueError as exc:
            raise RelayStateError(f"relay YAML {path} has invalid path/slug setting: {exc}") from None

        tls_cert = str(data["tls_cert"]).strip() if data.get("tls_cert") else None
        tls_key = str(data["tls_key"]).strip() if data.get("tls_key") else None
        tls_self_signed = data.get("tls_self_signed", False)
        if not isinstance(tls_self_signed, bool):
            raise RelayStateError("tls_self_signed must be a boolean")

        trust_proxy_headers: bool | None = None
        if "trust_proxy_headers" in data:
            if not isinstance(data["trust_proxy_headers"], bool):
                raise RelayStateError("trust_proxy_headers must be a boolean")
            trust_proxy_headers = data["trust_proxy_headers"]

        limits = data.get("limits") or {}
        if not isinstance(limits, dict):
            raise RelayStateError("limits must be a mapping")

        def _pos_int(name: str, default: int) -> int:
            val = limits.get(name, default)
            if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
                raise RelayStateError(f"limits.{name} must be a positive integer")
            return val

        cfg = StaticRelayConfig(
            domain=domain,
            control_host=control_host,
            listen=listen,
            base_path=base_path,
            tunnel_path=tunnel_path,
            enroll_path=enroll_path,
            default_slug=default_slug,
            tls_cert=tls_cert,
            tls_key=tls_key,
            tls_self_signed=tls_self_signed,
            trust_proxy_headers=trust_proxy_headers,
            max_streams_per_tunnel=_pos_int("max_streams_per_tunnel", DEFAULT_MAX_STREAMS_PER_TUNNEL),
            max_body_bytes=_pos_int("max_body_bytes", DEFAULT_MAX_BODY_BYTES),
            stream_window_bytes=_pos_int("stream_window_bytes", DEFAULT_STREAM_WINDOW_BYTES),
        )

        raw_tunnels = data.get("tunnels") or {}
        if not isinstance(raw_tunnels, dict):
            raise RelayStateError(f"relay YAML {path} tunnels must be a mapping")

        tunnels: dict[str, TunnelRecord] = {}
        for slug, item in raw_tunnels.items():
            try:
                validate_slug(str(slug))
            except ValueError as exc:
                raise RelayStateError(f"relay YAML {path} contains {exc}") from None
            if not isinstance(item, dict):
                raise RelayStateError(f"relay YAML {path} tunnel {slug!r} must be a mapping")
            token_hash = item.get("token_sha256")
            if not isinstance(token_hash, str) or not is_valid_secret_hash(token_hash):
                raise RelayStateError(f"relay YAML {path} tunnel {slug!r} has invalid token_sha256")
            enabled = item.get("enabled", True)
            if not isinstance(enabled, bool):
                raise RelayStateError(f"relay YAML {path} tunnel {slug!r} enabled must be a boolean")
            tunnels[str(slug)] = TunnelRecord(
                slug=str(slug),
                token_sha256=token_hash.strip().lower(),
                enabled=enabled,
                created_at=str(item.get("created_at") or ""),
                last_seen_at=str(item["last_seen_at"]) if item.get("last_seen_at") is not None else None,
            )
        return cfg, tunnels

    @property
    def mode(self) -> str:
        """``'volume'`` or ``'static'``."""
        return self._mode

    @property
    def read_only(self) -> bool:
        return self._mode != "volume"

    @property
    def state_path(self) -> Path:
        return self._state_path

    @property
    def static_config(self) -> StaticRelayConfig | None:
        return self._static_config

    def consume_initial_join_secret(self) -> str | None:
        """Return and clear the one-time initial join secret (only set on brand-new volume creation)."""
        with self._lock:
            secret = self._initial_join_secret
            self._initial_join_secret = None
            return secret

    def _serialize_volume_state(self) -> bytes:
        assert self._join_secret_sha256 is not None
        payload = {
            "version": 1,
            "join_secret_sha256": self._join_secret_sha256,
            "tunnels": {
                slug: {
                    "token_sha256": rec.token_sha256,
                    "enabled": rec.enabled,
                    "created_at": rec.created_at,
                    "last_seen_at": rec.last_seen_at,
                }
                for slug, rec in sorted(self._tunnels.items())
            },
        }
        return (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")

    def _reload_if_changed_locked(self) -> bool:
        """Refresh volume state from disk when modified by another CLI process."""
        if self._mode != "volume":
            return False
        sig = _stat_signature(self._state_path)
        if sig is None or sig == self._file_sig:
            return False
        join_hash, tunnels = self._parse_volume_file(self._state_path)
        self._join_secret_sha256 = join_hash
        self._tunnels = tunnels
        self._file_sig = sig
        return True

    def reload(self) -> bool:
        """Reload state from disk (supports SIGHUP in static YAML mode and external updates in volume mode).

        Raises ``RelayStateError`` on invalid files while leaving the previous valid snapshot intact.
        Returns ``True`` when the reloaded snapshot changed.
        """
        with self._lock:
            if self._mode == "static":
                static_cfg, tunnels = self._parse_static_yaml(self._state_path)
                changed = tunnels != self._tunnels or static_cfg != self._static_config
                self._static_config = static_cfg
                self._tunnels = tunnels
                self._file_sig = _stat_signature(self._state_path)
                return changed
            with self._file_lock(self._lock_path):
                join_hash, tunnels = self._parse_volume_file(self._state_path)
                changed = join_hash != self._join_secret_sha256 or tunnels != self._tunnels
                self._join_secret_sha256 = join_hash
                self._tunnels = tunnels
                self._file_sig = _stat_signature(self._state_path)
                return changed

    def refresh_volume_if_changed(self) -> bool:
        """Lightweight mtime/inode check for volume mode; returns True if state changed on disk."""
        with self._lock:
            if self._mode != "volume":
                return False
            sig = _stat_signature(self._state_path)
            if sig is None or sig == self._file_sig:
                return False
            with self._file_lock(self._lock_path):
                return self._reload_if_changed_locked()

    def verify_join_secret(self, secret: str) -> bool:
        with self._lock:
            self._reload_if_changed_locked()
            if not self._join_secret_sha256:
                return False
            return verify_secret_hash(secret, self._join_secret_sha256)

    def enroll(self, slug: str, join_secret: str) -> tuple[TunnelRecord, str]:
        """Atomically claim ``slug`` using ``join_secret`` and issue a one-time ``looper_rly_`` token."""
        if self.read_only:
            raise ReadOnlyStateError("enrollment is disabled in static YAML mode")
        validate_slug(slug)
        with self._lock, self._file_lock(self._lock_path):
            self._reload_if_changed_locked()
            if not self._join_secret_sha256 or not verify_secret_hash(join_secret, self._join_secret_sha256):
                raise InvalidJoinSecretError("invalid join_secret")
            if slug in self._tunnels:
                raise SlugTakenError(slug)
            token = generate_relay_token()
            record = TunnelRecord(
                slug=slug,
                token_sha256=hash_secret(token),
                enabled=True,
                created_at=_utc_now_iso(),
                last_seen_at=None,
            )
            self._tunnels[slug] = record
            _atomic_write_private(self._state_path, self._serialize_volume_state())
            self._file_sig = _stat_signature(self._state_path)
            return record, token

    def revoke(self, slug: str) -> TunnelRecord:
        """Disable a registered slug so new/existing tunnels and TLS issuance are rejected."""
        if self.read_only:
            raise ReadOnlyStateError("revoke is disabled in static YAML mode; edit relay.yaml and send SIGHUP")
        validate_slug(slug)
        with self._lock, self._file_lock(self._lock_path):
            self._reload_if_changed_locked()
            existing = self._tunnels.get(slug)
            if existing is None:
                raise SlugNotFoundError(slug)
            updated = TunnelRecord(
                slug=existing.slug,
                token_sha256=existing.token_sha256,
                enabled=False,
                created_at=existing.created_at,
                last_seen_at=existing.last_seen_at,
            )
            self._tunnels[slug] = updated
            _atomic_write_private(self._state_path, self._serialize_volume_state())
            self._file_sig = _stat_signature(self._state_path)
            return updated

    def rotate_join_secret(self, new_secret: str | None = None) -> str:
        """Rotate ``join_secret_sha256`` without affecting already-enrolled tunnels."""
        if self.read_only:
            raise ReadOnlyStateError("rotate_join_secret is disabled in static YAML mode")
        if new_secret is not None:
            candidate = new_secret.strip()
            if len(candidate) < MIN_JOIN_SECRET_CHARS:
                raise RelayStateError(
                    f"join secret must be at least {MIN_JOIN_SECRET_CHARS} characters"
                )
        else:
            candidate = generate_join_secret()
        with self._lock, self._file_lock(self._lock_path):
            self._reload_if_changed_locked()
            self._join_secret_sha256 = hash_secret(candidate)
            _atomic_write_private(self._state_path, self._serialize_volume_state())
            self._file_sig = _stat_signature(self._state_path)
            return candidate

    def touch_last_seen(self, slug: str) -> None:
        """Best-effort update of ``last_seen_at`` for an active tunnel in volume mode."""
        if self.read_only:
            return
        with self._lock, self._file_lock(self._lock_path):
            self._reload_if_changed_locked()
            existing = self._tunnels.get(slug)
            if existing is None:
                return
            self._tunnels[slug] = TunnelRecord(
                slug=existing.slug,
                token_sha256=existing.token_sha256,
                enabled=existing.enabled,
                created_at=existing.created_at,
                last_seen_at=_utc_now_iso(),
            )
            _atomic_write_private(self._state_path, self._serialize_volume_state())
            self._file_sig = _stat_signature(self._state_path)

    def list_tunnels(self) -> list[TunnelRecord]:
        with self._lock:
            self._reload_if_changed_locked()
            return [self._tunnels[k] for k in sorted(self._tunnels)]

    def get_tunnel(self, slug: str) -> TunnelRecord | None:
        if not is_valid_slug(slug):
            return None
        with self._lock:
            self._reload_if_changed_locked()
            return self._tunnels.get(slug)

    def authenticate_tunnel(self, slug: str, token: str) -> bool:
        """Constant-time check that ``slug`` is enabled and ``token`` matches its stored hash."""
        if not is_valid_slug(slug):
            return False
        with self._lock:
            self._reload_if_changed_locked()
            record = self._tunnels.get(slug)
            if record is None or not record.enabled:
                return False
            return verify_secret_hash(token, record.token_sha256)

    def is_tunnel_still_authorized(self, slug: str, token_sha256: str) -> bool:
        """Check whether a live session's slug and token hash are still enabled in the current state."""
        with self._lock:
            self._reload_if_changed_locked()
            record = self._tunnels.get(slug)
            return bool(record is not None and record.enabled and record.token_sha256 == token_sha256)

    def is_tls_allowed(self, host: str, *, domain: str, control_host: str) -> bool:
        """Decide whether Caddy On-Demand TLS may issue a certificate for ``host``."""
        if not isinstance(host, str):
            return False
        candidate = host.strip().lower().rstrip(".")
        if not candidate or "/" in candidate or ":" in candidate or " " in candidate:
            return False
        norm_domain = _normalize_domain(domain)
        norm_control = _normalize_domain(control_host)
        if candidate == norm_control:
            return True
        suffix = f".{norm_domain}"
        if not candidate.endswith(suffix):
            return False
        slug = candidate[: -len(suffix)]
        if "." in slug or not is_valid_slug(slug):
            return False
        with self._lock:
            self._reload_if_changed_locked()
            record = self._tunnels.get(slug)
            return bool(record is not None and record.enabled)
