"""Wave 2 verification: DSH/ACP compaction & overflow self-heal, hot/cold SessionJournal,
pre-cleanup worktree Git diff archiving, and 54-min prompt-cache idle compaction."""

from __future__ import annotations

import asyncio
import subprocess
import time
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from looper.agents import prompt_cache_lifecycle, session_continuation, session_routing
from looper.agents.claude_cli import ResidentClaude
from looper.agents.live_workers import (
    LiveWorkerPool,
    WorkerSessionSpec,
    _LiveHandle,
    capture_worktree_git_snapshot,
)
from looper.agents.runtimes import ADAPTERS
from looper.agents.runtimes.live_session import LiveTurnResult
from looper.agents.tiers.manager import ManagerAgent
from looper.agents.tiers.manager_session import ManagerSession
from looper.db import session_journal as db_session_journal


# ---------------------------------------------------------------------------
# 1. Compaction event & context-overflow error detection
# ---------------------------------------------------------------------------


def test_is_compaction_event_recognizes_boundary_and_dsh_runner_compaction() -> None:
    assert session_continuation.is_compaction_event({"type": "system", "subtype": "compact_boundary"}) is True
    assert session_continuation.is_compaction_event({"type": "usage", "request_kind": "compaction"}) is True
    assert session_continuation.is_compaction_event({"type": "usage", "request_kind": "turn"}) is False
    assert session_continuation.is_compaction_event({"type": "system", "subtype": "init"}) is False
    assert session_continuation.is_compaction_event(None) is False


def test_is_context_overflow_error_positive_and_negative() -> None:
    assert session_continuation.is_context_overflow_error("HTTP 400: context_length_exceeded") is True
    assert session_continuation.is_context_overflow_error("This model's maximum context length is 128000 tokens") is True
    assert session_continuation.is_context_overflow_error({"is_error": True, "errors": ["Prompt is too long"]}) is True
    assert session_continuation.is_context_overflow_error({"error": "Input tokens exceed limit"}) is True
    assert session_continuation.is_context_overflow_error("rate limit exceeded, retry in 5s") is False
    assert session_continuation.is_context_overflow_error({"is_error": False, "result": "all good"}) is False
    assert session_continuation.is_context_overflow_error(None) is False


# ---------------------------------------------------------------------------
# 2. LiveWorkerPool: compaction event invalidation + context_overflow self-heal
# ---------------------------------------------------------------------------


