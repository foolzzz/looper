"""The Claude session each resident agent resumes after a restart (``agent_sessions``).

One row per agent: ``manager``, or ``planner-<task_id>``. The session's
running totals are stored with its id, so a process that resumes the session
counts only its own spending (``run_usage.Usage``), and so are the runtime
type and the provider it belongs to and the Agent Profile that ran it last
(``runtimes.can_resume``). ``clean_start`` marks a session the user dropped
(the Manager's ``/new``): the next one starts without a resume brief. ``selected_profile_id`` is the Agent Profile the user chose for the
Manager's current session (``select_profile``); ``save_session`` never writes it.
``pending_handoff`` survives a failed first request, until the new session stores its context.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import asyncpg

from .connection import _connection, get_pool


def _parse_json_obj(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return dict(parsed) if isinstance(parsed, dict) else {}
    return dict(raw) if isinstance(raw, Mapping) else {}


def _parse_json_dict_list(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return []
    elif isinstance(raw, (list, tuple)):
        parsed = list(raw)
    else:
        return []
    if not isinstance(parsed, list):
        return []
    return [dict(item) for item in parsed if isinstance(item, Mapping)]


async def get_session(
    agent_id: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    """``{"session_id", "session_totals", "runtime_type", "provider_id", "profile_id", "clean_start",
    "selected_profile_id"}`` saved for ``agent_id``; None when nothing is saved.
    Includes ``pending_handoff`` only while a summary awaits the new session."""
    pool = pool or get_pool()
    row = await pool.fetchrow(
        "SELECT session_id, session_totals, runtime_type, provider_id, profile_id, clean_start, "
        "selected_profile_id, pending_handoff, context_tokens, "
        "provider_handle_chain, context_boundary_seq, context_receipts, compaction_gen "
        "FROM agent_sessions WHERE agent_id = $1", agent_id,
    )
    if row is None:
        return None
    totals = row["session_totals"]
    saved = {"session_id": row["session_id"], "session_totals": json.loads(totals) if isinstance(totals, str) else {},
             "runtime_type": row["runtime_type"], "provider_id": row["provider_id"],
             "profile_id": row["profile_id"], "clean_start": row["clean_start"],
             "selected_profile_id": row["selected_profile_id"],
             "provider_handle_chain": _parse_json_dict_list(row["provider_handle_chain"]),
             "context_boundary_seq": int(row["context_boundary_seq"] or 0),
             "context_receipts": _parse_json_obj(row["context_receipts"]),
             "compaction_gen": int(row["compaction_gen"] or 0)}
    if row["pending_handoff"] is not None:
        saved["pending_handoff"] = row["pending_handoff"]
    if row["context_tokens"] is not None:
        saved["context_tokens"] = row["context_tokens"]
    return saved


async def selects_profile(
    agent_id: str, profile_id: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> bool:
    """Whether ``agent_id``'s current session has ``profile_id`` selected."""
    pool = pool or get_pool()
    return bool(await pool.fetchval(
        "SELECT 1 FROM agent_sessions WHERE agent_id = $1 AND selected_profile_id = $2", agent_id, profile_id))


