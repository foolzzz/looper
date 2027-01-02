"""Disposable PostgreSQL tests for Migration 2970, llmrec_blobs dedup, PG FTS, Waterfall & Prompt Diff."""

from __future__ import annotations

import json
import zlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from looper.agents.llmrec import capture, trace_inspector
from looper.db import llm_requests, session_prompts
from looper.db.migrations import llmrec_blobs_and_fts
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")


def _make_capture(*, route_id: str, agent_id: str, task_id: str, seq: int, system_text: str,
                  user_text: str, tool_name: str = "rg_search", started_at: datetime | None = None,
                  status: int = 200, outcome: str = "completed", error: str | None = None,
                  input_tokens: int = 100, output_tokens: int = 50,
                  cache_read_tokens: int = 4000, cache_write_tokens: int = 0):
    now = started_at or datetime.now(timezone.utc)
    req_body = {
        "model": "test-model-a",
        "system": [{"type": "text", "text": system_text}],
        "tools": [{"name": tool_name, "description": "search code", "input_schema": {"type": "object"}}],
        "messages": [{"role": "user", "content": user_text}],
        "stream": False,
    }
    resp_body = {
        "id": f"msg_{seq}",
        "type": "message",
        "content": [
            {"type": "thinking", "thinking": f"analyzing step {seq}"},
            {"type": "text", "text": f"result for {user_text[:40]}"},
        ],
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_read_input_tokens": cache_read_tokens,
            "cache_creation_input_tokens": cache_write_tokens,
        },
    }
    route = SimpleNamespace(
        id=route_id,
        upstream="https://api.example.invalid/v1/messages",
        protocol="anthropic-messages",
        runtime_type="claude_code",
        provider_id="test-prov",
        model="test-model-a",
        agent_id=agent_id,
        task_id=task_id,
        step_id=None,
        role="worker",
        created_at=now,
    )
    return capture.build_capture(
        route=route,
        instance="inst-2970",
        seq=seq,
        started_at=now,
        path="/v1/messages",
        status=status,
        outcome=outcome,
        error=error,
        duration_ms=250,
        ttfb_ms=80,
        request_body=capture.canonical(req_body),
        response_data=capture.canonical(resp_body),
        request_headers={"content-type": "application/json"},
        response_headers={"content-type": "application/json"},
        response_bytes=len(capture.canonical(resp_body)),
        use_blobs=True,
    )


def test_migration_2970_cross_route_dedup_zero_secret_and_gc():
    async def body(pool):
        shared_sys = ("You are an engineering assistant. " * 1200) + " Bearer super_secret_tok_987654321"
        base_time = datetime.now(timezone.utc) - timedelta(minutes=5)
        captures = [
            _make_capture(
                route_id=f"route-dedup-{i}",
                agent_id=f"worker-{i}",
                task_id="task-dedup-1",
                seq=i + 1,
                system_text=shared_sys,
                user_text=f"inspect module {i} with api_key=sk-ant-neverstore1234567890",
                started_at=base_time + timedelta(seconds=i * 2),
            )
            for i in range(12)
        ]
        await llm_requests.write_batch(captures, pool=pool)

        async with pool.acquire() as conn:
            sys_blobs = await conn.fetch("SELECT * FROM llmrec_blobs WHERE kind = 'system'")
            assert len(sys_blobs) == 1
            assert sys_blobs[0]["ref_count"] == 12
            assert sys_blobs[0]["sanitized"] is True

            # Verify zero plaintext secrets in decompressed blobs and search_tsv
            all_blobs = await conn.fetch("SELECT codec, body_compressed FROM llmrec_blobs")
            for b in all_blobs:
                raw = zlib.decompress(b["body_compressed"]).decode("utf-8")
                assert "super_secret_tok_987654321" not in raw
                assert "sk-ant-neverstore1234567890" not in raw

            tsv_rows = await conn.fetch("SELECT search_tsv::text AS tsv FROM llm_requests WHERE task_id = 'task-dedup-1'")
            assert len(tsv_rows) == 12
            for row in tsv_rows:
                assert "super_secret_tok_987654321" not in (row["tsv"] or "")
                assert "sk-ant-neverstore1234567890" not in (row["tsv"] or "")

            stats = await llm_requests.blob_dedup_stats(conn, task_id="task-dedup-1")
            assert stats["logical_bytes"] > stats["compressed_bytes"] * 5
            assert stats["saving_ratio"] >= 0.8

            # Purge task decrements ref_count to 0 and GC cleans up when grace=0
            await llm_requests.purge(conn, task_id="task-dedup-1")
            remaining_ref = await conn.fetchval(
                "SELECT ref_count FROM llmrec_blobs WHERE content_hash = $1",
                sys_blobs[0]["content_hash"],
            )
            assert remaining_ref == 0
            gc_count = await llm_requests.gc_unreferenced_blobs(conn, grace_minutes=0)
            assert gc_count >= 1

    run_db(body, timeout=15)


