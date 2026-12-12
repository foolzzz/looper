"""Read and write ``tasks.delivery`` and the step summary a long body is copied from."""

from __future__ import annotations

import json
from typing import Any

from .connection import get_pool

async def load_delivery_inputs(task_id: str) -> dict[str, Any] | None:
    """Read delivery, routing and the last verified step from one statement snapshot."""
    row = await get_pool().fetchrow(
        """
        SELECT t.run_no, t.delivery, t.title, t.goal_id, t.requirement,
               t.origin_thread, t.origin_channel_id, t.chat_id, t.chat_kind,
               t.chat_mention, t.chat_group, s.summary
        FROM tasks t
        LEFT JOIN LATERAL (
            SELECT p.result->>'summary' AS summary
            FROM task_steps p
            WHERE p.task_id = t.id AND p.status = 'verified'
            ORDER BY p.step_index DESC
            LIMIT 1
        ) s ON true
        WHERE t.id = $1
        """,
        task_id,
    )
    return dict(row) if row is not None else None


async def read_delivery(task_id: str) -> Any:
    """The raw ``tasks.delivery`` value (a dict, a JSON string, or None)."""
    return await get_pool().fetchval("SELECT delivery FROM tasks WHERE id = $1", task_id)


async def write_delivery(task_id: str, payload: dict[str, Any], *,
                         expected: dict[str, Any] | None = None) -> bool:
    """Advance only the current run and the exact body and part state the caller read."""
    return await get_pool().fetchval(
        """
        UPDATE tasks SET delivery = $2::jsonb, updated_at = now()
        WHERE id = $1 AND run_no = $3
          AND delivery IS NOT DISTINCT FROM $4::jsonb
        RETURNING true
        """,
        task_id, json.dumps(payload), payload["run_no"],
        json.dumps(expected) if expected is not None else None,
    ) is True


async def is_current_run(task_id: str, run_no: int) -> bool:
    return await get_pool().fetchval(
        "SELECT EXISTS (SELECT 1 FROM tasks WHERE id = $1 AND run_no = $2 "
        "AND status NOT IN ('stopped', 'cancelled'))",
        task_id, run_no,
    )


async def load_result_file_text(task_id: str, run_no: int, source: str) -> str | None:
    """Read verbatim task result text for file delivery from one snapshot of the current run."""
    row = await get_pool().fetchrow(
        """
        SELECT t.result_summary, s.summary AS step_summary
        FROM tasks t
        LEFT JOIN LATERAL (
            SELECT p.result->>'summary' AS summary
            FROM task_steps p
            WHERE p.task_id = t.id AND p.status = 'verified'
            ORDER BY p.step_index DESC
            LIMIT 1
        ) s ON true
        WHERE t.id = $1 AND t.run_no = $2
        """,
        task_id,
        run_no,
    )
    if row is None:
        return None
    if source == "step_summary":
        value = row["step_summary"]
        return value if isinstance(value, str) and value else None
    value = row["result_summary"]
    return value if isinstance(value, str) and value else None


async def read_file_delivery(task_id: str, run_no: int) -> dict[str, Any] | None:
    """Read the persisted ``file_delivery`` JSON object on ``tasks.delivery`` for ``run_no``."""
    raw = await get_pool().fetchval(
        """
        SELECT delivery->'file_delivery'
        FROM tasks
        WHERE id = $1 AND run_no = $2
          AND delivery IS NOT NULL
          AND (delivery->>'run_no')::int = $2
        """,
        task_id,
        run_no,
    )
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    return dict(raw) if isinstance(raw, dict) else None


async def record_file_delivery(
    task_id: str,
    run_no: int,
    file_delivery: dict[str, Any],
    *,
    body_sha256: str = "",
    char_count: int = 0,
) -> bool:
    """Atomically record ``file_delivery_status`` and ``file_delivery`` on ``tasks.delivery``.

    Preserves any existing ``DeliveryRecord`` fields for ``run_no``; creates a valid
    ``not_applicable`` delivery wrapper when no chunked body delivery record exists yet.
    """
    status = str(file_delivery["status"])
    patch = json.dumps({"file_delivery_status": status, "file_delivery": file_delivery})
    initial = json.dumps({
        "state": "not_applicable",
        "parts_sent": 0,
        "parts_total": 0,
        "chars_sent": 0,
        "chars_total": int(char_count),
        "failed_part": None,
        "run_no": int(run_no),
        **({"body_sha256": body_sha256} if body_sha256 else {}),
        "file_delivery_status": status,
        "file_delivery": file_delivery,
    })
    return await get_pool().fetchval(
        """
        UPDATE tasks
        SET delivery = CASE
                WHEN delivery IS NOT NULL AND (delivery->>'run_no')::int = $2
                THEN delivery || $3::jsonb
                ELSE $4::jsonb
            END,
            updated_at = now()
        WHERE id = $1 AND run_no = $2
        RETURNING true
        """,
        task_id,
        int(run_no),
        patch,
        initial,
    ) is True
