"""Operator-only mobile device pairing, management, and direct APNs push configuration."""

from __future__ import annotations

import socket
import urllib.parse
from typing import Any

from ...db import mobile_devices as db_mobile_devices
from .. import direct_tls, ios_udid, mobile_push, request_guard
from ..api_v1 import Operation, STATUS, _BOOL, _INT, _NULL_STR, _STR, _array, _object, _summary
from ..ops import ErrorCode, OpError
from ..ops.service import _plain
from ..projects import RequestError
from .remote_access import ENDPOINT_SCHEMA

_NULL_INT = {"type": ["integer", "null"]}

_SCOPE_SCHEMA = {"type": "string", "enum": ["full", "read_only"]}
_ENV_SCHEMA = {"type": "string", "enum": ["production", "sandbox"]}
_PAIR_MODE_SCHEMA = {"type": "string", "enum": ["both", "direct", "relay"]}

MOBILE_DEVICE = _object(
    {
        "device_id": _STR,
        "name": _STR,
        "platform": {"type": "string", "enum": ["ios", "android"]},
        "os_version": _STR,
        "app_version": _STR,
        "scope": _SCOPE_SCHEMA,
        "token_prefix": _STR,
        "push_provider": {"type": "string", "enum": ["apns", "apns_sandbox", "fcm", "none"]},
        "has_push_token": _BOOL,
        "live_activity_count": _INT,
        "last_seen_at": _NULL_STR,
        "last_ip_hint": _STR,
        "created_at": _STR,
        "revoked_at": _NULL_STR,
        "active": _BOOL,
    },
    closed=True,
)

PUSH_STATUS = _object(
    {
        "enabled": _BOOL,
        "configured": _BOOL,
        "team_id": _STR,
        "key_id": _STR,
        "bundle_id": _STR,
        "p8_key_path": _STR,
        "p8_key_valid": _BOOL,
        "p8_key_error": _STR,
        "h2_available": _BOOL,
        "environment": _ENV_SCHEMA,
        "events": _object(dict.fromkeys(mobile_push.CONFIGURABLE_EVENTS, _BOOL), closed=True),
        "cooldown_seconds": _INT,
        "stats_24h": _object({"sent": _INT, "failed": _INT, "skipped": _INT}, closed=True),
        "active_push_devices": _INT,
    },
    closed=True,
)

PUSH_TEST_ITEM = _object(
    {
        "device_id": _STR,
        "status": {"type": "string", "enum": ["sent", "failed", "skipped"]},
        "apns_status": _NULL_INT,
        "error_code": _STR,
        "token_cleared": _BOOL,
    },
    closed=True,
)

RESULTS: dict[str, dict[str, Any]] = {}

