"""Tests for llmrec recording queue, parsing, dedup/FTS consistency, and session prompt snapshots."""

from __future__ import annotations

import asyncio
import gzip
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import asyncpg
import pytest

from looper.agents import housekeeping, session_prompts
from looper.agents.llmrec import RouteFile
from looper.agents.llmrec.capture import (
    MIB,
    Capture,
    assemble,
    build_capture,
    canonical,
    decode,
    sanitize_payload,
    split_request_blobs,
    tokens,
)
from looper.agents.llmrec.dialects import DIALECTS, ChatDialect
from looper.agents.llmrec.proxy import Proxy
from looper.agents.llmrec.trace_inspector import _compute_context_window, get_waterfall, search_traces
from looper.agents.llmrec.translate_stream import StreamTranslator
from looper.agents.llmrec.writer import DbSink
from looper.db import llm_requests, session_prompts as db_session_prompts
from tests.db_support import DSN, run_db


def _route(route_id: str, *, task_id: str = "task-consistency", agent_id: str = "worker-a") -> RouteFile:
    return RouteFile(
        id=route_id,
        upstream="https://api.example.invalid/v1/messages",
        agent_id=agent_id,
        task_id=task_id,
        role="worker",
        created_at=datetime.now(timezone.utc).isoformat(),
    )


def _capture(route_id: str, seq: int, *, task_id: str = "task-consistency", agent_id: str = "worker-a") -> Capture:
    return Capture(
        route=_route(route_id, task_id=task_id, agent_id=agent_id),
        instance="inst-consistency",
        seq=seq,
        path="/v1/messages",
        started_at=datetime.now(timezone.utc),
    )


# ---------------------------------------------------------------------------
# Recording queue, write health, legacy route cleanup
# ---------------------------------------------------------------------------


def test_sink_isolates_permanent_row_error_and_marks_degraded_on_schema_error(monkeypatch):
    async def _run():
        written: list[int] = []

        async def fake_write_batch(captures, *, pool):
            del pool
            for cap in captures:
                if cap.seq == 2:
                    raise asyncpg.CheckViolationError("row constraint violation")
            written.extend(cap.seq for cap in captures)
            return ["recorded"] * len(captures)

        monkeypatch.setattr(llm_requests, "write_batch", fake_write_batch)
        sink = DbSink(object(), initial_backoff_s=0.01, max_backoff_s=0.02, max_permanent_retries=2)
        for seq in range(1, 5):
            assert sink.offer(_capture("a" * 22, seq))
        task = asyncio.create_task(sink.run(recover=True))
        await asyncio.sleep(0.15)
        await sink.close(timeout=2)
        await task

        assert written == [1, 3, 4]
        assert sink.recorded == 3
        assert sink.dropped == 1
        assert sink.permanent_write_errors == 1
        assert sink.pending == 0

        # Schema error marks writer degraded and drops the batch instead of stalling forever
        async def schema_fail(captures, *, pool):
            del captures, pool
            raise asyncpg.UndefinedColumnError("column missing")

        monkeypatch.setattr(llm_requests, "write_batch", schema_fail)
        sink2 = DbSink(object(), initial_backoff_s=0.01, max_backoff_s=0.02, max_permanent_retries=2)
        assert sink2.offer(_capture("b" * 22, 1))
        task2 = asyncio.create_task(sink2.run(recover=True))
        for _ in range(40):
            if sink2.pending == 0:
                break
            await asyncio.sleep(0.05)
        assert sink2.degraded is True
        assert sink2.writer_healthy is False
        assert sink2.dropped == 1
        assert sink2.pending == 0
        await sink2.close(timeout=2)
        await task2

    asyncio.run(_run())


def test_sink_counts_double_rejected_capture_as_dropped_not_gap(monkeypatch):
    async def _run():
        async def fake_write_batch(captures, *, pool):
            del pool
            captures[0].record_gap = "rejected_by_database"
            captures[1].record_gap = "rejected_by_database"
            return ["dropped", "metadata_only", "recorded"]

        monkeypatch.setattr(llm_requests, "write_batch", fake_write_batch)
        sink = DbSink(object(), initial_backoff_s=0.01, max_backoff_s=0.02)
        for seq in (1, 2, 3):
            assert sink.offer(_capture("c" * 22, seq))
        task = asyncio.create_task(sink.run(recover=True))
        await asyncio.sleep(0.1)
        await sink.close(timeout=2)
        await task

        assert sink.dropped == 1
        assert sink.gaps == 1
        assert sink.recorded == 1
        assert sink.pending == 0

    asyncio.run(_run())


