"""Unit and disposable PostgreSQL tests for Unified Linear-style Dashboard API (`/api/v1/dashboard/*`)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import pytest

from looper.agents.v1_domains import dashboard
from tests.db_support import DSN, run_db

_CONTRACT_FIXTURE_PATH = (
    Path(__file__).resolve().parents[1] / "web" / "src" / "fixtures" / "dashboard-contract-samples.json"
)
_FIXED_TS = "2027-01-01T12:00:00+00:00"


def _stabilize_contract_payload(obj):
    if isinstance(obj, dict):
        out = {}
        for key, value in obj.items():
            if key in ("server_time", "updated_at", "since") and isinstance(value, str):
                out[key] = _FIXED_TS
            elif key == "elapsed_seconds" and isinstance(value, int):
                out[key] = 120
            else:
                out[key] = _stabilize_contract_payload(value)
        return out
    if isinstance(obj, list):
        return [_stabilize_contract_payload(item) for item in obj]
    return obj


def _strip_top_level_options(obj):
    cloned = copy.deepcopy(obj)
    if isinstance(cloned, dict):
        if isinstance(cloned.get("needs_you"), dict):
            cloned["needs_you"].pop("options", None)
        if isinstance(cloned.get("items"), list):
            for item in cloned["items"]:
                if isinstance(item, dict) and isinstance(item.get("needs_you"), dict):
                    item["needs_you"].pop("options", None)
    return cloned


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


def test_dashboard_contract_fixture_covers_edge_shapes():
    assert _CONTRACT_FIXTURE_PATH.is_file(), f"missing shared fixture: {_CONTRACT_FIXTURE_PATH}"
    fixture = json.loads(_CONTRACT_FIXTURE_PATH.read_text(encoding="utf-8"))

    board = fixture["task_board"]
    legacy_board = fixture["task_board_without_top_level_options"]
    ws_remote = fixture["task_workspace_remote_host"]
    ws_gate = fixture["task_workspace_user_gate"]
    ws_gate_legacy = fixture["task_workspace_user_gate_without_top_level_options"]

    # Standalone work item has explicit null task_id
    standalone = [item for item in board["items"] if item["work_item_id"] == "wi-standalone-1"]
    assert len(standalone) == 1
    assert standalone[0]["task_id"] is None
    assert standalone[0]["card_id"] == "work_item:wi-standalone-1"

    # Legacy needs_you fixture strips top-level options while preserving nested asks / user_gate shape
    legacy_needs_you = [item["needs_you"] for item in legacy_board["items"] if item.get("needs_you")]
    assert len(legacy_needs_you) == 2
    assert all("options" not in ny for ny in legacy_needs_you)
    assert any(ny.get("source") == "work_item" and ny.get("asks") for ny in legacy_needs_you)
    assert any(ny.get("source") == "user_gate" and ny.get("item_id") is None for ny in legacy_needs_you)

    # Registered execution_host object shape
    host = ws_remote["execution_host"]
    assert isinstance(host, dict)
    assert host["host_id"] == "host-devbox-01"
    assert host["name"] == "devbox-prod"
    assert host["host_kind"] == "ssh_devbox"

    # User gate workspace shape (current and legacy without top-level options)
    assert ws_gate["needs_you"]["source"] == "user_gate"
    assert ws_gate["needs_you"]["item_id"] is None
    assert "options" not in ws_gate_legacy["needs_you"]


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_dashboard_contract_fixture_matches_real_server_projection_db():
    expected = json.loads(_CONTRACT_FIXTURE_PATH.read_text(encoding="utf-8"))

    async def body(pool):
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO projects (id, name, work_dir) VALUES ('proj-contract', 'Core', '/workspace/core') "
                "ON CONFLICT (id) DO NOTHING"
            )
            await conn.execute(
                """
                INSERT INTO execution_hosts (host_id, name, host_kind, ssh_host, remote_workdir, enabled, last_doctor_status)
                VALUES ('host-devbox-01', 'devbox-prod', 'ssh_devbox', 'devbox.example.com', '/workspace/core', true, 'pass')
                ON CONFLICT (host_id) DO NOTHING
                """
            )
            await conn.execute(
                """
                INSERT INTO tasks (id, requirement, status, phase, project_id, manager_id, work_dir, workspace_dir, config, updated_at)
                VALUES
                  ('task-needs-wi', 'Ship unified dashboard rollout', 'running', 'working', 'proj-contract', 'manager', '/workspace/core', 'wt-contract-1', $1::jsonb, '2027-01-01T12:00:00+00:00'::timestamptz),
                  ('task-needs-gate', 'Confirm production cutover', 'waiting_user', 'waiting_user', 'proj-contract', 'manager', '/workspace/core', 'wt-contract-gate', '{}'::jsonb, '2027-01-01T11:55:00+00:00'::timestamptz),
                  ('task-done-1', 'Completed migration task', 'completed', 'done', 'proj-contract', 'manager', '/workspace/core', 'wt-contract-done', '{}'::jsonb, '2027-01-01T11:50:00+00:00'::timestamptz)
                """,
                json.dumps({"branch": "codex/dashboard-contract", "diff_changed_files": 4, "execution_host_id": "host-devbox-01"}),
            )
            await conn.execute(
                """
                INSERT INTO work_items (item_id, title, summary, status, priority, manager_id, project_id, asks_json, version, updated_at)
                VALUES
                  ('wi-needs-1', 'Approve staging rollout', 'Linked to task-needs-wi', 'needs_you', 'high', 'manager', 'proj-contract', $1::jsonb, 2, '2027-01-01T12:00:00+00:00'::timestamptz),
                  ('wi-standalone-1', 'Plan Q2 roadmap', 'Standalone backlog item without task', 'planned', 'normal', 'manager', 'proj-contract', '[]'::jsonb, 1, '2027-01-01T11:58:00+00:00'::timestamptz)
                """,
                json.dumps([
                    {
                        "id": "ask-rollout",
                        "question": "Proceed with staging deploy?",
                        "options": [{"key": "yes", "label": "Approve"}, {"key": "no", "label": "Hold"}],
                        "recommended_index": 0,
                    }
                ]),
            )
            await conn.execute(
                """
                INSERT INTO work_item_links (item_id, target_kind, target_ref, relation, metadata_json)
                VALUES
                  ('wi-needs-1', 'task', 'task-needs-wi', 'owns', '{}'::jsonb),
                  ('wi-needs-1', 'pr', '2726', 'produced', '{"pr_number": 2726, "ci_status": "passing", "url": "https://github.com/example/repo/pull/2726"}'::jsonb)
                """
            )
            await conn.execute(
                """
                INSERT INTO task_steps (id, task_id, step_index, instruction, step_key, kind, status)
                VALUES ('gate-step-1', 'task-needs-gate', 0, 'Confirm production cutover tradeoff', 'cutover-gate', 'gate', 'waiting_user')
                """
            )
            await conn.execute(
                """
                INSERT INTO task_user_gates (step_id, task_id, topic, state)
                VALUES ('gate-step-1', 'task-needs-gate', 'Approve production cutover tradeoff', 'open')
                """
            )
            await conn.execute(
                """
                INSERT INTO worktree_diff_comments (comment_id, worktree_key, file_path, line_start, line_end, body, status)
                VALUES
                  ('wdc_contract_1', 'wt-contract-1', 'src/app.py', 10, 10, 'Verify retry bound', 'open'),
                  ('wdc_contract_2', 'wt-contract-1', 'src/app.py', 24, 26, 'Add null check', 'open')
                """
            )

        board = _stabilize_contract_payload(await dashboard.build_task_board(project_id="proj-contract", pool=pool))
        ws_remote = _stabilize_contract_payload(await dashboard.build_task_workspace(task_id="task-needs-wi", pool=pool))
        ws_gate = _stabilize_contract_payload(await dashboard.build_task_workspace(task_id="task-needs-gate", pool=pool))

        assert board == expected["task_board"]
        assert _strip_top_level_options(board) == expected["task_board_without_top_level_options"]
        assert ws_remote == expected["task_workspace_remote_host"]
        assert ws_gate == expected["task_workspace_user_gate"]
        assert _strip_top_level_options(ws_gate) == expected["task_workspace_user_gate_without_top_level_options"]

    run_db(body, timeout=15)