OPERATIONS = (
    Operation(
        "mobile_devices.pair_create",
        "POST",
        "/api/v1/mobile_devices/pair_create",
        _summary(
            "Create a short-lived one-time mobile pairing code and looper://pair URI. "
            "Operator only; the plaintext pairing code is returned once and stored only as SHA-256."
        ),
        "Create a short-lived one-time mobile pairing code and looper://pair URI. "
        "Operator only; the plaintext pairing code is returned once and stored only as SHA-256.",
        _object(
            {
                "label": {"type": "string", "maxLength": 80},
                "scope": _SCOPE_SCHEMA,
                "public_url": {"type": "string", "maxLength": 512},
                "mode": _PAIR_MODE_SCHEMA,
                "ttl_seconds": {
                    "type": "integer",
                    "minimum": db_mobile_devices.MIN_PAIRING_TTL_SECONDS,
                    "maximum": db_mobile_devices.MAX_PAIRING_TTL_SECONDS,
                },
            },
            [],
            closed=True,
        ),
        _object(
            {
                "code": _STR,
                "pairing_uri": _STR,
                "server_url": _STR,
                "server_name": _STR,
                "scope": _SCOPE_SCHEMA,
                "label": _STR,
                "expires_at": _STR,
                "ttl_seconds": _INT,
                "endpoints": _array(ENDPOINT_SCHEMA),
                "cert_sha256": _NULL_STR,
                "loopback_only": _BOOL,
            },
            closed=True,
        ),
        risk="write",
        operator_only=True,
        credential_write=True,
    ),
    Operation(
        "mobile_devices.list",
        "POST",
        "/api/v1/mobile_devices/list",
        _summary(
            "List paired mobile devices. Optionally includes revoked devices without exposing token hashes or raw push tokens."
        ),
        "List paired mobile devices. Optionally includes revoked devices without exposing token hashes or raw push tokens.",
        _object({"include_revoked": _BOOL}, [], closed=True),
        _object({"devices": _array(MOBILE_DEVICE), "default_server_url": _STR}, closed=True),
        risk="read",
        operator_only=True,
    ),
    Operation(
        "mobile_devices.update",
        "POST",
        "/api/v1/mobile_devices/update",
        _summary(
            "Update a non-revoked mobile device's display name or scope (full / read_only). Operator only."
        ),
        "Update a non-revoked mobile device's display name or scope (full / read_only). Operator only.",
        _object(
            {
                "device_id": {"type": "string", "minLength": 1, "maxLength": 64},
                "name": {"type": "string", "minLength": 1, "maxLength": 80},
                "scope": _SCOPE_SCHEMA,
            },
            ["device_id"],
            closed=True,
        ),
        _object({"device": MOBILE_DEVICE}, closed=True),
        risk="write",
        operator_only=True,
    ),
    Operation(
        "mobile_devices.revoke",
        "POST",
        "/api/v1/mobile_devices/revoke",
        _summary(
            "Immediately revoke a paired mobile device token and disconnect any open SSE streams owned by it. Operator only."
        ),
        "Immediately revoke a paired mobile device token and disconnect any open SSE streams owned by it. Operator only.",
        _object({"device_id": {"type": "string", "minLength": 1, "maxLength": 64}}, ["device_id"], closed=True),
        _object({"revoked": _STR, "closed_streams": _INT}, closed=True),
        risk="write",
        operator_only=True,
        credential_write=True,
    ),
    Operation(
        "mobile_devices.test_push",
        "POST",
        "/api/v1/mobile_devices/test_push",
        _summary(
            "Trigger a safe test push notification (or dry-run check) to a paired mobile device or all active devices. Operator only."
        ),
        "Trigger a safe test push notification (or dry-run check) to a paired mobile device or all active devices. Operator only.",
        _object(
            {
                "device_id": {"type": "string", "minLength": 1, "maxLength": 64},
                "dry_run": _BOOL,
                "title": {"type": "string", "maxLength": 80},
                "body": {"type": "string", "maxLength": 160},
            },
            [],
            closed=True,
        ),
        _object(
            {
                "dry_run": _BOOL,
                "attempted": _INT,
                "sent": _INT,
                "failed": _INT,
                "skipped": _INT,
                "results": _array(PUSH_TEST_ITEM),
            },
            closed=True,
        ),
        risk="write",
        operator_only=True,
    ),
    Operation(
        "mobile_push.status",
        "POST",
        "/api/v1/mobile_push/status",
        _summary(
            "Return APNs direct push configuration health and 24-hour delivery counts. Never returns .p8 private key contents."
        ),
        "Return APNs direct push configuration health and 24-hour delivery counts. Never returns .p8 private key contents.",
        _object({}, closed=True),
        PUSH_STATUS,
        risk="read",
        operator_only=True,
    ),
    Operation(
        "mobile_push.configure",
        "POST",
        "/api/v1/mobile_push/configure",
        _summary(
            "Configure direct APNs HTTP/2 push settings. Sets Apple team_id, key_id, bundle_id, runtime-root .p8 key path, environment, and event switches. Operator only."
        ),
        "Configure direct APNs HTTP/2 push settings. Sets Apple team_id, key_id, bundle_id, runtime-root .p8 key path, environment, and event switches. Operator only.",
        _object(
            {
                "enabled": _BOOL,
                "team_id": {"type": "string", "maxLength": 16},
                "key_id": {"type": "string", "maxLength": 16},
                "bundle_id": {"type": "string", "maxLength": 128},
                "p8_key_path": {"type": "string", "maxLength": 512},
                "environment": _ENV_SCHEMA,
                "events": _object(dict.fromkeys(mobile_push.CONFIGURABLE_EVENTS, _BOOL), [], closed=True),
                "cooldown_seconds": {"type": "integer", "minimum": 0, "maximum": 86400},
            },
            [],
            closed=True,
        ),
        PUSH_STATUS,
        risk="write",
        operator_only=True,
        credential_write=True,
    ),
    Operation(
        "mobile_push.test",
        "POST",
        "/api/v1/mobile_push/test",
        _summary(
            "Send a test push notification (or dry-run check) to one or all active push-enabled mobile devices. Operator only."
        ),
        "Send a test push notification (or dry-run check) to one or all active push-enabled mobile devices. Operator only.",
        _object(
            {
                "device_id": {"type": "string", "minLength": 1, "maxLength": 64},
                "dry_run": _BOOL,
                "title": {"type": "string", "maxLength": 80},
                "body": {"type": "string", "maxLength": 160},
            },
            [],
            closed=True,
        ),
        _object(
            {
                "dry_run": _BOOL,
                "attempted": _INT,
                "sent": _INT,
                "failed": _INT,
                "skipped": _INT,
                "results": _array(PUSH_TEST_ITEM),
            },
            closed=True,
        ),
        risk="write",
        operator_only=True,
    ),
    Operation(
        "mobile_devices.udid_watch_create",
        "POST",
        "/api/v1/mobile_devices/udid_watch_create",
        _summary(
            "Create a 15-minute iOS UDID capture watch session and reachable /ios/udid help URL for QR scanning. Operator only."
        ),
        "Create a 15-minute iOS UDID capture watch session and reachable /ios/udid help URL for QR scanning. Operator only.",
        _object(
            {
                "public_url": {"type": "string", "maxLength": 512},
                "ttl_seconds": {"type": "integer", "minimum": 60, "maximum": 3600},
            },
            [],
            closed=True,
        ),
        _object(
            {
                "watch_id": _STR,
                "expires_at": _STR,
                "ttl_seconds": _INT,
                "help_url": _STR,
                "base_url": _STR,
                "loopback_only": _BOOL,
                "is_https": _BOOL,
                "endpoints": _array(ENDPOINT_SCHEMA),
            },
            closed=True,
        ),
        risk="write",
        operator_only=True,
    ),
    Operation(
        "mobile_devices.udid_watch_poll",
        "POST",
        "/api/v1/mobile_devices/udid_watch_poll",
        _summary("Poll an active iOS UDID watch session for a device UDID captured from /ios/udid. Operator only."),
        "Poll an active iOS UDID watch session for a device UDID captured from /ios/udid. Operator only.",
        _object(
            {"watch_id": {"type": "string", "minLength": 1, "maxLength": 96}},
            ["watch_id"],
            closed=True,
        ),
        _object(
            {
                "watch_id": _STR,
                "active": _BOOL,
                "expires_at": _NULL_STR,
                "captured": {
                    "type": ["object", "null"],
                    "properties": {
                        "udid": _STR,
                        "product": _STR,
                        "version": _STR,
                        "device_name": _STR,
                        "source": _STR,
                        "captured_at": _STR,
                        "synced_to_desktop": _BOOL,
                    },
                    "required": ["udid", "product", "version", "device_name", "source", "captured_at", "synced_to_desktop"],
                    "additionalProperties": False,
                },
            },
            closed=True,
        ),
        risk="read",
        operator_only=True,
    ),
    Operation(
        "mobile_devices.ios_usb_detect",
        "POST",
        "/api/v1/mobile_devices/ios_usb_detect",
        _summary("Detect USB-connected iOS devices on macOS and return canonical Apple UDIDs. Operator only."),
        "Detect USB-connected iOS devices on macOS and return canonical Apple UDIDs. Operator only.",
        _object({}, [], closed=True),
        _object(
            {
                "supported": _BOOL,
                "devices": _array(
                    _object(
                        {
                            "udid": _STR,
                            "name": _STR,
                            "os_version": _STR,
                            "model": _STR,
                            "source": _STR,
                        },
                        closed=True,
                    )
                ),
            },
            closed=True,
        ),
        risk="read",
        operator_only=True,
    ),
)


