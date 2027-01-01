"""Tests for Migration 2980, session_prompt_snapshots dedup/scrubbing, delivery_mode, diff & legacy fallback."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from looper.agents import session_prompts
from looper.agents.system_prompt_mode import SystemPromptMode
from looper.db import connection, session_prompts as db_session_prompts
from looper.db.migrations import session_prompt_snapshots as mig_2980


# ---------------------------------------------------------------------------
# Pure unit tests (always run, no PG required)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("runtime_type", "sp_mode", "native_sent", "transport", "expected"),
    [
        ("claude-code", SystemPromptMode.REPLACE, None, None, "native_system_prompt"),
        ("claude-code", SystemPromptMode.APPEND, None, None, "append_system_prompt"),
        ("codex", SystemPromptMode.REPLACE, None, None, "native_system_prompt"),
        ("codex", SystemPromptMode.APPEND, None, None, "developer_instructions"),
        ("ttadk-codex", SystemPromptMode.APPEND, None, None, "developer_instructions"),
        ("dsh", SystemPromptMode.APPEND, None, None, "acp_patch_or_rules_file"),
        ("dsh-acp", SystemPromptMode.APPEND, False, "acp", "first_user_prompt_prepend"),
        ("dsh-acp", SystemPromptMode.APPEND, True, "acp", "native_system_prompt"),
        ("agy", SystemPromptMode.APPEND, False, "acp", "first_user_prompt_prepend"),
        ("agy", SystemPromptMode.APPEND, True, "acp", "native_system_prompt"),
        ("grok", SystemPromptMode.REPLACE, None, None, "native_system_prompt"),
        ("grok", SystemPromptMode.APPEND, None, None, "append_system_prompt"),
        ("grok-acp", SystemPromptMode.APPEND, False, "acp", "first_user_prompt_prepend"),
        ("omp", SystemPromptMode.APPEND, None, None, "append_system_prompt"),
        ("omp", SystemPromptMode.REPLACE, None, None, "native_system_prompt"),
        ("cursor-agent", SystemPromptMode.APPEND, None, None, "acp_patch_or_rules_file"),
        ("api", SystemPromptMode.APPEND, None, None, "native_system_prompt"),
        (None, None, None, None, "unknown"),
    ],
)
def test_resolve_prompt_delivery_mode(runtime_type, sp_mode, native_sent, transport, expected):
    mode, note = session_prompts.resolve_prompt_delivery_mode(
        runtime_type,
        system_prompt_mode=sp_mode,
        native_system_prompt_sent=native_sent,
        transport=transport,
    )
    assert mode == expected
    assert isinstance(note, str) and len(note) > 10


def test_sanitize_and_hash_scrubs_secrets_before_hashing():
    secret_a = "Bearer sk-ant-api03-SECRETTOKENVALUE1234567890"
    secret_b = "Bearer sk-ant-api03-DIFFERENTSECRET9876543210"
    s_a, h_a, enc_a = db_session_prompts.sanitize_and_hash_text(f"Header: {secret_a}\nHello")
    s_b, h_b, _ = db_session_prompts.sanitize_and_hash_text(f"Header: {secret_b}\nHello")
    assert "SECRETTOKENVALUE" not in s_a
    assert "SECRETTOKENVALUE" not in enc_a.decode("utf-8")
    assert h_a == h_b
    assert len(h_a) == 64


def test_record_session_prompt_snapshot_is_fail_open():
    async def _run():
        with patch.object(
            db_session_prompts,
            "record_snapshot",
            new=AsyncMock(side_effect=RuntimeError("db down")),
        ):
            res = await session_prompts.record_session_prompt_snapshot(
                session_key="manager:main",
                session_kind="bot",
                system_prompt="You are a bot.",
            )
            assert res is None

    asyncio.run(_run())


def test_estimate_tokens_bilingual():
    assert db_session_prompts.estimate_tokens("") == 0
    assert db_session_prompts.estimate_tokens("hello world") >= 2
    assert db_session_prompts.estimate_tokens("你好世界，这是一个测试提示词") >= 6


# ---------------------------------------------------------------------------
# Disposable PostgreSQL tests
# ---------------------------------------------------------------------------

_PG_URL = os.environ.get("LOOPER_TEST_DATABASE_URL", "").strip()


@pytest.mark.skipif(not _PG_URL, reason="LOOPER_TEST_DATABASE_URL not set")
def test_migration_2980_dedup_first_user_carry_forward_and_diff(tmp_path: Path):
    async def _run():
        pool = await connection.init_pool(_PG_URL)
        try:
            async with pool.acquire() as conn:
                await connection.ensure_schema(conn)
                # Idempotent migration + rollback + reapply
                assert await mig_2980.pending(conn) is False
                assert await mig_2980.apply(conn, sql="", state="") is False
                await conn.execute(mig_2980.rollback_ddl)
                await conn.execute("DELETE FROM schema_migrations WHERE name = $1", mig_2980.name)
                assert await mig_2980.pending(conn) is True
                assert await mig_2980.apply(conn, sql="", state="") is True
                assert await mig_2980.pending(conn) is False

                await conn.execute("DELETE FROM session_prompt_snapshots WHERE session_key LIKE 'test-2980%'")

            # 1. Initial system-prompt-only record with secret that must be scrubbed
            snap1 = await session_prompts.record_session_prompt_snapshot(
                session_key="test-2980:coord",
                session_kind="coordinator",
                task_id="task-2980",
                bot_id="manager",
                agent_id="manager",
                runtime_type="codex",
                model="gpt-5",
                delivery_mode="developer_instructions",
                system_prompt="Persona A\nAPI_KEY=sk-proj-SUPERSECRETVALUE1234567890",
                system_prompt_sections=[
                    {"key": "base_persona", "label": "Base Persona", "text": "Persona A"},
                    {"key": "tool_and_collab_rules", "label": "Tool Rules", "text": "API_KEY=sk-proj-SUPERSECRETVALUE1234567890"},
                ],
                pool=pool,
            )
            assert snap1 is not None
            assert snap1["revision"] == 1
            assert snap1["first_user_prompt_blob_hash"] is None
            assert snap1["delivery_mode"] == "developer_instructions"

            # 2. First user prompt arrives -> atomic in-place fill on revision 1
            snap1_filled = await session_prompts.record_session_prompt_snapshot(
                session_key="test-2980:coord",
                session_kind="coordinator",
                task_id="task-2980",
                bot_id="manager",
                agent_id="manager",
                runtime_type="codex",
                model="gpt-5",
                delivery_mode="developer_instructions",
                system_prompt="Persona A\nAPI_KEY=sk-proj-SUPERSECRETVALUE1234567890",
                first_user_prompt="Turn 1 user prompt with Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig1234567890",
                pool=pool,
            )
            assert snap1_filled is not None
            assert snap1_filled["revision"] == 1
            assert snap1_filled["first_user_prompt_blob_hash"] is not None

            # 3. Identical call is a strict no-op (still revision 1)
            snap_noop = await session_prompts.record_session_prompt_snapshot(
                session_key="test-2980:coord",
                session_kind="coordinator",
                task_id="task-2980",
                runtime_type="codex",
                delivery_mode="developer_instructions",
                system_prompt="Persona A\nAPI_KEY=sk-proj-SUPERSECRETVALUE1234567890",
                first_user_prompt="Turn 2 user prompt should NOT overwrite Turn 1",
                pool=pool,
            )
            assert snap_noop is not None
            assert snap_noop["revision"] == 1
            assert snap_noop["first_user_prompt_blob_hash"] == snap1_filled["first_user_prompt_blob_hash"]

            # 4. System prompt changes -> revision 2, carrying forward Turn-1 first_user_prompt
            snap2 = await session_prompts.record_session_prompt_snapshot(
                session_key="test-2980:coord",
                session_kind="coordinator",
                task_id="task-2980",
                runtime_type="agy",
                model="gemini-3",
                delivery_mode="first_user_prompt_prepend",
                system_prompt="Persona A\nNew Memory Section",
                system_prompt_sections=[
                    {"key": "base_persona", "label": "Base Persona", "text": "Persona A"},
                    {"key": "bot_memory", "label": "Bot Memory", "text": "New Memory Section"},
                ],
                first_user_prompt="Turn 3 user prompt should NOT overwrite Turn 1",
                pool=pool,
            )
            assert snap2 is not None
            assert snap2["revision"] == 2
            assert snap2["delivery_mode"] == "first_user_prompt_prepend"
            assert snap2["first_user_prompt_blob_hash"] == snap1_filled["first_user_prompt_blob_hash"]

            # 5. Add a worker session under the same task
            await session_prompts.record_session_prompt_snapshot(
                session_key="worker:test-2980-w1",
                session_kind="worker",
                task_id="task-2980",
                agent_id="live-worker-backend",
                runtime_type="claude-code",
                model="claude-sonnet-4-6",
                delivery_mode="append_system_prompt",
                system_prompt="You are live seat backend.",
                first_user_prompt="Implement migration 2980",
                pool=pool,
            )

            # 6. Inspect with diff between revision 1 and 2
            inspected = await session_prompts.inspect_session_prompt(
                session_key="test-2980:coord",
                compare_revision=1,
                pool=pool,
            )
            assert inspected["source"] == "snapshot"
            assert inspected["session"]["revision"] == 2
            assert inspected["session"]["delivery_mode"] == "first_user_prompt_prepend"
            assert "SUPERSECRETVALUE" not in inspected["system_prompt"]["text"]
            assert "sig1234567890" not in inspected["first_user_prompt"]["text"]
            assert "Turn 1 user prompt" in inspected["first_user_prompt"]["text"]
            assert inspected["first_user_prompt"]["captured"] is True
            assert len(inspected["revisions"]) == 2
            assert len(inspected["available_sessions"]) == 2
            assert inspected["diff"] is not None
            assert inspected["diff"]["from_revision"] == 1
            assert inspected["diff"]["to_revision"] == 2
            assert "New Memory Section" in inspected["diff"]["unified_diff"]

            # 7. Empty / unknown session returns clean empty payload (no 500)
            empty = await session_prompts.inspect_session_prompt(
                session_key="nonexistent-session-xyz",
                runtime_root=tmp_path,
                pool=pool,
            )
            assert empty["source"] == "empty"
            assert empty["session"] is None

            async with pool.acquire() as conn:
                await conn.execute(
                    "DELETE FROM session_prompt_snapshots WHERE session_key IN ('test-2980:coord', 'worker:test-2980-w1')"
                )
        finally:
            await connection.close_pool()

    asyncio.run(_run())
