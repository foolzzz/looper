"""PostgreSQL integration tests for Migration 2900 (step_result_receipts) and transactional apply."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from looper.agents import step_receipts
from looper.db import activity as db_activity
from looper.db import connection
from looper.db import plans as db_plans
from looper.db import step_result_receipts as db_receipts
from looper.db.migrations import hot_upgrade_step_receipts
from tests.db_support import DSN, fresh_connection, fresh_schema

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")


def _run(coro):
    return asyncio.run(asyncio.wait_for(coro, 60))


async def _seed_task_and_step(pool, *, task_id: str = "task-rcpt-1", step_id: str = "step-rcpt-1") -> None:
    await pool.execute(
        """
        INSERT INTO projects (id, name, description, work_dir)
        VALUES ('proj-rcpt', 'Receipt Project', '', '/tmp')
        ON CONFLICT (id) DO NOTHING
        """
    )
    await pool.execute(
        """
        INSERT INTO tasks (id, project_id, requirement, status, work_dir)
        VALUES ($1, 'proj-rcpt', 'test requirement', 'in_progress', '/tmp')
        ON CONFLICT (id) DO NOTHING
        """,
        task_id,
    )
    await db_plans.save(
        task_id,
        plan={
            "plan_id": f"plan-{task_id}",
            "status": "executing",
            "correlation_id": "corr-1",
            "origin_channel_id": "",
            "final_summary": "",
            "fail_reason": "",
        },
        steps=[{
            "id": step_id,
            "index": 0,
            "key": "s1",
            "instruction": "do work",
            "status": "dispatched",
            "worker_id": "worker-rcpt-1",
        }],
        pool=pool,
    )


def test_migration_2900_pending_apply_and_rollback() -> None:
    async def _test() -> None:
        async with fresh_connection() as conn:
            await connection.ensure_schema(conn)
            assert await hot_upgrade_step_receipts.pending(conn) is False
            assert await hot_upgrade_step_receipts.apply(conn, sql="", state="") is False

            # Rollback removes only step_result_receipts; re-apply restores it and records migration marker.
            await conn.execute(hot_upgrade_step_receipts.rollback_ddl)
            await conn.execute(
                "DELETE FROM schema_migrations WHERE name = $1",
                "hot_upgrade_step_receipts",
            )
            assert await hot_upgrade_step_receipts.pending(conn) is True
            assert await hot_upgrade_step_receipts.apply(conn, sql="", state="") is True
            assert await hot_upgrade_step_receipts.pending(conn) is False
            assert await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)",
                "hot_upgrade_step_receipts",
            ) is True

    _run(_test())


def test_persist_receipt_idempotent_and_atomic_apply_with_rollback_on_fault() -> None:
    async def _test() -> None:
        async with fresh_schema() as pool:
            await connection.ensure_schema(pool)
            await _seed_task_and_step(pool)

            payload = {"status": "completed", "summary": "Built feature cleanly"}
            first = await db_receipts.persist_receipt(
                run_id="worker-rcpt-1",
                task_id="task-rcpt-1",
                step_id="step-rcpt-1",
                result_kind="work_result",
                payload_json=payload,
                producer_epoch=3,
                pool=pool,
            )
            duplicate = await db_receipts.persist_receipt(
                run_id="worker-rcpt-1",
                task_id="task-rcpt-1",
                step_id="step-rcpt-1",
                result_kind="work_result",
                payload_json={"status": "completed", "summary": "different replay"},
                producer_epoch=4,
                pool=pool,
            )
            assert duplicate.receipt_id == first.receipt_id
            assert duplicate.apply_state == "persisted"
            assert duplicate.payload_json == payload

            pending = await db_receipts.list_pending_receipts(task_ids=["task-rcpt-1"], pool=pool)
            assert [r.receipt_id for r in pending] == [first.receipt_id]

            # Fault injection inside the transaction: both step update and receipt state MUST roll back.
            async def _failing_apply(conn, receipt):
                await db_plans.write(
                    conn,
                    "task-rcpt-1",
                    steps=[{
                        "id": "step-rcpt-1",
                        "index": 0,
                        "key": "s1",
                        "instruction": "do work",
                        "status": "deciding",
                        "worker_id": "worker-rcpt-1",
                        "result": receipt.payload_json,
                    }],
                )
                raise RuntimeError("injected activity_log write failure")

            with pytest.raises(RuntimeError, match="injected activity_log write failure"):
                await step_receipts.apply_receipt_atomically(
                    first.receipt_id,
                    epoch=5,
                    apply_fn=_failing_apply,
                    pool=pool,
                )

            # Verify full rollback: receipt still 'persisted', step still 'dispatched', 0 activity rows.
            after_fail = await db_receipts.get_receipt(first.receipt_id, pool=pool)
            assert after_fail is not None and after_fail.apply_state == "persisted"
            loaded = await db_plans.load("task-rcpt-1", pool=pool)
            assert loaded is not None and loaded["steps"][0]["status"] == "dispatched"
            activities = await db_activity.list_activity("task-rcpt-1", pool=pool)
            assert activities == []

            # Retry succeeds atomically: step, activity, and receipt commit together.
            async def _ok_apply(conn, receipt):
                await db_plans.write(
                    conn,
                    "task-rcpt-1",
                    steps=[{
                        "id": "step-rcpt-1",
                        "index": 0,
                        "key": "s1",
                        "instruction": "do work",
                        "status": "deciding",
                        "worker_id": "worker-rcpt-1",
                        "result": receipt.payload_json,
                    }],
                )
                await db_activity.insert_activity(
                    task_id="task-rcpt-1",
                    worker="worker-rcpt-1",
                    kind="text",
                    category=db_activity.ActivityCategory.PROGRESS,
                    summary=receipt.payload_json["summary"],
                    pool=conn,
                )

            outcome, applied = await step_receipts.apply_receipt_atomically(
                first.receipt_id,
                epoch=5,
                apply_fn=_ok_apply,
                pool=pool,
            )
            assert outcome is db_receipts.ApplyOutcome.APPLIED
            assert applied is not None and applied.apply_state == "applied"
            assert applied.applied_epoch == 5
            assert applied.applied_at is not None and applied.expires_at is not None

            loaded_after = await db_plans.load("task-rcpt-1", pool=pool)
            assert loaded_after is not None and loaded_after["steps"][0]["status"] == "deciding"
            activities_after = await db_activity.list_activity("task-rcpt-1", pool=pool)
            assert len(activities_after) == 1
            assert activities_after[0]["summary"] == "Built feature cleanly"

    _run(_test())


def test_concurrent_replays_apply_at_most_once() -> None:
    async def _test() -> None:
        async with fresh_schema() as pool:
            await connection.ensure_schema(pool)
            await _seed_task_and_step(pool, task_id="task-conc-1", step_id="step-conc-1")
            receipt = await db_receipts.persist_receipt(
                run_id="worker-conc-1",
                task_id="task-conc-1",
                step_id="step-conc-1",
                result_kind="work_result",
                payload_json={"status": "completed", "summary": "Concurrent test"},
                pool=pool,
            )

            applied_calls = 0

            async def _apply_once(conn, rcpt):
                nonlocal applied_calls
                applied_calls += 1
                await db_activity.insert_activity(
                    task_id="task-conc-1",
                    worker="worker-conc-1",
                    kind="text",
                    category=db_activity.ActivityCategory.PROGRESS,
                    summary=rcpt.payload_json["summary"],
                    pool=conn,
                )

            results = await asyncio.gather(*(
                step_receipts.apply_receipt_atomically(
                    receipt.receipt_id,
                    epoch=7,
                    apply_fn=_apply_once,
                    pool=pool,
                )
                for _ in range(5)
            ))
            outcomes = [outcome for outcome, _ in results]
            assert outcomes.count(db_receipts.ApplyOutcome.APPLIED) == 1
            assert outcomes.count(db_receipts.ApplyOutcome.ALREADY_APPLIED) == 4
            assert applied_calls == 1

            activities = await db_activity.list_activity("task-conc-1", pool=pool)
            assert len(activities) == 1

    _run(_test())


def test_retention_purge_deletes_only_expired_applied_receipts() -> None:
    async def _test() -> None:
        async with fresh_schema() as pool:
            await connection.ensure_schema(pool)
            r_expired = await db_receipts.persist_receipt(
                run_id="run-expired",
                task_id="t1",
                step_id="s1",
                result_kind="work_result",
                payload_json={"status": "completed"},
                pool=pool,
            )
            r_fresh_applied = await db_receipts.persist_receipt(
                run_id="run-fresh",
                task_id="t1",
                step_id="s2",
                result_kind="work_result",
                payload_json={"status": "completed"},
                pool=pool,
            )
            r_persisted = await db_receipts.persist_receipt(
                run_id="run-persisted",
                task_id="t1",
                step_id="s3",
                result_kind="work_result",
                payload_json={"status": "completed"},
                pool=pool,
            )
            r_rejected = await db_receipts.persist_receipt(
                run_id="run-rejected",
                task_id="t1",
                step_id="s4",
                result_kind="verify_result",
                payload_json={"passed": False},
                pool=pool,
            )

            async def _noop(_conn, _rcpt):
                return None

            await step_receipts.apply_receipt_atomically(r_expired.receipt_id, apply_fn=_noop, pool=pool)
            await step_receipts.apply_receipt_atomically(r_fresh_applied.receipt_id, apply_fn=_noop, pool=pool)
            await db_receipts.reject_receipt(r_rejected.receipt_id, reason="invalid contract", pool=pool)

            # Backdate r_expired past the 14-day retention window, and also backdate persisted/rejected.
            old_ts = datetime.now(timezone.utc) - timedelta(days=30)
            await pool.execute(
                "UPDATE step_result_receipts SET applied_at = $2, expires_at = $2 WHERE receipt_id = $1",
                r_expired.receipt_id,
                old_ts,
            )
            await pool.execute(
                "UPDATE step_result_receipts SET persisted_at = $2 WHERE receipt_id = ANY($1::text[])",
                [r_persisted.receipt_id, r_rejected.receipt_id],
                old_ts,
            )

            purged = await db_receipts.purge_expired_applied_receipts(retention_days=14, pool=pool)
            assert purged == 1
            assert await db_receipts.get_receipt(r_expired.receipt_id, pool=pool) is None
            assert await db_receipts.get_receipt(r_fresh_applied.receipt_id, pool=pool) is not None
            assert await db_receipts.get_receipt(r_persisted.receipt_id, pool=pool) is not None
            assert await db_receipts.get_receipt(r_rejected.receipt_id, pool=pool) is not None

    _run(_test())
