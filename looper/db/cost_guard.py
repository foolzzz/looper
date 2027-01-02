"""Raw accounting evidence for the cost guard; never a model-visible record view."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from .connection import get_pool
from .llm_records import EQUIVALENT, RUN_KIND

_METADATA_PROJECTION = """(
    CASE WHEN r.metadata ? 'session_reset' THEN jsonb_build_object('session_reset', true) ELSE '{}'::jsonb END
    || CASE WHEN r.metadata ? 'session_profile' THEN jsonb_build_object('session_profile', true) ELSE '{}'::jsonb END
    || CASE WHEN r.metadata ? 'cost_guard' THEN jsonb_build_object('cost_guard', r.metadata->'cost_guard') ELSE '{}'::jsonb END
    || CASE WHEN r.status = 'running' AND r.metadata ? 'reservation'
            THEN jsonb_build_object('reservation', r.metadata->'reservation')
            WHEN r.status <> 'running' AND r.metadata ? 'reservation'
            THEN jsonb_build_object('reservation_token', r.metadata->'reservation'->>'token')
            ELSE '{}'::jsonb END
    || CASE WHEN r.status <> 'running' AND r.cost_usd IS NULL THEN (
            CASE WHEN r.metadata ? 'model_reported' THEN jsonb_build_object('model_reported', r.metadata->'model_reported') ELSE '{}'::jsonb END
            || CASE WHEN r.metadata ? 'unknown_price_models' THEN jsonb_build_object('unknown_price_models', r.metadata->'unknown_price_models') ELSE '{}'::jsonb END
            || CASE WHEN r.metadata ? 'pricing' THEN jsonb_build_object('pricing', r.metadata->'pricing') ELSE '{}'::jsonb END
            || CASE WHEN r.metadata ? 'profile' THEN jsonb_build_object('profile', jsonb_build_object(
                   'provider', jsonb_build_object('auth', r.metadata->'profile'->'provider'->>'auth'),
                   'runtime', jsonb_build_object('type', r.metadata->'profile'->'runtime'->>'type'))) ELSE '{}'::jsonb END
       ) ELSE '{}'::jsonb END
)"""


async def history(now: datetime, *, pool=None) -> list[dict]:
    pool = pool or get_pool()
    # Active tasks may have spent money before the sampling window. Running records from any day still reserve.
    # Split the OR predicates into UNION branches so PostgreSQL can use the created_at, running and task indexes,
    # and project only the small metadata fields accounting inspects instead of pulling full prompt/command blobs.
    rows = await pool.fetch(f"""
        WITH matched AS (
            SELECT id FROM llm_records WHERE created_at >= $1
            UNION
            SELECT id FROM llm_records WHERE status = 'running'
            UNION
            SELECT r.id FROM llm_records r
            JOIN tasks t ON t.id = r.task_id
            WHERE t.status NOT IN ('completed', 'failed', 'cancelled', 'stopped')
        )
        SELECT r.id, COALESCE(r.metadata->'cost_guard'->>'run_kind',
                    {RUN_KIND.replace('run_kind', 'r.run_kind').replace('agent_id', 'r.agent_id')},
                    r.metadata->'prompt_layers'->'role'->>'config_id') AS run_kind,
               r.task_id, COALESCE(t.schedule_id, r.metadata->>'cost_guard_schedule_id') AS schedule_id,
               r.created_at, r.status, r.cost_usd,
               r.input_tokens, r.output_tokens, r.cache_read_tokens, r.cache_creation_tokens,
               COALESCE(r.metadata->>'model_reported', r.model) AS model,
               {_METADATA_PROJECTION} AS metadata,
               CASE WHEN {EQUIVALENT.replace('metadata', 'r.metadata')} THEN 'equivalent_usd'
                    ELSE 'provider_priced_usd' END AS currency
        FROM matched m
        JOIN llm_records r ON r.id = m.id
        LEFT JOIN tasks t ON t.id = r.task_id
        ORDER BY r.created_at, r.id
    """, now - timedelta(days=30))
    result = []
    for row in rows:
        item = dict(row)
        item['metadata'] = json.loads(item['metadata']) if isinstance(item['metadata'], str) else item['metadata'] or {}
        result.append(item)
    return result


async def limits(*, now: datetime | None = None, pool=None) -> dict:
    pool = pool or get_pool()
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=30)
    tasks = await pool.fetch(
        "SELECT t.id, t.schedule_id, COALESCE(t.budget_usd, p.task_budget_usd) AS cap "
        "FROM tasks t JOIN projects p ON p.id = t.project_id "
        "WHERE t.status NOT IN ('completed', 'failed', 'cancelled', 'stopped') "
        "OR t.created_at >= $1 OR t.updated_at >= $1",
        cutoff,
    )
    schedules = await pool.fetch("SELECT id, daily_budget_usd, daily_budget_equivalent_usd FROM schedules")
    return {'tasks': {r['id']: {'cap': float(r['cap']) if r['cap'] is not None else None,
                               'schedule_id': r['schedule_id']} for r in tasks},
            'schedules': {r['id']: _schedule_caps(r) for r in schedules}}


async def context(task_id: str | None, schedule_id: str | None, *, pool=None) -> dict:
    """Read small configuration rows before admission, including tasks created after startup."""
    pool = pool or get_pool()
    result = {'tasks': {}, 'schedules': {}}
    if task_id:
        row = await pool.fetchrow(
            "SELECT t.id, t.schedule_id, COALESCE(t.budget_usd, p.task_budget_usd) AS cap "
            "FROM tasks t JOIN projects p ON p.id = t.project_id WHERE t.id = $1", task_id)
        if row:
            result['tasks'][task_id] = {'cap': float(row['cap']) if row['cap'] is not None else None,
                                         'schedule_id': row['schedule_id']}
            schedule_id = schedule_id or row['schedule_id']
    if schedule_id:
        row = await pool.fetchrow("SELECT daily_budget_usd, daily_budget_equivalent_usd FROM schedules WHERE id = $1", schedule_id)
        if row:
            result['schedules'][schedule_id] = _schedule_caps(row)
    return result


def _schedule_caps(row):
    return {key: float(row[column]) if row[column] is not None else None
            for key, column in (('usd', 'daily_budget_usd'), ('equivalent_usd', 'daily_budget_equivalent_usd'))}