def test_live_worker_pool_self_heals_on_context_overflow_and_compaction_event(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def _run() -> None:
        pool = LiveWorkerPool.__new__(LiveWorkerPool)
        pool._runtime_root = tmp_path
        pool._handles = {}
        pool._by_seat = {}
        pool._clock = time.monotonic
        pool._publish_delta = MagicMock()
        pool._publish_state = MagicMock()
        pool._schedule_persist_event = MagicMock()
        pool._persist_turn_trace = AsyncMock(return_value=None)
        pool._finalize_worker_completion = AsyncMock(return_value=None)
        pool._maybe_trigger_async_review = AsyncMock(return_value=None)
        pool._notify_lead_of_turn = AsyncMock(return_value=None)
        pool._record_task_activity = AsyncMock(return_value=None)
        pool._wake_for_seat = AsyncMock(return_value=None)
        pool._emit_worker_chat = AsyncMock(return_value=None)
        pool._room_ops = None
        pool._event_persist_tasks = set()
        pool._idle_ttl_override = 60.0
        pool._on_worker_idle = None
        pool._on_worker_failed = None
        pool._operator_wake_timers = {}
        pool._operator_wake_notes = {}
        pool._operator_wake_reasons = {}
        pool._scheduled_reviews = set()
        pool._maybe_schedule_async_review = MagicMock()
        pool._max_idle_override = 10
        pool._bus = None

        from looper.db import live_workers as db_lw
        from looper.db import llm_records as db_llm

        link_mock = AsyncMock(return_value=[{"link_id": "lnk-ovf"}])
        bump_mock = AsyncMock(return_value=1)
        monkeypatch.setattr(db_lw, "append_provider_handle_link", link_mock)
        monkeypatch.setattr(db_lw, "bump_compaction_gen", bump_mock)
        monkeypatch.setattr(
            db_lw,
            "get_dispatch",
            AsyncMock(return_value={"id": "lw-ovf", "task_id": "t-1", "seat_key": "worker@a", "state": "working", "turn_count": 3}),
        )
        monkeypatch.setattr(db_lw, "update_dispatch", AsyncMock(return_value={"id": "lw-ovf", "state": "idle"}))
        monkeypatch.setattr(db_lw, "update_context_receipts", AsyncMock(return_value=True))
        monkeypatch.setattr(db_llm, "start_record", AsyncMock(return_value=None))
        monkeypatch.setattr(db_llm, "finish_record", AsyncMock(return_value=None))
        monkeypatch.setattr(db_llm, "append_events", AsyncMock(return_value=None))
        monkeypatch.setattr(db_session_journal, "record_turn_to_journal", AsyncMock(return_value=0))

        catchup = session_continuation.ContinuationBundle(
            prompt="[RESUME] Overflow continuation brief",
            inline_chars=36,
            total_chars=36,
            omitted=False,
        )
        monkeypatch.setattr(session_continuation, "build_live_worker_catchup", AsyncMock(return_value=catchup))

        seen_prompts: list[str] = []

        class _OverflowSession:
            runtime_type = "dsh"
            transport_mode = "duplex_chat"
            can_steer = False
            session_id = "dsh-sid-oversized"
            stopped = False

            async def run_turn(self, prompt: str, on_event: Any) -> LiveTurnResult:
                seen_prompts.append(prompt)
                await on_event({"type": "usage", "request_kind": "compaction"})
                return LiveTurnResult(
                    outcome="failed",
                    summary="",
                    error="HTTP 400: maximum context length exceeded",
                    session_id="dsh-sid-oversized",
                )

            async def stop(self) -> None:
                self.stopped = True

        class _FreshSession:
            runtime_type = "dsh"
            transport_mode = "duplex_chat"
            can_steer = False
            session_id = "dsh-sid-fresh"

            async def run_turn(self, prompt: str, on_event: Any) -> LiveTurnResult:
                seen_prompts.append(prompt)
                return LiveTurnResult(outcome="succeeded", summary="recovered after overflow", session_id="dsh-sid-fresh")

            async def stop(self) -> None:
                pass

        rebuilt_specs: list[WorkerSessionSpec] = []

        async def _fake_build(spec: WorkerSessionSpec) -> Any:
            rebuilt_specs.append(spec)
            return _FreshSession()

        pool._build_session = _fake_build  # type: ignore[method-assign]
        prompt_file = tmp_path / "p.md"
        prompt_file.write_text("prompt", encoding="utf-8")
        spec = WorkerSessionSpec(
            dispatch_id="lw-ovf",
            task_id="t-1",
            seat_key="worker@a",
            role_kind="work",
            role_key="worker",
            work_dir=str(tmp_path),
            prompt_file=prompt_file,
            prompt_signature="sig",
            profile_id=None,
            project_id=None,
            resume_session_id=None,
        )
        ovf_sess = _OverflowSession()
        handle = _LiveHandle(
            dispatch_id="lw-ovf",
            task_id="t-1",
            manager_id="bot-a",
            seat_key="worker@a",
            role_kind="work",
            role_key="worker",
            session=ovf_sess,  # type: ignore[arg-type]
            prompt_signature="sig",
            run_id="live-lw-ovf",
            work_dir=str(tmp_path),
            session_spec=spec,
            state="working",
            keep_open=True,
            turn_seq=2,
            context_receipts={"playbooks": {"sop-1": 1}},
        )
        pool._handles[handle.dispatch_id] = handle

        await pool._run_turn_loop(handle, "run next diagnostic step", 2)

        assert bump_mock.await_count == 1
        assert handle.compaction_gen == 1
        assert handle.context_receipts == {}
        assert ovf_sess.stopped is True
        assert len(rebuilt_specs) == 1
        assert rebuilt_specs[0].resume_session_id is None
        assert len(seen_prompts) == 2
        assert "[RESUME] Overflow continuation brief" in seen_prompts[1]
        assert link_mock.await_args.args[1]["replace_reason"] == "context_overflow"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. Prompt Cache 54-minute (90% of 1h TTL) Idle Compaction policy & execution
# ---------------------------------------------------------------------------


def test_prompt_cache_lifecycle_window_boundaries() -> None:
    fn = prompt_cache_lifecycle.should_proactively_compact_idle_cache
    # Too early (53 min)
    assert fn(idle_seconds=53 * 60, last_input_tokens=220_000) is False
    # Inside [54 min, 58 min] with >= 200k tokens
    assert fn(idle_seconds=54 * 60, last_input_tokens=200_000) is True
    assert fn(idle_seconds=56 * 60, last_input_tokens=250_000) is True
    assert fn(idle_seconds=58 * 60, last_input_tokens=250_000) is True
    # Too close to expiry (< 2 min remaining at 59 min)
    assert fn(idle_seconds=59 * 60, last_input_tokens=250_000) is False
    # Below 200k token threshold
    assert fn(idle_seconds=55 * 60, last_input_tokens=199_999) is False
    # Already compacted during this idle stretch
    assert fn(idle_seconds=55 * 60, last_input_tokens=250_000, already_compacted=True) is False


def test_manager_proactive_cache_compact_acp_and_claude(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def _run() -> None:
        mgr = ManagerAgent.__new__(ManagerAgent)
        mgr._definition = SimpleNamespace(id="bot-a", idle_timeout_seconds=0)
        mgr._log = "manager[bot-a]"
        mgr._runtime_root = tmp_path
        mgr._current = ContextVar("test_cache_mgr", default=None)
        mgr._running = True
        mgr._turned_off = False
        mgr._router = MagicMock()
        mgr._router.idle = lambda _s: True
        mgr._router.changed = AsyncMock(return_value=None)
        mgr._save_session_state = AsyncMock(return_value=None)

        from looper.db import manager_sessions as db_ms

        monkeypatch.setattr(db_ms, "append_provider_handle_link", AsyncMock(return_value=[{"link_id": "lnk-ttl"}]))
        monkeypatch.setattr(session_continuation, "build_manager_session_catchup", AsyncMock(return_value=None))

        # Case A: ACP session at 55 min idle and 240k tokens -> rolls over & stops resident.
        class _FakeAcp:
            started = True
            stopped = False

            async def stop(self) -> None:
                self.stopped = True
                self.started = False

        ws_id = "ws-" + ("e" * 32)
        acp_claude = _FakeAcp()
        acp_sess = ManagerSession(
            key=f"workspace:web:{ws_id}",
            route=session_routing.SessionKey(kind=session_routing.SessionKind.WORKSPACE, channel_id="web", chat=ws_id),
            claude=acp_claude,
            claude_runtime=ADAPTERS["agy"],
            last_activity=100.0,
            session_id="agy-big-sid",
            last_turn_input_tokens=240_000,
        )
        mgr._sessions = {"main": acp_sess, acp_sess.key: acp_sess}
        did_acp = await mgr._maybe_proactive_cache_compact(acp_sess, now=100.0 + 55 * 60)
        assert did_acp is True
        assert acp_claude.stopped is True
        assert acp_sess.session_id is None
        assert acp_sess.compaction_gen == 1
        assert acp_sess.last_turn_input_tokens == 0
        assert acp_sess.pending_switch is not None

        # Second sweep must be a no-op (already_compacted).
        assert await mgr._maybe_proactive_cache_compact(acp_sess, now=100.0 + 56 * 60) is False

        # Case B: ResidentClaude session at 55 min idle and 210k tokens -> runs /compact then stops.
        class _FakeResidentClaude(ResidentClaude):
            def __init__(self) -> None:
                self._started = True
                self.ran_prompts: list[str] = []
                self.stopped = False

            @property
            def started(self) -> bool:
                return self._started

            async def run_turn(self, prompt: str, on_event: Any, **kwargs: Any) -> Any:
                self.ran_prompts.append(prompt)
                return SimpleNamespace(result_event={"type": "result", "subtype": "success"})

            async def stop(self, *, kill: bool = False) -> None:
                self.stopped = True
                self._started = False

        rc = _FakeResidentClaude()
        cl_sess = ManagerSession(
            key="main",
            route=session_routing.SessionKey(kind=session_routing.SessionKind.MAIN),
            claude=rc,
            claude_runtime=ADAPTERS["claude-code"],
            last_activity=200.0,
            session_id="cl-big-sid",
            last_turn_input_tokens=210_000,
        )
        did_cl = await mgr._maybe_proactive_cache_compact(cl_sess, now=200.0 + 55 * 60)
        assert did_cl is True
        assert rc.ran_prompts == ["/compact"]
        assert rc.stopped is True
        assert cl_sess.compaction_gen == 1
        assert cl_sess.last_turn_input_tokens == 0

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Pre-cleanup Worktree Git Diff capture (real temp git repo & worktree)
# ---------------------------------------------------------------------------


def test_capture_worktree_git_snapshot_real_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git_env = {
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "PATH": "/usr/bin:/bin:/opt/homebrew/bin",
    }

    def _git(cwd: Path, *args: str) -> None:
        subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, env=git_env)

    _git(repo, "init", "-b", "main")
    (repo / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "init")

    wt = tmp_path / "wt-seat"
    _git(repo, "worktree", "add", "-b", "looper/test-seat", str(wt))

    # Clean worktree returns None.
    assert capture_worktree_git_snapshot(str(wt), str(repo)) is None

    # Uncommitted edit is captured cleanly.
    (wt / "app.py").write_text("def run():\n    return 42\n", encoding="utf-8")
    snap = capture_worktree_git_snapshot(str(wt), str(repo))
    assert snap is not None
    assert snap["branch"] == "looper/test-seat"
    assert "app.py" in snap["files_changed"]
    assert "+    return 42" in snap["diff_text"]


# ---------------------------------------------------------------------------
# 5. PostgreSQL 18 Integration: Migration 2820, Hot/Cold Blobs, Concurrent Seq,
#    Pre-Cleanup Git Diff Archive & Continuation Journal Read
# ---------------------------------------------------------------------------


def test_migration_2820_session_journal_hot_cold_and_continuation_db(tmp_path: Path) -> None:
    from tests.db_support import DSN, run_db

    if not DSN:
        pytest.skip("LOOPER_TEST_DATABASE_URL is not set")

    async def _run(pool: Any) -> None:
        scope = db_session_journal.manager_scope("bot-j", f"workspace:web:ws-{'f' * 32}")
        big_output = "LINE_HEADER\n" + ("payload-chunk-" * 400) + "\nLINE_TAIL"
        assert len(big_output) > db_session_journal.HOT_PREVIEW_MAX_CHARS

        # Concurrent appends must get strictly monotonic seq values without PK collision.
        batch_a, batch_b = await asyncio.gather(
            db_session_journal.append_items(
                scope,
                [
                    {"item_kind": "message", "role": "user", "full_text": "Investigate latency spike"},
                    {
                        "item_kind": "tool_pair",
                        "tool_name": "query_logs",
                        "tool_call_id": "tc-1",
                        "full_text": big_output,
                        "payload_json": {"input_preview": "service=checkout"},
                    },
                ],
                pool=pool,
            ),
            db_session_journal.append_items(
                scope,
                [
                    {
                        "item_kind": "tool_pair",
                        "tool_name": "query_logs_repeat",
                        "tool_call_id": "tc-2",
                        "full_text": big_output,  # identical content -> deduplicated by sha256!
                        "payload_json": {"input_preview": "service=checkout"},
                    },
                    {"item_kind": "message", "role": "assistant", "full_text": "Found slow index scan on orders."},
                ],
                pool=pool,
            ),
        )
        all_rows = await db_session_journal.list_recent_items(scope, pool=pool)
        assert [r["seq"] for r in all_rows] == [1, 2, 3, 4]
        tool_rows = [r for r in all_rows if r["item_kind"] == "tool_pair"]
        assert len(tool_rows) == 2
        assert tool_rows[0]["blob_sha256"] is not None
        assert tool_rows[0]["blob_sha256"] == tool_rows[1]["blob_sha256"]
        assert "[cold_blob sha256=" in tool_rows[0]["preview_text"]
        blob = await db_session_journal.get_blob(tool_rows[0]["blob_sha256"], pool=pool)
        assert blob is not None
        assert blob["content"] == big_output

        # Append a pre-cleanup git_diff item and verify Continuation reads from SessionJournal!
        await db_session_journal.append_items(
            scope,
            [
                {
                    "item_kind": "git_diff",
                    "preview_text": "Worktree archive: modified retry.py",
                    "full_text": "diff --git a/retry.py b/retry.py\n+MAX_RETRIES = 3\n",
                    "payload_json": {"branch": "looper/live-fix"},
                }
            ],
            pool=pool,
        )
        bundle = await session_continuation.build_manager_session_catchup(
            "bot-j",
            f"workspace:web:ws-{'f' * 32}",
            reason="context_overflow",
            pool=pool,
            allow_snapshot_file=False,
        )
        assert bundle is not None
        assert "Investigate latency spike" in bundle.prompt
        assert "Found slow index scan on orders." in bundle.prompt
        assert "[tool:query_logs]" in bundle.prompt
        assert "Archived worktree git diff (looper/live-fix):" in bundle.prompt

        # Verify after_seq boundary filtering hides earlier items.
        after_bundle = await session_continuation.build_manager_session_catchup(
            "bot-j",
            f"workspace:web:ws-{'f' * 32}",
            after_seq=4,
            reason="boundary_reset",
            pool=pool,
            allow_snapshot_file=False,
        )
        assert after_bundle is not None
        assert "Investigate latency spike" not in after_bundle.prompt
        assert "Archived worktree git diff (looper/live-fix):" in after_bundle.prompt

    run_db(_run)
