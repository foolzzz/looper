"""Research tasks: a task that only reads and reports.

A research task carries an immutable marker (``tasks.research``, written with the row by ``db.tasks.create_task`` and
refused any later change by a trigger). Every launch of one of its agents is lowered by ``task_access`` and nothing
else decides it: the Planner runs with ``Access.RESEARCH`` (read-only, no web tool, Looper's own MCP server only), a
Worker, a Reviewer or any other role of the task with ``Access.EXPLORE`` (local reading tools, no shell, web, MCP or
child agents). A runtime that can only check afterwards (``ReadOnly.CHECK``), or that cannot leave the checkout's
own configuration unread, refuses to start one. Claude Code research launches load no project settings or hooks.
Grok research launches do not trust the checkout. The task has no agent room, knowledge vault, advisor, explorers,
lessons or step worktrees (``ProjectExecution.researched``), so parallel steps do not checkpoint the checkout or
open a branch. It stores no skill proposal. Its end notice and its gate questions are not posted to a group chat.
It runs in its directory, and its result is the Planner's ``final``, which Looper writes to
``<runtime_root>/research/<task id>.md`` even when a restarted Planner completes the task before a turn.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Mapping

from ..db import tasks as db_tasks
from .agent_settings import Access, AgentType

logger = logging.getLogger(__name__)

# What a marker's ``source.kind`` may be, and what a research task may spend at most.
SOURCE_KINDS = ("intent", "lead")
MAX_BUDGET_USD = 20.0


def marker(*, source_kind: str, source_id: str, budget_usd: float, created_via: str) -> dict[str, Any]:
    """The marker of a new research task; ValueError for a source or a cap it cannot take."""
    if source_kind not in SOURCE_KINDS or not source_id:
        raise ValueError(f"a research task needs a source of kind {SOURCE_KINDS}")
    if not 0 < budget_usd <= MAX_BUDGET_USD:
        raise ValueError(f"a research task needs a spend cap of at most ${MAX_BUDGET_USD:g}")
    return {"source": {"kind": source_kind, "id": source_id}, "budget_usd": float(budget_usd),
            "created_via": created_via}


def is_research(task: Mapping[str, Any] | None) -> bool:
    """Whether ``task`` (a task row) is a research task."""
    return bool(task and task.get("research"))


# What a research task's own tools answer when asked to change something. The launches already withhold write,
# shell and web tools; this is the same promise for Looper's platform tools (configuration and messages).
WRITE_REFUSAL = ("a research task only reads; it does not write the repository, send messages or change "
                 "configuration")


def task_access(task: Mapping[str, Any] | None, role: AgentType | None) -> Access | None:
    """The access every launch of ``role`` for ``task`` must have; None for an ordinary task (the launch keeps its
    own). Every role of a research task is lowered, so a role added later is read-only until it is placed here."""
    if not is_research(task):
        return None
    return Access.RESEARCH if role in (AgentType.PLANNER, AgentType.TASK_MANAGER) else Access.EXPLORE


async def access_for(task_id: str | None, role: AgentType | None) -> Access | None:
    """``task_access`` for the task ``task_id`` as stored now; None without a task.

    A process that has not opened the database has no row to read, so the launch keeps its own access. Any other
    failure still propagates: a research task is not started as an ordinary one when its row cannot be read.
    """
    if not task_id:
        return None
    from ..db.connection import PoolNotInitializedError

    try:
        task = await db_tasks.get_task(task_id)
    except PoolNotInitializedError:
        return None
    return task_access(task, role)


def result_path(runtime_root: str | os.PathLike[str], task_id: str) -> Path:
    return Path(runtime_root) / "research" / f"{task_id}.md"


def write_result(runtime_root: str | os.PathLike[str], task_id: str, markdown: str) -> Path:
    """Write the research result to disk (mode 0600) and return its path."""
    path = result_path(runtime_root, task_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(markdown)
    os.chmod(path, 0o600)
    return path
