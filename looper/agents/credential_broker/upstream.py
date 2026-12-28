"""Host-side upstream credential resolution, SSRF guard, auth header injection,
single-flight OAuth 401 refresh, and 429 multi-account rotation.

Real API keys and OAuth tokens are resolved exclusively on the host inside this
module and injected into outbound upstream requests; they never cross back to
child processes.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from urllib.parse import urlsplit

from .leases import BrokerLease

logger = logging.getLogger(__name__)

# Cloud metadata and link-local hosts that must never be reached via the broker.
_BLOCKED_METADATA_HOSTS = frozenset({
    "169.254.169.254",
    "169.254.170.2",
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "fd00:ec2::254",
})

_HOP_BY_HOP_HEADERS = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
})

_INBOUND_AUTH_HEADERS = frozenset({
    "authorization",
    "x-api-key",
    "api-key",
    "x-goog-api-key",
    "chatgpt-account-id",
    "x-broker-token",
})

_ANTHROPIC_OFFICIAL_HOSTS = frozenset({"api.anthropic.com"})


class SSRFBlockedError(Exception):
    """Raised when an upstream URL fails scheme, host-pin, or SSRF validation."""

    def __init__(self, reason: str, *, detail: str = "") -> None:
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail or reason


@dataclass(frozen=True)
class UpstreamCredential:
    """Resolved host-side real credential ready for outbound header injection."""

    auth_kind: str  # "api_key" | "oauth"
    secret: str
    provider_id: str
    runtime_type: str
    account_id: str | None = None
    extra_headers: tuple[tuple[str, str], ...] = ()

    def __repr__(self) -> str:
        return (
            f"UpstreamCredential(auth_kind={self.auth_kind!r}, provider_id={self.provider_id!r}, "
            f"runtime_type={self.runtime_type!r}, account_id={self.account_id!r}, secret=<redacted>)"
        )


def _check_ip_safety(host: str, *, allow_loopback: bool) -> None:
    lower = host.lower().strip("[]")
    if lower in _BLOCKED_METADATA_HOSTS:
        raise SSRFBlockedError("metadata_host_blocked", detail=f"Blocked metadata host: {host}")
    try:
        addr = ipaddress.ip_address(lower)
    except ValueError:
        if lower == "localhost" and not allow_loopback:
            raise SSRFBlockedError("loopback_blocked", detail="Loopback upstream requires explicit opt-in")
        return
    if addr.is_link_local or addr.is_multicast or addr.is_unspecified:
        raise SSRFBlockedError("forbidden_ip_range", detail=f"Blocked link-local/special IP: {host}")
    if addr.is_loopback:
        if not allow_loopback:
            raise SSRFBlockedError("loopback_blocked", detail=f"Blocked loopback upstream IP: {host}")
        return
    if addr.is_private or addr.is_reserved:
        raise SSRFBlockedError("private_ip_blocked", detail=f"Blocked private/reserved upstream IP: {host}")


def validate_upstream_url(
    base_url: str,
    *,
    allowed_host: str | None = None,
    allow_loopback: bool = False,
) -> tuple[str, str]:
    """Validate an upstream base URL against scheme, pinned host, and SSRF rules.

    Returns ``(normalized_base_url, hostname)``.
    """
    parsed = urlsplit((base_url or "").strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if not host:
        raise SSRFBlockedError("missing_host", detail="Upstream URL is missing a hostname")
    if parsed.username or parsed.password:
        raise SSRFBlockedError("userinfo_forbidden", detail="Upstream URL must not embed userinfo")
    if scheme == "https":
        pass
    elif scheme == "http" and allow_loopback:
        pass
    else:
        raise SSRFBlockedError("scheme_not_allowed", detail=f"Upstream URL scheme {scheme!r} is not allowed")

    _check_ip_safety(host, allow_loopback=allow_loopback)

    if allowed_host is not None:
        pinned = allowed_host.strip().lower()
        if pinned and host != pinned:
            raise SSRFBlockedError(
                "host_mismatch",
                detail=f"Upstream host {host!r} does not match lease allowed_upstream_host {pinned!r}",
            )

    return base_url.strip().rstrip("/"), host


def build_upstream_target(
    base_url: str,
    request_target: str,
    *,
    allowed_host: str | None = None,
    allow_loopback: bool = False,
) -> str:
    """Safely join validated ``base_url`` with a relative ``request_target`` (path + optional query)."""
    clean_base, _ = validate_upstream_url(
        base_url,
        allowed_host=allowed_host,
        allow_loopback=allow_loopback,
    )
    if not request_target.startswith("/") or request_target.startswith("//"):
        raise SSRFBlockedError("invalid_request_target", detail="Request target must be an origin-form path")
    parsed_target = urlsplit(request_target)
    if parsed_target.scheme or parsed_target.netloc:
        raise SSRFBlockedError("absolute_uri_forbidden", detail="Absolute URI request targets are forbidden")
    path = parsed_target.path
    if ".." in path.split("/"):
        raise SSRFBlockedError("path_traversal_forbidden", detail="Path traversal segments are forbidden")

    # Avoid duplicating trailing /v1 or /anthropic when both base_url and path carry it.
    base_path = urlsplit(clean_base).path.rstrip("/")
    if base_path and (path == base_path or path.startswith(base_path + "/")):
        path = path[len(base_path):] or "/"
    joined = clean_base + path
    if parsed_target.query:
        joined = f"{joined}?{parsed_target.query}"
    return joined


def strip_inbound_auth_headers(headers: Iterable[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
    """Strip hop-by-hop headers, ``Host``, and all child-supplied auth headers."""
    pairs = list(headers)
    connection_tokens: set[str] = set()
    for key, value in pairs:
        if key.lower() == b"connection":
            connection_tokens.update(
                part.strip().lower() for part in value.decode("latin-1").split(",") if part.strip()
            )
    blocked = _HOP_BY_HOP_HEADERS | connection_tokens | _INBOUND_AUTH_HEADERS | {"host"}
    result: list[tuple[bytes, bytes]] = []
    for key, value in pairs:
        name = key.decode("latin-1").lower()
        if name in blocked or name.startswith("proxy-"):
            continue
        result.append((key, value))
    return result


def inject_upstream_auth_headers(
    headers: list[tuple[bytes, bytes]],
    *,
    runtime_type: str,
    protocol: str,
    credential: UpstreamCredential,
    upstream_base_url: str,
) -> list[tuple[bytes, bytes]]:
    """Return a new header list with the real host-side upstream auth headers injected."""
    out = list(headers)
    secret = credential.secret
    host = (urlsplit(upstream_base_url).hostname or "").lower()

    if runtime_type == "claude-code":
        if credential.auth_kind == "oauth":
            out.append((b"authorization", f"Bearer {secret}".encode("latin-1")))
        elif host in _ANTHROPIC_OFFICIAL_HOSTS or protocol == "anthropic-messages":
            out.append((b"x-api-key", secret.encode("latin-1")))
        else:
            out.append((b"authorization", f"Bearer {secret}".encode("latin-1")))
    elif runtime_type == "dsh":
        if protocol == "anthropic-messages":
            out.append((b"x-api-key", secret.encode("latin-1")))
        else:
            out.append((b"authorization", f"Bearer {secret}".encode("latin-1")))
    elif runtime_type in ("codex", "agy", "grok"):
        out.append((b"authorization", f"Bearer {secret}".encode("latin-1")))
    else:
        out.append((b"authorization", f"Bearer {secret}".encode("latin-1")))

    for extra_key, extra_val in credential.extra_headers:
        out.append((extra_key.encode("latin-1"), extra_val.encode("latin-1")))
    return out


RefreshCallback = Callable[[str, str, str], Awaitable[UpstreamCredential | None]]
RotateCallback = Callable[[str, str, str | None], Awaitable[UpstreamCredential | None]]
ResolveCallback = Callable[[BrokerLease], Awaitable[UpstreamCredential | None]]


class UpstreamCredentialResolver:
    """Resolves, refreshes (single-flight on 401), and rotates (on 429) real credentials on the host."""

    def __init__(
        self,
        *,
        resolve_fn: ResolveCallback | None = None,
        refresh_fn: RefreshCallback | None = None,
        rotate_fn: RotateCallback | None = None,
    ) -> None:
        self._static_credentials: dict[tuple[str, str | None], UpstreamCredential] = {}
        self._resolve_fn = resolve_fn
        self._refresh_fn = refresh_fn
        self._rotate_fn = rotate_fn
        self._refresh_locks: dict[str, asyncio.Lock] = {}

    def register_credential(self, credential: UpstreamCredential) -> None:
        """Register a host-side real credential in memory for a provider/account."""
        self._static_credentials[(credential.provider_id, credential.account_id)] = credential
        if credential.account_id is not None:
            self._static_credentials.setdefault((credential.provider_id, None), credential)

    def _lock_for_account(self, account_id: str) -> asyncio.Lock:
        lock = self._refresh_locks.get(account_id)
        if lock is None:
            lock = asyncio.Lock()
            self._refresh_locks[account_id] = lock
        return lock

    async def resolve(self, lease: BrokerLease) -> UpstreamCredential | None:
        """Resolve the current real credential for ``lease``."""
        cred = self._static_credentials.get((lease.provider_id, lease.account_id))
        if cred is not None:
            return cred
        if self._resolve_fn is not None:
            resolved = await self._resolve_fn(lease)
            if resolved is not None:
                return resolved
        if lease.auth_kind == "oauth" and lease.account_id:
            from .. import account_pool

            token = await account_pool.read_account_access_token_for_broker(
                lease.account_id,
                runtime_type=lease.runtime_type,
            )
            if token:
                return UpstreamCredential(
                    auth_kind="oauth",
                    secret=token,
                    provider_id=lease.provider_id,
                    runtime_type=lease.runtime_type,
                    account_id=lease.account_id,
                )
        if lease.auth_kind == "api_key":
            try:
                from ...db.connection import PoolNotInitializedError
                from ...db import profile_registry as db_profile_registry

                api_key = await db_profile_registry.get_api_key(lease.provider_id)
            except PoolNotInitializedError:
                api_key = None
            except Exception:
                logger.debug("credential_broker failed to read api_key for %s", lease.provider_id, exc_info=True)
                api_key = None
            if api_key:
                return UpstreamCredential(
                    auth_kind="api_key",
                    secret=api_key,
                    provider_id=lease.provider_id,
                    runtime_type=lease.runtime_type,
                    account_id=lease.account_id,
                )
        return self._static_credentials.get((lease.provider_id, None))

    async def refresh_on_unauthorized(
        self,
        lease: BrokerLease,
        failed_credential: UpstreamCredential,
    ) -> UpstreamCredential | None:
        """Single-flight OAuth token refresh on upstream 401."""
        if failed_credential.auth_kind != "oauth":
            return None
        account_key = failed_credential.account_id or lease.account_id or lease.provider_id
        async with self._lock_for_account(account_key):
            # Another concurrent request may already have refreshed this account's token.
            current = self._static_credentials.get((lease.provider_id, failed_credential.account_id))
            if current is not None and current.secret != failed_credential.secret:
                return current

            refreshed: UpstreamCredential | None = None
            if self._refresh_fn is not None:
                refreshed = await self._refresh_fn(
                    lease.provider_id,
                    account_key,
                    lease.runtime_type,
                )
            elif lease.account_id:
                from .. import account_pool

                new_token = await account_pool.refresh_account_token_for_broker(
                    lease.account_id,
                    provider_id=lease.provider_id,
                    runtime_type=lease.runtime_type,
                )
                if new_token:
                    refreshed = UpstreamCredential(
                        auth_kind="oauth",
                        secret=new_token,
                        provider_id=lease.provider_id,
                        runtime_type=lease.runtime_type,
                        account_id=lease.account_id,
                    )
            if refreshed is not None:
                self.register_credential(refreshed)
            return refreshed

    async def rotate_on_rate_limit(
        self,
        lease: BrokerLease,
        failed_credential: UpstreamCredential,
    ) -> UpstreamCredential | None:
        """Rotate to a healthy backup account in the pool on upstream 429."""
        rotated: UpstreamCredential | None = None
        if self._rotate_fn is not None:
            rotated = await self._rotate_fn(
                lease.provider_id,
                lease.runtime_type,
                failed_credential.account_id or lease.account_id,
            )
        elif lease.auth_kind == "oauth":
            from .. import account_pool

            next_acct = await account_pool.rotate_account_on_rate_limit_for_broker(
                lease.provider_id,
                runtime_type=lease.runtime_type,
                failed_account_id=failed_credential.account_id or lease.account_id,
            )
            if next_acct is not None:
                account_id, new_token = next_acct
                rotated = UpstreamCredential(
                    auth_kind="oauth",
                    secret=new_token,
                    provider_id=lease.provider_id,
                    runtime_type=lease.runtime_type,
                    account_id=account_id,
                )
        if rotated is not None:
            lease.account_id = rotated.account_id
            self.register_credential(rotated)
        return rotated
