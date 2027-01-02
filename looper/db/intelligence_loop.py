"""Database reads and writes for M3 Track A intelligence-loop observability and eval flywheel exports."""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

import asyncpg

from .connection import get_pool

Database = asyncpg.Pool | asyncpg.Connection

_VALID_EVENT_KINDS = frozenset({
    "prompt_inject",
    "guardrail_event",
    "false_positive_override",
    "tidy_run",
    "tidy_undo",
})
_VALID_TIERS = frozenset({"", "tier1_soul", "tier2_hot_memory", "tier3_topic", "tier4_archive"})
_VALID_OUTCOMES = frozenset({
    "ok",
    "hit",
    "miss",
    "blocked",
    "restored",
    "applied",
    "skipped",
    "undone",
    "error",
})


def _parse_json(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, type(default)):
                return parsed
        except ValueError:
            return default
    return default


def _iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value) if value is not None else None


async def record_bot_memory_telemetry(
    bot_id: str,
    event_kind: str,
    *,
    doc_key: str = "",
    tier: str = "",
    session_key: str | None = None,
    guardrail_code: str | None = None,
    outcome: str = "ok",
    injected_chars: int = 0,
    batch_id: str | None = None,
    meta: Mapping[str, Any] | None = None,
    created_at: datetime | None = None,
    pool: Database | None = None,
) -> str:
    """Insert one bot-memory telemetry event and return its generated ``bmt_*`` event_id."""
    if event_kind not in _VALID_EVENT_KINDS:
        raise ValueError(f"unsupported telemetry event_kind: {event_kind!r}")
    clean_tier = tier if tier in _VALID_TIERS else ""
    clean_outcome = outcome if outcome in _VALID_OUTCOMES else "ok"
    chars = max(0, int(injected_chars or 0))
    event_id = f"bmt_{uuid.uuid4().hex[:12]}"
    ts = created_at or datetime.now(timezone.utc)
    meta_json = json.dumps(dict(meta or {}), ensure_ascii=False)
    db = pool or get_pool()
    await db.execute(
        """
        INSERT INTO bot_memory_telemetry_events (
            event_id, bot_id, event_kind, doc_key, tier, session_key,
            guardrail_code, outcome, injected_chars, batch_id, meta_json, created_at
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11::jsonb, $12)
        """,
        event_id,
        bot_id.strip()[:96],
        event_kind,
        (doc_key or "")[:200],
        clean_tier,
        session_key[:256] if session_key else None,
        guardrail_code[:96] if guardrail_code else None,
        clean_outcome,
        chars,
        batch_id[:96] if batch_id else None,
        meta_json,
        ts,
    )
    return event_id


async def recent_guardrail_event_for_doc(
    bot_id: str,
    doc_key: str,
    *,
    within_hours: int = 24,
    now: datetime | None = None,
    pool: Database | None = None,
) -> dict[str, Any] | None:
    """Return the most recent guardrail event on ``(bot_id, doc_key)`` within ``within_hours``."""
    since = (now or datetime.now(timezone.utc)) - timedelta(hours=max(1, int(within_hours)))
    db = pool or get_pool()
    row = await db.fetchrow(
        """
        SELECT event_id, guardrail_code, outcome, created_at
        FROM bot_memory_telemetry_events
        WHERE bot_id = $1
          AND doc_key = $2
          AND event_kind = 'guardrail_event'
          AND created_at >= $3
        ORDER BY created_at DESC
        LIMIT 1
        """,
        bot_id,
        doc_key,
        since,
    )
    if row is None:
        return None
    return {
        "event_id": row["event_id"],
        "guardrail_code": row["guardrail_code"],
        "outcome": row["outcome"],
        "created_at": _iso(row["created_at"]),
    }


async def bot_memory_telemetry_rows(
    since: datetime,
    until: datetime,
    *,
    bot_id: str | None = None,
    limit: int = 5000,
    pool: Database | None = None,
) -> list[dict[str, Any]]:
    """Read bounded bot-memory telemetry rows in ``[since, until)``."""
    db = pool or get_pool()
    rows = await db.fetch(
        """
        SELECT event_id, bot_id, event_kind, doc_key, tier, session_key,
               guardrail_code, outcome, injected_chars, batch_id, meta_json, created_at
        FROM bot_memory_telemetry_events
        WHERE created_at >= $1 AND created_at < $2
          AND ($3::text IS NULL OR bot_id = $3)
        ORDER BY created_at DESC
        LIMIT $4
        """,
        since,
        until,
        bot_id,
        max(1, min(int(limit), 20000)),
    )
    result: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["meta_json"] = _parse_json(item.get("meta_json"), {})
        result.append(item)
    return result


