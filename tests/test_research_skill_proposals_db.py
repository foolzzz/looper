"""A research task does not store a skill proposal or replace a pending one of the same name.

Runs only when LOOPER_TEST_DATABASE_URL points at a disposable database.
"""
from __future__ import annotations

from typing import Any

import pytest

from looper.agents import research
from looper.agents import skill_proposal_sources as sources
from looper.agents import skill_proposals as proposals
from looper.db import projects, tasks
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

MARKER = research.marker(source_kind="intent", source_id="I-0001", budget_usd=3, created_via="test")


def _item(name: str = "release-check", content: str = "Run the project checks before publishing.\n") -> dict[str, str]:
    return {"action": "create", "name": name, "description": "Use before a project release.",
            "content": content, "why": "Repeated during two steps."}


async def _project(pool: Any) -> str:
    project = await projects.create_project(name="Proposal source", pool=pool)
    await proposals.set_mode(project["id"], "on")
    return project["id"]


def test_a_research_task_stores_no_skill_proposal_and_does_not_supersede(
        monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        project = await _project(pool)
        await tasks.create_task(task_id="task-r", requirement="Read the release checks.", project_id=project,
                                status="executing", research=MARKER, pool=pool)
        existing = await proposals.propose(project, _item(), proposer="planner-other",
                                           evidence=[{"task": "task-r"}])
        assert existing.proposal is not None and existing.refusal is None
        await sources.from_planner("task-r", project, [_item(content="Run the checks a different way.\n")], None)
        rows = await pool.fetch("SELECT status, proposer FROM skill_proposals ORDER BY id")
        events = await pool.fetch("SELECT action FROM skill_proposal_events ORDER BY id")
        assert [dict(row) for row in rows] == [{"status": "pending", "proposer": "planner-other"}]
        assert [row["action"] for row in events] == ["propose"]

    run_db(test, monkeypatch)


def test_an_ordinary_task_still_stores_a_skill_proposal(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        project = await _project(pool)
        await tasks.create_task(task_id="task-o", requirement="Write the release checks.", project_id=project,
                                status="executing", pool=pool)
        await sources.from_planner("task-o", project, [_item()], None)
        assert await pool.fetchval("SELECT count(*) FROM skill_proposals") == 1
        assert await pool.fetchval("SELECT status FROM skill_proposals") == "pending"

    run_db(test, monkeypatch)