async def manager_sessions_selecting(
    profile_id: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> list[str]:
    """The ids of the Managers (``manager``, ``manager-…``) whose current session has ``profile_id`` selected."""
    pool = pool or get_pool()
    rows = await pool.fetch(
        "SELECT agent_id FROM agent_sessions WHERE (agent_id = 'manager' OR agent_id LIKE 'manager-%') "
        "AND selected_profile_id = $1 ORDER BY agent_id", profile_id)
    return [r["agent_id"] for r in rows]


async def select_profile(
    agent_id: str, profile_id: str | None, *, operator: bool = False,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> None:
    """Set the Agent Profile the user chose for ``agent_id``'s current session (None: follow Settings).

    Writes the choice and its source; with no row yet, inserts one without a session.
    """
    pool = pool or get_pool()
    await pool.execute(
        """
        INSERT INTO agent_sessions (agent_id, selected_profile_id, selected_profile_by_operator, updated_at)
        VALUES ($1, $2, $3, now())
        ON CONFLICT (agent_id) DO UPDATE SET selected_profile_id = EXCLUDED.selected_profile_id,
            selected_profile_by_operator = EXCLUDED.selected_profile_by_operator, updated_at = now()
        """,
        agent_id, profile_id, operator if profile_id is not None else None,
    )


async def save_session(
    agent_id: str,
    session_id: str | None,
    session_totals: Mapping[str, Any],
    *,
    runtime_type: str | None = None,
    provider_id: str | None = None,
    profile_id: str | None = None,
    clean_start: bool = False,
    pending_handoff: str | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> None:
    """Replace ``agent_id``'s session, with the runtime type and the provider it belongs to and the Agent Profile
    that ran it; a None ``session_id`` makes its next turn start a new one, without a resume brief when
    ``clean_start``."""
    from . import api_sessions

    pool = pool or get_pool()
    async with _connection(pool) as conn, conn.transaction():
        old = await conn.fetchrow(
            "SELECT session_id, runtime_type FROM agent_sessions WHERE agent_id = $1 FOR UPDATE", agent_id)
        if old and old["runtime_type"] == "api" and old["session_id"] is not None and old["session_id"] != session_id:
            await api_sessions.delete(old["session_id"], pool=conn)
        await conn.execute(
            """
            INSERT INTO agent_sessions (agent_id, session_id, session_totals, runtime_type, provider_id, profile_id,
                                        clean_start, pending_handoff, updated_at)
            VALUES ($1, $2, $3::jsonb, $4, $5, $6, $7, $8, now())
            ON CONFLICT (agent_id) DO UPDATE
            SET session_id = EXCLUDED.session_id, session_totals = EXCLUDED.session_totals,
                runtime_type = EXCLUDED.runtime_type, provider_id = EXCLUDED.provider_id,
                profile_id = EXCLUDED.profile_id, clean_start = EXCLUDED.clean_start,
                pending_handoff = EXCLUDED.pending_handoff,
                context_tokens = CASE WHEN agent_sessions.session_id IS DISTINCT FROM EXCLUDED.session_id
                                      THEN NULL ELSE agent_sessions.context_tokens END,
                last_turn_cost_usd = CASE WHEN agent_sessions.session_id IS DISTINCT FROM EXCLUDED.session_id
                                          THEN NULL ELSE agent_sessions.last_turn_cost_usd END,
                updated_at = now()
            """,
            agent_id, session_id, json.dumps(dict(session_totals)), runtime_type, provider_id, profile_id,
            clean_start, pending_handoff,
        )


async def save_measurements(
    agent_id: str, *, context_tokens: int | None, last_turn_cost_usd: float | None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> None:
    """Store this turn's measurements only; an unknown value clears the preceding turn's measurement."""
    pool = pool or get_pool()
    await pool.execute(
        "UPDATE agent_sessions SET context_tokens = $2, last_turn_cost_usd = $3 WHERE agent_id = $1",
        agent_id, context_tokens, last_turn_cost_usd,
    )


async def other_live_task_has_session(
    session_id: str, task_id: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> bool:
    """Whether a live task other than ``task_id`` stores ``session_id`` on its Planner (``planner-<id>``).

    Live is ``tasks.ACTIVE_STATUSES``. A restored schedule run uses this so two Planners do not continue one
    native session after reset has cleared the schedule's holder.
    """
    from .tasks import ACTIVE_STATUSES

    if not session_id:
        return False
    pool = pool or get_pool()
    return bool(await pool.fetchval(
        """
        SELECT EXISTS (
            SELECT 1 FROM tasks t
            JOIN agent_sessions s ON s.agent_id = 'planner-' || t.id
            WHERE t.id <> $1 AND s.session_id = $2 AND t.status = ANY($3::text[])
        )
        """,
        task_id, session_id, list(ACTIVE_STATUSES),
    ))


async def saved_sessions(*, pool: asyncpg.Pool | asyncpg.Connection | None = None) -> list[tuple[str, str | None]]:
    """``(agent_id, runtime_type)`` of every agent with a saved session to resume."""
    pool = pool or get_pool()
    rows = await pool.fetch("SELECT agent_id, runtime_type FROM agent_sessions WHERE session_id IS NOT NULL")
    return [(row["agent_id"], row["runtime_type"]) for row in rows]


async def leads_session(agent_id: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None) -> str | None:
    """The session of ``agent_id`` (a Manager) in which a leads search found leads, if any."""
    pool = pool or get_pool()
    return await pool.fetchval("SELECT leads_session_id FROM agent_sessions WHERE agent_id = $1", agent_id)


async def set_leads_session(agent_id: str, session_id: str, *,
                            pool: asyncpg.Pool | asyncpg.Connection | None = None) -> None:
    """A leads search found leads in ``session_id`` of ``agent_id`` (a Manager): its later task writes are marked."""
    pool = pool or get_pool()
    await pool.execute("INSERT INTO agent_sessions (agent_id, leads_session_id) VALUES ($1, $2) "
                       "ON CONFLICT (agent_id) DO UPDATE SET leads_session_id = EXCLUDED.leads_session_id", agent_id,
                       session_id)


async def update_context_receipts(
    agent_id: str,
    receipts: Mapping[str, Any],
    *,
    expected_compaction_gen: int | None = None,
    replace: bool = False,
    sync_compaction_gen: bool = False,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> bool:
    """Persist compact ``context_receipts`` on ``agent_sessions`` with optional ``compaction_gen`` CAS guard."""
    pool = pool or get_pool()
    payload = json.dumps(dict(receipts), ensure_ascii=False)
    expr = "$2::jsonb" if replace else "COALESCE(context_receipts, '{}'::jsonb) || $2::jsonb"
    if expected_compaction_gen is not None and sync_compaction_gen:
        status = await pool.execute(
            f"UPDATE agent_sessions SET context_receipts = {expr}, "
            "compaction_gen = GREATEST(compaction_gen, $3), updated_at = now() "
            "WHERE agent_id = $1 AND compaction_gen <= $3",
            agent_id, payload, int(expected_compaction_gen),
        )
    elif expected_compaction_gen is not None:
        status = await pool.execute(
            f"UPDATE agent_sessions SET context_receipts = {expr}, updated_at = now() "
            "WHERE agent_id = $1 AND compaction_gen = $3",
            agent_id, payload, int(expected_compaction_gen),
        )
    else:
        status = await pool.execute(
            f"UPDATE agent_sessions SET context_receipts = {expr}, updated_at = now() "
            "WHERE agent_id = $1",
            agent_id, payload,
        )
    return not status.endswith(" 0")


async def append_provider_handle_link(
    agent_id: str,
    link: Mapping[str, Any],
    *,
    max_links: int = 32,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> list[dict[str, Any]]:
    """Append one provider handle lineage entry to ``agent_sessions``."""
    pool = pool or get_pool()
    existing = await pool.fetchval(
        "SELECT provider_handle_chain FROM agent_sessions WHERE agent_id = $1",
        agent_id,
    )
    chain = _parse_json_dict_list(existing)
    chain.append(dict(link))
    if len(chain) > max_links:
        chain = chain[-max_links:]
    await pool.execute(
        "UPDATE agent_sessions SET provider_handle_chain = $2::jsonb, updated_at = now() "
        "WHERE agent_id = $1",
        agent_id, json.dumps(chain, ensure_ascii=False),
    )
    return chain


async def bump_compaction_gen(
    agent_id: str,
    *,
    clear_receipts: bool = True,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> int:
    """Increment ``compaction_gen`` on ``agent_sessions`` and optionally clear ``context_receipts``."""
    pool = pool or get_pool()
    if clear_receipts:
        val = await pool.fetchval(
            "UPDATE agent_sessions SET compaction_gen = compaction_gen + 1, "
            "context_receipts = '{}'::jsonb, updated_at = now() "
            "WHERE agent_id = $1 RETURNING compaction_gen",
            agent_id,
        )
    else:
        val = await pool.fetchval(
            "UPDATE agent_sessions SET compaction_gen = compaction_gen + 1, updated_at = now() "
            "WHERE agent_id = $1 RETURNING compaction_gen",
            agent_id,
        )
    return int(val or 0)