async def unpriced_run_rows(
    since: datetime,
    until: datetime,
    *,
    project_id: str | None = None,
    limit: int = 500,
    pool: Database | None = None,
) -> list[dict[str, Any]]:
    """Read ended ``llm_records`` rows with ``cost_usd IS NULL`` in ``[since, until)``."""
    db = pool or get_pool()
    rows = await db.fetch(
        """
        SELECT r.id, r.agent_id, r.task_id, r.session_id, r.status, r.model,
               r.input_tokens, r.output_tokens, r.cache_read_tokens, r.cache_creation_tokens,
               r.error, r.metadata, r.created_at, r.finished_at, r.run_kind,
               r.failure_class, r.failure_cause, t.project_id
        FROM llm_records r
        LEFT JOIN tasks t ON t.id = r.task_id
        WHERE r.created_at >= $1 AND r.created_at < $2
          AND r.status <> 'running'
          AND r.cost_usd IS NULL
          AND ($3::text IS NULL OR t.project_id = $3)
        ORDER BY r.created_at DESC, r.id DESC
        LIMIT $4
        """,
        since,
        until,
        project_id,
        max(1, min(int(limit), 2000)),
    )
    result: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["metadata"] = _parse_json(item.get("metadata"), {})
        item["created_at"] = _iso(item.get("created_at"))
        item["finished_at"] = _iso(item.get("finished_at"))
        result.append(item)
    return result


async def ended_llm_run_counts(
    since: datetime,
    until: datetime,
    *,
    project_id: str | None = None,
    pool: Database | None = None,
) -> tuple[int, int]:
    """Count all ended and unpriced ``llm_records`` rows in ``[since, until)`` in one query."""
    db = pool or get_pool()
    row = await db.fetchrow(
        """
        SELECT count(*)::bigint AS total_ended,
               count(*) FILTER (WHERE r.cost_usd IS NULL)::bigint AS total_unpriced
        FROM llm_records r
        LEFT JOIN tasks t ON t.id = r.task_id
        WHERE r.created_at >= $1 AND r.created_at < $2
          AND r.status <> 'running'
          AND ($3::text IS NULL OR t.project_id = $3)
        """,
        since,
        until,
        project_id,
    )
    if row is None:
        return 0, 0
    return int(row["total_ended"] or 0), int(row["total_unpriced"] or 0)


async def total_ended_llm_runs(
    since: datetime,
    until: datetime,
    *,
    project_id: str | None = None,
    pool: Database | None = None,
) -> int:
    """Count all ended ``llm_records`` rows in ``[since, until)``."""
    total_ended, _ = await ended_llm_run_counts(since, until, project_id=project_id, pool=pool)
    return total_ended


async def pricing_catalog_snapshot(*, pool: Database | None = None) -> dict[str, Any]:
    """Read provider, model, profile, and gateway-alias pricing metadata for root-cause classification."""
    db = pool or get_pool()
    providers = [
        dict(row)
        for row in await db.fetch(
            "SELECT id, vendor_type, auth, oauth_runtime_type, enabled FROM llm_providers"
        )
    ]
    models = [
        dict(row)
        for row in await db.fetch(
            """
            SELECT id, provider_id, protocol, name,
                   input_usd_per_mtok, output_usd_per_mtok,
                   cache_read_usd_per_mtok, cache_write_usd_per_mtok
            FROM llm_models
            ORDER BY catalog_order ASC, name ASC, id ASC
            """
        )
    ]
    profiles = [
        dict(row)
        for row in await db.fetch("SELECT id, name, model_id FROM agent_profiles")
    ]
    aliases = [
        dict(row)
        for row in await db.fetch("SELECT alias, model_id FROM gateway_aliases")
    ]
    return {
        "providers": providers,
        "models": models,
        "profiles": profiles,
        "aliases": aliases,
    }


