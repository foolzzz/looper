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


async def read_delivery(task_id: str) -> Any:
    """The raw ``tasks.delivery`` value (a dict, a JSON string, or None)."""
    return await get_pool().fetchval("SELECT delivery FROM tasks WHERE id = $1", task_id)


async def write_delivery(task_id: str, payload: dict[str, Any]) -> None:
    await get_pool().execute(
        "UPDATE tasks SET delivery = $2::jsonb, updated_at = now() WHERE id = $1",
        task_id, json.dumps(payload),
    )
