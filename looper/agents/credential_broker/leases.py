"""Short-lived, scope-bound session leases for the Host Credential Broker.

Security invariants:
- Lease tokens carry the ``lcb_`` prefix and 32 bytes of CSPRNG entropy.
- Plaintext tokens are returned ONCE at issuance time and NEVER persisted to
  PostgreSQL, logged, or returned by status/list APIs; only SHA-256 hex digests
  are stored.
- Revocation immediately evicts the lease from the hot in-memory table so
  subsequent proxy requests fail closed with 401 ``broker_lease_revoked``.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from ...db import credential_broker as db_broker

BROKER_TOKEN_PREFIX = "lcb_"
DEFAULT_LEASE_TTL_SECONDS = db_broker.DEFAULT_TTL_SECONDS
MIN_LEASE_TTL_SECONDS = db_broker.MIN_TTL_SECONDS
MAX_LEASE_TTL_SECONDS = db_broker.MAX_TTL_SECONDS

# Allowed upstream request path prefixes per runtime family.
RUNTIME_PATH_ALLOWLIST: dict[str, tuple[str, ...]] = {
    "claude-code": (
        "/v1/messages",
        "/v1/messages/count_tokens",
        "/v1/complete",
    ),
    "codex": (
        "/v1/responses",
        "/v1/chat/completions",
        "/responses",
        "/chat/completions",
    ),
    "dsh": (
        "/v1/messages",
        "/v1/messages/count_tokens",
        "/v1/chat/completions",
        "/v1/responses",
        "/anthropic/v1/messages",
        "/anthropic/v1/messages/count_tokens",
        "/chat/completions",
        "/responses",
    ),
    "agy": (
        "/v1/",
        "/v1beta/",
        "/v1internal:",
        "/v1internal/",
        "/rpc/",
        "/acp/",
    ),
    "grok": (
        "/v1/chat/completions",
        "/v1/responses",
        "/chat/completions",
        "/responses",
    ),
    "diagnostic": (
        "/healthz",
    ),
}


def is_broker_token(value: str | None) -> bool:
    """Return True if ``value`` looks like a broker-issued short-lived session token."""
    return isinstance(value, str) and value.startswith(BROKER_TOKEN_PREFIX) and len(value) >= 24


def hash_token(token: str) -> str:
    """Return the 64-character lowercase SHA-256 hex digest of ``token``."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_token() -> tuple[str, str]:
    """Generate a fresh ``(plaintext_token, sha256_hex)`` pair."""
    token = f"{BROKER_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
    return token, hash_token(token)


def path_allowed_for_runtime(runtime_type: str, path: str) -> bool:
    """Check whether ``path`` (without query string) is permitted for ``runtime_type``."""
    clean = path.split("?", 1)[0]
    if not clean.startswith("/") or ".." in clean.split("/"):
        return False
    allowed = RUNTIME_PATH_ALLOWLIST.get(runtime_type)
    if not allowed:
        return False
    for prefix in allowed:
        if prefix.endswith("/") or prefix.endswith(":"):
            if clean.startswith(prefix):
                return True
        else:
            if clean == prefix or clean.startswith(prefix + "/"):
                return True
    return False


