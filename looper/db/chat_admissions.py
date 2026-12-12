"""Channel chat admission rules decoupled from Manager bindings (Global Message Routing Phase 1)."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from enum import StrEnum
from typing import Any, TypedDict

import asyncpg

from . import chat_bindings
from .connection import get_pool

_Reader = asyncpg.Pool | asyncpg.Connection
_KEEP = object()

DEFAULT_AMBIENT_MIN_CONF = 0.75
DEFAULT_AMBIENT_RATE_LIMIT = 20


class AdmitMode(StrEnum):
    OFF = "off"
    MENTION_ONLY = "mention_only"
    AMBIENT = "ambient"


class AdmissionSenderPolicy(StrEnum):
    OPERATOR_ONLY = "operator_only"
    LISTED = "listed"
    CHAT = "chat"


class ChannelRoutingMode(StrEnum):
    LEGACY_BOT = "legacy_bot"
    GLOBAL_ROUTER = "global_router"


class ChatAdmission(TypedDict):
    channel_id: str
    chat_id: str
    admit_mode: AdmitMode
    sender_policy: AdmissionSenderPolicy
    allowed_senders: list[str]
    scope_cap_id: str | None
    ambient_min_conf: float
    ambient_rate_limit: int
    updated_at: datetime


def _parse_senders(raw: Any) -> list[str]:
    if isinstance(raw, str):
        parsed = json.loads(raw)
        return [str(x) for x in parsed] if isinstance(parsed, list) else []
    if isinstance(raw, list):
        return [str(x) for x in raw]
    return []


def _row_to_admission(row: asyncpg.Record) -> ChatAdmission:
    return ChatAdmission(
        channel_id=row["channel_id"],
        chat_id=row["chat_id"],
        admit_mode=AdmitMode(row["admit_mode"]),
        sender_policy=AdmissionSenderPolicy(row["sender_policy"]),
        allowed_senders=_parse_senders(row["allowed_senders"]),
        scope_cap_id=row["scope_cap_id"],
        ambient_min_conf=float(row["ambient_min_conf"]),
        ambient_rate_limit=int(row["ambient_rate_limit"]),
        updated_at=row["updated_at"],
    )


async def list_admissions(
    channel_id: str | None = None,
    *,
    pool: _Reader | None = None,
) -> list[ChatAdmission]:
    reader = pool or get_pool()
    if channel_id is not None:
        await chat_bindings._channel(channel_id, reader)
    rows = await reader.fetch(
        "SELECT channel_id, chat_id, admit_mode, sender_policy, allowed_senders, "
        "scope_cap_id, ambient_min_conf, ambient_rate_limit, updated_at "
        "FROM channel_chat_admissions "
        "WHERE ($1::text IS NULL OR channel_id = $1) "
        "ORDER BY channel_id, chat_id",
        channel_id,
    )
    return [_row_to_admission(row) for row in rows]


async def get_admission(
    channel_id: str,
    chat_id: str,
    *,
    pool: _Reader | None = None,
) -> ChatAdmission | None:
    reader = pool or get_pool()
    row = await reader.fetchrow(
        "SELECT channel_id, chat_id, admit_mode, sender_policy, allowed_senders, "
        "scope_cap_id, ambient_min_conf, ambient_rate_limit, updated_at "
        "FROM channel_chat_admissions WHERE channel_id = $1 AND chat_id = $2",
        channel_id,
        chat_id,
    )
    return _row_to_admission(row) if row is not None else None


async def validate_scope_cap(conn: _Reader, scope_cap_id: object) -> None:
    """Validate an admission's capability cap; ``full`` and ``legacy`` are forbidden."""
    if scope_cap_id is None:
        return
    if not isinstance(scope_cap_id, str) or not scope_cap_id.strip():
        raise ValueError("scope_cap_id must be a capability set id or null")
    if scope_cap_id in ("full", "legacy"):
        raise ValueError("scope_cap_id cannot be 'full' or 'legacy'")
    if not await conn.fetchval(
        "SELECT true FROM capability_sets WHERE id = $1 AND deleted_at IS NULL",
        scope_cap_id,
    ):
        raise ValueError("unknown or deleted capability set")


