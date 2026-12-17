"""Operator-only remote access management: direct LAN/TLS access and optional Relay tunnel."""

from __future__ import annotations

from typing import Any

import httpx

from ...relay.client import RelayEnrollError
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _STR, _array, _object, _summary
from ..ops import ErrorCode, OpError
from ..ops.service import _plain
from ..remote_access import RemoteAccessController

ENDPOINT_SCHEMA = _object(
    {
        "url": _STR,
        "kind": {"type": "string", "enum": ["direct_lan", "direct_public", "relay"]},
        "tls_pinned": _BOOL,
    },
    closed=True,
)

DIRECT_STATUS = _object(
    {
        "listen_host": _STR,
        "listen_port": _INT,
        "tls_mode": {"type": "string", "enum": ["off", "custom", "self_signed"]},
        "cert_sha256": _NULL_STR,
        "allow_private_lan_http": _BOOL,
        "public_url": _STR,
        "bonjour_enabled": _BOOL,
        "bonjour_active": _BOOL,
        "loopback_only": _BOOL,
        "advertised_urls": _array(_STR),
    },
    closed=True,
)

RELAY_STATUS = _object(
    {
        "enabled": _BOOL,
        "state": {
            "type": "string",
            "enum": ["disabled", "stopped", "connecting", "connected", "reconnecting", "auth_failed"],
        },
        "url": _STR,
        "slug": _STR,
        "public_url": _STR,
        "transport": {"type": "string", "enum": ["auto", "ws", "https"]},
        "active_transport": {"type": ["string", "null"], "enum": ["ws", "https", None]},
        "has_token": _BOOL,
        "has_extra_headers": _BOOL,
        "connected_since": _NULL_STR,
        "active_streams": _INT,
        "reconnect_count": _INT,
        "last_error": _NULL_STR,
    },
    closed=True,
)

EXTRA_HEADERS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": {"type": "string", "maxLength": 4096},
    "maxProperties": 32,
}

REMOTE_ACCESS_STATUS = _object(
    {
        "direct": DIRECT_STATUS,
        "relay": RELAY_STATUS,
        "recommended_endpoints": _array(ENDPOINT_SCHEMA),
    },
    closed=True,
)

RESULTS: dict[str, dict[str, Any]] = {}

OPERATIONS = (
    Operation(
        "remote_access.status",
        "POST",
        "/api/v1/remote_access/status",
        _summary(
            "Return direct access listener, TLS fingerprint, optional Relay tunnel state, and recommended endpoints."
        ),
        "Return direct access listener, TLS fingerprint, optional Relay tunnel state, and recommended endpoints. "
        "Operator only; never returns Relay tokens or private TLS keys.",
        _object({}, closed=True),
        REMOTE_ACCESS_STATUS,
        risk="read",
        operator_only=True,
    ),
    Operation(
        "remote_access.configure_direct",
        "POST",
        "/api/v1/remote_access/configure_direct",
        _summary(
            "Update direct access settings: private LAN HTTP switch, custom public URL, and Bonjour advertising."
        ),
        "Update direct access settings: private LAN HTTP switch, custom public URL, and Bonjour advertising. "
        "Operator only; persists non-secret config to <runtime_root>/remote-access.json.",
        _object(
            {
                "allow_private_lan_http": _BOOL,
                "public_url": {"type": "string", "maxLength": 512},
                "bonjour_enabled": _BOOL,
            },
            [],
            closed=True,
        ),
        REMOTE_ACCESS_STATUS,
        risk="write",
        operator_only=True,
    ),
    Operation(
        "remote_access.configure_relay",
        "POST",
        "/api/v1/remote_access/configure_relay",
        _summary(
            "Enable, disable, or reconfigure the optional outbound Relay tunnel and save its 0600 bearer token."
        ),
        "Enable, disable, or reconfigure the optional outbound Relay tunnel and save its 0600 bearer token. "
        "Operator only; hot-reconnects or stops RelayClient without restarting looper serve.",
        _object(
            {
                "enabled": _BOOL,
                "url": {"type": "string", "maxLength": 512},
                "slug": {"type": "string", "maxLength": 64},
                "token": {"type": "string", "maxLength": 256},
                "public_url": {"type": "string", "maxLength": 512},
                "transport": {"type": "string", "enum": ["auto", "ws", "https"]},
                "extra_headers": EXTRA_HEADERS_SCHEMA,
            },
            [],
            closed=True,
        ),
        REMOTE_ACCESS_STATUS,
        risk="write",
        operator_only=True,
        credential_write=True,
    ),
    Operation(
        "remote_access.relay_join",
        "POST",
        "/api/v1/remote_access/relay_join",
        _summary(
            "Self-enroll this host with a Relay node using a join secret, save the 0600 token, and start the tunnel."
        ),
        "Self-enroll this host with a Relay node using a join secret, save the 0600 token, and start the tunnel. "
        "Operator only; calls POST /v1/enroll on the Relay node and starts RelayClient immediately.",
        _object(
            {
                "relay_url": {"type": "string", "minLength": 1, "maxLength": 512},
                "slug": {"type": "string", "minLength": 1, "maxLength": 64},
                "join_secret": {"type": "string", "minLength": 1, "maxLength": 256},
                "transport": {"type": "string", "enum": ["auto", "ws", "https"]},
                "extra_headers": EXTRA_HEADERS_SCHEMA,
            },
            ["relay_url", "slug", "join_secret"],
            closed=True,
        ),
        REMOTE_ACCESS_STATUS,
        risk="write",
        operator_only=True,
        credential_write=True,
    ),
)