async def routing_health_summary(
    since: datetime,
    until: datetime,
    *,
    project_id: str | None = None,
    pool: Database | None = None,
) -> dict[str, Any]:
    """Loosely-coupled read-only summary from ``routing_circuit_breaks`` and ``llm_records`` routing tags."""
    db = pool or get_pool()
    cb_row = await db.fetchrow(
        """
        SELECT
            count(*) FILTER (WHERE state IN ('open', 'half_open')) AS active_open_circuits,
            count(*) FILTER (WHERE opened_at >= $1 AND opened_at < $2) AS circuit_breaks_in_window,
            count(*) FILTER (WHERE eval_lead_status = 'pending') AS pending_circuit_break_leads
        FROM routing_circuit_breaks
        WHERE $3::text IS NULL OR project_id = $3
        """,
        since,
        until,
        project_id,
    )
    run_row = await db.fetchrow(
        """
        SELECT
            count(*) FILTER (
                WHERE (r.metadata ? 'smart_routing')
                   OR (r.metadata ? 'routing_tier')
            ) AS routed_turns,
            count(*) FILTER (
                WHERE COALESCE(r.metadata->'smart_routing'->>'tier', r.metadata->>'routing_tier') = 'fast'
            ) AS fast_turns,
            count(*) FILTER (
                WHERE (
                    (r.metadata ? 'smart_routing')
                    OR (r.metadata ? 'routing_tier')
                )
                  AND r.cost_usd IS NULL
            ) AS routed_unpriced_turns,
            COALESCE(
                sum(
                    CASE
                        WHEN (r.metadata->'smart_routing'->>'estimated_savings_usd') ~ '^-?[0-9]+(\\.[0-9]+)?$'
                        THEN (r.metadata->'smart_routing'->>'estimated_savings_usd')::double precision
                        ELSE 0.0
                    END
                ) FILTER (
                    WHERE (r.metadata ? 'smart_routing') AND r.cost_usd IS NOT NULL
                ),
                0.0
            ) AS raw_savings_usd,
            count(*) FILTER (
                WHERE (r.metadata->'smart_routing'->>'estimated_savings_usd') ~ '^-?[0-9]+(\\.[0-9]+)?$'
                  AND r.cost_usd IS NOT NULL
            ) AS priced_savings_turns
        FROM llm_records r
        LEFT JOIN tasks t ON t.id = r.task_id
        WHERE r.created_at >= $1 AND r.created_at < $2
          AND r.status <> 'running'
          AND ($3::text IS NULL OR t.project_id = $3)
        """,
        since,
        until,
        project_id,
    )
    routed_turns = int((run_row["routed_turns"] if run_row else 0) or 0)
    fast_turns = int((run_row["fast_turns"] if run_row else 0) or 0)
    routed_unpriced = int((run_row["routed_unpriced_turns"] if run_row else 0) or 0)
    priced_savings_turns = int((run_row["priced_savings_turns"] if run_row else 0) or 0)
    estimated_savings: float | None = None
    if routed_turns > 0 and routed_unpriced == 0 and priced_savings_turns > 0:
        estimated_savings = round(float(run_row["raw_savings_usd"] or 0.0), 6)
    return {
        "routed_turns": routed_turns,
        "fast_share": round(fast_turns / routed_turns, 4) if routed_turns > 0 else 0.0,
        "active_open_circuits": int((cb_row["active_open_circuits"] if cb_row else 0) or 0),
        "circuit_breaks_in_window": int((cb_row["circuit_breaks_in_window"] if cb_row else 0) or 0),
        "estimated_savings_usd": estimated_savings,
        "pending_circuit_break_leads": int((cb_row["pending_circuit_break_leads"] if cb_row else 0) or 0),
    }


async def record_eval_flywheel_export(
    *,
    case_id: str,
    source_kind: str,
    source_ref: str,
    task_id: str | None,
    target_mode: str,
    export_path: str,
    redaction_sha256: str,
    ci_gate_status: str = "pending",
    created_by: str = "operator",
    circuit_break_id: str | None = None,
    pool: Database | None = None,
) -> dict[str, Any]:
    """Upsert an export ledger entry in ``eval_flywheel_exports``."""
    db = pool or get_pool()
    export_id = f"efe_{uuid.uuid4().hex[:12]}"
    now = datetime.now(timezone.utc)
    row = await db.fetchrow(
        """
        INSERT INTO eval_flywheel_exports (
            export_id, case_id, source_kind, source_ref, task_id,
            target_mode, export_path, redaction_sha256, ci_gate_status,
            created_by, created_at, updated_at
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $11)
        ON CONFLICT (case_id) DO UPDATE SET
            source_kind = EXCLUDED.source_kind,
            source_ref = EXCLUDED.source_ref,
            task_id = EXCLUDED.task_id,
            target_mode = EXCLUDED.target_mode,
            export_path = EXCLUDED.export_path,
            redaction_sha256 = EXCLUDED.redaction_sha256,
            ci_gate_status = EXCLUDED.ci_gate_status,
            updated_at = EXCLUDED.updated_at
        RETURNING export_id, case_id, source_kind, source_ref, task_id,
                  target_mode, export_path, redaction_sha256, ci_gate_status,
                  last_smoke_at, created_by, created_at, updated_at
        """,
        export_id,
        case_id,
        source_kind,
        source_ref,
        task_id,
        target_mode,
        export_path,
        redaction_sha256,
        ci_gate_status,
        created_by,
        now,
    )
    if circuit_break_id:
        await db.execute(
            """
            UPDATE routing_circuit_breaks
            SET eval_lead_status = 'exported', updated_at = $2
            WHERE break_id = $1 AND eval_lead_status = 'pending'
            """,
            circuit_break_id,
            now,
        )
    return _export_row_to_dict(row)


