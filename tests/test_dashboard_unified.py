"""Unit and disposable PostgreSQL tests for Unified Linear-style Dashboard API (`/api/v1/dashboard/*`)."""

from __future__ import annotations

import json
import pytest

from looper.agents.v1_domains import dashboard
from tests.db_support import DSN, run_db


def test_classify_board_column_priority_and_mapping():
    # needs_you beats in_progress even with active workers
    assert dashboard.classify_board_column(
        task_status="running", work_item_status="in_progress", has_needs_you=True, active_worker_count=2
    ) == "needs_you"
    assert dashboard.classify_board_column(task_status="waiting_user") == "needs_you"
    assert dashboard.classify_board_column(task_status="awaiting_budget") == "needs_you"
    assert dashboard.classify_board_column(work_item_status="needs_you") == "needs_you"
    # in_progress
    assert dashboard.classify_board_column(task_status="running") == "in_progress"
    assert dashboard.classify_board_column(task_status="pending", active_worker_count=1) == "in_progress"
    # waiting / planned / done
    assert dashboard.classify_board_column(task_status="waiting") == "waiting"
    assert dashboard.classify_board_column(task_status="pending") == "planned"
    assert dashboard.classify_board_column(task_status="completed") == "done"
    assert dashboard.classify_board_column(work_item_status="done") == "done"


def test_publish_task_board_updated_emits_topic():
    published = []

    class FakeBroadcaster:
        def publish_topic(self, topic, payload, *, task_id="*"):
            published.append((topic, payload, task_id))

    dashboard.publish_task_board_updated(
        FakeBroadcaster(),
        task_id="task-1",
        prev_column="in_progress",
        next_column="needs_you",
        needs_you_count=1,
        active_worker_count=2,
    )
    assert len(published) == 1
    topic, payload, tid = published[0]
    assert topic == "dashboard.task_board.updated"
    assert tid == "task-1"
    assert payload["next_column"] == "needs_you"
    assert payload["needs_you_count"] == 1


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_dashboard_task_board_dedup_and_workspace_db():
    async def body(pool):
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO projects (id, name, work_dir) VALUES ('proj-dash', 'DashProj', '/tmp/dash') "
                "ON CONFLICT (id) DO NOTHING"
            )
            await conn.execute(
                """
                INSERT INTO tasks (id, requirement, status, phase, project_id, manager_id, config)
                VALUES ('task-dash-1', 'Implement unified dashboard', 'running', 'working', 'proj-dash', 'manager', $1::jsonb),
                       ('task-dash-2', 'Completed migration task', 'completed', 'done', 'proj-dash', 'manager', '{}'::jsonb)
                """,
                json.dumps({"branch": "codex/dash-1", "diff_changed_files": 4}),
            )
            await conn.execute(
                """
                INSERT INTO work_items (item_id, title, summary, status, priority, manager_id, project_id, asks_json)
                VALUES ('wi-linked-1', 'Unified Dashboard Card', 'Linked to task-dash-1', 'needs_you', 'high', 'manager', 'proj-dash', $1::jsonb),
                       ('wi-standalone-1', 'Standalone Planning Item', 'No task yet', 'planned', 'normal', 'manager', 'proj-dash', '[]'::jsonb)
                """,
                json.dumps([{"id": "ask1", "question": "Approve rollout?", "options": [{"key": "yes", "label": "Yes"}], "recommended_index": 0}]),
            )
            await conn.execute(
                """
                INSERT INTO work_item_links (item_id, target_kind, target_ref, relation, metadata_json)
                VALUES ('wi-linked-1', 'task', 'task-dash-1', 'owns', '{}'::jsonb),
                       ('wi-linked-1', 'pr', '2726', 'produced', '{"pr_number": 2726, "ci_status": "passing", "url": "https://github.com/example/repo/pull/2726"}'::jsonb)
                """
            )

        board = await dashboard.build_task_board(project_id="proj-dash", pool=pool)
        # Strict dedup: 2 tasks + 2 work items with 1 linked pair => exactly 3 cards!
        assert len(board["items"]) == 3
        assert board["columns"]["needs_you"] == 1
        assert board["columns"]["planned"] == 1
        assert board["columns"]["done"] == 1

        # Top card is needs_you
        top = board["items"][0]
        assert top["task_id"] == "task-dash-1"
        assert top["work_item_id"] == "wi-linked-1"
        assert top["board_column"] == "needs_you"
        assert top["pr_status"]["pr_number"] == 2726
        assert top["diff_changed_files"] == 4
        assert top["needs_you"]["recommended_index"] == 0

        # needs_you_only filter
        ny_only = await dashboard.build_task_board(project_id="proj-dash", needs_you_only=True, pool=pool)
        assert len(ny_only["items"]) == 1
        assert ny_only["items"][0]["task_id"] == "task-dash-1"

        # Resolve workspace by work_item_id -> finds linked task-dash-1
        ws = await dashboard.build_task_workspace(work_item_id="wi-linked-1", pool=pool)
        assert ws["task_id"] == "task-dash-1"
        assert ws["work_item_id"] == "wi-linked-1"
        assert ws["branch"] == "codex/dash-1"
        assert ws["board_column"] == "needs_you"

    run_db(body, timeout=15)
