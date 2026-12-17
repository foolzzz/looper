"""Database storage helpers for Inter-Employee Collab, Connector Vault & Heartbeat (migration 2730).

Pure DB layer (never imports the agents package). Persists typed collaboration
requests, host-managed encrypted connector credentials (stripping ciphertext
from public projections by default), and Work-Ledger heartbeat patrol runs.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from .connection import get_pool

VALID_COLLAB_KINDS = frozenset({"question", "handoff", "status"})
VALID_CALLER_TIERS = frozenset({"operator", "manager", "planner", "worker"})
VALID_COLLAB_STATES = frozenset({"open", "answered", "accepted", "rejected", "logged"})
VALID_ACTION_POLICIES = frozenset({"allow", "ask", "off"})
VALID_HEARTBEAT_OUTCOMES = frozenset({"HEARTBEAT_OK", "ESCALATED"})

_COLLAB_COLUMNS = (
    "collab_id, from_manager_id, to_manager_id, collab_kind, caller_tier, "
    "hop_depth, subject, payload_json, effective_capabilities_json, state, "
    "response_text, created_at, updated_at"
)
_CREDENTIAL_PUBLIC_COLUMNS = (
    "credential_id, connector_kind, display_name, secret_digest, secret_hint, "
    "allowed_managers_json, action_policy, rotated_at, created_at"
)
_CREDENTIAL_SECRET_COLUMNS = (
    "credential_id, connector_kind, display_name, secret_digest, secret_ciphertext, "
    "secret_hint, allowed_managers_json, action_policy, rotated_at, created_at"
)
_HEARTBEAT_COLUMNS = (
    "run_id, manager_id, checked_at, due_count, escalated_count, outcome, details_json"
)


def _decode_json(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return default
    return value


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _collab_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    data = dict(row)
    payload = _decode_json(data.pop("payload_json", None), {})
    caps = _decode_json(data.pop("effective_capabilities_json", None), [])
    data["payload"] = payload if isinstance(payload, dict) else {}
    data["effective_capabilities"] = [str(item) for item in caps] if isinstance(caps, list) else []
    data["hop_depth"] = int(data.get("hop_depth", 0))
    data["response_text"] = str(data.get("response_text") or "")
    data["created_at"] = _iso(data.get("created_at"))
    data["updated_at"] = _iso(data.get("updated_at"))
    return data


def _credential_dict(row: Mapping[str, Any], *, include_secret: bool = False) -> dict[str, Any]:
    data = dict(row)
    if not include_secret:
        data.pop("secret_ciphertext", None)
    managers = _decode_json(data.pop("allowed_managers_json", None), [])
    data["allowed_managers"] = [str(item) for item in managers] if isinstance(managers, list) else []
    data["rotated_at"] = _iso(data.get("rotated_at"))
    data["created_at"] = _iso(data.get("created_at"))
    return data


def _heartbeat_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    data = dict(row)
    details = _decode_json(data.pop("details_json", None), {})
    data["details"] = details if isinstance(details, dict) else {}
    data["due_count"] = int(data.get("due_count", 0))
    data["escalated_count"] = int(data.get("escalated_count", 0))
    data["checked_at"] = _iso(data.get("checked_at"))
    return data


# --- Inter-Employee Collaboration Requests ---


async def create_collab_request(
    *,
    from_manager_id: str,
    to_manager_id: str,
    collab_kind: str,
    caller_tier: str,
    subject: str,
    hop_depth: int = 0,
    payload: Mapping[str, Any] | None = None,
    effective_capabilities: Sequence[str] = (),
    state: str = "open",
    response_text: str = "",
    collab_id: str | None = None,
    pool=None,
) -> dict[str, Any]:
    if collab_kind not in VALID_COLLAB_KINDS:
        raise ValueError(f"unsupported collab_kind: {collab_kind!r}")
    if caller_tier not in VALID_CALLER_TIERS:
        raise ValueError(f"unsupported caller_tier: {caller_tier!r}")
    if state not in VALID_COLLAB_STATES:
        raise ValueError(f"unsupported collab state: {state!r}")
    if type(hop_depth) is not int or hop_depth < 0:
        raise ValueError("hop_depth must be a non-negative integer")
    pool = pool or get_pool()
    cid = (collab_id or "").strip() or f"col-{uuid.uuid4().hex[:12]}"
    payload_json = json.dumps(dict(payload or {}), ensure_ascii=False)
    caps_json = json.dumps([str(c).strip() for c in effective_capabilities if str(c).strip()], ensure_ascii=False)
    row = await pool.fetchrow(
        f"""
        INSERT INTO employee_collab_requests (
            collab_id, from_manager_id, to_manager_id, collab_kind, caller_tier,
            hop_depth, subject, payload_json, effective_capabilities_json, state,
            response_text
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9::jsonb, $10, $11)
        RETURNING {_COLLAB_COLUMNS}
        """,
        cid,
        from_manager_id,
        to_manager_id,
        collab_kind,
        caller_tier,
        hop_depth,
        subject,
        payload_json,
        caps_json,
        state,
        response_text,
    )
    return _collab_dict(row)


async def get_collab_request(
    collab_id: str,
    *,
    pool=None,
) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"SELECT {_COLLAB_COLUMNS} FROM employee_collab_requests WHERE collab_id = $1",
        collab_id,
    )
    return _collab_dict(row) if row is not None else None


async def list_collab_requests(
    manager_id: str | None = None,
    *,
    from_manager_id: str | None = None,
    to_manager_id: str | None = None,
    collab_kind: str | None = None,
    state: str | None = None,
    limit: int = 50,
    pool=None,
) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    clauses: list[str] = []
    params: list[Any] = []
    if manager_id is not None:
        params.append(manager_id)
        clauses.append(f"(from_manager_id = ${len(params)} OR to_manager_id = ${len(params)})")
    if from_manager_id is not None:
        params.append(from_manager_id)
        clauses.append(f"from_manager_id = ${len(params)}")
    if to_manager_id is not None:
        params.append(to_manager_id)
        clauses.append(f"to_manager_id = ${len(params)}")
    if collab_kind is not None:
        if collab_kind not in VALID_COLLAB_KINDS:
            raise ValueError(f"unsupported collab_kind: {collab_kind!r}")
        params.append(collab_kind)
        clauses.append(f"collab_kind = ${len(params)}")
    if state is not None:
        if state not in VALID_COLLAB_STATES:
            raise ValueError(f"unsupported collab state: {state!r}")
        params.append(state)
        clauses.append(f"state = ${len(params)}")
    bounded_limit = max(1, min(int(limit), 200))
    params.append(bounded_limit)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = await pool.fetch(
        f"SELECT {_COLLAB_COLUMNS} FROM employee_collab_requests {where} "
        f"ORDER BY created_at DESC, collab_id ASC LIMIT ${len(params)}",
        *params,
    )
    return [_collab_dict(row) for row in rows]


async def update_collab_response(
    collab_id: str,
    *,
    state: str,
    response_text: str = "",
    pool=None,
) -> dict[str, Any] | None:
    if state not in VALID_COLLAB_STATES:
        raise ValueError(f"unsupported collab state: {state!r}")
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"""
        UPDATE employee_collab_requests
        SET state = $2, response_text = $3, updated_at = now()
        WHERE collab_id = $1
        RETURNING {_COLLAB_COLUMNS}
        """,
        collab_id,
        state,
        response_text,
    )
    return _collab_dict(row) if row is not None else None


async def update_collab_resolution(
    collab_id: str,
    *,
    state: str,
    response_text: str = "",
    payload_patch: Mapping[str, Any] | None = None,
    pool=None,
) -> dict[str, Any] | None:
    """Update collaboration state, response summary and merge structured metadata into ``payload_json``."""
    if state not in VALID_COLLAB_STATES:
        raise ValueError(f"unsupported collab state: {state!r}")
    pool = pool or get_pool()
    patch_json = json.dumps(dict(payload_patch or {}), ensure_ascii=False)
    row = await pool.fetchrow(
        f"""
        UPDATE employee_collab_requests
        SET state = $2,
            response_text = $3,
            payload_json = COALESCE(payload_json, '{{}}'::jsonb) || $4::jsonb,
            updated_at = now()
        WHERE collab_id = $1
        RETURNING {_COLLAB_COLUMNS}
        """,
        collab_id,
        state,
        response_text,
        patch_json,
    )
    return _collab_dict(row) if row is not None else None


# --- Host-Managed Connector Credential Vault ---


async def upsert_connector_credential(
    *,
    connector_kind: str,
    display_name: str,
    secret_digest: str,
    secret_ciphertext: str,
    secret_hint: str,
    allowed_managers: Sequence[str] = (),
    action_policy: str = "ask",
    credential_id: str | None = None,
    pool=None,
) -> dict[str, Any]:
    """Insert or rotate a host connector credential, returning ONLY public metadata."""
    if action_policy not in VALID_ACTION_POLICIES:
        raise ValueError(f"unsupported action_policy: {action_policy!r}")
    pool = pool or get_pool()
    cid = (credential_id or "").strip() or f"cred-{uuid.uuid4().hex[:12]}"
    managers_json = json.dumps(
        sorted({str(m).strip() for m in allowed_managers if str(m).strip()}),
        ensure_ascii=False,
    )
    row = await pool.fetchrow(
        f"""
        INSERT INTO host_connector_credentials (
            credential_id, connector_kind, display_name, secret_digest,
            secret_ciphertext, secret_hint, allowed_managers_json, action_policy
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8)
        ON CONFLICT (credential_id) DO UPDATE SET
            connector_kind = EXCLUDED.connector_kind,
            display_name = EXCLUDED.display_name,
            secret_digest = EXCLUDED.secret_digest,
            secret_ciphertext = EXCLUDED.secret_ciphertext,
            secret_hint = EXCLUDED.secret_hint,
            allowed_managers_json = EXCLUDED.allowed_managers_json,
            action_policy = EXCLUDED.action_policy,
            rotated_at = now()
        RETURNING {_CREDENTIAL_PUBLIC_COLUMNS}
        """,
        cid,
        connector_kind,
        display_name,
        secret_digest,
        secret_ciphertext,
        secret_hint,
        managers_json,
        action_policy,
    )
    return _credential_dict(row, include_secret=False)


async def get_connector_credential(
    credential_id: str,
    *,
    include_secret: bool = False,
    pool=None,
) -> dict[str, Any] | None:
    pool = pool or get_pool()
    cols = _CREDENTIAL_SECRET_COLUMNS if include_secret else _CREDENTIAL_PUBLIC_COLUMNS
    row = await pool.fetchrow(
        f"SELECT {cols} FROM host_connector_credentials WHERE credential_id = $1",
        credential_id,
    )
    return _credential_dict(row, include_secret=include_secret) if row is not None else None


async def list_connector_credentials(
    *,
    connector_kind: str | None = None,
    manager_id: str | None = None,
    limit: int = 100,
    pool=None,
) -> list[dict[str, Any]]:
    """List connector credential metadata (never selects or returns ciphertext)."""
    pool = pool or get_pool()
    clauses: list[str] = []
    params: list[Any] = []
    if connector_kind is not None:
        params.append(connector_kind)
        clauses.append(f"connector_kind = ${len(params)}")
    if manager_id is not None:
        params.append(json.dumps([manager_id], ensure_ascii=False))
        clauses.append(f"allowed_managers_json @> ${len(params)}::jsonb")
    bounded_limit = max(1, min(int(limit), 200))
    params.append(bounded_limit)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = await pool.fetch(
        f"SELECT {_CREDENTIAL_PUBLIC_COLUMNS} FROM host_connector_credentials {where} "
        f"ORDER BY rotated_at DESC, credential_id ASC LIMIT ${len(params)}",
        *params,
    )
    return [_credential_dict(row, include_secret=False) for row in rows]


async def delete_connector_credential(
    credential_id: str,
    *,
    pool=None,
) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"DELETE FROM host_connector_credentials WHERE credential_id = $1 "
        f"RETURNING {_CREDENTIAL_PUBLIC_COLUMNS}",
        credential_id,
    )
    return _credential_dict(row, include_secret=False) if row is not None else None


# --- Work-Ledger Heartbeat Runs ---


async def record_ledger_heartbeat_run(
    *,
    manager_id: str | None = None,
    checked_at: datetime | None = None,
    due_count: int = 0,
    escalated_count: int = 0,
    outcome: str = "HEARTBEAT_OK",
    details: Mapping[str, Any] | None = None,
    run_id: str | None = None,
    pool=None,
) -> dict[str, Any]:
    if outcome not in VALID_HEARTBEAT_OUTCOMES:
        raise ValueError(f"unsupported heartbeat outcome: {outcome!r}")
    pool = pool or get_pool()
    rid = (run_id or "").strip() or f"hb-{uuid.uuid4().hex[:12]}"
    details_json = json.dumps(dict(details or {}), ensure_ascii=False)
    if checked_at is not None:
        row = await pool.fetchrow(
            f"""
            INSERT INTO ledger_heartbeat_runs (
                run_id, manager_id, checked_at, due_count, escalated_count,
                outcome, details_json
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb)
            RETURNING {_HEARTBEAT_COLUMNS}
            """,
            rid,
            manager_id,
            checked_at,
            max(0, int(due_count)),
            max(0, int(escalated_count)),
            outcome,
            details_json,
        )
    else:
        row = await pool.fetchrow(
            f"""
            INSERT INTO ledger_heartbeat_runs (
                run_id, manager_id, due_count, escalated_count, outcome, details_json
            )
            VALUES ($1, $2, $3, $4, $5, $6::jsonb)
            RETURNING {_HEARTBEAT_COLUMNS}
            """,
            rid,
            manager_id,
            max(0, int(due_count)),
            max(0, int(escalated_count)),
            outcome,
            details_json,
        )
    return _heartbeat_dict(row)


async def list_ledger_heartbeat_runs(
    manager_id: str | None = None,
    *,
    outcome: str | None = None,
    limit: int = 50,
    pool=None,
) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    clauses: list[str] = []
    params: list[Any] = []
    if manager_id is not None:
        params.append(manager_id)
        clauses.append(f"(manager_id = ${len(params)} OR manager_id IS NULL)")
    if outcome is not None:
        if outcome not in VALID_HEARTBEAT_OUTCOMES:
            raise ValueError(f"unsupported heartbeat outcome: {outcome!r}")
        params.append(outcome)
        clauses.append(f"outcome = ${len(params)}")
    bounded_limit = max(1, min(int(limit), 200))
    params.append(bounded_limit)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = await pool.fetch(
        f"SELECT {_HEARTBEAT_COLUMNS} FROM ledger_heartbeat_runs {where} "
        f"ORDER BY checked_at DESC, run_id ASC LIMIT ${len(params)}",
        *params,
    )
    return [_heartbeat_dict(row) for row in rows]
