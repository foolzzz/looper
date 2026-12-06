"""The registry of an operator's named dashboard sessions (``operator_sessions``): which dashboard thread is bound to
which operator session of a Manager, and whether it is active or archived. Routing reads it; the operations that
create, rename, archive and restore rows write it."""

from __future__ import annotations

from typing import Any

import asyncpg

from .connection import get_pool

_COLUMNS = ("thread_id, manager_id, name, name_key, state, selected_profile_id, created_at, name_updated_at, "
            "archived_at")


async def get(manager_id: str, thread_id: str, *,
              pool: asyncpg.Pool | asyncpg.Connection | None = None) -> dict[str, Any] | None:
    """The row of ``thread_id`` under ``manager_id``; None when the thread is not registered. A read error is raised
    to the caller: routing never falls back to main on it."""
    pool = pool or get_pool()
    record = await pool.fetchrow(
        f"SELECT {_COLUMNS} FROM operator_sessions WHERE manager_id = $1 AND thread_id = $2", manager_id, thread_id)
    return None if record is None else dict(record)


async def task_thread(task_id: str, *,
                      pool: asyncpg.Pool | asyncpg.Connection | None = None) -> str | None:
    """The originating dashboard thread of a task started after named sessions were in use."""
    pool = pool or get_pool()
    return await pool.fetchval(
        "SELECT t.origin_thread FROM tasks t WHERE t.id = $1 AND t.manager_id = 'manager' "
        "AND t.origin_channel_id = 'channel-web' AND t.client_id IS NULL "
        "AND EXISTS (SELECT 1 FROM operator_sessions s WHERE s.manager_id = t.manager_id "
        "AND s.created_at <= t.created_at)",
        task_id)


async def in_use(*, pool: asyncpg.Pool | asyncpg.Connection | None = None) -> bool:
    """Whether the operator has opened named sessions for the default Manager."""
    return await (pool or get_pool()).fetchval(
        "SELECT EXISTS (SELECT 1 FROM operator_sessions WHERE manager_id = 'manager')")


class SessionNotFound(LookupError):
    """No row of that thread under the Manager."""


class NameTaken(ValueError):
    """Another active session of the Manager has this name (compared case-folded)."""


class ActiveLimitReached(ValueError):
    """The Manager already has the most active sessions the registry allows."""


class ProfileNotFound(ValueError):
    """The Agent Profile a session was asked to use does not exist."""


class WrongState(ValueError):
    """The row is already in the state the call would move it to (``state``) or cannot take the call in it."""

    def __init__(self, state: str) -> None:
        super().__init__(state)
        self.state = state


