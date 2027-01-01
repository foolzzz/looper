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

import ipaddress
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
    "mobile_devices.test_push",
    "mobile_push.configure",
    "mobile_push.test",
    "browser.desktop_approve_once",
    "browser.desktop_approve_session",
    "browser.desktop_deny",
    "browser.desktop_grant_decide",
    "browser.desktop_confirm",
    "manager_sessions.create",
    "manager_sessions.rename",
    "manager_sessions.archive",
    "manager_sessions.restore",
    "manager_sessions.reset",
    "clients.create",
    "clients.revoke",
    "remote_access.configure_direct",
    "remote_access.configure_relay",
    "remote_access.relay_join",
    "provider_pool.import_host",
    "provider_pool.import_credential",
    "provider_pool.update",
    "provider_pool.remove",
    "provider_pool.poll_usage",
    "provider_pool.clear_cooldown",
    "webhooks.create",
    "webhooks.update",
    "webhooks.delete",
    "webhooks.rotate_secret",
    "webhooks.test_fire",
    "workspace_env.update_project",
    "workspace_env.provision_test",
    "workspace_env.reap_instance",
    "workspace_groups.set",
    "workspace_groups.provision_task_worktrees",
    "workspace_groups.cleanup_task_worktrees",
    "provider_pool.oauth_start",
    "provider_pool.oauth_submit_code",
    "provider_pool.pin_session_account",
    "provider_pool.bind_profile_account",
    "provider_pool.set_mode",
    "operator_chat.fork_session",
    "operator_chat.update_session",
    "quick_squad.launch",
    "quick_squad.presets_save",
    "quick_squad.presets_delete",
    "tasks.git_commit_push",
    "tasks.pr_create",
    "tasks.file_write",
    "proactive_delivery.apply_preset",
    "attention.acknowledge_stale",
    "tasks.attachment_upload",
    "tasks.attachment_delete",
    "tasks.archive",
    "tasks.unarchive",
    "browser.cookie_import_validate",
    "browser.cookie_import_save",
    "browser.cookie_import_clear",
    "browser.annotation_create",
    "browser.annotation_update",
    "browser.annotation_inject",
    "browser.cookie_import_chrome",
    "browser.embedded_tab_open",
    "browser.embedded_tab_close",
    "browser.intercept_set",
    "browser.intercept_remove",
    "browser.verify_run",
    "tasks.room_post",
    "digital_employees.playbooks_upsert",
    "digital_employees.playbooks_delete",
    "digital_employees.triggers_bind",
    "digital_employees.triggers_unbind",
    "digital_employees.watches_upsert",
    "digital_employees.watches_transition",
    "digital_employees.watches_poll",
    "digital_employees.trust_set",
    "digital_employees.trust_record_outcome",
    "digital_employees.apply_role_template",
    "digital_employees.scratchpad_tidy",
    "digital_employees.scratchpad_undo",
    "digital_employees.consolidate_managers",
    "digital_employees.split_to_backoffice",
    "digital_employees.blueprint_import",
    "digital_employees.blueprint_rollback",
    "inbound_bus.ingest",
    "inbound_bus.github_ingest",
    "learning_proposals.create",
    "learning_proposals.decide",
    "cross_review.presets_save",
    "cross_review.presets_delete",
    "employee_collab.send",
    "employee_collab.respond",
    "connector_vault.upsert",
    "connector_vault.delete",
    "ledger_heartbeat.run",
    "brainstorm.create",
    "brainstorm.run_round1",
    "brainstorm.run_critique",
    "brainstorm.ask",
    "brainstorm.synthesize",
    "brainstorm.export_erd",
    "brainstorm.convert_task",
    "prompt_diet.apply",
    "prompt_diet.rollback",
    "live_workers.start",
    "live_workers.send",
    "live_workers.stop",
    "live_workers.set_review",
    "contract_gates.policy_set",
    "contract_gates.preapproval_create",
    "contract_gates.preapproval_revoke",
    "contract_gates.package_submit",
    "contract_gates.evaluate_merge",
    "work_items.create",
    "work_items.update",
    "work_items.comment",
    "work_items.link",
    "work_items.set_status",
    "work_items.answer",
    "work_items.done",
    "work_items.cancel",
    "automations.create",
    "automations.update",
    "automations.delete",
    "automations.trigger",
    "automations.watch_pr",
    "eval_flywheel.export_task_case",
    "onboarding.settings_update",
    "onboarding.quick_create_bot",
    "onboarding.generate_soul_draft",
    "onboarding.apply_soul_draft",
    "onboarding.dismiss_soul_draft",
    "onboarding.dismiss_setup_card",
    "credential_broker.revoke_lease",
    "credential_broker.update_config",
    "execution_hosts.upsert",
    "execution_hosts.delete",
    "execution_hosts.reap_orphans",
    "bot_mail.settings_set",
    "bot_mail.send",
    "bot_mail.reply",
    "bot_mail.thread_close",
    "bot_rooms.settings_set",
    "bot_rooms.create",
    "bot_rooms.members_update",
    "bot_rooms.post",
    "bot_rooms.archive",
    "worktree_diff.comment_create",
    "worktree_diff.comment_update",
    "worktree_diff.comments_inject",
    "remote_worktree.port_forward_start",
    "remote_worktree.port_forward_stop",
})