def test_prune_route_files_cleans_ended_legacy_format_routes(tmp_path: Path):
    now = datetime.now(timezone.utc)
    old_ended = (now - timedelta(days=3)).isoformat()
    created = (now - timedelta(days=5)).isoformat()

    for fmt, rid in ((3, "d" * 22), (4, "e" * 22), (5, "f" * 22)):
        route = RouteFile(
            format=fmt,
            id=rid,
            upstream="https://api.example.invalid",
            agent_id="worker-legacy",
            created_at=created,
            ended_at=old_ended,
        )
        route.write(tmp_path / f"{rid}.json")

    active_legacy = RouteFile(
        format=4,
        id="g" * 22,
        upstream="https://api.example.invalid",
        agent_id="worker-active",
        created_at=created,
        ended_at=None,
    )
    active_legacy.write(tmp_path / f"{active_legacy.id}.json")

    deleted = housekeeping.prune_route_files(tmp_path, now)
    assert deleted == 3
    assert not (tmp_path / f"{'d' * 22}.json").exists()
    assert not (tmp_path / f"{'e' * 22}.json").exists()
    assert not (tmp_path / f"{'f' * 22}.json").exists()
    assert (tmp_path / f"{'g' * 22}.json").exists()


# ---------------------------------------------------------------------------
# Streaming decompression cap, SSE/Gemini/usage parsing, nested JSON redaction
# ---------------------------------------------------------------------------


def test_decode_enforces_streaming_cap_on_gzip_bomb():
    oversized = b"A" * (18 * MIB)
    compressed = gzip.compress(oversized)
    assert len(compressed) < 100_000

    bounded = decode(compressed, "gzip", max_bytes=16 * MIB)
    assert bounded is not None
    assert len(bounded) == 16 * MIB + 1

    cap = build_capture(
        route=_route("h" * 22),
        instance="inst",
        seq=1,
        path="/v1/messages",
        request_body=compressed,
        response_data=b"{}",
        request_headers={"content-encoding": "gzip"},
        response_headers={"content-type": "application/json"},
    )
    assert cap is not None
    assert cap.record_gap == "request_too_large"
    assert cap.skeleton is None


def test_translated_capture_preserves_estimated_input_when_upstream_usage_missing():
    translator = StreamTranslator(
        DIALECTS[ChatDialect.OPENAI],
        "client-model",
        "msg_test_1",
        start_input_tokens=45,
    )
    frames = translator.start()
    frames.extend(
        translator.feed(
            {
                "id": "chat-1",
                "choices": [{"index": 0, "delta": {"content": "hello"}, "finish_reason": "stop"}],
            }
        )
    )
    frames.extend(translator.finish())
    assert translator.usage_missing is True

    raw_sse = b"".join(frames)
    cap = build_capture(
        route=_route("i" * 22),
        instance="inst",
        seq=1,
        path="/v1/messages",
        request_body=b'{"model":"client-model","messages":[{"role":"user","content":"hi"}]}',
        response_data=raw_sse,
        decoded_response=raw_sse,
        request_headers={"content-type": "application/json"},
        response_headers={"content-type": "text/event-stream"},
        translation={
            "usage_missing": True,
            "start_usage_estimated": True,
            "start_input_tokens": 45,
            "usage_source": "estimated",
        },
    )
    assert cap is not None
    assert cap.input_tokens == 45
    assert cap.output_tokens is None
    assert cap.usage is not None
    assert cap.usage["usage_missing"] is True
    assert cap.usage["estimated"] is True


def test_assemble_handles_leading_comment_heartbeat_and_cr_only_sse():
    resp_obj = {"id": "resp-1", "output": [], "usage": {"input_tokens": 10, "output_tokens": 2}}
    heartbeat_sse = (
        ": keep-alive\n\n"
        f"data: {json.dumps({'type': 'response.completed', 'response': resp_obj})}\n\n"
    ).encode()
    res1 = assemble("/v1/responses", "", heartbeat_sse)
    assert res1.gap is None
    assert res1.body == resp_obj

    cr_only_sse = (
        'data: {"choices":[{"index":0,"delta":{"role":"assistant","content":"hi"}}]}\r\r'
        'data: {"choices":[{"index":0,"delta":{"content":"!"},"finish_reason":"stop"}]}\r\r'
    ).encode()
    res2 = assemble("/v1/chat/completions", "", cr_only_sse)
    assert res2.gap is None
    assert res2.body["choices"][0]["message"]["content"] == "hi!"