async def _lock(conn: asyncpg.Connection, manager_id: str) -> None:
    """One writer per Manager: the count check and the write that follows it cannot interleave."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext('operator_sessions:' || $1::text))", manager_id)


async def _check_free(conn: asyncpg.Connection, manager_id: str, name_key: str, *, except_thread: str | None = None) -> None:
    taken = await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM operator_sessions WHERE manager_id = $1 AND name_key = $2 "
        "AND state = 'active' AND thread_id IS DISTINCT FROM $3)", manager_id, name_key, except_thread)
    if taken:
        raise NameTaken(name_key)


async def _check_room(conn: asyncpg.Connection, manager_id: str, limit: int) -> None:
    active = await conn.fetchval(
        "SELECT count(*) FROM operator_sessions WHERE manager_id = $1 AND state = 'active'", manager_id)
    if active >= limit:
        raise ActiveLimitReached(str(limit))


async def _locked_row(conn: asyncpg.Connection, manager_id: str, thread_id: str) -> dict[str, Any]:
    record = await conn.fetchrow(
        f"SELECT {_COLUMNS} FROM operator_sessions WHERE manager_id = $1 AND thread_id = $2 FOR UPDATE",
        manager_id, thread_id)
    if record is None:
        raise SessionNotFound(thread_id)
    return dict(record)


async def list_rows(manager_id: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None) -> list[dict[str, Any]]:
    """Every row of the Manager, active and archived, oldest first."""
    pool = pool or get_pool()
    records = await pool.fetch(
        f"SELECT {_COLUMNS} FROM operator_sessions WHERE manager_id = $1 ORDER BY created_at, thread_id", manager_id)
    return [dict(record) for record in records]


async def create(manager_id: str, thread_id: str, name: str, name_key: str, profile_id: str | None, *,
                 limit: int) -> dict[str, Any]:
    """Insert an active session and claim its dashboard thread for the Manager, in one transaction."""
    from . import chat as db_chat
    from .connection import transaction

    async with transaction() as conn:
        await _lock(conn, manager_id)
        if profile_id is not None and not await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM agent_profiles WHERE id = $1)", profile_id):
            raise ProfileNotFound(profile_id)
        await _check_room(conn, manager_id, limit)
        await _check_free(conn, manager_id, name_key)
        try:
            record = await conn.fetchrow(
                f"INSERT INTO operator_sessions (thread_id, manager_id, name, name_key, selected_profile_id) "
                f"VALUES ($1, $2, $3, $4, $5) RETURNING {_COLUMNS}", thread_id, manager_id, name, name_key, profile_id)
        except asyncpg.UniqueViolationError:
            raise NameTaken(name_key) from None
        await db_chat.claim_thread(thread_id, manager_id, client_id=None, pool=conn)
        return dict(record)


async def rename(manager_id: str, thread_id: str, name: str, name_key: str) -> tuple[dict[str, Any], str]:
    """Set the name of a session in either state; ``(row, previous_name)``. Another active session with the name
    refuses it; an archived session is compared again when it is restored."""
    from .connection import transaction

    async with transaction() as conn:
        await _lock(conn, manager_id)
        row = await _locked_row(conn, manager_id, thread_id)
        if row["state"] == "active":
            await _check_free(conn, manager_id, name_key, except_thread=thread_id)
        try:
            record = await conn.fetchrow(
                f"UPDATE operator_sessions SET name = $3, name_key = $4, name_updated_at = now() "
                f"WHERE manager_id = $1 AND thread_id = $2 RETURNING {_COLUMNS}", manager_id, thread_id, name, name_key)
        except asyncpg.UniqueViolationError:
            raise NameTaken(name_key) from None
        return dict(record), row["name"]


async def archive(manager_id: str, thread_id: str) -> dict[str, Any]:
    from .connection import transaction

    async with transaction() as conn:
        await _lock(conn, manager_id)
        row = await _locked_row(conn, manager_id, thread_id)
        if row["state"] != "active":
            raise WrongState(row["state"])
        record = await conn.fetchrow(
            f"UPDATE operator_sessions SET state = 'archived', archived_at = now() "
            f"WHERE manager_id = $1 AND thread_id = $2 RETURNING {_COLUMNS}", manager_id, thread_id)
        return dict(record)


async def restore(manager_id: str, thread_id: str, *, limit: int) -> dict[str, Any]:
    from .connection import transaction

    async with transaction() as conn:
        await _lock(conn, manager_id)
        row = await _locked_row(conn, manager_id, thread_id)
        if row["state"] != "archived":
            raise WrongState(row["state"])
        await _check_room(conn, manager_id, limit)
        await _check_free(conn, manager_id, row["name_key"])
        try:
            record = await conn.fetchrow(
                f"UPDATE operator_sessions SET state = 'active', archived_at = NULL "
                f"WHERE manager_id = $1 AND thread_id = $2 RETURNING {_COLUMNS}", manager_id, thread_id)
        except asyncpg.UniqueViolationError:
            raise NameTaken(row["name_key"]) from None
        return dict(record)


async def select_profile(manager_id: str, thread_id: str, profile_id: str | None, *,
                         conn: asyncpg.Connection | None = None) -> dict[str, Any]:
    """Store the Agent Profile of an active session (None follows Settings).

    Use the caller's transaction when it supplies a connection. An archived session keeps its choice.
    """
    from .connection import transaction

    if conn is None:
        async with transaction() as owned:
            return await select_profile(manager_id, thread_id, profile_id, conn=owned)
    row = await _locked_row(conn, manager_id, thread_id)
    if row["state"] != "active":
        raise WrongState(row["state"])
    record = await conn.fetchrow(
        f"UPDATE operator_sessions SET selected_profile_id = $3 WHERE manager_id = $1 AND thread_id = $2 "
        f"RETURNING {_COLUMNS}", manager_id, thread_id, profile_id)
    return dict(record)