# Strictly private LAN / CGNAT / ULA / link-local ranges allowed only when the operator
# explicitly enables ``allow_private_lan_http``. Loopback is handled separately; public IPs
# are never included here.
_PRIVATE_LAN_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def is_private_lan_ip(host: str | None) -> bool:
    """True strictly for private LAN / CGNAT / IPv6 ULA or link-local IP addresses.

    Excludes loopback (127.0.0.0/8, ::1), unspecified, multicast, link-local IPv4
    (169.254.0.0/16), hostnames, and all public IP addresses.
    """
    addr = ip_address(host)
    if addr is None or addr.is_loopback or addr.is_unspecified or addr.is_multicast:
        return False
    return any(addr in net for net in _PRIVATE_LAN_NETWORKS if addr.version == net.version)


DEVICE_TOKEN_HEADER = "x-looper-device-token"


def device_token(headers: Mapping[str, str]) -> str | None:
    """Return a ``looper_dev_`` device token from ``X-Looper-Device-Token`` or ``Authorization: Bearer``.

    Strictly accepts ``looper_dev_`` tokens only; never extracts operator or API-client credentials.
    """
    alt = (headers.get(DEVICE_TOKEN_HEADER) or "").strip()
    if alt and alt.startswith(DEVICE_TOKEN_PREFIX):
        return alt
    token = operator_auth.bearer(headers)
    if token and token.startswith(DEVICE_TOKEN_PREFIX):
        return token
    return None


def is_device_bearer(headers: Mapping[str, str]) -> bool:
    """True when request headers present a ``looper_dev_`` device token."""
    return device_token(headers) is not None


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


def mobile_transport_rejection_reason(
    headers: Mapping[str, str],
    *,
    peer_host: str | None,
    is_tls: bool = False,
    allow_private_lan_http: bool = False,
) -> str | None:
    """Return ``None`` when the transport is allowed for mobile auth, else a structured log reason.

    Allowed:
    - Native TLS directly on ``looper serve`` (``is_tls=True``).
    - Direct loopback peer (e.g. local dev / iOS Simulator) with no proxy headers.
    - Loopback peer behind a local reverse proxy or built-in RelayClient whose forwarded
      protocol is ``https``.
    - Direct private LAN peer (RFC1918 / CGNAT / IPv6 ULA / link-local, no proxy headers)
      only when ``allow_private_lan_http=True``.

    Rejected (client receives HTTP 403 ``https_required``):
    - Proxied loopback request whose forwarded protocol is missing or not ``https``.
    - Plaintext private LAN peer when ``allow_private_lan_http=False`` or proxy headers are present.
    - Any plaintext public IP or unknown peer.
    """
    if is_tls:
        return None
    if peer_host is None:
        return "https_required"
    proxied = any(name in headers for name in operator_auth.PROXY_HEADERS)
    if is_loopback(peer_host):
        if not proxied:
            return None
        return None if _forwarded_proto(headers) == "https" else "https_required"
    if is_private_lan_ip(peer_host):
        if allow_private_lan_http and not proxied:
            return None
        return "private_lan_http_disabled" if (not proxied and not allow_private_lan_http) else "https_required"
    return "public_plaintext_denied"


def is_mobile_transport_allowed(
    headers: Mapping[str, str],
    *,
    peer_host: str | None,
    is_tls: bool = False,
    allow_private_lan_http: bool = False,
) -> bool:
    """Enforce the transport security gate for mobile device tokens and pairing exchange."""
    return (
        mobile_transport_rejection_reason(
            headers,
            peer_host=peer_host,
            is_tls=is_tls,
            allow_private_lan_http=allow_private_lan_http,
        )
        is None
    )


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
