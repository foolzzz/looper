"""A research task does not post a gate question into a group chat.

A direct chat still receives it. The channel post is a stand-in. Runs only
when LOOPER_TEST_DATABASE_URL points at a disposable database.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from looper.agents import research
from looper.agents.channels.base import PostReceipt
from looper.db import plans, projects, tasks
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

MARKER = research.marker(source_kind="intent", source_id="I-0001", budget_usd=3, created_via="test")
AGENDA = [{"id": "q1", "question": "Which database?", "options": ["PostgreSQL", "SQLite"], "status": "open",
           "answer": ""}]


class _Poster:
    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []

    async def __call__(self, channel: str, target: Any, text: str, *, reply_to: str | None = None,
                       idempotency_key: str | None = None) -> PostReceipt:
        self.posts.append({"channel": channel, "text": text, "key": idempotency_key})
        return PostReceipt(True, external_ids=("om_101",))


async def _gate(pool: Any, task_id: str, *, group: bool) -> None:
    project = await projects.create_project(name="calc", pool=pool)
    await tasks.create_task(
        task_id=task_id, requirement="Read the settings.", project_id=project["id"], work_dir="/w",
        status="waiting_user", origin_channel_id="channel-lark",
        chat_id="oc_team" if group else "ou_requester", chat_kind="chat" if group else "user",
        chat_mention="ou_requester" if group else None, chat_group=group, title="settings",
        research=MARKER, pool=pool)
    await plans.save(
        task_id, plan={"plan_id": f"plan-{task_id}", "status": "executing"},
        steps=[{"id": "step-g1", "index": 1, "key": "g1", "instruction": "storage", "status": "waiting_user",
                "kind": "gate"}],
        gates=[{"step_id": "step-g1", "topic": "storage", "agenda": AGENDA, "findings": "", "state": "open",
                "summary": None, "resolution": "", "ended_by_user": False, "delivered_through": 0, "turns": 0,
                "plan_change": None, "opened_at": datetime.now(timezone.utc), "closed_at": None}],
        gate_messages=[{"step_id": "step-g1", "role": "looper", "kind": "opened", "text": "Gate opened: storage"}],
        pool=pool)


def test_a_research_task_does_not_post_a_gate_question_to_a_group(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        from looper.agents.gate_courier import GateCourier

        await _gate(pool, "task-rg", group=True)
        poster = _Poster()
        assert await GateCourier(poster).run_once() == 1
        assert poster.posts == []
        assert await pool.fetchval("SELECT count(*) FROM task_user_gate_posts") == 0
        assert await pool.fetchval("SELECT post_state FROM task_user_gate_messages") == "none"

    run_db(test, monkeypatch)


def test_a_research_task_still_posts_a_gate_question_to_a_direct_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        from looper.agents.gate_courier import GateCourier

        await _gate(pool, "task-rd", group=False)
        poster = _Poster()
        await GateCourier(poster).run_once()
        assert len(poster.posts) == 1 and "Which database?" in poster.posts[0]["text"]
        assert await pool.fetchval("SELECT count(*) FROM task_user_gate_posts") == 1

    run_db(test, monkeypatch)
