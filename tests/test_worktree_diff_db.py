"""PostgreSQL integration tests for Worktree Live Diff inline comments & atomic injection (migration 2960)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from looper.agents import worktree_diff as wt_diff
from looper.agents.bus import MessageBus
from looper.agents.ops import ErrorCode, OpError
from looper.db import system_settings as db_settings
from looper.db import worktree_diff_comments as db_comments
from looper.db.migrations import worktree_diff_comments as mig_2960
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")


class _FakeLiveWorkers:
    def __init__(self, *, fail: bool = False, delivery_mode: str = "steered") -> None:
        self.fail = fail
        self.delivery_mode = delivery_mode
        self.sent: list[dict[str, Any]] = []

    async def send_to_worker(self, **kwargs: Any) -> dict[str, Any]:
        if self.fail:
            raise RuntimeError("simulated worker delivery failure")
        self.sent.append(dict(kwargs))
        return {
            "task_id": kwargs.get("task_id") or "t1",
            "to": kwargs.get("to") or "d1",
            "matched_dispatches": [kwargs.get("to") or "d1"],
            "delivery_mode": self.delivery_mode,
            "interrupt_status": self.delivery_mode,
            "fallback_reason": None if self.delivery_mode == "steered" else "runtime_no_mid_turn_input",
            "message_id": 1,
        }


def test_migration_2960_crud_and_atomic_concurrent_inject(tmp_path: Path) -> None:
    repo = tmp_path / "wt"
    repo.mkdir()
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")

    async def scenario(pool: Any) -> None:
        async with pool.acquire() as conn:
            assert await mig_2960.pending(conn) is False

        # Live DB toggle of workbench.worktree_diff.enabled without restart.
        await db_settings.put_settings({wt_diff.WORKTREE_DIFF_ENABLED_KEY: "false"}, pool=pool)
        assert await wt_diff.is_worktree_diff_enabled(pool=pool) is False
        await db_settings.put_settings({wt_diff.WORKTREE_DIFF_ENABLED_KEY: "true"}, pool=pool)
        assert await wt_diff.is_worktree_diff_enabled(pool=pool) is True

        # Create 3 open inline comments.
        c1 = await wt_diff.create_comment(
            worktree_key="wt_concurrent",
            file_path="app.py",
            line_start=1,
            body="Fix naming",
            code_excerpt="x = 1",
            session_key="sess_1",
            allowed_roots={"wt_concurrent": repo},
            pool=pool,
        )
        c2 = await wt_diff.create_comment(
            worktree_key="wt_concurrent",
            file_path="app.py",
            line_start=2,
            line_end=4,
            body="Add type hint",
            session_key="sess_1",
            allowed_roots={"wt_concurrent": repo},
            pool=pool,
        )
        c3 = await wt_diff.create_comment(
            worktree_key="wt_concurrent",
            file_path="app.py",
            line_start=5,
            body="Check edge case",
            session_key="sess_1",
            allowed_roots={"wt_concurrent": repo},
            pool=pool,
        )
        assert c1["comment_id"].startswith("wdc_")
        listed = await wt_diff.list_comments(worktree_key="wt_concurrent", pool=pool)
        assert listed["open_count"] == 3
        assert len(listed["comments"]) == 3

        # Update comment body.
        updated = await wt_diff.update_comment(c3["comment_id"], body="Check edge case carefully", pool=pool)
        assert updated["body"] == "Check edge case carefully"

        # 5 concurrent atomic injections: strictly ONE caller claims all 3, the rest get 0!
        results = await asyncio.gather(
            *(
                wt_diff.inject_comments(
                    worktree_key="wt_concurrent",
                    session_key="sess_1",
                    delivery="steer",
                    pool=pool,
                )
                for _ in range(5)
            )
        )
        total_injected = sum(r["injected_count"] for r in results)
        non_empty = [r for r in results if r["injected_count"] > 0]
        assert total_injected == 3
        assert len(non_empty) == 1
        winner = non_empty[0]
        assert winner["injected_run_id"].startswith("wdr_")
        assert set(winner["comment_ids"]) == {c1["comment_id"], c2["comment_id"], c3["comment_id"]}
        assert "[UNTRUSTED REPO CONTENT]" in winner["message_preview"]

        # Verify open_count is now 0 and rows have status='injected'.
        after = await wt_diff.list_comments(worktree_key="wt_concurrent", pool=pool)
        assert after["open_count"] == 0
        assert all(row["status"] == "injected" and row["injected_run_id"] == winner["injected_run_id"] for row in after["comments"])

    run_db(scenario)


def test_delivery_failure_compensates_comments_back_to_open(tmp_path: Path) -> None:
    repo = tmp_path / "wt2"
    repo.mkdir()
    (repo / "mod.py").write_text("y = 2\n", encoding="utf-8")

    async def scenario(pool: Any) -> None:
        c = await wt_diff.create_comment(
            worktree_key="wt_fail",
            file_path="mod.py",
            line_start=1,
            body="Handle timeout",
            allowed_roots={"wt_fail": repo},
            pool=pool,
        )

        # Monkeypatch _find_target_worker to return a live worker row, and pass failing pool.
        orig_finder = wt_diff._find_target_worker

        async def _fake_finder(**kwargs: Any) -> dict[str, Any]:
            return {"id": "disp_1", "task_id": "task_1", "coordinator_session_key": "sess_fail"}

        wt_diff._find_target_worker = _fake_finder  # type: ignore[assignment]
        try:
            with pytest.raises(RuntimeError, match="simulated worker delivery failure"):
                await wt_diff.inject_comments(
                    worktree_key="wt_fail",
                    delivery="steer",
                    live_workers=_FakeLiveWorkers(fail=True),
                    pool=pool,
                )
        finally:
            wt_diff._find_target_worker = orig_finder  # type: ignore[assignment]

        # Comment must have been compensated back to 'open' with NULL injected_run_id!
        reloaded = await db_comments.get_comment(c["comment_id"], pool=pool)
        assert reloaded is not None
        assert reloaded["status"] == "open"
        assert reloaded["injected_run_id"] is None

    run_db(scenario)


def test_inject_verifies_recipient_delivery_via_worker_and_bus(tmp_path: Path) -> None:
    repo = tmp_path / "wt_deliver"
    repo.mkdir()
    (repo / "service.py").write_text("def run():\n    return 1\n", encoding="utf-8")

    async def scenario(pool: Any) -> None:
        c1 = await wt_diff.create_comment(
            worktree_key="wt_deliver_worker",
            file_path="service.py",
            line_start=1,
            body="Add logging on retry",
            allowed_roots={"wt_deliver_worker": repo},
            pool=pool,
        )
        c2 = await wt_diff.create_comment(
            worktree_key="wt_deliver_bus",
            file_path="service.py",
            line_start=2,
            body="Check return type",
            session_key="op-sess-diff-1",
            allowed_roots={"wt_deliver_bus": repo},
            pool=pool,
        )

        # 1. Live worker path: assert recipient actually received the exact claimed comment body.
        worker_receiver = _FakeLiveWorkers(fail=False, delivery_mode="steered")
        orig_finder = wt_diff._find_target_worker

        async def _fake_finder(**kwargs: Any) -> dict[str, Any] | None:
            if kwargs.get("worktree_key") == "wt_deliver_worker":
                return {"id": "disp_real_1", "task_id": "task_real_1", "coordinator_session_key": "sess_w1"}
            return None

        wt_diff._find_target_worker = _fake_finder  # type: ignore[assignment]
        try:
            res_worker = await wt_diff.inject_comments(
                worktree_key="wt_deliver_worker",
                delivery="steer",
                live_workers=worker_receiver,
                pool=pool,
            )
            assert res_worker["injected_count"] == 1
            assert res_worker["delivery_channel"] == "live_worker"
            assert res_worker["target_dispatch_id"] == "disp_real_1"
            assert len(worker_receiver.sent) == 1
            assert worker_receiver.sent[0]["to"] == "disp_real_1"
            assert "Add logging on retry" in worker_receiver.sent[0]["body"]

            # 2. Session bus path: assert real MessageBus subscriber receives the envelope.
            bus = MessageBus(tmp_path / "bus_runtime")
            await bus.start()
            received_envelopes: list[Any] = []

            async def _consume() -> None:
                async for env in bus.subscribe("manager"):
                    received_envelopes.append(env)
                    break

            consumer = asyncio.create_task(_consume())
            await asyncio.sleep(0)
            try:
                res_bus = await wt_diff.inject_comments(
                    worktree_key="wt_deliver_bus",
                    session_key="op-sess-diff-1",
                    delivery="queue",
                    bus=bus,
                    pool=pool,
                )
                assert res_bus["injected_count"] == 1
                assert res_bus["delivery_channel"] == "session_queue"
                await asyncio.wait_for(consumer, timeout=2.0)
                assert len(received_envelopes) == 1
                env = received_envelopes[0]
                assert env.payload["injected_run_id"] == res_bus["injected_run_id"]
                assert env.payload["comment_ids"] == [c2["comment_id"]]
                assert "Check return type" in env.payload["text"]
            finally:
                if not consumer.done():
                    consumer.cancel()
                    await asyncio.gather(consumer, return_exceptions=True)
                await bus.shutdown()
        finally:
            wt_diff._find_target_worker = orig_finder  # type: ignore[assignment]

        reloaded = await db_comments.get_comment(c1["comment_id"], pool=pool)
        assert reloaded is not None and reloaded["status"] == "injected"

    run_db(scenario)


def test_inject_no_target_and_cancellation_compensate_for_reclaim(tmp_path: Path) -> None:
    repo = tmp_path / "wt_comp"
    repo.mkdir()
    (repo / "handler.py").write_text("value = 0\n", encoding="utf-8")

    async def scenario(pool: Any) -> None:
        c = await wt_diff.create_comment(
            worktree_key="wt_comp",
            file_path="handler.py",
            line_start=1,
            body="Guard division by zero",
            allowed_roots={"wt_comp": repo},
            pool=pool,
        )

        # 1. No delivery target (no worker and no session_key) -> raises CONFLICT and compensates to open.
        with pytest.raises(OpError) as exc_info:
            await wt_diff.inject_comments(
                worktree_key="wt_comp",
                delivery="steer",
                live_workers=None,
                pool=pool,
            )
        assert exc_info.value.code == ErrorCode.CONFLICT
        assert (exc_info.value.details or {}).get("reason") == "no_delivery_target"
        reloaded = await db_comments.get_comment(c["comment_id"], pool=pool)
        assert reloaded is not None and reloaded["status"] == "open" and reloaded["injected_run_id"] is None

        # 2. Cancellation before delivery starts -> propagates CancelledError and compensates to open.
        orig_finder = wt_diff._find_target_worker

        async def _cancelling_finder(**kwargs: Any) -> dict[str, Any] | None:
            del kwargs
            raise asyncio.CancelledError()

        wt_diff._find_target_worker = _cancelling_finder  # type: ignore[assignment]
        try:
            with pytest.raises(asyncio.CancelledError):
                await wt_diff.inject_comments(
                    worktree_key="wt_comp",
                    delivery="steer",
                    live_workers=_FakeLiveWorkers(fail=False),
                    pool=pool,
                )
        finally:
            wt_diff._find_target_worker = orig_finder  # type: ignore[assignment]

        reloaded_after_cancel = await db_comments.get_comment(c["comment_id"], pool=pool)
        assert reloaded_after_cancel is not None
        assert reloaded_after_cancel["status"] == "open"
        assert reloaded_after_cancel["injected_run_id"] is None

        # 3. Subsequent retry with a live worker succeeds and delivers the reclaimed comment.
        worker_ok = _FakeLiveWorkers(fail=False)

        async def _valid_finder(**kwargs: Any) -> dict[str, Any] | None:
            del kwargs
            return {"id": "disp_after_cancel", "task_id": "task_after_cancel"}

        wt_diff._find_target_worker = _valid_finder  # type: ignore[assignment]
        try:
            retry_res = await wt_diff.inject_comments(
                worktree_key="wt_comp",
                delivery="steer",
                live_workers=worker_ok,
                pool=pool,
            )
            assert retry_res["injected_count"] == 1
            assert retry_res["delivery_channel"] == "live_worker"
            assert len(worker_ok.sent) == 1
            assert "Guard division by zero" in worker_ok.sent[0]["body"]
        finally:
            wt_diff._find_target_worker = orig_finder  # type: ignore[assignment]

    run_db(scenario)