def _server_name(server: Any) -> str:
    if server is not None and getattr(server, "_public_host", None):
        return str(server._public_host)
    return socket.gethostname() or "looper"


def _default_server_url(server: Any, stored_public_url: str) -> str:
    if stored_public_url:
        return stored_public_url
    dashboard_url = getattr(server, "_dashboard_url", None) if server is not None else None
    if dashboard_url:
        return str(dashboard_url).rstrip("/")
    host = getattr(server, "_host", "127.0.0.1") if server is not None else "127.0.0.1"
    port = getattr(server, "_port", 8767) if server is not None else 8767
    return f"http://{host}:{port}"


def _validate_public_url(raw: str) -> str:
    url = raw.strip().rstrip("/")
    if not url:
        return ""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        raise OpError(ErrorCode.INVALID, "public_url must be a valid http:// or https:// URL")
    return url


async def run(server: Any, operation: Operation, arguments: dict[str, Any], principal: Any, headers: Any) -> dict[str, Any]:
    op_id = operation.operation_id
    runtime_root = getattr(server, "_runtime_root", None) if server is not None else None

    if op_id == "mobile_devices.pair_create":
        scope = arguments.get("scope", "full")
        label = arguments.get("label", "")
        mode = arguments.get("mode", "both")
        ttl = arguments.get("ttl_seconds", db_mobile_devices.DEFAULT_PAIRING_TTL_SECONDS)
        override_url = arguments.get("public_url")
        if override_url is not None:
            server_url = _validate_public_url(override_url)
            if server_url:
                await mobile_push.save_public_url(server_url)
        else:
            server_url = ""

        stored = await mobile_push.load_public_url()
        server_name = _server_name(server)
        remote_access = getattr(server, "_remote_access", None) if server is not None else None
        if remote_access is not None:
            if server_url:
                remote_access.register_allowed_public_url(server_url)
            if stored:
                remote_access.register_allowed_public_url(stored)

        # Pre-validate mode/endpoints before consuming a pairing code row in the DB.
        if remote_access is not None:
            try:
                preview = remote_access.build_pairing_uri(
                    "placeholder",
                    public_url=server_url or None,
                    mode=mode,
                    label=label,
                    server_name=server_name,
                    legacy_public_url=stored or None,
                )
            except ValueError as exc:
                raise OpError(ErrorCode.INVALID, str(exc)) from None
        else:
            if mode == "relay":
                raise OpError(ErrorCode.INVALID, "relay is not enabled or has no public URL")
            preview = None

        try:
            created = await db_mobile_devices.create_pairing_code(scope=scope, label=label, ttl_seconds=ttl)
        except db_mobile_devices.MobileDeviceError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None

        if remote_access is not None and preview is not None:
            built = remote_access.build_pairing_uri(
                created["code"],
                public_url=server_url or None,
                mode=mode,
                label=label,
                server_name=server_name,
                legacy_public_url=stored or None,
            )
            return _plain(
                {
                    "code": created["code"],
                    "pairing_uri": built["pairing_uri"],
                    "server_url": built["server_url"],
                    "server_name": built["server_name"],
                    "scope": created["scope"],
                    "label": created["label"],
                    "expires_at": created["expires_at"],
                    "ttl_seconds": created["ttl_seconds"],
                    "endpoints": built["endpoints"],
                    "cert_sha256": built["cert_sha256"],
                    "loopback_only": built["loopback_only"],
                }
            )

        if not server_url:
            server_url = _default_server_url(server, stored)
        query = urllib.parse.urlencode(
            {"url": server_url, "code": created["code"], "name": server_name},
            quote_via=urllib.parse.quote,
        )
        return _plain(
            {
                "code": created["code"],
                "pairing_uri": f"looper://pair?{query}",
                "server_url": server_url,
                "server_name": server_name,
                "scope": created["scope"],
                "label": created["label"],
                "expires_at": created["expires_at"],
                "ttl_seconds": created["ttl_seconds"],
                "endpoints": [{"url": server_url, "kind": "direct_public", "tls_pinned": False}],
                "cert_sha256": None,
                "loopback_only": request_guard.is_loopback(urllib.parse.urlsplit(server_url).hostname or ""),
            }
        )

    if op_id == "mobile_devices.list":
        include_revoked = arguments.get("include_revoked", True)
        devices = await db_mobile_devices.list_devices(include_revoked=include_revoked)
        stored = await mobile_push.load_public_url()
        return _plain(
            {
                "devices": devices,
                "default_server_url": _default_server_url(server, stored),
            }
        )

    if op_id == "mobile_devices.update":
        if "name" not in arguments and "scope" not in arguments:
            raise OpError(ErrorCode.INVALID, "provide at least one of name or scope")
        try:
            updated = await db_mobile_devices.update_device(
                arguments["device_id"],
                name=arguments.get("name"),
                scope=arguments.get("scope"),
            )
        except db_mobile_devices.MobileDeviceError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None
        if updated is None:
            raise OpError(ErrorCode.NOT_FOUND, "no active mobile device with that device_id")
        return _plain({"device": updated})

    if op_id == "mobile_devices.revoke":
        device_id = arguments["device_id"]
        if not await db_mobile_devices.revoke_device(device_id):
            raise RequestError(STATUS[ErrorCode.NOT_FOUND], "no active mobile device")
        closed = server.close_device_streams(device_id) if server is not None and hasattr(server, "close_device_streams") else 0
        return {"revoked": device_id, "closed_streams": closed}

    if op_id == "mobile_push.status":
        return _plain(await mobile_push.status(runtime_root=runtime_root))

    if op_id == "mobile_push.configure":
        try:
            result = await mobile_push.configure(arguments, runtime_root=runtime_root)
        except mobile_push.PushConfigError as exc:
            raise RequestError(STATUS[ErrorCode.INVALID], str(exc)) from None
        return _plain(result)

    if op_id in ("mobile_push.test", "mobile_devices.test_push"):
        result = await mobile_push.send_event(
            "test",
            "test",
            title=arguments.get("title") or "Looper Test Push",
            body=arguments.get("body") or "Direct APNs notification is working.",
            device_id=arguments.get("device_id"),
            dry_run=bool(arguments.get("dry_run", False)),
            runtime_root=runtime_root,
        )
        return _plain(result)

    if op_id == "mobile_devices.udid_watch_create":
        registry = getattr(server, "_ios_udid", None) if server is not None else None
        if registry is None:
            registry = ios_udid.IosUdidRegistry()
            if server is not None:
                server._ios_udid = registry
        override_raw = arguments.get("public_url")
        base_url = _validate_public_url(override_raw) if isinstance(override_raw, str) and override_raw.strip() else ""
        ttl = int(arguments.get("ttl_seconds", ios_udid.DEFAULT_WATCH_TTL_SECONDS))
        remote_access = getattr(server, "_remote_access", None) if server is not None else None
        endpoints: list[dict[str, Any]] = []
        if remote_access is not None:
            snapshot = remote_access.status_snapshot()
            endpoints = list(snapshot.get("recommended_endpoints") or [])
        if not base_url:
            non_loopback = [
                ep["url"]
                for ep in endpoints
                if isinstance(ep.get("url"), str)
                and not request_guard.is_loopback(urllib.parse.urlsplit(ep["url"]).hostname or "")
            ]
            https_preferred = [u for u in non_loopback if u.startswith("https://")]
            if https_preferred:
                base_url = https_preferred[0].rstrip("/")
            elif non_loopback:
                base_url = non_loopback[0].rstrip("/")
            else:
                stored = await mobile_push.load_public_url()
                if remote_access is not None and stored:
                    remote_access.register_allowed_public_url(stored)
                base_url = _default_server_url(server, stored).rstrip("/")
                parsed_default = urllib.parse.urlsplit(base_url)
                listen_host = str(getattr(server, "_host", "127.0.0.1") or "127.0.0.1") if server is not None else "127.0.0.1"
                listen_port = int(getattr(server, "_port", 8767) or 8767) if server is not None else 8767
                if request_guard.is_loopback(parsed_default.hostname or "") and not request_guard.is_loopback(listen_host):
                    lan_ips = direct_tls.discover_lan_ipv4_addresses()
                    if lan_ips:
                        scheme = "https" if getattr(server, "_ssl_context", None) is not None else "http"
                        base_url = f"{scheme}://{lan_ips[0]}:{listen_port}"
        if remote_access is not None and base_url:
            remote_access.register_allowed_public_url(base_url)
        watch = registry.create_watch(ttl_seconds=ttl)
        help_url = f"{base_url}/ios/udid?watch={urllib.parse.quote(watch['watch_id'], safe='')}"
        parsed_base = urllib.parse.urlsplit(base_url)
        return _plain(
            {
                "watch_id": watch["watch_id"],
                "expires_at": watch["expires_at"],
                "ttl_seconds": watch["ttl_seconds"],
                "help_url": help_url,
                "base_url": base_url,
                "loopback_only": request_guard.is_loopback(parsed_base.hostname or ""),
                "is_https": parsed_base.scheme == "https",
                "endpoints": endpoints,
            }
        )

    if op_id == "mobile_devices.udid_watch_poll":
        registry = getattr(server, "_ios_udid", None) if server is not None else None
        if registry is None:
            return _plain(
                {
                    "watch_id": str(arguments["watch_id"]),
                    "active": False,
                    "expires_at": None,
                    "captured": None,
                }
            )
        return _plain(registry.poll_watch(arguments["watch_id"]))

    if op_id == "mobile_devices.ios_usb_detect":
        return _plain(await ios_udid.detect_usb_ios_devices())

    raise OpError(ErrorCode.NOT_FOUND, f"unknown operation {op_id}")
