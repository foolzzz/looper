"""Database storage helpers for Multi-Model Brainstorm Rooms (migration 2740).

Pure DB layer with no dependency on the agent runtime package. Persists
brainstorm rooms, seat bindings, per-round messages, budget accounting,
synthesized consensus Markdown, and converted task links.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from .connection import get_pool

VALID_ROOM_STATUSES = frozenset({"draft", "round1_ready", "critiqued", "discussing", "completed"})
VALID_AUTHOR_KINDS = frozenset({"seat", "moderator", "operator"})
VALID_MESSAGE_STATUSES = frozenset({"completed", "failed"})

_ROOM_COLUMNS = (
    "room_id, title, topic, project_id, status, seats_json, moderator_profile_id, "
    "max_hops, budget_cap_usd, spent_usd, consensus_markdown, converted_task_id, "
    "created_at, updated_at"
)

_MESSAGE_COLUMNS = (
    "message_id, room_id, round_no, author_kind, seat_id, profile_id, hop, blind, "
    "content, cost_usd, record_id, status, created_at"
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


def _room_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    data = dict(row)
    raw_seats = _decode_json(data.pop("seats_json", None), [])
    data["seats"] = [dict(seat) for seat in raw_seats if isinstance(seat, Mapping)] if isinstance(raw_seats, list) else []
    data["max_hops"] = int(data.get("max_hops", 2))
    data["budget_cap_usd"] = round(float(data.get("budget_cap_usd", 2.0)), 6)
    data["spent_usd"] = round(float(data.get("spent_usd", 0.0)), 6)
    data["consensus_markdown"] = str(data.get("consensus_markdown") or "")
    data["project_id"] = data.get("project_id") or None
    data["moderator_profile_id"] = data.get("moderator_profile_id") or None
    data["converted_task_id"] = data.get("converted_task_id") or None
    data["created_at"] = _iso(data.get("created_at"))
    data["updated_at"] = _iso(data.get("updated_at"))
    return data


def _message_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    data = dict(row)
    data["round_no"] = int(data.get("round_no", 1))
    data["hop"] = int(data.get("hop", 0))
    data["blind"] = bool(data.get("blind", False))
    data["cost_usd"] = round(float(data.get("cost_usd", 0.0)), 6)
    data["record_id"] = int(data["record_id"]) if data.get("record_id") is not None else None
    data["seat_id"] = data.get("seat_id") or None
    data["profile_id"] = data.get("profile_id") or None
    data["content"] = str(data.get("content") or "")
    data["status"] = str(data.get("status") or "completed")
    data["created_at"] = _iso(data.get("created_at"))
    return data


async def create_room(
    *,
    title: str,
    topic: str,
    seats: Sequence[Mapping[str, Any]],
    project_id: str | None = None,
    moderator_profile_id: str | None = None,
    max_hops: int = 2,
    budget_cap_usd: float = 2.0,
    status: str = "draft",
    room_id: str | None = None,
    pool=None,
) -> dict[str, Any]:
    if status not in VALID_ROOM_STATUSES:
        raise ValueError(f"unsupported room status: {status!r}")
    pool = pool or get_pool()
    rid = (room_id or "").strip() or f"bsr-{uuid.uuid4().hex[:12]}"
    seats_json = json.dumps([dict(seat) for seat in seats], ensure_ascii=False)
    row = await pool.fetchrow(
        f"""
        INSERT INTO brainstorm_rooms (
            room_id, title, topic, project_id, status, seats_json,
            moderator_profile_id, max_hops, budget_cap_usd
        )
        VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8, $9)
        RETURNING {_ROOM_COLUMNS}
        """,
        rid,
        title,
        topic,
        project_id,
        status,
        seats_json,
        moderator_profile_id,
        int(max_hops),
        float(budget_cap_usd),
    )
    return _room_dict(row)


async def get_room(room_id: str, *, pool=None) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"SELECT {_ROOM_COLUMNS} FROM brainstorm_rooms WHERE room_id = $1",
        room_id,
    )
    return _room_dict(row) if row is not None else None


async def list_rooms(
    *,
    project_id: str | None = None,
    status: str | None = None,
    limit: int = 50,
    pool=None,
) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    clauses: list[str] = []
    params: list[Any] = []
    if project_id is not None:
        params.append(project_id)
        clauses.append(f"project_id = ${len(params)}")
    if status is not None:
        if status not in VALID_ROOM_STATUSES:
            raise ValueError(f"unsupported room status: {status!r}")
        params.append(status)
        clauses.append(f"status = ${len(params)}")
    bounded_limit = max(1, min(int(limit), 200))
    params.append(bounded_limit)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = await pool.fetch(
        f"SELECT {_ROOM_COLUMNS} FROM brainstorm_rooms {where} "
        f"ORDER BY updated_at DESC, room_id ASC LIMIT ${len(params)}",
        *params,
    )
    return [_room_dict(row) for row in rows]


_UNSET = object()


async def update_room(
    room_id: str,
    *,
    status: str | Any = _UNSET,
    spent_usd_delta: float | None = None,
    consensus_markdown: str | Any = _UNSET,
    converted_task_id: str | None | Any = _UNSET,
    moderator_profile_id: str | None | Any = _UNSET,
    pool=None,
) -> dict[str, Any] | None:
    pool = pool or get_pool()
    sets: list[str] = ["updated_at = NOW()"]
    params: list[Any] = [room_id]
    if status is not _UNSET:
        if status not in VALID_ROOM_STATUSES:
            raise ValueError(f"unsupported room status: {status!r}")
        params.append(status)
        sets.append(f"status = ${len(params)}")
    if spent_usd_delta is not None:
        params.append(max(0.0, float(spent_usd_delta)))
        sets.append(f"spent_usd = spent_usd + ${len(params)}")
    if consensus_markdown is not _UNSET:
        params.append(str(consensus_markdown))
        sets.append(f"consensus_markdown = ${len(params)}")
    if converted_task_id is not _UNSET:
        params.append(converted_task_id)
        sets.append(f"converted_task_id = ${len(params)}")
    if moderator_profile_id is not _UNSET:
        params.append(moderator_profile_id)
        sets.append(f"moderator_profile_id = ${len(params)}")
    row = await pool.fetchrow(
        f"""
        UPDATE brainstorm_rooms
        SET {', '.join(sets)}
        WHERE room_id = $1
        RETURNING {_ROOM_COLUMNS}
        """,
        *params,
    )
    return _room_dict(row) if row is not None else None


async def add_message(
    *,
    room_id: str,
    round_no: int,
    author_kind: str,
    content: str,
    seat_id: str | None = None,
    profile_id: str | None = None,
    hop: int = 0,
    blind: bool = False,
    cost_usd: float = 0.0,
    record_id: int | None = None,
    status: str = "completed",
    message_id: str | None = None,
    pool=None,
) -> dict[str, Any]:
    if author_kind not in VALID_AUTHOR_KINDS:
        raise ValueError(f"unsupported author_kind: {author_kind!r}")
    if status not in VALID_MESSAGE_STATUSES:
        raise ValueError(f"unsupported message status: {status!r}")
    pool = pool or get_pool()
    mid = (message_id or "").strip() or f"bsm-{uuid.uuid4().hex[:12]}"
    row = await pool.fetchrow(
        f"""
        INSERT INTO brainstorm_messages (
            message_id, room_id, round_no, author_kind, seat_id, profile_id,
            hop, blind, content, cost_usd, record_id, status
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
        RETURNING {_MESSAGE_COLUMNS}
        """,
        mid,
        room_id,
        int(round_no),
        author_kind,
        seat_id,
        profile_id,
        int(hop),
        bool(blind),
        content,
        max(0.0, float(cost_usd)),
        record_id,
        status,
    )
    return _message_dict(row)


async def list_messages(
    room_id: str,
    *,
    round_no: int | None = None,
    author_kind: str | None = None,
    pool=None,
) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    clauses: list[str] = ["room_id = $1"]
    params: list[Any] = [room_id]
    if round_no is not None:
        params.append(int(round_no))
        clauses.append(f"round_no = ${len(params)}")
    if author_kind is not None:
        if author_kind not in VALID_AUTHOR_KINDS:
            raise ValueError(f"unsupported author_kind: {author_kind!r}")
        params.append(author_kind)
        clauses.append(f"author_kind = ${len(params)}")
    rows = await pool.fetch(
        f"SELECT {_MESSAGE_COLUMNS} FROM brainstorm_messages "
        f"WHERE {' AND '.join(clauses)} "
        f"ORDER BY round_no ASC, created_at ASC, message_id ASC",
        *params,
    )
    return [_message_dict(row) for row in rows]
