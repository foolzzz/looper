"""Mobile device authentication, remote HTTPS enforcement, scope checks and pairing rate limits.

Strict boundaries (RFC ``mobile-ios-v0`` §7):
- ``operator-token`` stays local-only via ``operator_auth.py``; this module only handles
  ``looper_dev_`` device tokens and ``/api/mobile/*`` endpoints.
- Remote requests carrying ``looper_dev_`` tokens (or pairing exchange) MUST arrive via a
  loopback reverse proxy asserting ``X-Forwarded-Proto: https`` (or ``Forwarded: proto=https``),
  or directly from loopback with no proxy headers (local dev / iOS Simulator). Plaintext
  non-loopback peers or proxied ``http`` requests are rejected with 403 ``https_required``.
- ``read_only`` devices are allowed only read-only / SSE stream operations and mobile
  bootstrap / push_token / disconnect routes; mutating ``/api/v1`` operations fail with 403
  ``device_read_only``.
"""

from __future__ import annotations

import logging
import math
import time
from collections import deque
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from ..db import mobile_devices as db_mobile_devices
from . import operator_auth
from .ops import client_policy
from .request_guard import ip_address, is_loopback

if TYPE_CHECKING:
    from .api_v1 import Operation

logger = logging.getLogger(__name__)

DEVICE_TOKEN_PREFIX = db_mobile_devices.TOKEN_PREFIX
PAIRING_RATE_LIMIT_MAX = 10
PAIRING_RATE_LIMIT_WINDOW_SECONDS = 60.0
_RATE_LIMIT_MAX_KEYS = 4096

# Operations that a read_only paired device may never invoke even if risk is omitted.
_READ_ONLY_DENIED_OPS = frozenset({
    "auth.set_password",
    "auth.clear_password",
    "auth.sign_out_everywhere",
    "config.export",
    "config.import_upload",
    "config.import_preview",
    "config.import_apply",
    "config.import_cancel",
    "mobile_devices.pair_create",
    "mobile_devices.update",
    "mobile_devices.revoke",
    "mobile_push.configure",
    "mobile_push.test",
    "clients.create",
    "clients.revoke",
})


def is_device_bearer(headers: Mapping[str, str]) -> bool:
    """True when ``Authorization: Bearer`` presents a ``looper_dev_`` token."""
    token = operator_auth.bearer(headers)
    return bool(token and token.startswith(DEVICE_TOKEN_PREFIX))


def _forwarded_proto(headers: Mapping[str, str]) -> str | None:
    """The protocol reported by the local reverse proxy (rightmost entry), lowercased."""
    xfp = headers.get("x-forwarded-proto")
    if xfp is not None:
        parts = [p.strip().lower() for p in xfp.split(",") if p.strip()]
        return parts[-1] if parts else None
    forwarded = headers.get("forwarded")
    if forwarded is not None:
        for item in reversed(forwarded.split(",")):
            for part in item.split(";"):
                name, _, value = part.strip().partition("=")
                if name.lower() == "proto":
                    return value.strip().strip('"').lower() or None
    return None


def is_mobile_transport_allowed(headers: Mapping[str, str], *, peer_host: str | None) -> bool:
    """Enforce the remote HTTPS gate for mobile device tokens and pairing exchange.

    Allowed:
    - Direct loopback peer (e.g. local dev / iOS Simulator) with no proxy headers.
    - Loopback peer behind a local reverse proxy (e.g. cloudflared / tailscale serve)
      whose forwarded protocol is ``https``.
    Rejected:
    - Any non-loopback peer (direct plaintext remote HTTP).
    - Any proxied loopback request whose forwarded protocol is missing or not ``https``.
    """
    if peer_host is None or not is_loopback(peer_host):
        return False
    proxied = any(name in headers for name in operator_auth.PROXY_HEADERS)
    if not proxied:
        return True
    return _forwarded_proto(headers) == "https"


def client_ip_hint(headers: Mapping[str, str], *, peer_host: str | None) -> str:
    """Best-effort source IP hint for rate limiting and device activity metadata."""
    if peer_host is None:
        return "unknown"
    if is_loopback(peer_host) and any(name in headers for name in operator_auth.PROXY_HEADERS):
        for candidate in (
            headers.get("cf-connecting-ip"),
            headers.get("x-real-ip"),
            operator_auth._proxied_address(headers),
        ):
            if candidate and ip_address(candidate.strip()) is not None:
                return candidate.strip()
        return "fwd:unknown"
    addr = ip_address(peer_host)
    return str(addr) if addr is not None else "unknown"


def is_read_only_allowed(operation: Operation | None) -> bool:
    """Whether a ``read_only`` mobile device may invoke ``operation``."""
    if operation is None:
        return False
    if operation.operation_id in _READ_ONLY_DENIED_OPS:
        return False
    if operation.credential_write:
        return False
    if client_policy.writes(operation):
        return False
    return operation.risk in (None, "read")


def log_auth_rejected(*, reason: str, path: str, peer_host: str | None, device_id: str | None = None) -> None:
    """Structured boundary log for rejected mobile requests (never logs tokens or codes)."""
    logger.warning(
        "mobile_auth_rejected reason=%s path=%s peer=%s device_id=%s",
        reason,
        path,
        peer_host or "unknown",
        device_id or "-",
    )


def log_pair_exchange(*, outcome: str, platform: str = "", device_id: str | None = None, peer_host: str | None = None) -> None:
    """Structured boundary log for pairing exchange attempts (never logs code or token)."""
    logger.info(
        "mobile_pair_exchange outcome=%s platform=%s device_id=%s peer=%s",
        outcome,
        platform or "-",
        device_id or "-",
        peer_host or "unknown",
    )


class PairingRateLimiter:
    """In-memory sliding-window rate limiter for ``POST /api/mobile/pair/exchange``."""

    def __init__(
        self,
        *,
        max_attempts: int = PAIRING_RATE_LIMIT_MAX,
        window_seconds: float = PAIRING_RATE_LIMIT_WINDOW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_attempts = max(1, int(max_attempts))
        self._window = float(window_seconds)
        self._clock = clock
        self._hits: dict[str, deque[float]] = {}

    def check_and_record(self, key: str) -> tuple[bool, int]:
        """Record an attempt for ``key``. Returns ``(allowed, retry_after_seconds)``."""
        now = self._clock()
        cutoff = now - self._window
        bucket = self._hits.get(key)
        if bucket is not None:
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if not bucket:
                self._hits.pop(key, None)
                bucket = None

        if bucket is not None and len(bucket) >= self._max_attempts:
            retry_after = max(1, math.ceil(bucket[0] + self._window - now))
            return False, retry_after

        if bucket is None:
            if len(self._hits) >= _RATE_LIMIT_MAX_KEYS:
                self._prune(cutoff)
            if len(self._hits) >= _RATE_LIMIT_MAX_KEYS:
                oldest_key = next(iter(self._hits))
                self._hits.pop(oldest_key, None)
            bucket = deque()
            self._hits[key] = bucket

        bucket.append(now)
        return True, 0

    def _prune(self, cutoff: float) -> None:
        stale = []
        for k, q in self._hits.items():
            while q and q[0] <= cutoff:
                q.popleft()
            if not q:
                stale.append(k)
        for k in stale:
            self._hits.pop(k, None)