def test_assemble_handles_malformed_sse_event_and_marks_incomplete_stream():
    # Non-dict SSE payload must not raise AttributeError and drop the recording
    null_res = assemble("/v1/responses", "text/event-stream", b"data: null\n\n")
    assert null_res.gap == "unparsable_stream"

    # Mixed valid + malformed event retains valid body with gap
    mixed = (
        b"data: null\n\n"
        b'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
    )
    mixed_res = assemble("/v1/chat/completions", "text/event-stream", mixed)
    assert mixed_res.body["choices"][0]["message"]["content"] == "ok"
    assert mixed_res.gap == "malformed_stream_event"

    # Incomplete Anthropic stream (missing message_stop / stop_reason)
    partial_anth = (
        b'data: {"type":"message_start","message":{"id":"m1","content":[]}}\n\n'
        b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
        b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"partial"}}\n\n'
    )
    cap_anth = build_capture(
        route=_route("j" * 22),
        instance="inst",
        seq=1,
        path="/v1/messages",
        request_body=b'{"model":"m","messages":[]}',
        response_data=partial_anth,
        decoded_response=partial_anth,
        request_headers={},
        response_headers={"content-type": "text/event-stream"},
    )
    assert cap_anth is not None
    assert cap_anth.record_gap == "incomplete_stream"
    assert cap_anth.outcome == "incomplete"
    assert cap_anth.response_body["content"][0]["text"] == "partial"

    # Incomplete Chat stream (missing finish_reason)
    partial_chat = b'data: {"choices":[{"index":0,"delta":{"content":"half"}}]}\n\n'
    cap_chat = build_capture(
        route=_route("k" * 22),
        instance="inst",
        seq=2,
        path="/v1/chat/completions",
        request_body=b'{"model":"m","messages":[]}',
        response_data=partial_chat,
        decoded_response=partial_chat,
        request_headers={},
        response_headers={"content-type": "text/event-stream"},
    )
    assert cap_chat is not None
    assert cap_chat.record_gap == "incomplete_stream"
    assert cap_chat.outcome == "incomplete"