def test_trace_fts_waterfall_detail_and_diff_turns_db():
    async def body(pool):
        t0 = datetime.now(timezone.utc) - timedelta(seconds=30)
        c1 = _make_capture(
            route_id="route-fts-1",
            agent_id="worker-alpha",
            task_id="task-fts-1",
            seq=101,
            system_text="System rules alpha",
            user_text="check latency_spike_needle in payment service",
            tool_name="trace_tool_alpha",
            started_at=t0,
            cache_read_tokens=3000,
            cache_write_tokens=0,
        )
        c2 = _make_capture(
            route_id="route-fts-1",
            agent_id="worker-alpha",
            task_id="task-fts-1",
            seq=102,
            system_text="System rules alpha MODIFIED",
            user_text="retry after timeout_error_needle",
            tool_name="trace_tool_beta",
            started_at=t0 + timedelta(seconds=5),
            status=500,
            outcome="upstream_error",
            error="upstream timeout_error_needle",
            cache_read_tokens=0,
            cache_write_tokens=3500,
        )
        c3 = _make_capture(
            route_id="route-fts-2",
            agent_id="worker-beta",
            task_id="task-fts-1",
            seq=103,
            system_text="System rules alpha",
            user_text="parallel subworker check",
            tool_name="trace_tool_alpha",
            started_at=t0 + timedelta(seconds=2),
        )
        await llm_requests.write_batch([c1, c2, c3], pool=pool)

        # 1. PG FTS keyword + error + cache_miss search
        res_kw = await trace_inspector.search_traces(query="latency_spike_needle", task_id="task-fts-1", pool=pool)
        assert len(res_kw["items"]) == 1
        assert res_kw["items"][0]["agent_id"] == "worker-alpha"

        res_err = await trace_inspector.search_traces(has_error=True, cache_miss=True, task_id="task-fts-1", pool=pool)
        assert len(res_err["items"]) == 1
        assert res_err["items"][0]["outcome"] == "upstream_error"
        assert res_err["items"][0]["cache_miss"] is True

        res_tool = await trace_inspector.search_traces(tool_name="trace_tool_beta", task_id="task-fts-1", pool=pool)
        assert len(res_tool["items"]) == 1

        # 2. Multi-worker Gantt Waterfall
        wf = await trace_inspector.get_waterfall(task_id="task-fts-1", pool=pool)
        assert wf["task_id"] == "task-fts-1"
        assert len(wf["lanes"]) == 2
        assert wf["total_duration_ms"] >= 5000

        # 3. Structured Request Detail & prev/next links
        id1 = res_kw["items"][0]["id"]
        id2 = res_err["items"][0]["id"]
        detail = await trace_inspector.get_request_detail(request_id=id1, include_raw_json=True, pool=pool)
        req = detail["request"]
        assert req["body_sanitized"] is True
        assert req["next_request_id"] == id2
        assert len(req["system_blocks"]) == 1
        assert len(req["thinking_blocks"]) == 1
        assert req["cache"]["status"] == "hit"

        # 4. Adjacent-Turn Prompt Diff
        diff = await trace_inspector.diff_turns(base_request_id=id1, target_request_id=id2, pool=pool)
        assert diff["prefix_broken"] is True
        assert diff["first_diverged_section"] == "system"
        assert "trace_tool_beta" in diff["sections"]["tools_added"]
        assert "trace_tool_alpha" in diff["sections"]["tools_removed"]

    run_db(body, timeout=15)


