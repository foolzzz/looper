"""PostgreSQL integration tests for Migration 2870 and ``looper.db.embedded_browser``."""

from __future__ import annotations

import asyncpg
import pytest

from looper.db import embedded_browser as db_embedded
from looper.db.migrations import embedded_browser_control
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


def test_migration_2870_pending_apply_and_crud() -> None:
    async def scenario(pool: asyncpg.Pool) -> None:
        async with pool.acquire() as conn:
            assert await embedded_browser_control.pending(conn) is False
            assert await embedded_browser_control.apply(conn, sql="", state="fresh") is False

        # 1. Create and query embedded browser tab
        tab = await db_embedded.create_tab(
            worktree_key="wt/m2-track-b",
            current_url="http://127.0.0.1:3000/dashboard",
            page_title="Dashboard",
            session_key="sess-1",
            profile_id="local-dev",
            backend_kind="playwright",
            pool=pool,
        )
        assert tab["tab_id"].startswith("ebt_")
        assert tab["partition_name"] == "persist:looper-browser-local-dev"
        assert tab["state"] == "open"
        assert tab["closed_at"] is None

        fetched = await db_embedded.get_tab(tab["tab_id"], pool=pool)
        assert fetched is not None and fetched["tab_id"] == tab["tab_id"]

        listed = await db_embedded.list_tabs(worktree_key="wt/m2-track-b", state="open", pool=pool)
        assert [t["tab_id"] for t in listed] == [tab["tab_id"]]

        updated = await db_embedded.update_tab_navigation(
            tab["tab_id"],
            current_url="http://127.0.0.1:3000/settings",
            page_title="Settings",
            mark_snapshot=True,
            pool=pool,
        )
        assert updated is not None
        assert updated["current_url"] == "http://127.0.0.1:3000/settings"
        assert updated["last_snapshot_url"] == "http://127.0.0.1:3000/settings"
        assert updated["last_snapshot_at"] is not None

        # 2. Console telemetry entries + deduplication on (tab_id, seq)
        inserted_c = await db_embedded.append_console_entries(
            tab["tab_id"],
            [
                {"seq": 1, "level": "log", "message_text": "boot ok", "source_url": "app.js", "line_number": 10},
                {"seq": 2, "level": "error", "message_text": "TypeError: boom", "source_url": "app.js", "line_number": 42},
                {"seq": 2, "level": "error", "message_text": "duplicate ignored"},
            ],
            pool=pool,
        )
        assert inserted_c == 2
        errs = await db_embedded.list_console_entries(tab["tab_id"], level="error", pool=pool)
        assert len(errs) == 1 and errs[0]["seq"] == 2 and errs[0]["message_text"] == "TypeError: boom"

        # 3. Network telemetry entries + status_gte / url_contains filters
        inserted_n = await db_embedded.append_network_entries(
            tab["tab_id"],
            [
                {
                    "seq": 1,
                    "method": "GET",
                    "url": "http://127.0.0.1:3000/api/health",
                    "status_code": 200,
                    "duration_ms": 5,
                },
                {
                    "seq": 2,
                    "method": "POST",
                    "url": "http://127.0.0.1:3000/api/save",
                    "status_code": 500,
                    "duration_ms": 48,
                    "response_mime": "application/json",
                    "body_preview": '{"error":"db_timeout"}',
                },
            ],
            pool=pool,
        )
        assert inserted_n == 2
        net_errs = await db_embedded.list_network_entries(
            tab["tab_id"], status_gte=400, url_contains="/api/save", pool=pool
        )
        assert len(net_errs) == 1 and net_errs[0]["status_code"] == 500

        # 4. Intercept rules CRUD + hit increment
        rule = await db_embedded.upsert_intercept_rule(
            tab_id=tab["tab_id"],
            url_pattern="http://127.0.0.1:3000/api/flaky*",
            action="mock",
            status_code=503,
            response_body='{"retry":true}',
            pool=pool,
        )
        assert rule["rule_id"].startswith("bir_")
        await db_embedded.increment_intercept_hit(rule["rule_id"], pool=pool)
        rules = await db_embedded.list_intercept_rules(tab["tab_id"], pool=pool)
        assert len(rules) == 1 and rules[0]["hit_count"] == 1

        # 5. Verification run persistence
        run = await db_embedded.create_verification_run(
            tab_id=tab["tab_id"],
            worktree_key="wt/m2-track-b",
            target_url="http://127.0.0.1:3000/settings",
            final_url="http://127.0.0.1:3000/settings",
            verdict="fail",
            console_error_cnt=1,
            network_error_cnt=1,
            evidence_dir="/tmp/evidence/bvr_test",
            screenshot_path="/tmp/evidence/bvr_test/fullpage.png",
            summary_json={"failed_reasons": ["1 console error(s)"]},
            duration_ms=120,
            pool=pool,
        )
        assert run["run_id"].startswith("bvr_")
        runs = await db_embedded.list_verification_runs(worktree_key="wt/m2-track-b", pool=pool)
        assert len(runs) == 1 and runs[0]["verdict"] == "fail"

        # 6. Closing tab clears intercept rules atomically and sets closed_at
        closed = await db_embedded.close_tab(tab["tab_id"], pool=pool)
        assert closed is not None and closed["state"] == "closed" and closed["closed_at"] is not None
        assert await db_embedded.list_intercept_rules(tab["tab_id"], pool=pool) == []

    run_db(scenario)
