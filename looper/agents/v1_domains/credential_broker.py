"""Operator-only Host Credential Broker API (``/api/v1/credential_broker/*``).

All endpoints are ``operator_only=True`` and NEVER return raw API keys, OAuth
tokens, session tokens, or token hashes.
"""

from __future__ import annotations

from pathlib import Path

from .. import credential_broker
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _array, _object, _BOOL, _INT, _NULL_STR, _STR
from ..ops import ErrorCode, PublicOpError
from ...db import credential_broker as db_broker

_LISTEN_MODE = {"type": "string", "enum": ["both", "uds", "loopback"]}
_LEASE_STATE = {"type": "string", "enum": ["active", "revoked", "expired"]}
_AUDIENCE = {"type": "string", "enum": ["local", "sandbox", "remote_tunnel"]}
_AUDIT_SUMMARY = {"type": "object", "additionalProperties": _INT}

BROKER_CONFIG = _object(
    {
        "enabled": _BOOL,
        "default_ttl_seconds": _INT,
        "listen_mode": _LISTEN_MODE,
    },
    closed=True,
)

BROKER_LEASE = _object(
    {
        "lease_id": _STR,
        "run_id": _STR,
        "session_key": _STR,
        "provider_id": _STR,
        "account_id": _NULL_STR,
        "runtime_type": _STR,
        "audience": _AUDIENCE,
        "host_id": _NULL_STR,
        "allowed_upstream_host": _STR,
        "state": _LEASE_STATE,
        "request_count": _INT,
        "issued_at": _NULL_STR,
        "last_used_at": _NULL_STR,
        "expires_at": _NULL_STR,
        "revoked_at": _NULL_STR,
        "revoke_reason": _STR,
    },
    closed=True,
)

BROKER_STATUS = _object(
    {
        "config": BROKER_CONFIG,
        "running": _BOOL,
        "loopback_url": _NULL_STR,
        "uds_path": _NULL_STR,
        "active_leases": _INT,
        "recent_audit_24h": _AUDIT_SUMMARY,
    },
    closed=True,
)

SCHEMAS = {
    "CredentialBrokerConfig": BROKER_CONFIG,
    "CredentialBrokerLease": BROKER_LEASE,
    "CredentialBrokerStatus": BROKER_STATUS,
}
RESULTS: dict[str, dict] = {}


def _public_lease(row: dict) -> dict:
    """Strip internal fields (such as ``token_sha256``) before returning to callers."""
    return {
        "lease_id": row["lease_id"],
        "run_id": row["run_id"],
        "session_key": row.get("session_key", ""),
        "provider_id": row["provider_id"],
        "account_id": row.get("account_id"),
        "runtime_type": row["runtime_type"],
        "audience": row.get("audience", "local"),
        "host_id": row.get("host_id"),
        "allowed_upstream_host": row["allowed_upstream_host"],
        "state": row["state"],
        "request_count": int(row.get("request_count", 0)),
        "issued_at": row.get("issued_at"),
        "last_used_at": row.get("last_used_at"),
        "expires_at": row.get("expires_at"),
        "revoked_at": row.get("revoked_at"),
        "revoke_reason": row.get("revoke_reason", ""),
    }


def _op(action, summary, request, result, *, risk="write", level=ActionLevel.INSIDE):
    return Operation(
        "credential_broker." + action,
        "POST",
        "/api/v1/credential_broker/" + action,
        summary,
        summary,
        request,
        result,
        risk=risk,
        operator_only=True,
        level=level,
    )


