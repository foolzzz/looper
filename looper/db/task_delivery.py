"""Read and write ``tasks.delivery`` and the step summary a long body is copied from."""

from __future__ import annotations

import json
from typing import Any

from .connection import get_pool

_SUMMARY = """
SELECT result->>'summary'
FROM task_steps
WHERE task_id = $1 AND status = 'verified' AND coalesce(result->>'summary', '') <> ''
ORDER BY step_index DESC
LIMIT 1
"""


async def load_step_summary(task_id: str) -> str | None:
    """The last verified step summary that is non-empty. The body does not pass through the Planner."""
    row = await get_pool().fetchrow(_SUMMARY, task_id)
    if row is None:
        return None
    text = row[0]
    return text if isinstance(text, str) and text else None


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
        "SELECT EXISTS (SELECT 1 FROM tasks WHERE id = $1 AND run_no = $2)", task_id, run_no)