def _export_row_to_dict(row: Any) -> dict[str, Any]:
    return {
        "export_id": row["export_id"],
        "case_id": row["case_id"],
        "source_kind": row["source_kind"],
        "source_ref": row["source_ref"],
        "task_id": row["task_id"],
        "target_mode": row["target_mode"],
        "export_path": row["export_path"],
        "redaction_sha256": row["redaction_sha256"],
        "ci_gate_status": row["ci_gate_status"],
        "last_smoke_at": _iso(row["last_smoke_at"]),
        "created_by": row["created_by"],
        "created_at": _iso(row["created_at"]),
        "updated_at": _iso(row["updated_at"]),
    }


async def list_eval_flywheel_exports(
    *,
    source_kind: str | None = None,
    target_mode: str | None = None,
    limit: int = 100,
    pool: Database | None = None,
) -> list[dict[str, Any]]:
    """List recorded eval flywheel exports ordered newest-first."""
    db = pool or get_pool()
    rows = await db.fetch(
        """
        SELECT export_id, case_id, source_kind, source_ref, task_id,
               target_mode, export_path, redaction_sha256, ci_gate_status,
               last_smoke_at, created_by, created_at, updated_at
        FROM eval_flywheel_exports
        WHERE ($1::text IS NULL OR source_kind = $1)
          AND ($2::text IS NULL OR target_mode = $2)
        ORDER BY created_at DESC, export_id DESC
        LIMIT $3
        """,
        source_kind,
        target_mode,
        max(1, min(int(limit), 500)),
    )
    return [_export_row_to_dict(row) for row in rows]


async def eval_flywheel_export_counts(*, pool: Database | None = None) -> dict[str, Any]:
    """Return export counts and CI gate pass summary from ``eval_flywheel_exports``."""
    db = pool or get_pool()
    row = await db.fetchrow(
        """
        SELECT
            count(*) AS total_exports,
            count(*) FILTER (WHERE target_mode = 'repo_evals') AS repo_exports,
            count(*) FILTER (WHERE ci_gate_status = 'passed') AS passed_exports,
            count(*) FILTER (WHERE ci_gate_status IN ('passed', 'failed')) AS evaluated_exports
        FROM eval_flywheel_exports
        """
    )
    evaluated = int((row["evaluated_exports"] if row else 0) or 0)
    passed = int((row["passed_exports"] if row else 0) or 0)
    return {
        "total_exports": int((row["total_exports"] if row else 0) or 0),
        "repo_exports": int((row["repo_exports"] if row else 0) or 0),
        "last_smoke_pass_rate": round(passed / evaluated, 4) if evaluated > 0 else None,
    }


async def fetch_task_failure_context(
    task_id: str,
    *,
    pool: Database | None = None,
) -> dict[str, Any] | None:
    """Fetch minimal task and step-attempt failure/rework context for eval case export."""
    db = pool or get_pool()
    task_row = await db.fetchrow(
        """
        SELECT id, project_id, status, requirement, result_summary, error, created_at, completed_at
        FROM tasks
        WHERE id = $1
        """,
        task_id,
    )
    if task_row is None:
        return None
    attempt_rows = await db.fetch(
        """
        SELECT step_key, task_run_no, attempt, trigger, profile_id,
               run_outcome, review_outcome, blocking_findings, decision, failure_kind,
               started_at, decided_at
        FROM step_attempts
        WHERE task_id = $1
        ORDER BY task_run_no DESC, step_key ASC, attempt ASC
        LIMIT 100
        """,
        task_id,
    )
    outcome_row = await db.fetchrow(
        """
        SELECT run_no, outcome, stop_cause, failure_kind, ended_at
        FROM task_outcomes
        WHERE task_id = $1
        ORDER BY run_no DESC
        LIMIT 1
        """,
        task_id,
    )
    return {
        "task_id": task_row["id"],
        "project_id": task_row["project_id"],
        "status": task_row["status"],
        "requirement": task_row["requirement"] or "",
        "result_summary": task_row["result_summary"] or "",
        "error": task_row["error"] or "",
        "created_at": _iso(task_row["created_at"]),
        "completed_at": _iso(task_row["completed_at"]),
        "latest_outcome": dict(outcome_row) if outcome_row else None,
        "attempts": [dict(r) for r in attempt_rows],
    }


