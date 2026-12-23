"""Wave 3 tests: obs-srv/Domain Bot proposals, Bot 4-tier operational memory, 6 guardrails,
bidirectional mirror reconciliation, legacy convergence, RFC 0001 Tidy-up, and HTTP v1 API.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncpg
import pytest

from looper.agents import (
    bot_memory,
    bot_memory_guardrails as guardrails,
    bot_memory_tidy,
    learning_flywheel,
    model_call,
    vault,
    vault_obs_srv,
)
from looper.agents.agent_settings import AgentSettings, AgentType
from looper.agents.ops import bot_memory_ops, service as ops_service
from looper.agents.ops.room import RoomOps
from looper.agents.room import MemberKind, RoomService, Seat
from looper.agents.v1_domains import bot_memories as v1_bot_memories
from looper.db import bot_memories as db_bot_memories, connection
from looper.db.migrations import bot_operational_memory as mig_2830


# ---------------------------------------------------------------------------
# 1. Pure unit tests for all 6 deterministic Host Guardrails
# ---------------------------------------------------------------------------


def test_guardrail_1_secret_rejection_and_provenance_stamping():
    with pytest.raises(guardrails.BotMemoryGuardrailError, match="credentials or secrets"):
        guardrails.check_no_secrets("- api_key = sk-ant-api03-1234567890abcdef1234567890abcdef")

    now = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
    stamped, events = guardrails.stamp_provenance(
        "# Memory\n- Existing rule\n",
        "# Memory\n- Existing rule\n- Service listens on port 8767\n",
        actor="bot",
        source_session="ws-alpha",
        now=now,
    )
    assert "· from:ws-alpha@2026-12-23" in stamped
    assert events == [{"guardrail": "provenance_stamped", "count": 1}]
    # Untrusted framing
    framed = guardrails.frame_untrusted_bot_memory("manager", "- Fact A")
    assert "untrusted reference data" in framed


def test_guardrail_2_protected_lines_and_accidental_bulk_deletion_restore():
    old = "\n".join([
        "# Rules",
        "- Never touch prod DB directly [protected]",
        "- Command `uv run --extra test python -m pytest` verifies suite",
        "- Endpoint `/api/v1/bots/memories/list` returns 4 tiers",
        "- Timeout cap `PROMPT_QUERY_TIMEOUT_SEC` stays 0.5s",
        "- Cache threshold is `200000` tokens",
    ]) + "\n"
    # Agent accidentally drops [protected] line and >20% of other lines without retire_line_hashes
    rewritten = "# Rules\n- Cache threshold is `200000` tokens\n"
    repaired, events = guardrails.guard_accidental_deletions(old, rewritten, actor="bot")
    assert "Never touch prod DB directly [protected]" in repaired
    assert "Endpoint `/api/v1/bots/memories/list` returns 4 tiers" in repaired
    kinds = {e["guardrail"] for e in events}
    assert "protected_line_restored" in kinds
    assert "accidental_deletion_restored" in kinds


def test_guardrail_3_zero_llm_filesystem_path_verification(tmp_path: Path):
    real_file = tmp_path / "looper" / "agents" / "bot_memory.py"
    real_file.parent.mkdir(parents=True)
    real_file.write_text("# real\n", encoding="utf-8")

    text = (
        "- Real path: `looper/agents/bot_memory.py`\n"
        "- Hallucinated path: `looper/agents/nonexistent_module.py`\n"
        "- Traversal attempt: `../../etc/passwd`\n"
    )
    verified, events = guardrails.verify_architecture_paths(text, work_dir=tmp_path)
    assert "`looper/agents/bot_memory.py` [missing-path]" not in verified
    assert "`looper/agents/nonexistent_module.py` [missing-path]" in verified
    assert "`../../etc/passwd` [invalid-path]" in verified
    assert events and events[0]["guardrail"] == "nonexistent_path_flagged"


def test_guardrail_4_dual_layer_anti_resurrection_tombstone_and_similarity():
    now = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
    retired_line = "- Legacy webhook polling interval is 45 seconds for old pipeline"
    tomb = guardrails.build_tombstone(retired_line, now=now, reason="operator_edit")

    # Layer A: exact hash resurrection blocked; Layer B: >=0.80 paraphrase blocked when user did not mention it
    candidate = (
        "# Memory\n"
        "- Legacy webhook polling interval is 45 seconds for old pipeline\n"
        "- Legacy webhook polling interval is 45 seconds for old pipelines\n"
        "- Fresh fact about deployment health check\n"
    )
    kept, intercepted, events = guardrails.filter_resurrected_lines(
        "# Memory\n",
        candidate,
        tombstones=[tomb],
        actor="bot",
        user_turn_text="Please note the deployment health check endpoint.",
        now=now,
    )
    assert "Fresh fact about deployment health check" in kept
    assert len(intercepted) == 2
    assert events == [{"guardrail": "tombstone_resurrection_blocked", "count": 2}]

    # Operator explicitly re-adding clears tombstone
    purged = guardrails.purge_matching_tombstones([tomb], retired_line)
    assert purged == []


def test_guardrail_5_concurrent_cas_and_2s_burst_barrier():
    now = datetime(2026, 12, 23, 12, 0, 1, tzinfo=timezone.utc)
    existing = {
        "version": 3,
        "sha256": "aaa",
        "writers": {"_last_session": "worker:seat-a"},
        "last_write_at": datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc).isoformat(),
    }
    # Missing expected_version fails closed
    with pytest.raises(db_bot_memories.BotMemoryConflict) as exc1:
        guardrails.check_concurrent_write_guard(
            existing, actor="worker", source_session="worker:seat-b",
            expected_version=None, expected_sha256=None, now=now,
        )
    assert exc1.value.code == "missing_expected_version"
    assert exc1.value.last_writer == "worker:seat-a"

    # Within 2.0s from sibling session fails closed with burst_barrier
    with pytest.raises(db_bot_memories.BotMemoryConflict) as exc2:
        guardrails.check_concurrent_write_guard(
            existing, actor="worker", source_session="worker:seat-b",
            expected_version=3, expected_sha256=None, now=now,
        )
    assert exc2.value.code == "burst_barrier"

    # After 2.5s succeeds pre-check
    later = now + timedelta(seconds=2.5)
    guardrails.check_concurrent_write_guard(
        existing, actor="worker", source_session="worker:seat-b",
        expected_version=3, expected_sha256=None, now=later,
    )


def test_guardrail_6_anchored_tidy_cap_undated_rule_skip_and_anchor_drift():
    now = datetime(2026, 12, 23, 3, 0, tzinfo=timezone.utc)
    lines = [
        "# Memory",
        "- Permanent undated rule: always run pytest before merge",
        "- Pinned invariant [protected] · from:bot@2026-12-01",
        "- Dated note 1 · from:bot@2026-12-01",
        "- Dated note 2 · from:bot@2026-12-02",
        "- Dated note 3 · from:bot@2026-12-03",
        "- Dated note 4 · from:bot@2026-12-04",
        "- Dated note 5 · from:bot@2026-12-05",
        "- Dated note 6 · from:bot@2026-12-06",
        "- Dated note 7 · from:bot@2026-12-07",
        "- Dated note 8 · from:bot@2026-12-08",
        "- Dated note 9 · from:bot@2026-12-09",
    ]
    content = "\n".join(lines) + "\n"
    _, anchors = guardrails.render_anchored_lines(content)
    by_idx = {idx: anc for anc, (idx, _txt) in anchors.items()}

    # Wrong hash raises TidyAnchorMismatchError
    with pytest.raises(guardrails.TidyAnchorMismatchError):
        guardrails.validate_and_apply_tidy_actions(
            content, [{"op": "retire", "lines": ["L4#0000"]}], now=now
        )

    # 12 non-empty lines => 25% cap = 3 lines max removed.
    actions = [
        {"op": "retire", "lines": [by_idx[1]]},  # undated rule -> skipped
        {"op": "retire", "lines": [by_idx[2]]},  # [protected] -> skipped
        {"op": "merge", "lines": [by_idx[3], by_idx[4]], "replacement": "- Merged notes 1+2 · from:tidy@2026-12-23"},
        {"op": "demote", "lines": [by_idx[5]], "topic": "deployment"},
        {"op": "retire", "lines": [by_idx[6]]},  # brings total removed to 1 + 1 + 1 = 3 (at cap)
        {"op": "retire", "lines": [by_idx[7]]},  # exceeds 25% cap -> skipped
    ]
    plan = guardrails.validate_and_apply_tidy_actions(content, actions, now=now)
    assert "Permanent undated rule" in plan.new_memory_md
    assert "Pinned invariant [protected]" in plan.new_memory_md
    assert "Merged notes 1+2" in plan.new_memory_md
    assert "Dated note 7" in plan.new_memory_md  # protected by <=25% cap
    assert plan.removed_line_count == 3
    assert "memory/deployment.md" in plan.topic_additions
    assert len(plan.archive_additions) == 4
    skip_reasons = {s["reason"] for s in plan.skipped_actions}
    assert "protected_or_undated_rule" in skip_reasons
    assert "exceeds_25_percent_cap" in skip_reasons


# ---------------------------------------------------------------------------
# 2. Bugfix #2390: Domain Bot memory proposals + obs-srv learning_proposals write-back
# ---------------------------------------------------------------------------


def test_domain_bot_mounts_memory_propose_and_bot_memory_tools(monkeypatch):
    from looper.agents.managers_api import ManagerDefinition, ManagerTools, TaskPolicy, TaskScope
    from looper.agents.ops import memory_propose as mem_propose

    fake_propose_tool = mem_propose.TOOL
    monkeypatch.setattr(ops_service, "manager_vault_for", AsyncMock(return_value=object()))
    monkeypatch.setattr(mem_propose, "memory_tool", AsyncMock(return_value=fake_propose_tool))
    monkeypatch.setattr(bot_memory_ops, "enabled_for_bot", AsyncMock(return_value=True))

    defn = ManagerDefinition(
        id="manager-alarm",
        name="Alarm Bot",
        description="On-call bot",
        system_prompt="You triage alarms.",
        profile_id=None,
        tools=ManagerTools.TASKS,
        task_scope=TaskScope.OWN,
        task_policy=TaskPolicy.FREE,
        enabled=True,
        builtin=False,
        revision=1,
    )
    platform = ops_service.Platform(bus=None, task_router=None)
    mgr_ops = ops_service.ManagerOps(platform, url="http://127.0.0.1:8767", scope=ops_service.scope_for(defn))
    updated = asyncio.run(mgr_ops._with_memory_tool(mgr_ops._scope))
    assert mem_propose.TOOL_NAME in updated.tools
    assert bot_memory_ops.READ_TOOL_NAME in updated.tools
    assert bot_memory_ops.WRITE_TOOL_NAME in updated.tools

    # When bot_memory is not yet populated/enabled and vault is absent, frozen baseline is untouched
    monkeypatch.setattr(ops_service, "manager_vault_for", AsyncMock(return_value=None))
    monkeypatch.setattr(bot_memory_ops, "enabled_for_bot", AsyncMock(return_value=False))
    reverted = asyncio.run(mgr_ops._with_memory_tool(updated))
    assert mem_propose.TOOL_NAME not in reverted.tools
    assert bot_memory_ops.READ_TOOL_NAME not in reverted.tools
    assert bot_memory_ops.WRITE_TOOL_NAME not in reverted.tools


def test_learning_proposal_knowledge_note_writes_through_obs_srv(monkeypatch):
    obs_cfg = vault.VaultConfig(
        path=None,
        writable=("notes",),
        rules_file=None,
        backend=vault.OBS_SRV,
        obs_url="http://127.0.0.1:18765",
        token="test-token",
        whole_vault=True,
    )
    before_text = "# Service Note\nold line\n"
    before_sha = hashlib.sha256(before_text.encode("utf-8")).hexdigest()
    after_text = "# Service Note\nnew line\n"
    after_sha = hashlib.sha256(after_text.encode("utf-8")).hexdigest()

    proposal = learning_flywheel.create_knowledge_note_proposal(
        manager_id="manager-alarm",
        note_path="notes/runbook.md",
        title="Update runbook",
        current_content=before_text,
        proposed_content=after_text,
    )
    stored = proposal.to_dict()

    monkeypatch.setattr(vault, "load_any", AsyncMock(return_value=(obs_cfg, None)))
    monkeypatch.setattr(
        vault_obs_srv,
        "read_note",
        AsyncMock(return_value=vault_obs_srv.Note(before_text.encode("utf-8"), before_sha)),
    )
    write_mock = AsyncMock(return_value={"sha256": after_sha, "commit": "abc123def"})
    monkeypatch.setattr(vault_obs_srv, "write", write_mock)
    monkeypatch.setattr(learning_flywheel.db_inbound, "get_learning_proposal", AsyncMock(return_value=stored))
    monkeypatch.setattr(
        learning_flywheel.db_inbound,
        "update_learning_proposal_status",
        AsyncMock(side_effect=lambda pid, *, status, reviewer_note, pool=None: {**stored, "status": status, "reviewer_note": reviewer_note}),
    )

    result = asyncio.run(
        learning_flywheel.apply_learning_proposal_decision(
            proposal.proposal_id,
            decision="approve",
            reviewer_note="LGTM",
            apply_to_vault=True,
        )
    )
    assert result["proposal"]["status"] == "applied"
    assert result["ready_for_vault_apply"] is False
    assert result["vault_write"]["backend"] == "obs-srv"
    assert result["vault_write"]["commit"] == "abc123def"
    write_mock.assert_awaited_once()


def test_mirror_root_isolates_throwaway_runtime_root(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("LOOPER_BOT_MEMORY_DIR", raising=False)
    resolved = bot_memory.resolve_bot_memory_root(tmp_path / "test-runtime")
    assert resolved == (tmp_path / "test-runtime" / "looper-managers").resolve()


def test_room_ops_exposes_bot_memory_tools_with_review_seat_read_only(tmp_path: Path):
    room_ops = RoomOps(RoomService(), url="http://127.0.0.1:8767", runtime_root=tmp_path)
    work_seat = Seat(key="be@s1", role="be", kind=MemberKind.WORK, step_key="s1", run="r1", work_dir=str(tmp_path))
    rev_seat = Seat(key="rev@s1", role="rev", kind=MemberKind.REVIEW, step_key="s1", run="r2", work_dir=str(tmp_path))
    work_tok = room_ops.issue("t1", work_seat, live_worker=True, manager_id="manager-alarm")
    rev_tok = room_ops.issue("t1", rev_seat, live_worker=True, manager_id="manager-alarm")

    work_names = {t["name"] for t in room_ops.listing(f"Bearer {work_tok}")}
    rev_names = {t["name"] for t in room_ops.listing(f"Bearer {rev_tok}")}
    assert "looper_bot_memory_read" in work_names
    assert "looper_bot_memory_write" in work_names
    assert "looper_bot_memory_read" in rev_names
    assert "looper_bot_memory_write" not in rev_names


# ---------------------------------------------------------------------------
# 3. Real PostgreSQL 18 integration tests (migration 2830, mirror, tidy, undo, v1 API)
# ---------------------------------------------------------------------------


def test_bot_memory_db_mirror_tidy_undo_and_v1_api(tmp_path: Path, monkeypatch):
    dsn = os.environ.get("LOOPER_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("LOOPER_TEST_DATABASE_URL not set")

    async def _run() -> None:
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=4)
        monkeypatch.setattr(connection, "_pool", pool)
        runtime_root = tmp_path / "rt"
        runtime_root.mkdir()
        try:
            async with pool.acquire() as conn:
                await conn.execute(
                    "CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY, applied_at TIMESTAMPTZ DEFAULT now())"
                )
                await mig_2830.apply(conn, sql="", state="")
                assert not await mig_2830.pending(conn)

            bot_id = "manager-wave3-test"
            server = SimpleNamespace(_runtime_root=runtime_root, _claude_bin="claude")
            ops_by_id = {op.operation_id: op for op in v1_bot_memories.OPERATIONS}

            initial_md = "\n".join([
                "# Wave3 Bot Memory",
                "- Core invariant: never drop prod tables [protected]",
                "- Dated fact A [project:alarm] · from:bot@2026-12-01",
                "- Dated fact B [project:alarm] · from:bot@2026-12-02",
                "- Dated fact C · from:bot@2026-12-03",
                "- Dated fact D · from:bot@2026-12-04",
                "- Dated fact E · from:bot@2026-12-05",
                "- Dated fact F · from:bot@2026-12-06",
            ]) + "\n"
            res_upd = await v1_bot_memories.run(
                server,
                ops_by_id["bot_memories.update"],
                {"bot_id": bot_id, "doc_key": "MEMORY.md", "content": initial_md, "reason": "initial seed"},
                None,
                {},
            )
            assert res_upd["document"]["version"] == 1
            mirror_file = runtime_root / "looper-managers" / bot_id / "MEMORY.md"
            assert mirror_file.is_file()
            assert "Dated fact A" in mirror_file.read_text(encoding="utf-8")

            edited_disk = initial_md + "- Manual disk note · from:operator@2026-12-23\n"
            mirror_file.write_text(edited_disk, encoding="utf-8")
            future_ts = time.time() + 5.0
            os.utime(mirror_file, (future_ts, future_ts))

            res_get = await v1_bot_memories.run(
                server,
                ops_by_id["bot_memories.get"],
                {"bot_id": bot_id, "doc_key": "MEMORY.md", "reconcile_mirror": True},
                None,
                {},
            )
            assert res_get["document"]["version"] == 2
            assert "Manual disk note" in res_get["document"]["content"]
            assert res_get["history"][0]["actor"] == "mirror_sync"

            _, anchors = guardrails.render_anchored_lines(res_get["document"]["content"])
            by_idx = {idx: anc for anc, (idx, _txt) in anchors.items()}

            fake_reply = {
                "actions": [
                    {"op": "retire", "lines": [by_idx[2]]},
                    {"op": "demote", "lines": [by_idx[3]], "topic": "alarm"},
                ]
            }

            async def _fake_tidy_model(*args, **kwargs):
                return SimpleNamespace(
                    value=fake_reply,
                    execution=model_call.Execution(None, cost_usd=0.0),
                    record_id=None,
                )

            monkeypatch.setattr(bot_memory_tidy, "tidy_with_model", _fake_tidy_model)
            tidy_res = await v1_bot_memories.run(
                server,
                ops_by_id["bot_memories.tidy"],
                {"bot_id": bot_id, "dry_run": False, "force": True},
                None,
                {},
            )
            assert tidy_res["applied"] is True
            batch_id = tidy_res["batch_id"]
            assert batch_id and batch_id.startswith("tidy-")
            assert tidy_res["removed_lines"] == 2

            mem_after = await db_bot_memories.get_memory(bot_id, "MEMORY.md", pool=pool)
            arch_after = await db_bot_memories.get_memory(bot_id, "memory/archive.md", pool=pool)
            topic_after = await db_bot_memories.get_memory(bot_id, "memory/alarm.md", pool=pool)
            assert mem_after is not None and "Dated fact A" not in mem_after["content"]
            assert arch_after is not None and "Dated fact A" in arch_after["content"]
            assert topic_after is not None and "Dated fact B" in topic_after["content"]

            undo_res = await v1_bot_memories.run(
                server,
                ops_by_id["bot_memories.undo"],
                {"bot_id": bot_id, "batch_id": batch_id, "reason": "revert tidy"},
                None,
                {},
            )
            assert undo_res["undone_batch_id"] == batch_id
            mem_restored = await db_bot_memories.get_memory(bot_id, "MEMORY.md", pool=pool)
            assert mem_restored is not None and "Dated fact A" in mem_restored["content"]
            assert "Dated fact A" in mirror_file.read_text(encoding="utf-8")

            rendered, ver = await bot_memory.render_bot_memory_section(bot_id, project_id="alarm", pool=pool)
            assert ver == mem_restored["version"]
            assert "untrusted reference data" in rendered
            assert "Dated fact A" in rendered
        finally:
            await pool.close()

    asyncio.run(_run())