OPERATIONS = (
    _op(
        "status",
        "Get Host Credential Broker runtime status, configuration, active lease count, and 24h audit summary; operator only.",
        _object({}, [], closed=True),
        BROKER_STATUS,
        risk="read",
        level=ActionLevel.INSIDE,
    ),
    _op(
        "list_leases",
        "List active or recent Host Credential Broker leases without exposing tokens or secrets; operator only.",
        _object(
            {
                "state": _LEASE_STATE,
                "run_id": _STR,
                "provider_id": _STR,
                "limit": _INT,
                "offset": _INT,
            },
            [],
            closed=True,
        ),
        _object({"leases": _array(BROKER_LEASE)}, closed=True),
        risk="read",
        level=ActionLevel.INSIDE,
    ),
    _op(
        "revoke_lease",
        "Immediately revoke a Host Credential Broker lease by lease_id or all leases for a run_id; operator only.",
        _object(
            {
                "lease_id": _STR,
                "run_id": _STR,
                "reason": _STR,
            },
            [],
            closed=True,
        ),
        _object({"revoked_count": _INT, "leases": _array(BROKER_LEASE)}, closed=True),
        risk="write",
        level=ActionLevel.MACHINE,
    ),
    _op(
        "update_config",
        "Update Host Credential Broker configuration (default-off toggle, TTL, listen mode); operator only.",
        _object(
            {
                "enabled": _BOOL,
                "default_ttl_seconds": _INT,
                "listen_mode": _LISTEN_MODE,
            },
            [],
            closed=True,
        ),
        _object({"config": BROKER_CONFIG}, closed=True),
        risk="write",
        level=ActionLevel.MACHINE,
    ),
)


async def run(server, operation, arguments, principal, headers):
    del principal, headers
    action = operation.operation_id.rsplit(".", 1)[1]
    runtime_root = getattr(server, "_runtime_root", None) or (Path.home() / ".looper")
    try:
        if action == "status":
            config = await db_broker.get_config()
            broker = credential_broker.get_global_broker()
            active_leases = await db_broker.count_active_leases()
            if broker is not None:
                active_leases = max(active_leases, broker.lease_store.active_count())
            recent_audit = await db_broker.summarize_recent_audit_events(hours=24)
            return {
                "config": config,
                "running": bool(broker and broker.running),
                "loopback_url": broker.loopback_url if broker is not None else None,
                "uds_path": str(broker.uds_path) if (broker is not None and broker.uds_path is not None) else None,
                "active_leases": active_leases,
                "recent_audit_24h": recent_audit,
            }

        if action == "list_leases":
            rows = await db_broker.list_leases(
                state=arguments.get("state"),
                run_id=arguments.get("run_id"),
                provider_id=arguments.get("provider_id"),
                limit=int(arguments.get("limit", 100)),
                offset=int(arguments.get("offset", 0)),
            )
            return {"leases": [_public_lease(row) for row in rows]}

        if action == "revoke_lease":
            lease_id = (arguments.get("lease_id") or "").strip()
            run_id = (arguments.get("run_id") or "").strip()
            reason = (arguments.get("reason") or "operator_revoked").strip()
            if not lease_id and not run_id:
                raise PublicOpError(ErrorCode.INVALID, "either lease_id or run_id is required")
            broker = credential_broker.get_global_broker()
            revoked_rows: list[dict] = []
            if lease_id:
                if broker is not None:
                    await broker.lease_store.revoke_lease(lease_id, reason=reason)
                row = await db_broker.revoke_lease(lease_id, reason=reason)
                if row is not None:
                    revoked_rows.append(_public_lease(row))
            else:
                if broker is not None:
                    await broker.lease_store.revoke_run(run_id, reason=reason)
                rows = await db_broker.revoke_run_leases(run_id, reason=reason)
                revoked_rows.extend(_public_lease(row) for row in rows)
            return {"revoked_count": len(revoked_rows), "leases": revoked_rows}

        if action == "update_config":
            config = await db_broker.update_config(
                enabled=arguments.get("enabled"),
                default_ttl_seconds=arguments.get("default_ttl_seconds"),
                listen_mode=arguments.get("listen_mode"),
            )
            await credential_broker.sync_global_broker(runtime_root, config=config)
            return {"config": config}
    except ValueError as exc:
        raise PublicOpError(ErrorCode.INVALID, str(exc)) from None

    raise PublicOpError(ErrorCode.NOT_FOUND, f"unknown credential_broker action: {action}")