def _controller(server: Any) -> RemoteAccessController:
    ctrl = getattr(server, "_remote_access", None) if server is not None else None
    if ctrl is None:
        raise OpError(ErrorCode.UNAVAILABLE, "remote access controller is not available")
    return ctrl


def _map_enroll_error(exc: RelayEnrollError) -> OpError:
    status_map = {
        400: ErrorCode.INVALID,
        401: ErrorCode.UNAUTHORIZED,
        403: ErrorCode.FORBIDDEN,
        409: ErrorCode.CONFLICT,
        429: ErrorCode.RATE_LIMITED,
    }
    code = status_map.get(exc.status_code, ErrorCode.UNAVAILABLE)
    return OpError(code, str(exc))


async def run(server: Any, operation: Operation, arguments: dict[str, Any], principal: Any, headers: Any) -> dict[str, Any]:
    op_id = operation.operation_id
    ctrl = _controller(server)

    if op_id == "remote_access.status":
        return _plain(ctrl.status_snapshot())

    if op_id == "remote_access.configure_direct":
        try:
            result = await ctrl.configure_direct(
                allow_private_lan_http=arguments.get("allow_private_lan_http"),
                public_url=arguments.get("public_url"),
                bonjour_enabled=arguments.get("bonjour_enabled"),
            )
        except ValueError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None
        return _plain(result)

    if op_id == "remote_access.configure_relay":
        try:
            result = await ctrl.configure_relay(
                enabled=arguments.get("enabled"),
                url=arguments.get("url"),
                slug=arguments.get("slug"),
                token=arguments.get("token"),
                public_url=arguments.get("public_url"),
                transport=arguments.get("transport"),
                extra_headers=arguments.get("extra_headers"),
            )
        except ValueError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None
        return _plain(result)

    if op_id == "remote_access.relay_join":
        try:
            result = await ctrl.relay_join(
                relay_url=arguments["relay_url"],
                slug=arguments["slug"],
                join_secret=arguments["join_secret"],
                transport=arguments.get("transport"),
                extra_headers=arguments.get("extra_headers"),
            )
        except ValueError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None
        except RelayEnrollError as exc:
            raise _map_enroll_error(exc) from None
        except httpx.HTTPError as exc:
            raise OpError(ErrorCode.UNAVAILABLE, f"cannot reach relay node: {exc}") from None
        return _plain(result)

    raise OpError(ErrorCode.NOT_FOUND, f"unknown operation {op_id}")