class LeaseVerificationError(Exception):
    """Typed rejection raised when a broker request fails token, expiry, or scope checks."""

    def __init__(
        self,
        status_code: int,
        error_code: str,
        message: str,
        *,
        audit_kind: str,
        lease_id: str | None = None,
        run_id: str = "",
        provider_id: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.message = message
        self.audit_kind = audit_kind
        self.lease_id = lease_id
        self.run_id = run_id
        self.provider_id = provider_id


@dataclass
class BrokerLease:
    """Active or historical lease metadata stored in the host broker hot table."""

    lease_id: str
    token_sha256: str
    run_id: str
    session_key: str
    provider_id: str
    runtime_type: str
    allowed_upstream_host: str
    upstream_base_url: str
    protocol: str
    auth_kind: str
    issued_at: datetime
    expires_at: datetime
    account_id: str | None = None
    audience: str = "local"
    host_id: str | None = None
    allow_loopback_upstream: bool = False
    state: str = "active"
    request_count: int = 0
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None
    revoke_reason: str = ""

    def to_public_dict(self) -> dict[str, Any]:
        """Serialize safe metadata for operator APIs (never includes token hash or secrets)."""
        return {
            "lease_id": self.lease_id,
            "run_id": self.run_id,
            "session_key": self.session_key,
            "provider_id": self.provider_id,
            "account_id": self.account_id,
            "runtime_type": self.runtime_type,
            "audience": self.audience,
            "host_id": self.host_id,
            "allowed_upstream_host": self.allowed_upstream_host,
            "state": self.state,
            "request_count": self.request_count,
            "issued_at": self.issued_at.astimezone(timezone.utc).isoformat(),
            "last_used_at": self.last_used_at.astimezone(timezone.utc).isoformat() if self.last_used_at else None,
            "expires_at": self.expires_at.astimezone(timezone.utc).isoformat(),
            "revoked_at": self.revoked_at.astimezone(timezone.utc).isoformat() if self.revoked_at else None,
            "revoke_reason": self.revoke_reason,
        }


@dataclass(frozen=True)
class IssuedLease:
    """Returned once at issuance: contains the plaintext token for child env injection."""

    lease: BrokerLease
    token: str = field(repr=False)


class LeaseStore:
    """Host-side hot lease store with optional PostgreSQL durability and audit logging."""

    def __init__(self, *, pool: Any = None) -> None:
        self._pool = pool
        self._by_sha256: dict[str, BrokerLease] = {}
        self._by_id: dict[str, BrokerLease] = {}
        self._by_run: dict[str, set[str]] = {}
        self._audit_log: list[dict[str, Any]] = []

    @property
    def audit_log(self) -> list[dict[str, Any]]:
        """In-memory ring of recent audit events (useful for diagnostics and tests)."""
        return list(self._audit_log)

    def _remember(self, lease: BrokerLease) -> None:
        self._by_id[lease.lease_id] = lease
        if lease.state == "active":
            self._by_sha256[lease.token_sha256] = lease
        else:
            self._by_sha256.pop(lease.token_sha256, None)
        self._by_run.setdefault(lease.run_id, set()).add(lease.lease_id)

    async def _append_audit(
        self,
        event_kind: str,
        *,
        lease_id: str | None = None,
        run_id: str = "",
        provider_id: str = "",
        detail: dict[str, Any] | None = None,
    ) -> None:
        entry = {
            "event_kind": event_kind,
            "lease_id": lease_id,
            "run_id": run_id,
            "provider_id": provider_id,
            "detail": dict(detail or {}),
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        self._audit_log.append(entry)
        if len(self._audit_log) > 2048:
            del self._audit_log[:512]
        if self._pool is not None:
            try:
                await db_broker.record_audit_event(
                    event_kind=event_kind,
                    lease_id=lease_id,
                    run_id=run_id,
                    provider_id=provider_id,
                    detail=detail,
                    pool=self._pool,
                )
            except Exception:
                pass

    async def record_audit(
        self,
        event_kind: str,
        *,
        lease_id: str | None = None,
        run_id: str = "",
        provider_id: str = "",
        detail: dict[str, Any] | None = None,
    ) -> None:
        await self._append_audit(
            event_kind,
            lease_id=lease_id,
            run_id=run_id,
            provider_id=provider_id,
            detail=detail,
        )

    async def issue_lease(
        self,
        *,
        run_id: str,
        session_key: str = "",
        provider_id: str,
        runtime_type: str,
        allowed_upstream_host: str,
        upstream_base_url: str,
        protocol: str = "anthropic-messages",
        auth_kind: str = "api_key",
        account_id: str | None = None,
        audience: str = "local",
        host_id: str | None = None,
        allow_loopback_upstream: bool = False,
        ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS,
        now: datetime | None = None,
    ) -> IssuedLease:
        """Issue a fresh short-lived lease bound to ``(run_id, session_key, provider_id)``."""
        if not run_id or not run_id.strip():
            raise ValueError("run_id is required")
        if not provider_id or not provider_id.strip():
            raise ValueError("provider_id is required")
        if runtime_type not in RUNTIME_PATH_ALLOWLIST:
            raise ValueError(f"unsupported runtime_type for broker lease: {runtime_type!r}")
        if audience not in db_broker.VALID_AUDIENCES:
            raise ValueError(f"invalid audience: {audience!r}")
        bounded_ttl = max(1, min(MAX_LEASE_TTL_SECONDS, int(ttl_seconds)))
        issued_at = now or datetime.now(timezone.utc)
        expires_at = issued_at + timedelta(seconds=bounded_ttl)
        token, digest = generate_token()
        lease_id = f"cbl_{secrets.token_hex(6)}"

        if self._pool is not None:
            await db_broker.create_lease(
                lease_id=lease_id,
                token_sha256=digest,
                run_id=run_id.strip(),
                session_key=session_key,
                provider_id=provider_id.strip(),
                runtime_type=runtime_type,
                allowed_upstream_host=allowed_upstream_host.strip().lower(),
                expires_at=expires_at,
                account_id=account_id,
                audience=audience,
                host_id=host_id,
                issued_at=issued_at,
                pool=self._pool,
            )

        lease = BrokerLease(
            lease_id=lease_id,
            token_sha256=digest,
            run_id=run_id.strip(),
            session_key=session_key,
            provider_id=provider_id.strip(),
            runtime_type=runtime_type,
            allowed_upstream_host=allowed_upstream_host.strip().lower(),
            upstream_base_url=upstream_base_url.rstrip("/"),
            protocol=protocol,
            auth_kind=auth_kind,
            issued_at=issued_at,
            expires_at=expires_at,
            account_id=account_id,
            audience=audience,
            host_id=host_id,
            allow_loopback_upstream=allow_loopback_upstream,
            state="active",
        )
        self._remember(lease)
        await self._append_audit(
            "issued",
            lease_id=lease.lease_id,
            run_id=lease.run_id,
            provider_id=lease.provider_id,
            detail={
                "runtime_type": lease.runtime_type,
                "audience": lease.audience,
                "ttl_seconds": bounded_ttl,
            },
        )
        return IssuedLease(lease=lease, token=token)

    async def verify_request(
        self,
        token: str | None,
        *,
        path: str,
        route_lease_id: str | None = None,
        now: datetime | None = None,
    ) -> BrokerLease:
        """Verify token authenticity, liveness, route binding, and runtime path allowlist."""
        if not token or not is_broker_token(token):
            await self._append_audit(
                "rejected_invalid_token",
                detail={"reason": "missing_or_malformed_token", "path": path[:128]},
            )
            raise LeaseVerificationError(
                401,
                "broker_token_invalid",
                "Missing or invalid credential broker session token",
                audit_kind="rejected_invalid_token",
            )

        digest = hash_token(token)
        lease = self._by_sha256.get(digest)
        if lease is None:
            # Check if it is a known revoked/expired lease in memory.
            known = next((item for item in self._by_id.values() if item.token_sha256 == digest), None)
            if known is not None:
                if known.state == "revoked":
                    await self._append_audit(
                        "rejected_invalid_token",
                        lease_id=known.lease_id,
                        run_id=known.run_id,
                        provider_id=known.provider_id,
                        detail={"reason": "revoked", "path": path[:128]},
                    )
                    raise LeaseVerificationError(
                        401,
                        "broker_lease_revoked",
                        "Credential broker session lease has been revoked",
                        audit_kind="rejected_invalid_token",
                        lease_id=known.lease_id,
                        run_id=known.run_id,
                        provider_id=known.provider_id,
                    )
                if known.state == "expired":
                    await self._append_audit(
                        "rejected_expired",
                        lease_id=known.lease_id,
                        run_id=known.run_id,
                        provider_id=known.provider_id,
                        detail={"path": path[:128]},
                    )
                    raise LeaseVerificationError(
                        401,
                        "broker_lease_expired",
                        "Credential broker session lease has expired",
                        audit_kind="rejected_expired",
                        lease_id=known.lease_id,
                        run_id=known.run_id,
                        provider_id=known.provider_id,
                    )
            await self._append_audit(
                "rejected_invalid_token",
                detail={"reason": "unknown_token", "path": path[:128]},
            )
            raise LeaseVerificationError(
                401,
                "broker_token_invalid",
                "Unknown credential broker session token",
                audit_kind="rejected_invalid_token",
            )

        current = now or datetime.now(timezone.utc)
        if lease.state == "revoked":
            self._by_sha256.pop(digest, None)
            await self._append_audit(
                "rejected_invalid_token",
                lease_id=lease.lease_id,
                run_id=lease.run_id,
                provider_id=lease.provider_id,
                detail={"reason": "revoked", "path": path[:128]},
            )
            raise LeaseVerificationError(
                401,
                "broker_lease_revoked",
                "Credential broker session lease has been revoked",
                audit_kind="rejected_invalid_token",
                lease_id=lease.lease_id,
                run_id=lease.run_id,
                provider_id=lease.provider_id,
            )

        if current >= lease.expires_at:
            lease.state = "expired"
            self._by_sha256.pop(digest, None)
            await self._append_audit(
                "rejected_expired",
                lease_id=lease.lease_id,
                run_id=lease.run_id,
                provider_id=lease.provider_id,
                detail={"path": path[:128]},
            )
            raise LeaseVerificationError(
                401,
                "broker_lease_expired",
                "Credential broker session lease has expired",
                audit_kind="rejected_expired",
                lease_id=lease.lease_id,
                run_id=lease.run_id,
                provider_id=lease.provider_id,
            )

        if route_lease_id is not None and route_lease_id != lease.lease_id:
            await self._append_audit(
                "rejected_scope_violation",
                lease_id=lease.lease_id,
                run_id=lease.run_id,
                provider_id=lease.provider_id,
                detail={"reason": "route_lease_mismatch", "requested_route": route_lease_id[:64]},
            )
            raise LeaseVerificationError(
                403,
                "broker_scope_violation",
                "Session token does not match the target lease route",
                audit_kind="rejected_scope_violation",
                lease_id=lease.lease_id,
                run_id=lease.run_id,
                provider_id=lease.provider_id,
            )

        if not path_allowed_for_runtime(lease.runtime_type, path):
            await self._append_audit(
                "rejected_scope_violation",
                lease_id=lease.lease_id,
                run_id=lease.run_id,
                provider_id=lease.provider_id,
                detail={"reason": "path_not_allowed", "runtime_type": lease.runtime_type, "path": path[:128]},
            )
            raise LeaseVerificationError(
                403,
                "broker_scope_violation",
                f"Path {path!r} is outside the allowed scope for runtime {lease.runtime_type!r}",
                audit_kind="rejected_scope_violation",
                lease_id=lease.lease_id,
                run_id=lease.run_id,
                provider_id=lease.provider_id,
            )

        return lease

    async def renew_lease(
        self,
        lease_id: str,
        *,
        extend_seconds: int = DEFAULT_LEASE_TTL_SECONDS,
        max_expires_at: datetime | None = None,
        now: datetime | None = None,
    ) -> BrokerLease | None:
        """Extend expiration for a single active non-expired lease."""
        current = now or datetime.now(timezone.utc)
        lease = self._by_id.get(lease_id)
        if lease is None or lease.state != "active" or current >= lease.expires_at:
            return None
        bounded = max(1, min(MAX_LEASE_TTL_SECONDS, int(extend_seconds)))
        new_expiry = current + timedelta(seconds=bounded)
        if max_expires_at is not None and new_expiry > max_expires_at:
            new_expiry = max_expires_at
        if new_expiry <= lease.expires_at:
            return None
        lease.expires_at = new_expiry
        await self._append_audit(
            "renewed",
            lease_id=lease.lease_id,
            run_id=lease.run_id,
            provider_id=lease.provider_id,
            detail={"extend_seconds": bounded},
        )
        if self._pool is not None:
            try:
                await db_broker.renew_lease(
                    lease_id,
                    expires_at=lease.expires_at,
                    now=current,
                    pool=self._pool,
                )
            except Exception:
                pass
        return lease

    async def renew_run(
        self,
        run_id: str,
        *,
        extend_seconds: int = DEFAULT_LEASE_TTL_SECONDS,
        now: datetime | None = None,
    ) -> list[BrokerLease]:
        """Extend expiration for all active non-expired leases of ``run_id``."""
        current = now or datetime.now(timezone.utc)
        bounded = max(MIN_LEASE_TTL_SECONDS, min(MAX_LEASE_TTL_SECONDS, int(extend_seconds)))
        new_expiry = current + timedelta(seconds=bounded)
        renewed: list[BrokerLease] = []
        for lease_id in list(self._by_run.get(run_id, ())):
            lease = self._by_id.get(lease_id)
            if lease is None or lease.state != "active" or current >= lease.expires_at:
                continue
            if new_expiry > lease.expires_at:
                lease.expires_at = new_expiry
            renewed.append(lease)
            await self._append_audit(
                "renewed",
                lease_id=lease.lease_id,
                run_id=lease.run_id,
                provider_id=lease.provider_id,
                detail={"extend_seconds": bounded},
            )
        if self._pool is not None:
            try:
                await db_broker.renew_run_leases(
                    run_id,
                    extend_seconds=bounded,
                    now=current,
                    pool=self._pool,
                )
            except Exception:
                pass
        return renewed

    async def revoke_lease(
        self,
        lease_id: str,
        *,
        reason: str = "",
        now: datetime | None = None,
    ) -> BrokerLease | None:
        """Immediately revoke a single lease and evict it from the hot table."""
        ts = now or datetime.now(timezone.utc)
        lease = self._by_id.get(lease_id)
        if lease is not None:
            lease.state = "revoked"
            lease.revoked_at = lease.revoked_at or ts
            if reason:
                lease.revoke_reason = reason[:256]
            self._by_sha256.pop(lease.token_sha256, None)
            await self._append_audit(
                "revoked",
                lease_id=lease.lease_id,
                run_id=lease.run_id,
                provider_id=lease.provider_id,
                detail={"reason": lease.revoke_reason},
            )
        if self._pool is not None:
            await db_broker.revoke_lease(lease_id, reason=reason, revoked_at=ts, pool=self._pool)
        return lease

    async def revoke_run(
        self,
        run_id: str,
        *,
        reason: str = "",
        now: datetime | None = None,
    ) -> list[BrokerLease]:
        """Immediately revoke all leases belonging to ``run_id``."""
        ts = now or datetime.now(timezone.utc)
        revoked: list[BrokerLease] = []
        for lease_id in list(self._by_run.get(run_id, ())):
            lease = self._by_id.get(lease_id)
            if lease is None or lease.state == "revoked":
                continue
            lease.state = "revoked"
            lease.revoked_at = ts
            if reason:
                lease.revoke_reason = reason[:256]
            self._by_sha256.pop(lease.token_sha256, None)
            revoked.append(lease)
            await self._append_audit(
                "revoked",
                lease_id=lease.lease_id,
                run_id=lease.run_id,
                provider_id=lease.provider_id,
                detail={"reason": lease.revoke_reason},
            )
        if self._pool is not None:
            await db_broker.revoke_run_leases(run_id, reason=reason, revoked_at=ts, pool=self._pool)
        return revoked

    async def record_usage(self, lease: BrokerLease, *, now: datetime | None = None) -> None:
        ts = now or datetime.now(timezone.utc)
        lease.request_count += 1
        lease.last_used_at = ts
        if self._pool is not None:
            try:
                await db_broker.record_lease_usage(lease.lease_id, count_delta=1, used_at=ts, pool=self._pool)
            except Exception:
                pass

    def get_lease(self, lease_id: str) -> BrokerLease | None:
        return self._by_id.get(lease_id)

    def active_count(self, *, now: datetime | None = None) -> int:
        current = now or datetime.now(timezone.utc)
        return sum(
            1 for lease in self._by_sha256.values()
            if lease.state == "active" and current < lease.expires_at
        )

    def list_in_memory(self, *, state: str | None = None, run_id: str | None = None) -> list[dict[str, Any]]:
        items = list(self._by_id.values())
        if state is not None:
            items = [item for item in items if item.state == state]
        if run_id is not None:
            items = [item for item in items if item.run_id == run_id]
        items.sort(key=lambda item: (item.issued_at, item.lease_id), reverse=True)
        return [item.to_public_dict() for item in items]