def test_assemble_extracts_gemini_json_array_stream_candidates_and_usage():
    path = "/v1beta/models/gemini-test:streamGenerateContent"
    payload = [
        {"candidates": [{"index": 0, "content": {"role": "model", "parts": [{"text": "Hello "}]}}]},
        {
            "candidates": [{"index": 0, "content": {"role": "model", "parts": [{"text": "Gemini"}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 65, "candidatesTokenCount": 12},
        },
    ]
    res = assemble(path, "application/json", json.dumps(payload).encode())
    assert res.gap is None
    assert isinstance(res.body, dict)
    assert res.body["candidates"][0]["content"]["parts"][0]["text"] == "Hello Gemini"
    assert tokens(path, res.body)[:2] == (65, 12)


def test_context_window_uses_total_input_when_cache_breakdown_missing():
    # Responses usage without input_tokens_details -> input_tokens is None, usage has input_tokens=500
    ctx_resp = _compute_context_window(None, 10, None, None, {"input_tokens": 500, "output_tokens": 10})
    assert ctx_resp["used_tokens"] == 510
    assert ctx_resp["computable"] is True

    # Chat usage without prompt_tokens_details -> input_tokens is None, usage has prompt_tokens=400
    ctx_chat = _compute_context_window(None, 20, None, 0, {"prompt_tokens": 400, "completion_tokens": 20})
    assert ctx_chat["used_tokens"] == 420
    assert ctx_chat["computable"] is True

    # Breakdown present -> no double-counting
    ctx_full = _compute_context_window(6, 2, 4, 0, {"input_tokens": 10, "output_tokens": 2})
    assert ctx_full["used_tokens"] == 12

    # Completely absent usage -> computable=False
    ctx_empty = _compute_context_window(None, None, None, None, None)
    assert ctx_empty["used_tokens"] == 0
    assert ctx_empty["computable"] is False


def test_cache_metrics_matches_index_for_zero_read_zero_write():
    metrics = llm_requests.compute_cache_metrics(120, 0, 0)
    assert metrics["status"] == "miss"

    cap = _capture("l" * 22, 1)
    cap.input_tokens = 120
    cap.cache_read_tokens = 0
    cap.cache_write_tokens = 0
    _, _, _, cache_miss, _ = llm_requests._compute_index_fields(cap)
    assert cache_miss is True


def test_index_fields_extract_multi_protocol_text_and_tools():
    # OpenAI Responses with string input + output
    resp_cap = build_capture(
        route=_route("m" * 22),
        instance="inst",
        seq=1,
        path="/v1/responses",
        request_body=canonical({"model": "m-resp", "input": "needle_responses_input"}),
        response_data=canonical({
            "id": "r1",
            "output": [
                {"type": "message", "content": [{"type": "output_text", "text": "needle_responses_output"}]},
                {"type": "function_call", "name": "resp_tool_x", "arguments": "{}"},
            ],
        }),
        request_headers={"content-type": "application/json"},
        response_headers={"content-type": "application/json"},
        use_blobs=True,
    )
    _, tools_r, _, _, tsv_r = llm_requests._compute_index_fields(resp_cap)
    assert "needle_responses_input" in tsv_r
    assert "needle_responses_output" in tsv_r
    assert "resp_tool_x" in tools_r

    # OpenAI Chat with choices
    chat_cap = build_capture(
        route=_route("n" * 22),
        instance="inst",
        seq=2,
        path="/v1/chat/completions",
        request_body=canonical({"model": "m-chat", "messages": [{"role": "user", "content": "needle_chat_in"}]}),
        response_data=canonical({
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "needle_chat_out"}, "finish_reason": "stop"}]
        }),
        request_headers={"content-type": "application/json"},
        response_headers={"content-type": "application/json"},
        use_blobs=True,
    )
    _, _, _, _, tsv_c = llm_requests._compute_index_fields(chat_cap)
    assert "needle_chat_in" in tsv_c
    assert "needle_chat_out" in tsv_c

    # Gemini nested request/response
    gem_cap = build_capture(
        route=_route("o" * 22),
        instance="inst",
        seq=3,
        path="/v1beta/models/gemini:generateContent",
        request_body=canonical({
            "request": {
                "systemInstruction": {"parts": [{"text": "needle_gem_sys"}]},
                "contents": [{"role": "user", "parts": [{"text": "needle_gem_in"}]}],
                "tools": [{"functionDeclarations": [{"name": "gem_decl_tool"}]}],
            }
        }),
        response_data=canonical({
            "response": {
                "candidates": [{
                    "content": {
                        "role": "model",
                        "parts": [
                            {"text": "needle_gem_out"},
                            {"functionCall": {"name": "gem_call_tool", "args": {"k": "v"}}},
                        ],
                    }
                }]
            }
        }),
        request_headers={"content-type": "application/json"},
        response_headers={"content-type": "application/json"},
        use_blobs=True,
    )
    _, tools_g, _, _, tsv_g = llm_requests._compute_index_fields(gem_cap)
    assert "needle_gem_sys" in tsv_g
    assert "needle_gem_in" in tsv_g
    assert "needle_gem_out" in tsv_g
    assert "gem_decl_tool" in tools_g
    assert "gem_call_tool" in tools_g


def test_sanitize_payload_preserves_valid_json_in_nested_tool_arguments():
    raw_args = json.dumps({
        "password": "my_super_secret_password",
        "count": 42,
        "nested": {"api_key": "sk-proj-secretvalue1234567890", "ok": True},
    })
    payload = {
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "auth_tool", "arguments": raw_args},
            }
        ]
    }
    sanitized, changed = sanitize_payload(payload)
    assert changed is True
    args_str = sanitized["tool_calls"][0]["function"]["arguments"]
    assert isinstance(args_str, str)
    parsed = json.loads(args_str)
    assert parsed["password"] == "<redacted>"
    assert parsed["count"] == 42
    assert parsed["nested"]["api_key"] == "<redacted>"
    assert parsed["nested"]["ok"] is True


