"""Database storage helpers for Event-Driven Webhook Gateway (Phase E2).

Pure DB layer (never imports ``looper.agents``). Persists webhook definitions,
rules, and delivery logs; signing secrets live strictly on local disk under
``<runtime_root>/.local/webhooks/``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from .connection import get_pool

VALID_TARGET_KINDS = frozenset({"manager", "task"})
VALID_DELIVERY_STATUSES = frozenset({"accepted", "folded", "filtered", "duplicate", "failed"})

_UNSET = object()

_WEBHOOK_COLUMNS = (
    "webhook_id, name, enabled, secret_hint, signature_header, "
    "where_rules, pick_paths, subject_from, target_kind, target_manager_id, "
    "target_project_id, prompt_template, created_at, updated_at"
)

_DELIVERY_COLUMNS = (
    "delivery_id, webhook_id, external_event_id, subject_key, "
    "status, target_ref, picked_payload, error, received_at"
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


def _webhook_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    data = dict(row)
    data["where_rules"] = list(_decode_json(data.get("where_rules"), []))
    data["pick_paths"] = list(_decode_json(data.get("pick_paths"), []))
    data["subject_from"] = list(_decode_json(data.get("subject_from"), []))
    return data


def _delivery_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    data = dict(row)
    decoded = _decode_json(data.get("picked_payload"), {})
    data["picked_payload"] = decoded if isinstance(decoded, dict) else {}
    return data


async def list_webhooks(*, pool=None) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    rows = await pool.fetch(
        f"SELECT {_WEBHOOK_COLUMNS} FROM webhooks ORDER BY created_at DESC, webhook_id ASC"
    )
    return [_webhook_dict(row) for row in rows]


async def get_webhook(webhook_id: str, *, pool=None) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"SELECT {_WEBHOOK_COLUMNS} FROM webhooks WHERE webhook_id = $1",
        webhook_id,
    )
    return _webhook_dict(row) if row is not None else None


async def insert_webhook(
    *,
    webhook_id: str,
    name: str,
    enabled: bool = True,
    secret_hint: str = "",
    signature_header: str = "X-Hub-Signature-256",
    where_rules: Sequence[Mapping[str, Any]] = (),
    pick_paths: Sequence[str] = (),
    subject_from: Sequence[str] = (),
    target_kind: str = "manager",
    target_manager_id: str = "manager",
    target_project_id: str | None = None,
    prompt_template: str = "",
    pool=None,
) -> dict[str, Any]:
    if target_kind not in VALID_TARGET_KINDS:
        raise ValueError(f"unsupported target_kind: {target_kind!r}")
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"""
        INSERT INTO webhooks (
            webhook_id, name, enabled, secret_hint, signature_header,
            where_rules, pick_paths, subject_from, target_kind,
            target_manager_id, target_project_id, prompt_template
        )
        VALUES (
            $1, $2, $3, $4, $5,
            $6::jsonb, $7::jsonb, $8::jsonb, $9,
            $10, $11, $12
        )
        RETURNING {_WEBHOOK_COLUMNS}
        """,
        webhook_id,
        name,
        bool(enabled),
        secret_hint,
        signature_header,
        json.dumps([dict(r) for r in where_rules], ensure_ascii=False),
        json.dumps(list(pick_paths), ensure_ascii=False),
        json.dumps(list(subject_from), ensure_ascii=False),
        target_kind,
        target_manager_id,
        target_project_id,
        prompt_template,
    )
    return _webhook_dict(row)


async def update_webhook(
    webhook_id: str,
    *,
    name: str | None = None,
    enabled: bool | None = None,
    secret_hint: str | None = None,
    signature_header: str | None = None,
    where_rules: Sequence[Mapping[str, Any]] | None = None,
    pick_paths: Sequence[str] | None = None,
    subject_from: Sequence[str] | None = None,
    target_kind: str | None = None,
    target_manager_id: str | None = None,
    target_project_id: Any = _UNSET,
    prompt_template: str | None = None,
    pool=None,
) -> dict[str, Any] | None:
    if target_kind is not None and target_kind not in VALID_TARGET_KINDS:
        raise ValueError(f"unsupported target_kind: {target_kind!r}")
    sets: list[str] = ["updated_at = now()"]
    params: list[Any] = [webhook_id]

    def _add(column: str, value: Any, *, cast: str = "") -> None:
        params.append(value)
        sets.append(f"{column} = ${len(params)}{cast}")

    if name is not None:
        _add("name", name)
    if enabled is not None:
        _add("enabled", bool(enabled))
    if secret_hint is not None:
        _add("secret_hint", secret_hint)
    if signature_header is not None:
        _add("signature_header", signature_header)
    if where_rules is not None:
        _add("where_rules", json.dumps([dict(r) for r in where_rules], ensure_ascii=False), cast="::jsonb")
    if pick_paths is not None:
        _add("pick_paths", json.dumps(list(pick_paths), ensure_ascii=False), cast="::jsonb")
    if subject_from is not None:
        _add("subject_from", json.dumps(list(subject_from), ensure_ascii=False), cast="::jsonb")
    if target_kind is not None:
        _add("target_kind", target_kind)
    if target_manager_id is not None:
        _add("target_manager_id", target_manager_id)
    if target_project_id is not _UNSET:
        _add("target_project_id", target_project_id)
    if prompt_template is not None:
        _add("prompt_template", prompt_template)

    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"""
        UPDATE webhooks
        SET {", ".join(sets)}
        WHERE webhook_id = $1
        RETURNING {_WEBHOOK_COLUMNS}
        """,
        *params,
    )
    return _webhook_dict(row) if row is not None else None


async def delete_webhook(webhook_id: str, *, pool=None) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"DELETE FROM webhooks WHERE webhook_id = $1 RETURNING {_WEBHOOK_COLUMNS}",
        webhook_id,
    )
    return _webhook_dict(row) if row is not None else None


async def record_delivery(
    *,
    delivery_id: str,
    webhook_id: str,
    external_event_id: str = "",
    subject_key: str = "",
    status: str,
    target_ref: str = "",
    picked_payload: Mapping[str, Any] | None = None,
    error: str = "",
    pool=None,
) -> dict[str, Any]:
    if status not in VALID_DELIVERY_STATUSES:
        raise ValueError(f"unsupported delivery status: {status!r}")
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"""
        INSERT INTO webhook_deliveries (
            delivery_id, webhook_id, external_event_id, subject_key,
            status, target_ref, picked_payload, error
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8)
        RETURNING {_DELIVERY_COLUMNS}
        """,
        delivery_id,
        webhook_id,
        external_event_id[:200],
        subject_key[:200],
        status,
        target_ref[:256],
        json.dumps(dict(picked_payload or {}), ensure_ascii=False),
        error[:500],
    )
    return _delivery_dict(row)


async def list_deliveries(
    webhook_id: str | None = None, *, limit: int = 50, pool=None
) -> list[dict[str, Any]]:
    bounded = max(1, min(int(limit), 200))
    pool = pool or get_pool()
    rows = await pool.fetch(
        f"""
        SELECT {_DELIVERY_COLUMNS}
        FROM webhook_deliveries
        WHERE ($1::text IS NULL OR webhook_id = $1)
        ORDER BY received_at DESC, delivery_id DESC
        LIMIT $2
        """,
        webhook_id,
        bounded,
    )
    return [_delivery_dict(row) for row in rows]


async def find_delivery_by_external_event(
    webhook_id: str, external_event_id: str, *, pool=None
) -> dict[str, Any] | None:
    if not external_event_id:
        return None
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"""
        SELECT {_DELIVERY_COLUMNS}
        FROM webhook_deliveries
        WHERE webhook_id = $1 AND external_event_id = $2
        ORDER BY received_at DESC
        LIMIT 1
        """,
        webhook_id,
        external_event_id,
    )
    return _delivery_dict(row) if row is not None else None


async def find_recent_subject_delivery(
    webhook_id: str, subject_key: str, *, pool=None
) -> dict[str, Any] | None:
    """Return the latest accepted/folded delivery for ``(webhook_id, subject_key)``."""
    if not subject_key:
        return None
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"""
        SELECT {_DELIVERY_COLUMNS}
        FROM webhook_deliveries
        WHERE webhook_id = $1
          AND subject_key = $2
          AND status IN ('accepted', 'folded')
          AND target_ref <> ''
        ORDER BY received_at DESC
        LIMIT 1
        """,
        webhook_id,
        subject_key,
    )
    return _delivery_dict(row) if row is not None else None
