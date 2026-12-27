"""PostgreSQL persistence for event-driven Automations and Automation runs (migration 2850)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

import asyncpg

from .connection import get_pool

VALID_KINDS: frozenset[str] = frozenset({"cron", "event", "watch_pr", "once"})
VALID_EVENT_SOURCES: frozenset[str] = frozenset({
    "webhook",
    "entity_watch",
    "internal_bus",
    "work_item",
})
VALID_RUN_STATUSES: frozenset[str] = frozenset({
    "pending",
    "running",
    "skipped_precheck",
    "folded",
    "succeeded",
    "failed",
    "circuit_broken",
    "denied_sender",
    "timed_out",
})
ACTIVE_RUN_STATUSES: frozenset[str] = frozenset({"pending", "running"})

MAX_FOLDED_EVENTS = 20
DEFAULT_ONCE_DEADLINE_DAYS = 7
MAX_SUBJECT_KEY_CHARS = 200
MAX_PRECHECK_TIMEOUT_SEC = 300
MAX_FIX_ATTEMPTS_LIMIT = 10

_AUTOMATION_COLUMNS = (
    "automation_id, name, kind, enabled, manager_id, project_id, "
    "cron, timezone, event_source, event_filter_json, "
    "precheck_command, precheck_timeout_sec, precheck_work_dir, "
    "subject_key_template, once, deadline_at, fired_once_at, "
    "target_session_key, origin_dispatch_id, work_item_id, prompt_template, "
    "entity_ref, max_fix_attempts, fix_attempts_used, who_can_ask_json, owner_gate, "
    "next_fire_at, last_fired_at, metadata_json, created_at, updated_at"
)

_RUN_COLUMNS = (
    "run_id, automation_id, subject_key, status, trigger_reason, "
    "folded_count, folded_events_json, precheck_exit_code, "
    "precheck_stdout_tail, precheck_stderr_tail, llm_tokens_used, "
    "target_ref, error, started_at, finished_at"
)


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _parse_json(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return default
        return parsed
    return value


def _automation_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    event_filter = _parse_json(row["event_filter_json"], {})
    who_can_ask = _parse_json(row["who_can_ask_json"], [])
    metadata = _parse_json(row["metadata_json"], {})
    return {
        "automation_id": str(row["automation_id"]),
        "name": str(row["name"]),
        "kind": str(row["kind"]),
        "enabled": bool(row["enabled"]),
        "manager_id": str(row["manager_id"]),
        "project_id": str(row["project_id"]) if row["project_id"] is not None else None,
        "cron": str(row["cron"]) if row["cron"] is not None else None,
        "timezone": str(row["timezone"] or "UTC"),
        "event_source": str(row["event_source"]) if row["event_source"] is not None else None,
        "event_filter": dict(event_filter) if isinstance(event_filter, Mapping) else {},
        "precheck_command": str(row["precheck_command"]) if row["precheck_command"] is not None else None,
        "precheck_timeout_sec": int(row["precheck_timeout_sec"]),
        "precheck_work_dir": str(row["precheck_work_dir"] or ""),
        "subject_key_template": str(row["subject_key_template"] or ""),
        "once": bool(row["once"]),
        "deadline_at": _iso(row["deadline_at"]),
        "fired_once_at": _iso(row["fired_once_at"]),
        "target_session_key": str(row["target_session_key"]) if row["target_session_key"] is not None else None,
        "origin_dispatch_id": str(row["origin_dispatch_id"]) if row["origin_dispatch_id"] is not None else None,
        "work_item_id": str(row["work_item_id"]) if row["work_item_id"] is not None else None,
        "prompt_template": str(row["prompt_template"] or ""),
        "entity_ref": str(row["entity_ref"]) if row["entity_ref"] is not None else None,
        "max_fix_attempts": int(row["max_fix_attempts"]),
        "fix_attempts_used": int(row["fix_attempts_used"]),
        "who_can_ask": [str(item) for item in who_can_ask] if isinstance(who_can_ask, Sequence) and not isinstance(who_can_ask, (str, bytes)) else [],
        "owner_gate": bool(row["owner_gate"]),
        "next_fire_at": _iso(row["next_fire_at"]),
        "last_fired_at": _iso(row["last_fired_at"]),
        "metadata": dict(metadata) if isinstance(metadata, Mapping) else {},
        "created_at": _iso(row["created_at"]),
        "updated_at": _iso(row["updated_at"]),
    }


def _run_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    folded_events = _parse_json(row["folded_events_json"], [])
    return {
        "run_id": str(row["run_id"]),
        "automation_id": str(row["automation_id"]),
        "subject_key": str(row["subject_key"] or ""),
        "status": str(row["status"]),
        "trigger_reason": str(row["trigger_reason"] or ""),
        "folded_count": int(row["folded_count"]),
        "folded_events": list(folded_events) if isinstance(folded_events, list) else [],
        "precheck_exit_code": int(row["precheck_exit_code"]) if row["precheck_exit_code"] is not None else None,
        "precheck_stdout_tail": str(row["precheck_stdout_tail"] or ""),
        "precheck_stderr_tail": str(row["precheck_stderr_tail"] or ""),
        "llm_tokens_used": int(row["llm_tokens_used"]),
        "target_ref": str(row["target_ref"] or ""),
        "error": str(row["error"] or ""),
        "started_at": _iso(row["started_at"]),
        "finished_at": _iso(row["finished_at"]),
    }


def normalize_subject_key(value: str | None) -> str:
    """Trim and bound a subject key to ``MAX_SUBJECT_KEY_CHARS``."""
    if not value:
        return ""
    cleaned = " ".join(str(value).strip().split())
    return cleaned[:MAX_SUBJECT_KEY_CHARS]


def _coerce_datetime(value: datetime | str | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _normalize_who_can_ask(items: Sequence[str] | None) -> list[str]:
    if not items:
        return []
    seen: list[str] = []
    for raw in items:
        cleaned = str(raw).strip().lstrip("@")
        if cleaned and cleaned not in seen:
            seen.append(cleaned)
    return seen


async def create_automation(
    *,
    name: str,
    kind: str,
    enabled: bool = True,
    manager_id: str = "manager",
    project_id: str | None = None,
    cron: str | None = None,
    timezone_name: str = "UTC",
    event_source: str | None = None,
    event_filter: Mapping[str, Any] | None = None,
    precheck_command: str | None = None,
    precheck_timeout_sec: int = 30,
    precheck_work_dir: str = "",
    subject_key_template: str = "",
    once: bool = False,
    deadline_at: datetime | str | None = None,
    target_session_key: str | None = None,
    origin_dispatch_id: str | None = None,
    work_item_id: str | None = None,
    prompt_template: str = "",
    entity_ref: str | None = None,
    max_fix_attempts: int = 2,
    who_can_ask: Sequence[str] | None = None,
    owner_gate: bool = True,
    next_fire_at: datetime | str | None = None,
    metadata: Mapping[str, Any] | None = None,
    automation_id: str | None = None,
    pool=None,
) -> dict[str, Any]:
    cleaned_name = (name or "").strip()
    if not cleaned_name or len(cleaned_name) > 160:
        raise ValueError("name must be 1..160 characters")
    if kind not in VALID_KINDS:
        raise ValueError(f"unsupported automation kind: {kind!r}")
    if event_source is not None and event_source not in VALID_EVENT_SOURCES:
        raise ValueError(f"unsupported event_source: {event_source!r}")
    timeout_sec = int(precheck_timeout_sec)
    if not 1 <= timeout_sec <= MAX_PRECHECK_TIMEOUT_SEC:
        raise ValueError(f"precheck_timeout_sec must be between 1 and {MAX_PRECHECK_TIMEOUT_SEC}")
    max_fix = int(max_fix_attempts)
    if not 1 <= max_fix <= MAX_FIX_ATTEMPTS_LIMIT:
        raise ValueError(f"max_fix_attempts must be between 1 and {MAX_FIX_ATTEMPTS_LIMIT}")

    is_once = bool(once or kind == "once")
    resolved_deadline = _coerce_datetime(deadline_at)
    if is_once and resolved_deadline is None:
        resolved_deadline = datetime.now(timezone.utc) + timedelta(days=DEFAULT_ONCE_DEADLINE_DAYS)
    resolved_next_fire = _coerce_datetime(next_fire_at)

    aid = (automation_id or "").strip() or f"aut_{uuid.uuid4().hex[:12]}"
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"""
        INSERT INTO automations (
            automation_id, name, kind, enabled, manager_id, project_id,
            cron, timezone, event_source, event_filter_json,
            precheck_command, precheck_timeout_sec, precheck_work_dir,
            subject_key_template, once, deadline_at,
            target_session_key, origin_dispatch_id, work_item_id, prompt_template,
            entity_ref, max_fix_attempts, who_can_ask_json, owner_gate,
            next_fire_at, metadata_json
        )
        VALUES (
            $1, $2, $3, $4, $5, $6,
            $7, $8, $9, $10::jsonb,
            $11, $12, $13,
            $14, $15, $16,
            $17, $18, $19, $20,
            $21, $22, $23::jsonb, $24,
            $25, $26::jsonb
        )
        RETURNING {_AUTOMATION_COLUMNS}
        """,
        aid,
        cleaned_name,
        kind,
        bool(enabled),
        (manager_id or "manager").strip() or "manager",
        project_id,
        cron.strip() if isinstance(cron, str) and cron.strip() else None,
        (timezone_name or "UTC").strip() or "UTC",
        event_source,
        json.dumps(dict(event_filter or {}), ensure_ascii=False),
        precheck_command.strip() if isinstance(precheck_command, str) and precheck_command.strip() else None,
        timeout_sec,
        (precheck_work_dir or "").strip(),
        (subject_key_template or "").strip(),
        is_once,
        resolved_deadline,
        target_session_key.strip() if isinstance(target_session_key, str) and target_session_key.strip() else None,
        origin_dispatch_id.strip() if isinstance(origin_dispatch_id, str) and origin_dispatch_id.strip() else None,
        work_item_id.strip() if isinstance(work_item_id, str) and work_item_id.strip() else None,
        prompt_template or "",
        entity_ref.strip() if isinstance(entity_ref, str) and entity_ref.strip() else None,
        max_fix,
        json.dumps(_normalize_who_can_ask(who_can_ask), ensure_ascii=False),
        bool(owner_gate),
        resolved_next_fire,
        json.dumps(dict(metadata or {}), ensure_ascii=False),
    )
    return _automation_dict(row)


async def get_automation(automation_id: str, *, pool=None) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"SELECT {_AUTOMATION_COLUMNS} FROM automations WHERE automation_id = $1",
        automation_id,
    )
    return _automation_dict(row) if row is not None else None


async def get_active_watch_pr(
    manager_id: str,
    entity_ref: str,
    *,
    pool=None,
) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"""
        SELECT {_AUTOMATION_COLUMNS}
        FROM automations
        WHERE kind = 'watch_pr'
          AND enabled = true
          AND manager_id = $1
          AND entity_ref = $2
        LIMIT 1
        """,
        manager_id,
        entity_ref,
    )
    return _automation_dict(row) if row is not None else None


async def list_automations(
    *,
    kind: str | None = None,
    enabled: bool | None = None,
    manager_id: str | None = None,
    project_id: str | None = None,
    event_source: str | None = None,
    limit: int = 100,
    pool=None,
) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    clauses: list[str] = []
    params: list[Any] = []
    if kind is not None:
        if kind not in VALID_KINDS:
            raise ValueError(f"unsupported automation kind: {kind!r}")
        params.append(kind)
        clauses.append(f"kind = ${len(params)}")
    if enabled is not None:
        params.append(bool(enabled))
        clauses.append(f"enabled = ${len(params)}")
    if manager_id is not None:
        params.append(manager_id)
        clauses.append(f"manager_id = ${len(params)}")
    if project_id is not None:
        params.append(project_id)
        clauses.append(f"project_id = ${len(params)}")
    if event_source is not None:
        if event_source not in VALID_EVENT_SOURCES:
            raise ValueError(f"unsupported event_source: {event_source!r}")
        params.append(event_source)
        clauses.append(f"event_source = ${len(params)}")
    params.append(max(1, min(int(limit), 200)))
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = await pool.fetch(
        f"""
        SELECT {_AUTOMATION_COLUMNS}
        FROM automations
        {where}
        ORDER BY updated_at DESC, automation_id ASC
        LIMIT ${len(params)}
        """,
        *params,
    )
    return [_automation_dict(row) for row in rows]


_UPDATABLE_COLUMNS: dict[str, tuple[str, str | None]] = {
    "name": ("name", None),
    "enabled": ("enabled", None),
    "project_id": ("project_id", None),
    "cron": ("cron", None),
    "timezone": ("timezone", None),
    "event_source": ("event_source", None),
    "event_filter": ("event_filter_json", "jsonb"),
    "precheck_command": ("precheck_command", None),
    "precheck_timeout_sec": ("precheck_timeout_sec", None),
    "precheck_work_dir": ("precheck_work_dir", None),
    "subject_key_template": ("subject_key_template", None),
    "once": ("once", None),
    "deadline_at": ("deadline_at", None),
    "target_session_key": ("target_session_key", None),
    "origin_dispatch_id": ("origin_dispatch_id", None),
    "work_item_id": ("work_item_id", None),
    "prompt_template": ("prompt_template", None),
    "entity_ref": ("entity_ref", None),
    "max_fix_attempts": ("max_fix_attempts", None),
    "fix_attempts_used": ("fix_attempts_used", None),
    "who_can_ask": ("who_can_ask_json", "jsonb"),
    "owner_gate": ("owner_gate", None),
    "next_fire_at": ("next_fire_at", None),
    "last_fired_at": ("last_fired_at", None),
    "metadata": ("metadata_json", "jsonb"),
}


async def update_automation(
    automation_id: str,
    *,
    pool=None,
    **fields: Any,
) -> dict[str, Any] | None:
    if not fields:
        return await get_automation(automation_id, pool=pool)
    assignments: list[str] = []
    params: list[Any] = [automation_id]
    for key, value in fields.items():
        if key not in _UPDATABLE_COLUMNS:
            raise ValueError(f"unsupported automation update field: {key!r}")
        col, cast = _UPDATABLE_COLUMNS[key]
        if key == "name":
            cleaned = (value or "").strip()
            if not cleaned or len(cleaned) > 160:
                raise ValueError("name must be 1..160 characters")
            value = cleaned
        elif key == "event_source" and value is not None and value not in VALID_EVENT_SOURCES:
            raise ValueError(f"unsupported event_source: {value!r}")
        elif key == "precheck_timeout_sec":
            value = int(value)
            if not 1 <= value <= MAX_PRECHECK_TIMEOUT_SEC:
                raise ValueError(f"precheck_timeout_sec must be between 1 and {MAX_PRECHECK_TIMEOUT_SEC}")
        elif key == "max_fix_attempts":
            value = int(value)
            if not 1 <= value <= MAX_FIX_ATTEMPTS_LIMIT:
                raise ValueError(f"max_fix_attempts must be between 1 and {MAX_FIX_ATTEMPTS_LIMIT}")
        elif key == "fix_attempts_used":
            value = int(value)
            if value < 0:
                raise ValueError("fix_attempts_used must be >= 0")
        elif key in ("deadline_at", "next_fire_at", "last_fired_at"):
            value = _coerce_datetime(value)
        elif key == "who_can_ask":
            value = json.dumps(_normalize_who_can_ask(value), ensure_ascii=False)
        elif key in ("event_filter", "metadata"):
            value = json.dumps(dict(value or {}), ensure_ascii=False)
        elif key == "precheck_command" and isinstance(value, str):
            value = value.strip() or None
        params.append(value)
        placeholder = f"${len(params)}::{cast}" if cast else f"${len(params)}"
        assignments.append(f"{col} = {placeholder}")
    assignments.append("updated_at = now()")
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"""
        UPDATE automations
        SET {', '.join(assignments)}
        WHERE automation_id = $1
        RETURNING {_AUTOMATION_COLUMNS}
        """,
        *params,
    )
    return _automation_dict(row) if row is not None else None


async def delete_automation(automation_id: str, *, pool=None) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"DELETE FROM automations WHERE automation_id = $1 RETURNING {_AUTOMATION_COLUMNS}",
        automation_id,
    )
    return _automation_dict(row) if row is not None else None


async def increment_fix_attempts(automation_id: str, *, pool=None) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"""
        UPDATE automations
        SET fix_attempts_used = fix_attempts_used + 1,
            last_fired_at = now(),
            updated_at = now()
        WHERE automation_id = $1
        RETURNING {_AUTOMATION_COLUMNS}
        """,
        automation_id,
    )
    return _automation_dict(row) if row is not None else None


async def mark_once_fired(
    automation_id: str,
    *,
    now: datetime | None = None,
    pool=None,
) -> dict[str, Any] | None:
    """Atomically claim a ``once=true`` automation so it fires at most once."""
    ts = now or datetime.now(timezone.utc)
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"""
        UPDATE automations
        SET fired_once_at = $2,
            enabled = false,
            last_fired_at = $2,
            next_fire_at = NULL,
            updated_at = now()
        WHERE automation_id = $1
          AND once = true
          AND enabled = true
          AND fired_once_at IS NULL
        RETURNING {_AUTOMATION_COLUMNS}
        """,
        automation_id,
        ts,
    )
    return _automation_dict(row) if row is not None else None


async def claim_due_once_deadlines(
    *,
    now: datetime | None = None,
    limit: int = 20,
    pool=None,
) -> list[dict[str, Any]]:
    """Atomically claim ``once=true`` automations whose ``deadline_at`` has elapsed."""
    ts = now or datetime.now(timezone.utc)
    pool = pool or get_pool()
    rows = await pool.fetch(
        f"""
        WITH due AS (
            SELECT automation_id
            FROM automations
            WHERE enabled = true
              AND once = true
              AND fired_once_at IS NULL
              AND deadline_at IS NOT NULL
              AND deadline_at <= $1
            ORDER BY deadline_at ASC, automation_id ASC
            LIMIT $2
            FOR UPDATE SKIP LOCKED
        )
        UPDATE automations a
        SET fired_once_at = $1,
            enabled = false,
            last_fired_at = $1,
            next_fire_at = NULL,
            updated_at = now()
        FROM due
        WHERE a.automation_id = due.automation_id
        RETURNING {_AUTOMATION_COLUMNS.replace('automation_id', 'a.automation_id', 1)}
        """,
        ts,
        max(1, min(int(limit), 100)),
    )
    return [_automation_dict(row) for row in rows]


async def list_due_cron_automations(
    *,
    now: datetime | None = None,
    limit: int = 20,
    pool=None,
) -> list[dict[str, Any]]:
    """Return enabled cron automations whose ``next_fire_at <= now``."""
    ts = now or datetime.now(timezone.utc)
    pool = pool or get_pool()
    rows = await pool.fetch(
        f"""
        SELECT {_AUTOMATION_COLUMNS}
        FROM automations
        WHERE enabled = true
          AND kind = 'cron'
          AND next_fire_at IS NOT NULL
          AND next_fire_at <= $1
        ORDER BY next_fire_at ASC, automation_id ASC
        LIMIT $2
        """,
        ts,
        max(1, min(int(limit), 100)),
    )
    return [_automation_dict(row) for row in rows]


async def start_or_fold_run(
    *,
    automation_id: str,
    subject_key: str = "",
    trigger_reason: str = "event",
    event_payload: Mapping[str, Any] | None = None,
    pool=None,
) -> tuple[dict[str, Any], bool]:
    """Start a new ``running`` run, or fold into the active run for ``(automation_id, subject_key)``.

    Uses the database unique partial index ``uq_automation_runs_active_subject``
    to prevent concurrent re-entry for the same subject. Returns ``(run_dict, folded)``.
    """
    norm_subject = normalize_subject_key(subject_key)
    run_id = f"arun_{uuid.uuid4().hex[:12]}"
    pool = pool or get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            if not norm_subject:
                row = await conn.fetchrow(
                    f"""
                    INSERT INTO automation_runs (
                        run_id, automation_id, subject_key, status, trigger_reason
                    )
                    VALUES ($1, $2, '', 'running', $3)
                    RETURNING {_RUN_COLUMNS}
                    """,
                    run_id,
                    automation_id,
                    (trigger_reason or "event").strip(),
                )
                return _run_dict(row), False

            row = await conn.fetchrow(
                f"""
                INSERT INTO automation_runs (
                    run_id, automation_id, subject_key, status, trigger_reason
                )
                VALUES ($1, $2, $3, 'running', $4)
                ON CONFLICT (automation_id, subject_key)
                    WHERE subject_key <> '' AND status IN ('pending', 'running')
                DO NOTHING
                RETURNING {_RUN_COLUMNS}
                """,
                run_id,
                automation_id,
                norm_subject,
                (trigger_reason or "event").strip(),
            )
            if row is not None:
                return _run_dict(row), False

            event_item = {
                "trigger_reason": (trigger_reason or "event").strip(),
                "received_at": datetime.now(timezone.utc).isoformat(),
                "payload": dict(event_payload or {}),
            }
            existing = await conn.fetchrow(
                f"""
                SELECT {_RUN_COLUMNS}
                FROM automation_runs
                WHERE automation_id = $1
                  AND subject_key = $2
                  AND status IN ('pending', 'running')
                FOR UPDATE
                """,
                automation_id,
                norm_subject,
            )
            if existing is None:
                # Active run finished between conflict and lock; insert fresh run.
                row = await conn.fetchrow(
                    f"""
                    INSERT INTO automation_runs (
                        run_id, automation_id, subject_key, status, trigger_reason
                    )
                    VALUES ($1, $2, $3, 'running', $4)
                    RETURNING {_RUN_COLUMNS}
                    """,
                    run_id,
                    automation_id,
                    norm_subject,
                    (trigger_reason or "event").strip(),
                )
                return _run_dict(row), False
            folded_events = _parse_json(existing["folded_events_json"], [])
            if not isinstance(folded_events, list):
                folded_events = []
            folded_events.append(event_item)
            if len(folded_events) > MAX_FOLDED_EVENTS:
                folded_events = folded_events[-MAX_FOLDED_EVENTS:]
            updated = await conn.fetchrow(
                f"""
                UPDATE automation_runs
                SET folded_count = folded_count + 1,
                    folded_events_json = $2::jsonb
                WHERE run_id = $1
                RETURNING {_RUN_COLUMNS}
                """,
                existing["run_id"],
                json.dumps(folded_events, ensure_ascii=False),
            )
            return _run_dict(updated), True


async def finish_run(
    run_id: str,
    *,
    status: str,
    precheck_exit_code: int | None = None,
    precheck_stdout_tail: str = "",
    precheck_stderr_tail: str = "",
    llm_tokens_used: int = 0,
    target_ref: str = "",
    error: str = "",
    pool=None,
) -> dict[str, Any] | None:
    if status not in VALID_RUN_STATUSES or status in ACTIVE_RUN_STATUSES:
        raise ValueError(f"finish_run requires a terminal status, got {status!r}")
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"""
        UPDATE automation_runs
        SET status = $2,
            precheck_exit_code = COALESCE($3, precheck_exit_code),
            precheck_stdout_tail = CASE WHEN $4 <> '' THEN $4 ELSE precheck_stdout_tail END,
            precheck_stderr_tail = CASE WHEN $5 <> '' THEN $5 ELSE precheck_stderr_tail END,
            llm_tokens_used = GREATEST(0, $6),
            target_ref = CASE WHEN $7 <> '' THEN $7 ELSE target_ref END,
            error = $8,
            finished_at = now()
        WHERE run_id = $1
        RETURNING {_RUN_COLUMNS}
        """,
        run_id,
        status,
        precheck_exit_code,
        (precheck_stdout_tail or "")[-4000:],
        (precheck_stderr_tail or "")[-2000:],
        max(0, int(llm_tokens_used)),
        (target_ref or "").strip(),
        (error or "").strip()[:2000],
    )
    return _run_dict(row) if row is not None else None


async def record_terminal_run(
    *,
    automation_id: str,
    status: str,
    subject_key: str = "",
    trigger_reason: str = "event",
    precheck_exit_code: int | None = None,
    precheck_stdout_tail: str = "",
    precheck_stderr_tail: str = "",
    llm_tokens_used: int = 0,
    target_ref: str = "",
    error: str = "",
    pool=None,
) -> dict[str, Any]:
    if status not in VALID_RUN_STATUSES or status in ACTIVE_RUN_STATUSES:
        raise ValueError(f"record_terminal_run requires a terminal status, got {status!r}")
    run_id = f"arun_{uuid.uuid4().hex[:12]}"
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"""
        INSERT INTO automation_runs (
            run_id, automation_id, subject_key, status, trigger_reason,
            precheck_exit_code, precheck_stdout_tail, precheck_stderr_tail,
            llm_tokens_used, target_ref, error, finished_at
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, now())
        RETURNING {_RUN_COLUMNS}
        """,
        run_id,
        automation_id,
        normalize_subject_key(subject_key),
        status,
        (trigger_reason or "event").strip(),
        precheck_exit_code,
        (precheck_stdout_tail or "")[-4000:],
        (precheck_stderr_tail or "")[-2000:],
        max(0, int(llm_tokens_used)),
        (target_ref or "").strip(),
        (error or "").strip()[:2000],
    )
    return _run_dict(row)


async def get_run(run_id: str, *, pool=None) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"SELECT {_RUN_COLUMNS} FROM automation_runs WHERE run_id = $1",
        run_id,
    )
    return _run_dict(row) if row is not None else None


async def list_runs(
    *,
    automation_id: str | None = None,
    status: str | None = None,
    subject_key: str | None = None,
    limit: int = 50,
    pool=None,
) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    clauses: list[str] = []
    params: list[Any] = []
    if automation_id is not None:
        params.append(automation_id)
        clauses.append(f"automation_id = ${len(params)}")
    if status is not None:
        if status not in VALID_RUN_STATUSES:
            raise ValueError(f"unsupported run status: {status!r}")
        params.append(status)
        clauses.append(f"status = ${len(params)}")
    if subject_key is not None:
        params.append(normalize_subject_key(subject_key))
        clauses.append(f"subject_key = ${len(params)}")
    params.append(max(1, min(int(limit), 200)))
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = await pool.fetch(
        f"""
        SELECT {_RUN_COLUMNS}
        FROM automation_runs
        {where}
        ORDER BY started_at DESC, run_id ASC
        LIMIT ${len(params)}
        """,
        *params,
    )
    return [_run_dict(row) for row in rows]