async def fetch_circuit_break_context(
    break_id: str,
    *,
    pool: Database | None = None,
) -> dict[str, Any] | None:
    """Fetch one routing circuit break record and optional linked task contexts."""
    db = pool or get_pool()
    row = await db.fetchrow(
        """
        SELECT break_id, project_id, use_id, state, from_profile_id, fallback_profile_id,
               trigger_reason, window_days, sample_size,
               routed_retry_rate, baseline_retry_rate,
               routed_mean_cost_usd, baseline_mean_cost_usd,
               sample_task_ids_json, eval_lead_status, opened_at
        FROM routing_circuit_breaks
        WHERE break_id = $1
        """,
        break_id,
    )
    if row is None:
        return None
    item = dict(row)
    item["sample_task_ids"] = [
        str(tid) for tid in _parse_json(item.pop("sample_task_ids_json", "[]"), []) if str(tid).strip()
    ]
    item["opened_at"] = _iso(item.get("opened_at"))
    return item


async def completed_task_cost_rows(
    since: datetime,
    until: datetime,
    *,
    project_id: str | None = None,
    pool: Database | None = None,
) -> list[dict[str, Any]]:
    """Read each task's latest outcome row ended in ``[since, until)`` for cost-per-completed-task summary."""
    db = pool or get_pool()
    rows = await db.fetch(
        """
        WITH ended AS (
            SELECT o.task_id, o.run_no, o.outcome, o.provider_priced_usd, o.equivalent_usd, o.unpriced_runs,
                   row_number() OVER (PARTITION BY o.task_id ORDER BY o.run_no DESC) = 1 AS last
            FROM task_outcomes o
            JOIN tasks t ON t.id = o.task_id
            WHERE o.ended_at >= $1 AND o.ended_at < $2
              AND ($3::text IS NULL OR t.project_id = $3)
        )
        SELECT task_id, run_no, outcome, provider_priced_usd, equivalent_usd, unpriced_runs, last
        FROM ended
        """,
        since,
        until,
        project_id,
    )
    return [dict(row) for row in rows]


async def list_failure_rework_candidates(
    since: datetime,
    until: datetime,
    *,
    project_id: str | None = None,
    limit: int = 20,
    pool: Database | None = None,
) -> list[dict[str, Any]]:
    """List failed, multi-retry, or circuit-break tasks in ``[since, until)`` for 1-click eval export."""
    db = pool or get_pool()
    rows = await db.fetch(
        """
        WITH retry_stats AS (
            SELECT task_id,
                   max(attempt) AS max_attempt,
                   count(*) FILTER (WHERE failure_kind IS NOT NULL) AS failed_attempts,
                   array_remove(array_agg(DISTINCT failure_kind), NULL) AS failure_kinds
            FROM step_attempts
            WHERE started_at >= $1 AND started_at < $2
            GROUP BY task_id
        )
        SELECT t.id AS task_id,
               t.project_id,
               t.status,
               left(t.requirement, 160) AS title,
               COALESCE(rs.max_attempt, 1) AS max_attempt,
               COALESCE(rs.failed_attempts, 0) AS failed_attempts,
               COALESCE(rs.failure_kinds, ARRAY[]::text[]) AS failure_kinds,
               t.updated_at
        FROM tasks t
        LEFT JOIN retry_stats rs ON rs.task_id = t.id
        WHERE t.updated_at >= $1 AND t.updated_at < $2
          AND ($3::text IS NULL OR t.project_id = $3)
          AND (
              t.status IN ('failed', 'attention', 'blocked')
              OR COALESCE(rs.max_attempt, 0) >= 2
              OR COALESCE(rs.failed_attempts, 0) >= 1
          )
        ORDER BY COALESCE(rs.max_attempt, 1) DESC, t.updated_at DESC
        LIMIT $4
        """,
        since,
        until,
        project_id,
        max(1, min(int(limit), 100)),
    )
    out: list[dict[str, Any]] = []
    for row in rows:
        out.append({
            "source_kind": "task_rework",
            "task_id": row["task_id"],
            "circuit_break_id": None,
            "project_id": row["project_id"],
            "status": row["status"],
            "title": row["title"] or row["task_id"],
            "max_attempt": int(row["max_attempt"] or 1),
            "failed_attempts": int(row["failed_attempts"] or 0),
            "failure_kinds": list(row["failure_kinds"] or ()),
            "updated_at": _iso(row["updated_at"]),
        })
    return out
