"""Requests an API client made that only the operator confirms (``client_confirm_requests``).

A request is stored when a marked operation is called by a client; nothing is applied until the operator claims it.
The claim is one conditional UPDATE, so a request applies at most once, and the table's own CHECK keeps a client from
ever being the decider. Rows are never rewritten after they reach a final state.
"""

from __future__ import annotations

import json
import secrets
from datetime import timedelta
from typing import Any

import asyncpg

from .connection import get_pool

TTL = timedelta(hours=24)  # the operator may be away: longer than the 10-minute confirmation of a client's own call
PER_CLIENT_PENDING = 20
GLOBAL_PENDING = 200
KEEP_DECIDED = timedelta(days=30)

PENDING, APPLYING, APPLIED, FAILED, DECLINED, EXPIRED, INTERRUPTED = (
    "pending", "applying", "applied", "failed", "declined", "expired", "interrupted")
STATES = (PENDING, APPLYING, APPLIED, FAILED, DECLINED, EXPIRED, INTERRUPTED)

_COLUMNS = ("id, client_id, client_name, session, operation_id, arguments, confirmation, impact, state, created_at, "
            "expires_at, decided_at, decided_by, reason, action_id")
_LOCK = "client_confirm_requests"


class LimitReached(Exception):
    """Too many pending requests, for the client or for Looper as a whole."""


def new_id() -> str:
    return f"cr-{secrets.token_hex(12)}"


def _row(record: asyncpg.Record | None) -> dict[str, Any] | None:
    if record is None:
        return None
    row = dict(record)
    for key in ("arguments", "confirmation"):
        if isinstance(row[key], str):
            row[key] = json.loads(row[key])
    return row


async def settle(*, pool: asyncpg.Pool | None = None) -> None:
    """Final states that follow from time and from revocation: a pending request past its expiry is ``expired``, one
    of a revoked client is ``declined`` (``client_revoked``), by the system. Decided rows past their keep time go."""
    pool = pool or get_pool()
    await pool.execute(
        "UPDATE client_confirm_requests SET state = 'expired', decided_at = now(), decided_by = 'system', "
        "reason = 'expired' WHERE state = 'pending' AND expires_at <= now()")
    await pool.execute(
        "UPDATE client_confirm_requests r SET state = 'declined', decided_at = now(), decided_by = 'system', "
        "reason = 'client_revoked' WHERE r.state = 'pending' AND EXISTS "
        "(SELECT 1 FROM api_clients c WHERE c.id = r.client_id AND c.revoked_at IS NOT NULL)")
    await pool.execute(
        "DELETE FROM client_confirm_requests WHERE state <> 'pending' AND state <> 'applying' "
        "AND decided_at < now() - $1::interval", KEEP_DECIDED)


async def create(*, client_id: str, client_name: str, session: str, operation_id: str, arguments: dict[str, Any],
                 confirmation: dict[str, Any], impact: str | None, pool: asyncpg.Pool | None = None
                 ) -> dict[str, Any]:
    """Store a new pending request; ``LimitReached`` over the per-client or global cap. The caps are counted under
    one lock, so two requests cannot both take the last place."""
    pool = pool or get_pool()
    await settle(pool=pool)
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", _LOCK)
        mine = await conn.fetchval(
            "SELECT count(*) FROM client_confirm_requests WHERE state = 'pending' AND client_id = $1", client_id)
        total = await conn.fetchval("SELECT count(*) FROM client_confirm_requests WHERE state = 'pending'")
        if mine >= PER_CLIENT_PENDING or total >= GLOBAL_PENDING:
            raise LimitReached("client" if mine >= PER_CLIENT_PENDING else "global")
        record = await conn.fetchrow(
            f"INSERT INTO client_confirm_requests (id, client_id, client_name, session, operation_id, arguments, "
            f"confirmation, impact, expires_at) VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7::jsonb, $8, "
            f"now() + $9::interval) RETURNING {_COLUMNS}",
            new_id(), client_id, client_name, session, operation_id, json.dumps(arguments, ensure_ascii=False),
            json.dumps(confirmation, ensure_ascii=False, default=str), impact, TTL)
    return _row(record)  # type: ignore[return-value]


