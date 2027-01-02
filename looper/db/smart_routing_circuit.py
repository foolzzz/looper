"""Database persistence and window-signal queries for ``routing_circuit_breaks``.

The ``routing_circuit_breaks`` table is introduced by Migration ``2890``
(``intelligence_loop_observability``). Read helpers degrade gracefully to empty
results when the table is not yet migrated so the main execution path stays
fail-safe before migration rollout.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

import asyncpg

from .connection import get_pool

Database = asyncpg.Pool | asyncpg.Connection

TABLE_NAME = "routing_circuit_breaks"
GLOBAL_PROJECT_ID = "__global__"

VALID_STATES = frozenset({"open", "half_open", "closed"})
VALID_TRIGGER_REASONS = frozenset(
    {"retry_rate_regression", "first_pass_drop", "cost_inversion", "manual_trip"}
)
VALID_EVAL_LEAD_STATUSES = frozenset({"pending", "exported", "dismissed"})


class CircuitTableUnavailableError(RuntimeError):
    """Raised on write operations when ``routing_circuit_breaks`` has not been migrated yet."""


def new_break_id() -> str:
    """Return a deterministic-prefix primary key ``rcb_<12 lowercase hex>``."""
    return f"rcb_{secrets.token_hex(6)}"


def normalize_project_scope(project_id: str | None) -> str:
    cleaned = (project_id or "").strip()
    return cleaned if cleaned else GLOBAL_PROJECT_ID


def _row_to_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    raw_tasks = row.get("sample_task_ids_json")
    if isinstance(raw_tasks, str):
        try:
            parsed_tasks = json.loads(raw_tasks)
        except json.JSONDecodeError:
            parsed_tasks = []
    elif isinstance(raw_tasks, list):
        parsed_tasks = list(raw_tasks)
    else:
        parsed_tasks = []

    def _iso(val: Any) -> str | None:
        if val is None:
            return None
        if isinstance(val, datetime):
            return val.isoformat()
        return str(val)

    return {
        "break_id": str(row["break_id"]),
        "project_id": str(row["project_id"]),
        "use_id": str(row["use_id"]),
        "state": str(row["state"]),
        "from_profile_id": str(row["from_profile_id"]),
        "fallback_profile_id": str(row["fallback_profile_id"]),
        "trigger_reason": str(row["trigger_reason"]),
        "window_days": int(row["window_days"]),
        "sample_size": int(row["sample_size"]),
        "routed_retry_rate": float(row["routed_retry_rate"]) if row.get("routed_retry_rate") is not None else None,
        "baseline_retry_rate": float(row["baseline_retry_rate"]) if row.get("baseline_retry_rate") is not None else None,
        "routed_mean_cost_usd": float(row["routed_mean_cost_usd"]) if row.get("routed_mean_cost_usd") is not None else None,
        "baseline_mean_cost_usd": float(row["baseline_mean_cost_usd"]) if row.get("baseline_mean_cost_usd") is not None else None,
        "sample_task_ids": [str(item) for item in parsed_tasks if item is not None],
        "eval_lead_status": str(row["eval_lead_status"]),
        "opened_at": _iso(row.get("opened_at")),
        "cooldown_until": _iso(row.get("cooldown_until")),
        "reset_at": _iso(row.get("reset_at")),
        "reset_by": str(row["reset_by"]) if row.get("reset_by") is not None else None,
        "reset_reason": str(row.get("reset_reason") or ""),
        "updated_at": _iso(row.get("updated_at")),
    }


async def table_exists(*, pool: Database | None = None) -> bool:
    conn = pool or get_pool()
    return bool(await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", TABLE_NAME))


async def get_active_circuit(
    project_id: str | None,
    use_id: str,
    *,
    pool: Database | None = None,
) -> dict[str, Any] | None:
    """Return the active (``open`` or ``half_open``) circuit record for ``(project_id, use_id)``, if any."""
    conn = pool or get_pool()
    if not await table_exists(pool=conn):
        return None
    scope = normalize_project_scope(project_id)
    row = await conn.fetchrow(
        """
        SELECT break_id, project_id, use_id, state, from_profile_id, fallback_profile_id,
               trigger_reason, window_days, sample_size, routed_retry_rate, baseline_retry_rate,
               routed_mean_cost_usd, baseline_mean_cost_usd, sample_task_ids_json,
               eval_lead_status, opened_at, cooldown_until, reset_at, reset_by,
               reset_reason, updated_at
        FROM routing_circuit_breaks
        WHERE project_id = $1 AND use_id = $2 AND state IN ('open', 'half_open')
        ORDER BY opened_at DESC
        LIMIT 1
        """,
        scope,
        use_id,
    )
    return _row_to_dict(row) if row is not None else None


async def list_circuits(
    *,
    project_id: str | None = None,
    use_id: str | None = None,
    state: str | None = None,
    limit: int = 50,
    pool: Database | None = None,
) -> list[dict[str, Any]]:
    """List circuit breaker records ordered by most recent ``opened_at``."""
    conn = pool or get_pool()
    if not await table_exists(pool=conn):
        return []
    clauses: list[str] = []
    args: list[Any] = []
    if project_id is not None:
        args.append(normalize_project_scope(project_id))
        clauses.append(f"project_id = ${len(args)}")
    if use_id is not None:
        args.append(use_id)
        clauses.append(f"use_id = ${len(args)}")
    if state is not None:
        args.append(state)
        clauses.append(f"state = ${len(args)}")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    args.append(max(1, min(int(limit), 200)))
    rows = await conn.fetch(
        f"""
        SELECT break_id, project_id, use_id, state, from_profile_id, fallback_profile_id,
               trigger_reason, window_days, sample_size, routed_retry_rate, baseline_retry_rate,
               routed_mean_cost_usd, baseline_mean_cost_usd, sample_task_ids_json,
               eval_lead_status, opened_at, cooldown_until, reset_at, reset_by,
               reset_reason, updated_at
        FROM routing_circuit_breaks
        {where}
        ORDER BY opened_at DESC
        LIMIT ${len(args)}
        """,
        *args,
    )
    return [_row_to_dict(row) for row in rows]


async def open_circuit(
    *,
    project_id: str | None,
    use_id: str,
    from_profile_id: str,
    fallback_profile_id: str,
    trigger_reason: str,
    window_days: int,
    sample_size: int,
    routed_retry_rate: float | None = None,
    baseline_retry_rate: float | None = None,
    routed_mean_cost_usd: float | None = None,
    baseline_mean_cost_usd: float | None = None,
    sample_task_ids: Sequence[str] = (),
    cooldown_hours: int = 24,
    pool: Database | None = None,
) -> dict[str, Any]:
    """Atomically open (or refresh an already active) circuit breaker for ``(project_id, use_id)``."""
    if trigger_reason not in VALID_TRIGGER_REASONS:
        raise ValueError(f"invalid trigger_reason: {trigger_reason!r}")
    conn = pool or get_pool()
    if not await table_exists(pool=conn):
        raise CircuitTableUnavailableError(
            "routing_circuit_breaks table is not available; apply migration 2890 first"
        )
    scope = normalize_project_scope(project_id)
    now = datetime.now(timezone.utc)
    cooldown_until = now + timedelta(hours=max(1, int(cooldown_hours)))
    tasks_json = json.dumps([str(t) for t in list(sample_task_ids)[:3]], ensure_ascii=False)

    existing = await conn.fetchrow(
        """
        SELECT break_id FROM routing_circuit_breaks
        WHERE project_id = $1 AND use_id = $2 AND state IN ('open', 'half_open')
        LIMIT 1
        """,
        scope,
        use_id,
    )
    if existing is not None:
        row = await conn.fetchrow(
            """
            UPDATE routing_circuit_breaks
            SET state = 'open',
                from_profile_id = $2,
                fallback_profile_id = $3,
                trigger_reason = $4,
                window_days = $5,
                sample_size = $6,
                routed_retry_rate = $7,
                baseline_retry_rate = $8,
                routed_mean_cost_usd = $9,
                baseline_mean_cost_usd = $10,
                sample_task_ids_json = $11::jsonb,
                eval_lead_status = 'pending',
                opened_at = $12,
                cooldown_until = $13,
                reset_at = NULL,
                updated_at = $12
            WHERE break_id = $1
            RETURNING break_id, project_id, use_id, state, from_profile_id, fallback_profile_id,
                      trigger_reason, window_days, sample_size, routed_retry_rate, baseline_retry_rate,
                      routed_mean_cost_usd, baseline_mean_cost_usd, sample_task_ids_json,
                      eval_lead_status, opened_at, cooldown_until, reset_at, reset_by,
                      reset_reason, updated_at
            """,
            existing["break_id"],
            from_profile_id,
            fallback_profile_id,
            trigger_reason,
            int(window_days),
            int(sample_size),
            routed_retry_rate,
            baseline_retry_rate,
            routed_mean_cost_usd,
            baseline_mean_cost_usd,
            tasks_json,
            now,
            cooldown_until,
        )
        return _row_to_dict(row)

    break_id = new_break_id()
    row = await conn.fetchrow(
        """
        INSERT INTO routing_circuit_breaks (
            break_id, project_id, use_id, state, from_profile_id, fallback_profile_id,
            trigger_reason, window_days, sample_size, routed_retry_rate, baseline_retry_rate,
            routed_mean_cost_usd, baseline_mean_cost_usd, sample_task_ids_json,
            eval_lead_status, opened_at, cooldown_until, reset_at, reset_by,
            reset_reason, updated_at
        )
        VALUES (
            $1, $2, $3, 'open', $4, $5,
            $6, $7, $8, $9, $10,
            $11, $12, $13::jsonb,
            'pending', $14, $15, NULL, NULL,
            '', $14
        )
        RETURNING break_id, project_id, use_id, state, from_profile_id, fallback_profile_id,
                  trigger_reason, window_days, sample_size, routed_retry_rate, baseline_retry_rate,
                  routed_mean_cost_usd, baseline_mean_cost_usd, sample_task_ids_json,
                  eval_lead_status, opened_at, cooldown_until, reset_at, reset_by,
                  reset_reason, updated_at
        """,
        break_id,
        scope,
        use_id,
        from_profile_id,
        fallback_profile_id,
        trigger_reason,
        int(window_days),
        int(sample_size),
        routed_retry_rate,
        baseline_retry_rate,
        routed_mean_cost_usd,
        baseline_mean_cost_usd,
        tasks_json,
        now,
        cooldown_until,
    )
    return _row_to_dict(row)


async def reset_circuit(
    break_id: str,
    *,
    target_state: str = "closed",
    reset_by: str = "operator",
    reset_reason: str = "",
    pool: Database | None = None,
) -> dict[str, Any] | None:
    """Transition an existing circuit break to ``closed`` (full reset) or ``half_open`` (5% probe)."""
    if target_state not in ("closed", "half_open"):
        raise ValueError("target_state must be 'closed' or 'half_open'")
    conn = pool or get_pool()
    if not await table_exists(pool=conn):
        raise CircuitTableUnavailableError(
            "routing_circuit_breaks table is not available; apply migration 2890 first"
        )
    now = datetime.now(timezone.utc)
    reset_at = now if target_state == "closed" else None
    row = await conn.fetchrow(
        """
        UPDATE routing_circuit_breaks
        SET state = $2,
            reset_at = $3,
            reset_by = $4,
            reset_reason = $5,
            updated_at = $6
        WHERE break_id = $1
        RETURNING break_id, project_id, use_id, state, from_profile_id, fallback_profile_id,
                  trigger_reason, window_days, sample_size, routed_retry_rate, baseline_retry_rate,
                  routed_mean_cost_usd, baseline_mean_cost_usd, sample_task_ids_json,
                  eval_lead_status, opened_at, cooldown_until, reset_at, reset_by,
                  reset_reason, updated_at
        """,
        break_id,
        target_state,
        reset_at,
        reset_by,
        reset_reason,
        now,
    )
    return _row_to_dict(row) if row is not None else None


async def query_window_signals(
    project_id: str | None,
    *,
    fast_profile_id: str,
    use_id: str | None = None,
    window_days: int = 14,
    pool: Database | None = None,
) -> dict[str, Any]:
    """Aggregate routed-fast vs baseline retry/first-pass/cost signals from ``step_attempts`` and ``task_outcomes``.

    Isolates samples by ``use_id`` when provided, separates routed-fast from pinned-fast runs
    when routing provenance is present, and assigns each ``(task_id, task_run_no)`` to a single
    mutually exclusive cost cohort (``routed``, ``baseline``, or ``mixed``) so one task's cost
    never appears in both comparison cohorts.

    Never treats ``unpriced_runs > 0`` as ``$0``: whenever any task in a cohort has
    ``unpriced_runs > 0``, that cohort reports ``cost_status = 'unknown'`` and
    ``mean_cost_usd = None``.
    """
    conn = pool or get_pool()
    since = datetime.now(timezone.utc) - timedelta(days=max(1, int(window_days)))
    proj_filter = None if (not project_id or project_id == GLOBAL_PROJECT_ID) else project_id
    use_filter = (use_id or "").strip() or None

    rows = await conn.fetch(
        """
        WITH scoped_attempts AS (
            SELECT a.task_id, a.task_run_no, a.step_key,
                   COUNT(*) AS attempts,
                   BOOL_OR(
                       CASE
                           WHEN lr.metadata ? 'smart_routing' THEN
                               COALESCE((lr.metadata->'smart_routing'->>'profile_switched')::boolean, false)
                               AND a.profile_id = $2
                           WHEN lr.metadata->'model_choice' ? 'chosen_by' THEN
                               (lr.metadata->'model_choice'->>'chosen_by' LIKE 'smart_routing:%')
                               AND a.profile_id = $2
                           ELSE a.profile_id = $2
                       END
                   ) AS used_fast,
                   BOOL_AND(a.trigger = 'first' AND a.decision = 'accept') AS first_pass,
                   BOOL_OR(a.attempt > 1) AS had_retry
            FROM step_attempts a
            JOIN tasks t ON t.id = a.task_id
            LEFT JOIN llm_records lr ON lr.id = a.worker_record_id
            WHERE a.decided_at >= $1
              AND ($3::text IS NULL OR t.project_id = $3)
              AND (
                  $4::text IS NULL
                  OR COALESCE(lr.metadata->'model_choice'->>'use_id', lr.run_kind, 'worker') = $4
              )
            GROUP BY a.task_id, a.task_run_no, a.step_key
        ),
        cohort_steps AS (
            SELECT CASE WHEN used_fast THEN 'routed' ELSE 'baseline' END AS cohort,
                   COUNT(*)::integer AS sample_size,
                   AVG(CASE WHEN had_retry THEN 1.0 ELSE 0.0 END) AS retry_rate,
                   AVG(CASE WHEN attempts = 1 AND first_pass THEN 1.0 ELSE 0.0 END) AS first_pass_rate
            FROM scoped_attempts
            GROUP BY 1
        ),
        task_cohorts AS (
            SELECT task_id, task_run_no,
                   CASE
                       WHEN BOOL_AND(used_fast) THEN 'routed'
                       WHEN NOT BOOL_OR(used_fast) THEN 'baseline'
                       ELSE 'mixed'
                   END AS cohort
            FROM scoped_attempts
            GROUP BY task_id, task_run_no
        ),
        mixed_summary AS (
            SELECT COUNT(*) FILTER (WHERE cohort = 'mixed')::integer AS mixed_task_runs
            FROM task_cohorts
        ),
        cohort_costs AS (
            SELECT tc.cohort,
                   COUNT(o.id)::integer AS outcome_count,
                   COALESCE(SUM(o.unpriced_runs), 0)::integer AS unpriced_runs,
                   AVG(o.provider_priced_usd + o.equivalent_usd) AS mean_cost_usd
            FROM task_cohorts tc
            JOIN task_outcomes o ON o.task_id = tc.task_id AND o.run_no = tc.task_run_no
            WHERE tc.cohort IN ('routed', 'baseline')
            GROUP BY 1
        )
        SELECT s.cohort, s.sample_size, s.retry_rate, s.first_pass_rate,
               c.outcome_count, c.unpriced_runs, c.mean_cost_usd,
               ms.mixed_task_runs
        FROM cohort_steps s
        LEFT JOIN cohort_costs c USING (cohort)
        CROSS JOIN mixed_summary ms
        """,
        since,
        fast_profile_id,
        proj_filter,
        use_filter,
    )

    top_rework_rows = await conn.fetch(
        """
        SELECT a.task_id, COUNT(*) AS attempts
        FROM step_attempts a
        JOIN tasks t ON t.id = a.task_id
        LEFT JOIN llm_records lr ON lr.id = a.worker_record_id
        WHERE a.decided_at >= $1
          AND a.profile_id = $2
          AND ($3::text IS NULL OR t.project_id = $3)
          AND (
              $4::text IS NULL
              OR COALESCE(lr.metadata->'model_choice'->>'use_id', lr.run_kind, 'worker') = $4
          )
          AND (
              NOT (lr.metadata ? 'smart_routing')
              OR COALESCE((lr.metadata->'smart_routing'->>'profile_switched')::boolean, false)
          )
          AND (a.attempt > 1 OR a.decision = 'fail')
        GROUP BY a.task_id
        ORDER BY attempts DESC, a.task_id ASC
        LIMIT 3
        """,
        since,
        fast_profile_id,
        proj_filter,
        use_filter,
    )
    top_rework = [str(r["task_id"]) for r in top_rework_rows]

    def _empty() -> dict[str, Any]:
        return {
            "sample_size": 0,
            "retry_rate": 0.0,
            "first_pass_rate": 1.0,
            "mean_cost_usd": None,
            "cost_status": "unknown",
            "top_rework_task_ids": [],
        }

    result: dict[str, Any] = {"routed": _empty(), "baseline": _empty(), "mixed_task_runs": 0}
    for row in rows:
        if row.get("mixed_task_runs") is not None:
            result["mixed_task_runs"] = int(row["mixed_task_runs"] or 0)
        cohort = str(row["cohort"])
        if cohort not in ("routed", "baseline"):
            continue
        outcome_count = int(row["outcome_count"] or 0)
        unpriced = int(row["unpriced_runs"] or 0)
        if outcome_count > 0 and unpriced == 0 and row["mean_cost_usd"] is not None:
            cost_status = "known"
            mean_cost_usd: float | None = float(row["mean_cost_usd"])
        else:
            cost_status = "unknown"
            mean_cost_usd = None
        result[cohort] = {
            "sample_size": int(row["sample_size"] or 0),
            "retry_rate": float(row["retry_rate"] or 0.0),
            "first_pass_rate": float(row["first_pass_rate"] or 0.0),
            "mean_cost_usd": mean_cost_usd,
            "cost_status": cost_status,
            "top_rework_task_ids": top_rework if cohort == "routed" else [],
        }
    return result