async def put_admission(
    channel_id: str,
    chat_id: str,
    *,
    conn: asyncpg.Connection,
    before_write: Callable[[], Awaitable[None]] | None = None,
    admit_mode: AdmitMode | str | None = None,
    sender_policy: AdmissionSenderPolicy | str | None = None,
    allowed_senders: Sequence[str] | None = None,
    scope_cap_id: object = _KEEP,
    ambient_min_conf: float | None = None,
    ambient_rate_limit: int | None = None,
) -> ChatAdmission:
    """Upsert one chat admission row under the caller's locked channel transaction."""
    chat_bindings._chat_id(channel_id, chat_id)
    chat_bindings._transaction(conn)
    kind = chat_bindings._kind(channel_id)
    parsed_mode = AdmitMode(admit_mode) if admit_mode is not None else None
    parsed_policy = AdmissionSenderPolicy(sender_policy) if sender_policy is not None else None
    if parsed_policy is AdmissionSenderPolicy.CHAT and kind == "telegram":
        raise ValueError("chat sender policy is only supported for Lark")
    if allowed_senders is not None:
        if (
            not isinstance(allowed_senders, list)
            or len(allowed_senders) > 100
            or any(not isinstance(s, str) or not s.strip() for s in allowed_senders)
        ):
            raise ValueError("allowed_senders must be a list of at most 100 non-empty strings")
    if ambient_min_conf is not None:
        if isinstance(ambient_min_conf, bool) or not isinstance(ambient_min_conf, (int, float)):
            raise ValueError("ambient_min_conf must be a number between 0.0 and 1.0")
        ambient_min_conf = float(ambient_min_conf)
        if not 0.0 <= ambient_min_conf <= 1.0:
            raise ValueError("ambient_min_conf must be between 0.0 and 1.0")
    if ambient_rate_limit is not None:
        if isinstance(ambient_rate_limit, bool) or not isinstance(ambient_rate_limit, int):
            raise ValueError("ambient_rate_limit must be an integer between 1 and 600")
        if not 1 <= ambient_rate_limit <= 600:
            raise ValueError("ambient_rate_limit must be between 1 and 600")

    await chat_bindings._channel(channel_id, conn, lock=True)
    if before_write is not None:
        await before_write()
    if scope_cap_id is not _KEEP:
        await validate_scope_cap(conn, scope_cap_id)

    previous = await conn.fetchrow(
        "SELECT admit_mode, sender_policy, allowed_senders, scope_cap_id, ambient_min_conf, ambient_rate_limit "
        "FROM channel_chat_admissions WHERE channel_id = $1 AND chat_id = $2 FOR UPDATE",
        channel_id,
        chat_id,
    )
    final_mode = (
        parsed_mode.value
        if parsed_mode is not None
        else (previous["admit_mode"] if previous else AdmitMode.MENTION_ONLY.value)
    )
    final_policy = (
        parsed_policy.value
        if parsed_policy is not None
        else (previous["sender_policy"] if previous else AdmissionSenderPolicy.LISTED.value)
    )
    final_senders = (
        list(allowed_senders)
        if allowed_senders is not None
        else (_parse_senders(previous["allowed_senders"]) if previous else [])
    )
    final_scope_cap = (
        scope_cap_id
        if scope_cap_id is not _KEEP
        else (previous["scope_cap_id"] if previous else None)
    )
    final_min_conf = (
        ambient_min_conf
        if ambient_min_conf is not None
        else (float(previous["ambient_min_conf"]) if previous else DEFAULT_AMBIENT_MIN_CONF)
    )
    final_rate_limit = (
        ambient_rate_limit
        if ambient_rate_limit is not None
        else (int(previous["ambient_rate_limit"]) if previous else DEFAULT_AMBIENT_RATE_LIMIT)
    )

    row = await conn.fetchrow(
        "INSERT INTO channel_chat_admissions "
        "(channel_id, chat_id, admit_mode, sender_policy, allowed_senders, scope_cap_id, "
        "ambient_min_conf, ambient_rate_limit, updated_at) "
        "VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7, $8, now()) "
        "ON CONFLICT (channel_id, chat_id) DO UPDATE SET "
        "admit_mode = EXCLUDED.admit_mode, "
        "sender_policy = EXCLUDED.sender_policy, "
        "allowed_senders = EXCLUDED.allowed_senders, "
        "scope_cap_id = EXCLUDED.scope_cap_id, "
        "ambient_min_conf = EXCLUDED.ambient_min_conf, "
        "ambient_rate_limit = EXCLUDED.ambient_rate_limit, "
        "updated_at = now() "
        "RETURNING channel_id, chat_id, admit_mode, sender_policy, allowed_senders, "
        "scope_cap_id, ambient_min_conf, ambient_rate_limit, updated_at",
        channel_id,
        chat_id,
        final_mode,
        final_policy,
        json.dumps(final_senders),
        final_scope_cap,
        final_min_conf,
        final_rate_limit,
    )
    return _row_to_admission(row)


async def delete_admission(
    channel_id: str,
    chat_id: str,
    *,
    conn: asyncpg.Connection,
    before_write: Callable[[], Awaitable[None]] | None = None,
) -> bool:
    chat_bindings._chat_id(channel_id, chat_id)
    chat_bindings._transaction(conn)
    await chat_bindings._channel(channel_id, conn, lock=True)
    if before_write is not None:
        await before_write()
    return (
        await conn.fetchval(
            "DELETE FROM channel_chat_admissions WHERE channel_id = $1 AND chat_id = $2 RETURNING true",
            channel_id,
            chat_id,
        )
        is True
    )