async def get(request_id: str, *, pool: asyncpg.Pool | None = None) -> dict[str, Any] | None:
    return _row(await (pool or get_pool()).fetchrow(
        f"SELECT {_COLUMNS} FROM client_confirm_requests WHERE id = $1", request_id))


async def listing(*, state: str | None = None, limit: int = 50, pool: asyncpg.Pool | None = None
                  ) -> list[dict[str, Any]]:
    """Newest first; settles time and revocation first, so a listed pending request can still be confirmed."""
    pool = pool or get_pool()
    await settle(pool=pool)
    rows = await pool.fetch(
        f"SELECT {_COLUMNS} FROM client_confirm_requests WHERE ($1::text IS NULL OR state = $1) "
        "ORDER BY created_at DESC, id DESC LIMIT $2", state, limit)
    return [_row(r) for r in rows]  # type: ignore[misc]


async def pending_summary(*, limit: int = 20, pool: asyncpg.Pool | None = None
                          ) -> tuple[list[dict[str, Any]], int]:
    """Pending requests newest first (up to ``limit``) and their total count, after settling expiry and revocation."""
    pool = pool or get_pool()
    await settle(pool=pool)
    total = int(await pool.fetchval("SELECT count(*) FROM client_confirm_requests WHERE state = 'pending'") or 0)
    if not total:
        return [], 0
    rows = await pool.fetch(
        f"SELECT {_COLUMNS} FROM client_confirm_requests WHERE state = 'pending' "
        "ORDER BY created_at DESC, id DESC LIMIT $1", limit)
    return [_row(r) for r in rows], total  # type: ignore[misc]


async def earliest_pending(*, pool: asyncpg.Pool | None = None) -> dict[str, Any] | None:
    """Oldest pending request, after settling expiry and revocation."""
    pool = pool or get_pool()
    await settle(pool=pool)
    return _row(await pool.fetchrow(
        f"SELECT {_COLUMNS} FROM client_confirm_requests WHERE state = 'pending' "
        "ORDER BY created_at ASC, id ASC LIMIT 1"))


async def claim(request_id: str, *, pool: asyncpg.Pool | None = None) -> dict[str, Any] | None:
    """The operator's claim: ``pending`` to ``applying`` in one conditional UPDATE, only while it has not expired and
    its client is not revoked. The row of the one caller that wins; None for every other (none, concurrent, decided,
    expired, revoked)."""
    return _row(await (pool or get_pool()).fetchrow(
        "UPDATE client_confirm_requests r SET state = 'applying', decided_at = now(), decided_by = 'operator' "
        "WHERE r.id = $1 AND r.state = 'pending' AND r.expires_at > now() AND NOT EXISTS "
        "(SELECT 1 FROM api_clients c WHERE c.id = r.client_id AND c.revoked_at IS NOT NULL) "
        f"RETURNING {_COLUMNS}", request_id))


async def decline(request_id: str, reason: str | None, *, pool: asyncpg.Pool | None = None) -> bool:
    status = await (pool or get_pool()).execute(
        "UPDATE client_confirm_requests SET state = 'declined', decided_at = now(), decided_by = 'operator', "
        "reason = $2 WHERE id = $1 AND state = 'pending' AND expires_at > now()", request_id, reason)
    return status.endswith(" 1")


async def finish(request_id: str, state: str, *, reason: str | None = None, action_id: int | None = None,
                 pool: asyncpg.Pool | None = None) -> bool:
    """The result of the claimed request: ``applied`` or ``failed``; only an ``applying`` row takes it."""
    if state not in (APPLIED, FAILED):
        raise ValueError(state)
    status = await (pool or get_pool()).execute(
        "UPDATE client_confirm_requests SET state = $2, reason = $3, action_id = $4 "
        "WHERE id = $1 AND state = 'applying'", request_id, state, reason, action_id)
    return status.endswith(" 1")


async def interrupt_applying(*, pool: asyncpg.Pool | None = None) -> int:
    """After a restart: a request claimed but never finished. It is never run again; the operator checks the result."""
    status = await (pool or get_pool()).execute(
        "UPDATE client_confirm_requests SET state = 'interrupted', reason = 'restarted' "
        "WHERE state = 'applying'")
    return int(status.rsplit(" ", 1)[-1])