def test_migration_2970_idempotent_and_rollback():
    async def body(pool):
        async with pool.acquire() as conn:
            assert await llmrec_blobs_and_fts.pending(conn) is False
            assert await llmrec_blobs_and_fts.apply(conn, sql="", state="") is False
            await conn.execute(llmrec_blobs_and_fts.rollback_ddl)
            await conn.execute("DELETE FROM schema_migrations WHERE name = $1", llmrec_blobs_and_fts.name)
            assert await llmrec_blobs_and_fts.pending(conn) is True
            assert await llmrec_blobs_and_fts.apply(conn, sql="", state="") is True
            assert await llmrec_blobs_and_fts.pending(conn) is False

    run_db(body, timeout=15)


def test_shared_blob_gc_protects_session_prompt_snapshot_owner():
    async def body(pool):
        shared_prompt = "Shared multi-owner prompt body for FTS and snapshot retention. " * 35
        expected_text, shared_hash, _ = session_prompts.sanitize_and_hash_text(shared_prompt)

        snap = await session_prompts.record_snapshot(
            session_key="sess-fts-owner-1",
            session_kind="bot",
            bot_id="manager",
            system_prompt=shared_prompt,
            pool=pool,
        )
        assert snap is not None and snap["system_prompt_blob_hash"] == shared_hash

        now = datetime.now(timezone.utc)
        req_body = {
            "model": "test-model-a",
            "system": shared_prompt,
            "tools": [{"name": "rg_search", "description": "search", "input_schema": {"type": "object"}}],
            "messages": [{"role": "user", "content": "verify shared blob owner"}],
            "stream": False,
        }
        resp_body = {"id": "msg_shared", "type": "message", "content": [{"type": "text", "text": "ok"}]}
        route = SimpleNamespace(
            id="route-shared-owner-1",
            upstream="https://api.example.invalid/v1/messages",
            protocol="anthropic-messages",
            runtime_type="claude_code",
            provider_id="test-prov",
            model="test-model-a",
            agent_id="worker-shared",
            task_id="task-shared-owner",
            step_id=None,
            role="worker",
            created_at=now,
        )
        cap = capture.build_capture(
            route=route,
            instance="inst-shared",
            seq=1,
            started_at=now,
            path="/v1/messages",
            status=200,
            outcome="completed",
            error=None,
            duration_ms=100,
            ttfb_ms=20,
            request_body=capture.canonical(req_body),
            response_data=capture.canonical(resp_body),
            request_headers={"content-type": "application/json"},
            response_headers={"content-type": "application/json"},
            response_bytes=len(capture.canonical(resp_body)),
            use_blobs=True,
        )
        await llm_requests.write_batch([cap], pool=pool)

        async with pool.acquire() as conn, conn.transaction():
            ref_before = await conn.fetchval(
                "SELECT ref_count FROM llmrec_blobs WHERE content_hash = $1",
                shared_hash,
            )
            assert ref_before == 2
            await llm_requests.purge(conn, task_id="task-shared-owner")
            await llm_requests.gc_unreferenced_blobs(conn, grace_minutes=0)
            ref_after = await conn.fetchval(
                "SELECT ref_count FROM llmrec_blobs WHERE content_hash = $1",
                shared_hash,
            )
            assert ref_after == 1

        texts, missing = await session_prompts.fetch_blob_texts_with_missing([shared_hash], pool=pool)
        assert missing == []
        assert texts[shared_hash] == expected_text

    run_db(body, timeout=15)
