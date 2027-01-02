"""PostgreSQL integration tests for atomic Bot Mail handoff transactions and migration integrity."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

import pytest

from looper.agents import bot_collab_guards as guards
from looper.agents import bot_mail as bot_mail_service
from looper.agents import work_items as work_items_service
from looper.agents.broadcast import Broadcaster
from looper.db import bot_mail as db_bot_mail
from looper.db import connection
from looper.db import managers as db_managers
from looper.db import work_items as db_work_items
from looper.db.migrations import (
    bot_group_rooms,
    bot_mail_and_directory,
    browser_verification_evidence_gate,
    llmrec_blobs_and_fts,
    session_prompt_snapshots,
    worktree_diff_comments,
)
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")


class _FakeBus:
    def __init__(self) -> None:
        self.published: list[Any] = []

    async def publish(self, envelope: Any) -> None:
        self.published.append(envelope)


async def _seed_bots(pool: Any) -> None:
    async with pool.acquire() as conn:
        for bot_id, name in (
            ("manager-alpha", "Alpha Bot"),
            ("manager-beta", "Beta Bot"),
            ("manager-gamma", "Gamma Bot"),
        ):
            await db_managers.insert_manager(
                {
                    "id": bot_id,
                    "name": name,
                    "description": f"{name} description",
                    "system_prompt": f"You are {name}.",
                    "profile_id": None,
                    "tools": "all",
                    "task_scope": "all",
                    "task_policy": "free",
                    "enabled": True,
                    "idle_timeout_seconds": 0,
                    "scope_project_ids": [],
                    "routing_aliases": [bot_id.replace("manager-", "")],
                    "routing_hint": name,
                },
                conn=conn,
            )
    await bot_mail_service.set_settings(enabled_value=True, max_hops=3, pool=pool)
    await work_items_service.set_enabled(True, pool=pool)


def test_handoff_rolls_back_atomically_when_link_fails_and_retry_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _seed_bots(pool)
        bus = _FakeBus()
        broadcaster = Broadcaster()
        q = broadcaster.subscribe_events("*")
        limiter = guards.BotCollabRateLimiter()

        wi, _ = await work_items_service.create_work_item(
            title="Atomic handoff work item",
            summary="Owned initially by alpha",
            status="in_progress",
            manager_id="manager-alpha",
            pool=pool,
        )

        orig_add_link = db_work_items.add_link
        should_fail = True

        async def _flaky_add_link(*args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal should_fail
            if should_fail:
                should_fail = False
                raise RuntimeError("simulated link write failure")
            return await orig_add_link(*args, **kwargs)

        monkeypatch.setattr(db_work_items, "add_link", _flaky_add_link)

        with pytest.raises(RuntimeError, match="simulated link write failure"):
            await bot_mail_service.send_mail(
                from_bot_id="manager-alpha",
                to_bot_id="manager-beta",
                kind="handoff",
                subject="Hand off item",
                body="Please take ownership.",
                work_item_id=wi["item_id"],
                idempotency_key="atomic-handoff-1",
                bus=bus,
                broadcaster=broadcaster,
                rate_limiter=limiter,
                pool=pool,
            )

        # Entire transaction must have rolled back: zero thread, zero outbox, unchanged owner, zero SSE/bus.
        async with pool.acquire() as conn:
            assert await conn.fetchval("SELECT COUNT(*) FROM bot_mail_threads") == 0
            assert await conn.fetchval("SELECT COUNT(*) FROM bot_mail_messages") == 0
            assert await conn.fetchval("SELECT COUNT(*) FROM bot_mail_wake_outbox") == 0
        readback_after_fail = await bot_mail_service.read_work_item_for_bot(wi["item_id"], pool=pool)
        assert readback_after_fail["item"]["manager_id"] == "manager-alpha"
        assert readback_after_fail["links"] == []
        assert bus.published == []
        assert q.empty()

        # Retry with the same idempotency key succeeds cleanly and completes ownership transfer + link.
        res = await bot_mail_service.send_mail(
            from_bot_id="manager-alpha",
            to_bot_id="manager-beta",
            kind="handoff",
            subject="Hand off item",
            body="Please take ownership.",
            work_item_id=wi["item_id"],
            idempotency_key="atomic-handoff-1",
            bus=bus,
            broadcaster=broadcaster,
            rate_limiter=limiter,
            pool=pool,
        )
        assert res["deduplicated"] is False
        readback_after_retry = await bot_mail_service.read_work_item_for_bot(wi["item_id"], pool=pool)
        assert readback_after_retry["item"]["manager_id"] == "manager-beta"
        assert any(
            lk["target_kind"] == "bot_mail_thread"
            and lk["target_ref"] == res["thread"]["thread_id"]
            and lk["relation"] == "owns"
            for lk in readback_after_retry["links"]
        )
        assert len(bus.published) == 1
        assert not q.empty()

        # Subsequent replay is deduplicated with no extra wakeups.
        dup = await bot_mail_service.send_mail(
            from_bot_id="manager-alpha",
            to_bot_id="manager-beta",
            kind="handoff",
            subject="Hand off item",
            body="Please take ownership.",
            work_item_id=wi["item_id"],
            idempotency_key="atomic-handoff-1",
            bus=bus,
            broadcaster=broadcaster,
            rate_limiter=limiter,
            pool=pool,
        )
        assert dup["deduplicated"] is True
        assert dup["thread"]["thread_id"] == res["thread"]["thread_id"]
        assert len(bus.published) == 1

    run_db(test, monkeypatch)


def test_handoff_auto_create_rollback_and_concurrent_idempotency(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _seed_bots(pool)
        bus = _FakeBus()
        broadcaster = Broadcaster()
        q = broadcaster.subscribe_events("*")
        limiter = guards.BotCollabRateLimiter()

        # 1. Failure during transfer_owner rolls back the auto-created Work Item too.
        orig_transfer = db_work_items.transfer_owner

        async def _fail_transfer(*args: Any, **kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("simulated transfer failure")

        monkeypatch.setattr(db_work_items, "transfer_owner", _fail_transfer)
        with pytest.raises(RuntimeError, match="simulated transfer failure"):
            await bot_mail_service.send_mail(
                from_bot_id="manager-alpha",
                to_bot_id="manager-beta",
                kind="handoff",
                subject="Auto-created work item handoff",
                body="Create work item and hand off.",
                idempotency_key="auto-wi-fail-1",
                bus=bus,
                broadcaster=broadcaster,
                rate_limiter=limiter,
                pool=pool,
            )

        async with pool.acquire() as conn:
            assert await conn.fetchval("SELECT COUNT(*) FROM work_items") == 0
            assert await conn.fetchval("SELECT COUNT(*) FROM bot_mail_threads") == 0
            assert await conn.fetchval("SELECT COUNT(*) FROM bot_mail_wake_outbox") == 0
        assert bus.published == []
        assert q.empty()

        # 2. Concurrent idempotent auto-create handoffs create exactly one Work Item and one thread.
        monkeypatch.setattr(db_work_items, "transfer_owner", orig_transfer)
        r1, r2 = await asyncio.gather(
            bot_mail_service.send_mail(
                from_bot_id="manager-alpha",
                to_bot_id="manager-beta",
                kind="handoff",
                subject="Concurrent handoff",
                body="Only one work item should be committed.",
                idempotency_key="concurrent-auto-wi-1",
                bus=bus,
                broadcaster=broadcaster,
                rate_limiter=limiter,
                pool=pool,
            ),
            bot_mail_service.send_mail(
                from_bot_id="manager-alpha",
                to_bot_id="manager-beta",
                kind="handoff",
                subject="Concurrent handoff",
                body="Only one work item should be committed.",
                idempotency_key="concurrent-auto-wi-1",
                bus=bus,
                broadcaster=broadcaster,
                rate_limiter=limiter,
                pool=pool,
            ),
        )
        assert sorted([r1["deduplicated"], r2["deduplicated"]]) == [False, True]
        assert r1["thread"]["thread_id"] == r2["thread"]["thread_id"]
        assert r1["thread"]["work_item_id"] == r2["thread"]["work_item_id"]
        assert r1["thread"]["work_item_id"] is not None

        async with pool.acquire() as conn:
            assert await conn.fetchval("SELECT COUNT(*) FROM work_items") == 1
            assert await conn.fetchval("SELECT COUNT(*) FROM bot_mail_threads") == 1
            assert await conn.fetchval("SELECT COUNT(*) FROM bot_mail_messages") == 1
            assert await conn.fetchval("SELECT COUNT(*) FROM work_item_links") == 1

    run_db(test, monkeypatch)


def test_idempotent_replay_compensates_partial_legacy_handoff(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _seed_bots(pool)
        limiter = guards.BotCollabRateLimiter()

        wi, _ = await work_items_service.create_work_item(
            title="Legacy partial handoff item",
            status="in_progress",
            manager_id="manager-alpha",
            pool=pool,
        )

        # Simulate a pre-fix half-committed handoff: thread + message exist, but owner transfer and link are missing.
        thread, msg, _outbox, _dedup = await db_bot_mail.create_thread_with_message(
            subject="Legacy partial handoff",
            kind="handoff",
            from_bot_id="manager-alpha",
            to_bot_id="manager-beta",
            current_owner_bot_id="manager-beta",
            body="Handed off before link/transfer committed.",
            work_item_id=wi["item_id"],
            idempotency_key="legacy-partial-1",
            pool=pool,
        )

        replayed = await bot_mail_service.send_mail(
            from_bot_id="manager-alpha",
            to_bot_id="manager-beta",
            kind="handoff",
            subject="Legacy partial handoff",
            body="Handed off before link/transfer committed.",
            work_item_id=wi["item_id"],
            idempotency_key="legacy-partial-1",
            rate_limiter=limiter,
            pool=pool,
        )
        assert replayed["deduplicated"] is True
        assert replayed["message"]["message_id"] == msg["message_id"]

        readback = await bot_mail_service.read_work_item_for_bot(wi["item_id"], pool=pool)
        assert readback["item"]["manager_id"] == "manager-beta"
        assert any(
            lk["target_kind"] == "bot_mail_thread"
            and lk["target_ref"] == thread["thread_id"]
            and lk["relation"] == "owns"
            for lk in readback["links"]
        )

        # Subsequent handoff to a third bot is NOT reverted if the first idempotency key is replayed again.
        await db_work_items.transfer_owner(
            wi["item_id"],
            new_manager_id="manager-gamma",
            handoff_from="manager-beta",
            thread_id="bmt_later",
            pool=pool,
        )
        await bot_mail_service.send_mail(
            from_bot_id="manager-alpha",
            to_bot_id="manager-beta",
            kind="handoff",
            subject="Legacy partial handoff",
            body="Handed off before link/transfer committed.",
            work_item_id=wi["item_id"],
            idempotency_key="legacy-partial-1",
            rate_limiter=limiter,
            pool=pool,
        )
        final_readback = await bot_mail_service.read_work_item_for_bot(wi["item_id"], pool=pool)
        assert final_readback["item"]["manager_id"] == "manager-gamma"

    run_db(test, monkeypatch)


def test_recent_migrations_detect_and_repair_missing_indexes_and_constraints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def test(pool: Any) -> None:
        modules = (
            browser_verification_evidence_gate,
            bot_mail_and_directory,
            bot_group_rooms,
            worktree_diff_comments,
            llmrec_blobs_and_fts,
            session_prompt_snapshots,
        )
        async with pool.acquire() as conn:
            for mod in modules:
                assert await mod.pending(conn) is False
            assert await connection.schema_change_pending(conn) is False

            # Simulate a partially restored database: tables and columns exist, but independent indexes
            # and CHECK constraints were dropped and migration markers are absent.
            await conn.execute(
                "DELETE FROM schema_migrations WHERE name = ANY($1::text[])",
                [*(mod.name for mod in modules), llmrec_blobs_and_fts.ONLINE_MARKER],
            )
            await conn.execute(
                """
                DROP INDEX IF EXISTS idx_change_packages_browser_run_id;
                ALTER TABLE repo_merge_policies DROP CONSTRAINT IF EXISTS chk_repo_merge_policies_browser_paths_array;
                ALTER TABLE change_packages DROP CONSTRAINT IF EXISTS chk_change_packages_browser_evidence_obj;

                DROP INDEX IF EXISTS uq_bot_mail_messages_idempotency;
                DROP INDEX IF EXISTS idx_bot_mail_threads_work_item;
                ALTER TABLE bot_mail_messages DROP CONSTRAINT IF EXISTS bot_mail_no_self_send;

                DROP INDEX IF EXISTS uq_bot_group_room_messages_idempotency;
                DROP INDEX IF EXISTS idx_bot_group_room_wake_outbox_pending;

                DROP INDEX IF EXISTS idx_worktree_diff_comments_wt_status;
                DROP INDEX IF EXISTS idx_worktree_diff_comments_run;

                DROP INDEX IF EXISTS idx_llmrec_blobs_gc;
                DROP INDEX IF EXISTS idx_llm_requests_search_tsv;
                DROP INDEX IF EXISTS idx_llm_requests_tool_names;
                DROP INDEX IF EXISTS idx_llm_requests_task_started;
                DROP INDEX IF EXISTS idx_llm_requests_error_cache;

                DROP INDEX IF EXISTS idx_session_prompt_snapshots_key_rev;
                DROP INDEX IF EXISTS idx_session_prompt_snapshots_bot_created;
                """
            )

            for mod in modules:
                assert await mod.pending(conn) is True, f"{mod.name} should detect missing indexes/constraints"
            assert await connection.schema_change_pending(conn) is True

        # Startup ensure_schema must repair all missing constraints, transactional indexes, and online indexes.
        await connection.ensure_schema(pool)

        async with pool.acquire() as conn:
            for mod in modules:
                assert await mod.pending(conn) is False, f"{mod.name} should be clean after ensure_schema"
            assert await connection.schema_change_pending(conn) is False

            for idx_name in (
                "idx_change_packages_browser_run_id",
                "uq_bot_mail_messages_idempotency",
                "idx_bot_mail_threads_work_item",
                "uq_bot_group_room_messages_idempotency",
                "idx_bot_group_room_wake_outbox_pending",
                "idx_worktree_diff_comments_wt_status",
                "idx_worktree_diff_comments_run",
                "idx_llmrec_blobs_gc",
                "idx_llm_requests_search_tsv",
                "idx_llm_requests_tool_names",
                "idx_llm_requests_task_started",
                "idx_llm_requests_error_cache",
                "idx_session_prompt_snapshots_key_rev",
                "idx_session_prompt_snapshots_bot_created",
            ):
                valid = await conn.fetchval(
                    "SELECT indisvalid AND indisready FROM pg_index WHERE indexrelid = to_regclass($1)",
                    idx_name,
                )
                assert valid is True, f"index {idx_name} should exist and be valid"

    run_db(test, monkeypatch)


def test_mismatched_non_unique_index_and_duplicate_rows_detection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def test(pool: Any) -> None:
        async with pool.acquire() as conn:
            # 1. Replace a UNIQUE index with a non-unique index of the same name; repair must replace it.
            await conn.execute("DROP INDEX IF EXISTS uq_bot_group_room_messages_idempotency")
            await conn.execute(
                "CREATE INDEX uq_bot_group_room_messages_idempotency "
                "ON bot_group_room_messages (room_id, sender_id, idempotency_key) "
                "WHERE idempotency_key IS NOT NULL"
            )
            assert await bot_group_rooms.pending(conn) is True
            assert await bot_group_rooms.apply(conn, sql="", state="current") is True
            assert await bot_group_rooms.pending(conn) is False
            is_unique = await conn.fetchval(
                "SELECT indisunique FROM pg_index WHERE indexrelid = to_regclass('uq_bot_group_room_messages_idempotency')"
            )
            assert is_unique is True

            # 2. Duplicate rows block unique index rebuild with an actionable error naming the index and table.
            await conn.execute("DROP INDEX IF EXISTS idx_session_prompt_snapshots_key_rev")
            await conn.execute(
                """
                INSERT INTO session_prompt_snapshots (snapshot_id, session_key, session_kind, revision)
                VALUES ('snap_dup_1', 'sess-dup', 'bot', 1),
                       ('snap_dup_2', 'sess-dup', 'bot', 1)
                """
            )
            assert await session_prompt_snapshots.pending(conn) is True
            with pytest.raises(RuntimeError, match="idx_session_prompt_snapshots_key_rev.*duplicate"):
                await session_prompt_snapshots.apply(conn, sql="", state="current")

            # After operator removes the duplicate row, repair succeeds cleanly.
            await conn.execute("DELETE FROM session_prompt_snapshots WHERE snapshot_id = 'snap_dup_2'")
            assert await session_prompt_snapshots.apply(conn, sql="", state="current") is True
            assert await session_prompt_snapshots.pending(conn) is False

    run_db(test, monkeypatch)


def test_llmrec_blobs_and_fts_defers_large_table_indexes_to_online_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def test(pool: Any) -> None:
        now = datetime.now(timezone.utc)
        async with pool.acquire() as conn:
            # Seed a pre-upgrade llm_requests row so we simulate an existing database upgrade.
            await conn.execute(
                """
                INSERT INTO llm_request_routes (
                    id, agent_id, runtime_type, upstream_host, created_at, last_request_at
                ) VALUES ('route-upgrade-1', 'worker-1', 'claude_code', 'api.example.invalid', $1, $1)
                """,
                now,
            )
            await conn.execute(
                """
                INSERT INTO llm_requests (
                    route_id, proxy_instance, proxy_seq, agent_id, task_id, started_at,
                    method, path, kind, outcome, request_headers, request_bytes, request_sha256
                ) VALUES (
                    'route-upgrade-1', 'inst-up', 1, 'worker-1', 'task-up-1', $1,
                    'POST', '/v1/messages', 'model', 'completed', '{}'::jsonb, 10, 'abc'
                )
                """,
                now,
            )

            # Roll back 2970 completely.
            await conn.execute(llmrec_blobs_and_fts.rollback_ddl)
            await conn.execute(
                "DELETE FROM schema_migrations WHERE name = ANY($1::text[])",
                [llmrec_blobs_and_fts.name, llmrec_blobs_and_fts.ONLINE_MARKER],
            )
            assert await llmrec_blobs_and_fts.pending(conn) is True

            # Transactional apply adds llmrec_blobs + columns ONLY; none of the 4 llm_requests indexes are built inside tx.
            async with conn.transaction():
                did_work = await llmrec_blobs_and_fts.apply(conn, sql="", state="current")
            assert did_work is True
            assert await conn.fetchval("SELECT to_regclass('llmrec_blobs') IS NOT NULL") is True
            assert await conn.fetchval("SELECT to_regclass('idx_llmrec_blobs_gc') IS NOT NULL") is True
            for idx_name, _ in llmrec_blobs_and_fts.ONLINE_INDEXES:
                assert await conn.fetchval("SELECT to_regclass($1) IS NULL", idx_name) is True
            assert await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)",
                llmrec_blobs_and_fts.name,
            ) is True
            assert await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)",
                llmrec_blobs_and_fts.ONLINE_MARKER,
            ) is False

        # Post-commit online step builds all four large-table indexes concurrently outside any transaction.
        await connection.ensure_schema(pool)

        async with pool.acquire() as conn:
            assert await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)",
                llmrec_blobs_and_fts.ONLINE_MARKER,
            ) is True
            for idx_name, _ in llmrec_blobs_and_fts.ONLINE_INDEXES:
                valid = await conn.fetchval(
                    "SELECT indisvalid AND indisready FROM pg_index WHERE indexrelid = to_regclass($1)",
                    idx_name,
                )
                assert valid is True, f"online index {idx_name} should be valid after ensure_schema"
            assert await llmrec_blobs_and_fts.pending(conn) is False

            # Even if both markers are recorded, dropping one online index triggers repair via ensure_schema.
            await conn.execute("DROP INDEX idx_llm_requests_search_tsv")
            assert await llmrec_blobs_and_fts.pending(conn) is True

        await connection.ensure_schema(pool)
        async with pool.acquire() as conn:
            valid = await conn.fetchval(
                "SELECT indisvalid AND indisready FROM pg_index WHERE indexrelid = to_regclass('idx_llm_requests_search_tsv')"
            )
            assert valid is True
            assert await llmrec_blobs_and_fts.pending(conn) is False

    run_db(test, monkeypatch)