def test_inspect_session_prompt_marks_missing_blobs_and_disables_fake_diff():
    async def _run():
        hash_rev1 = "1" * 64
        hash_rev2 = "2" * 64
        hash_fup = "3" * 64
        snap_rev1 = {
            "snapshot_id": "sps-1",
            "session_key": "bot:main",
            "session_kind": "bot",
            "task_id": None,
            "bot_id": "bot",
            "agent_id": "bot",
            "runtime_type": "claude-code",
            "model": "m1",
            "delivery_mode": "append_system_prompt",
            "revision": 1,
            "system_prompt_blob_hash": hash_rev1,
            "system_prompt_char_count": 10,
            "system_prompt_est_tokens": 3,
            "system_prompt_sections": [],
            "first_user_prompt_blob_hash": hash_fup,
            "first_user_prompt_char_count": 5,
            "first_user_prompt_est_tokens": 2,
            "created_at": "2027-01-01T00:00:00+00:00",
        }
        snap_rev2 = {
            **snap_rev1,
            "snapshot_id": "sps-2",
            "revision": 2,
            "system_prompt_blob_hash": hash_rev2,
            "system_prompt_char_count": 15,
            "created_at": "2027-01-01T01:00:00+00:00",
        }

        with (
            patch.object(db_session_prompts, "get_snapshot", new=AsyncMock(return_value=snap_rev2)),
            patch.object(db_session_prompts, "list_revisions", new=AsyncMock(return_value=[snap_rev1, snap_rev2])),
            patch.object(db_session_prompts, "list_sessions_for_scope", new=AsyncMock(return_value=[snap_rev2])),
            patch.object(db_session_prompts, "fetch_blob_texts", new=AsyncMock(return_value={hash_rev1: "Old prompt"})),
            patch.object(
                db_session_prompts,
                "llmrec_summary",
                new=AsyncMock(return_value={"request_count": 0, "task_id": None, "latest_request_id": None}),
            ),
        ):
            res = await session_prompts.inspect_session_prompt(session_key="bot:main", compare_revision=1)

        assert res["system_prompt"]["availability"] == "missing"
        assert res["system_prompt"]["blob_missing"] is True
        assert hash_rev2 in res["system_prompt"]["missing_blob_hashes"]
        assert res["first_user_prompt"]["availability"] == "missing"
        assert res["first_user_prompt"]["blob_missing"] is True
        assert res["first_user_prompt"]["captured"] is False
        assert res["diff"]["diff_unavailable"] is True
        assert res["diff"]["blob_missing"] is True
        assert res["diff"]["unavailable_reason"] == "blob_missing"
        assert res["diff"]["unified_diff"] == ""
        assert hash_rev2 in res["diff"]["missing_blob_hashes"]

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Disposable PostgreSQL integration tests
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_db_shared_blob_refcount_dedup_per_request_and_waterfall_limit():
    async def body(pool):
        repeated = {"role": "user", "content": "Shared large block content. " * 40}
        now = datetime.now(timezone.utc)
        req_body = {"model": "m1", "messages": [repeated, repeated]}

        c1 = build_capture(
            route=_route("p" * 22, task_id="task-refcount", agent_id="w1"),
            instance="inst-ref",
            seq=1,
            started_at=now - timedelta(seconds=10),
            path="/v1/messages",
            request_body=canonical(req_body),
            response_data=canonical({"id": "r1", "content": [{"type": "text", "text": "ok"}]}),
            request_headers={"content-type": "application/json"},
            response_headers={"content-type": "application/json"},
            use_blobs=True,
        )
        c2 = build_capture(
            route=_route("q" * 22, task_id="task-refcount", agent_id="w2"),
            instance="inst-ref",
            seq=2,
            started_at=now - timedelta(seconds=5),
            path="/v1/messages",
            request_body=canonical({"model": "m1", "messages": [repeated]}),
            response_data=canonical({"id": "r2", "content": [{"type": "text", "text": "ok"}]}),
            request_headers={"content-type": "application/json"},
            response_headers={"content-type": "application/json"},
            use_blobs=True,
        )
        outcomes = await llm_requests.write_batch([c1, c2], pool=pool)
        assert outcomes == ["recorded", "recorded"]

        blob_hash = next(iter(c1.blobs))
        async with pool.acquire() as conn:
            # Both requests incremented ref_count by 1 each -> 2
            assert await conn.fetchval("SELECT ref_count FROM llmrec_blobs WHERE content_hash = $1", blob_hash) == 2

            # Waterfall with limit=1 must bound dedup stats to only the first request
            wf1 = await get_waterfall(task_id="task-refcount", limit=1, pool=pool)
            wf2 = await get_waterfall(task_id="task-refcount", limit=10, pool=pool)
            assert wf1["dedup_stats"]["logical_bytes"] < wf2["dedup_stats"]["logical_bytes"]

            # Prune only the first request (which had 2 occurrences of blob_hash)
            deleted = await llm_requests.prune_older(conn, now - timedelta(seconds=7))
            assert deleted == 1
            # ref_count must drop from 2 to 1 (not 0!)
            assert await conn.fetchval("SELECT ref_count FROM llmrec_blobs WHERE content_hash = $1", blob_hash) == 1

    run_db(body, timeout=15)


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_db_backfill_index_fields_and_double_reject_outcome():
    async def body(pool):
        now = datetime.now(timezone.utc)
        c1 = build_capture(
            route=_route("r" * 22, task_id="task-backfill", agent_id="w1"),
            instance="inst-bf",
            seq=1,
            started_at=now,
            path="/v1/responses",
            status=500,
            outcome="upstream_error",
            error="upstream failure",
            request_body=canonical({"model": "m-bf", "input": "backfill_needle_text"}),
            response_data=canonical({
                "output": [{"type": "message", "content": [{"type": "output_text", "text": "err_detail"}]}],
            }),
            request_headers={"content-type": "application/json"},
            response_headers={"content-type": "application/json"},
            use_blobs=True,
        )
        c1.input_tokens = 120
        c1.cache_read_tokens = 0
        c1.cache_write_tokens = 0
        await llm_requests.write_batch([c1], pool=pool)

        # Simulate pre-upgrade row state: search_tsv=NULL, has_error=FALSE, cache_miss=FALSE
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE llm_requests SET search_tsv = NULL, has_error = FALSE, cache_miss = FALSE, tool_names = '{}' "
                "WHERE task_id = 'task-backfill'"
            )
            # Even before backfill, has_error and cache_miss filters classify accurately
            pre_err = await search_traces(task_id="task-backfill", has_error=True, pool=pool)
            pre_no_err = await search_traces(task_id="task-backfill", has_error=False, pool=pool)
            pre_miss = await search_traces(task_id="task-backfill", cache_miss=True, pool=pool)
            assert len(pre_err["items"]) == 1
            assert len(pre_no_err["items"]) == 0
            assert len(pre_miss["items"]) == 1

            # Run backfill
            updated = await llm_requests.backfill_index_fields(conn, batch=50)
            assert updated == 1

            post_kw = await search_traces(task_id="task-backfill", query="backfill_needle_text", pool=pool)
            assert len(post_kw["items"]) == 1
            assert post_kw["total_matched_estimate"] == 1

        # Double DataError (both body and metadata rejected) returns "dropped" while neighbor succeeds
        await pool.execute("""
            CREATE OR REPLACE FUNCTION reject_all_for_seq_99() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF NEW.proxy_seq = 99 THEN
                    RAISE EXCEPTION 'rejected row' USING ERRCODE = '22000';
                END IF;
                RETURN NEW;
            END;
            $$;
            CREATE TRIGGER trg_reject_seq_99 BEFORE INSERT ON llm_requests
            FOR EACH ROW EXECUTE FUNCTION reject_all_for_seq_99();
        """)
        c_bad = _capture("s" * 22, 99, task_id="task-reject")
        c_good = _capture("s" * 22, 100, task_id="task-reject")
        outcomes = await llm_requests.write_batch([c_bad, c_good], pool=pool)
        assert outcomes == ["dropped", "recorded"]

    run_db(body, timeout=15)


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_db_session_prompts_recency_ordering_and_turn1_immutability():
    async def body(pool):
        # 1. Verify newest session with alphabetically late key is not truncated by LIMIT
        for idx in range(55):
            key = f"worker:a-{idx:03d}"
            await db_session_prompts.record_snapshot(
                session_key=key,
                session_kind="worker",
                task_id="task-order",
                system_prompt=f"prompt {idx}",
                pool=pool,
            )
        await db_session_prompts.record_snapshot(
            session_key="worker:zzz-newest",
            session_kind="worker",
            task_id="task-order",
            system_prompt="newest prompt",
            pool=pool,
        )
        listed = await db_session_prompts.list_sessions_for_scope(task_id="task-order", limit=5, pool=pool)
        assert len(listed) == 5
        assert listed[0]["session_key"] == "worker:zzz-newest"

        # 2. Verify Turn 2 cannot hijack Turn-1 first_user_prompt after a Turn-1 write failure
        snap_t2 = await db_session_prompts.record_snapshot(
            session_key="bot:turn1-guard",
            session_kind="bot",
            bot_id="bot",
            system_prompt="system prompt v1",
            first_user_prompt="Turn 2 message must not occupy Turn 1",
            turn_index=2,
            pool=pool,
        )
        assert snap_t2 is not None
        assert snap_t2["first_user_prompt_blob_hash"] is None

    run_db(body, timeout=15)
