"""Unit and PostgreSQL integration tests for M3 Track A intelligence-loop metrics and eval flywheel export."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from looper.agents import bot_memory, eval_flywheel, intelligence_loop_metrics as il_metrics
from looper.db import connection, intelligence_loop as db_il
from tests.db_support import DSN, fresh_schema


def test_aggregate_bot_memory_telemetry_pure() -> None:
    rows = [
        {
            "event_kind": "prompt_inject",
            "outcome": "hit",
            "tier": "tier2_hot_memory",
            "injected_chars": 1000,
            "meta_json": {"tiers": ["tier1_soul", "tier2_hot_memory", "tier3_topic"]},
        },
        {
            "event_kind": "prompt_inject",
            "outcome": "miss",
            "tier": "tier2_hot_memory",
            "injected_chars": 0,
            "meta_json": {},
        },
        {
            "event_kind": "guardrail_event",
            "guardrail_code": "accidental_deletion_restored",
            "outcome": "restored",
            "meta_json": {"count": 2},
        },
        {
            "event_kind": "guardrail_event",
            "guardrail_code": "secret_detected",
            "outcome": "blocked",
            "meta_json": {"count": 1},
        },
        {
            "event_kind": "false_positive_override",
            "guardrail_code": "accidental_deletion_restored",
            "outcome": "ok",
            "meta_json": {},
        },
        {
            "event_kind": "tidy_run",
            "outcome": "applied",
            "batch_id": "tidy-aaa111",
            "meta_json": {"action_counts": {"merge": 2, "retire": 1, "demote": 1, "journal_migrate": 0, "operator_chat_add": 1}},
        },
        {
            "event_kind": "tidy_run",
            "outcome": "skipped",
            "batch_id": None,
            "meta_json": {"reason": "below_threshold"},
        },
        {
            "event_kind": "tidy_undo",
            "outcome": "undone",
            "batch_id": "tidy-aaa111",
            "meta_json": {},
        },
    ]

    agg = il_metrics.aggregate_bot_memory_telemetry(rows)
    assert agg["hit_rate"]["eligible_turns"] == 2
    assert agg["hit_rate"]["injected_turns"] == 1
    assert agg["hit_rate"]["ratio"] == pytest.approx(0.5)
    assert agg["hit_rate"]["by_tier"]["tier1_soul"] == 1
    assert agg["hit_rate"]["by_tier"]["tier2_hot_memory"] == 1
    assert agg["hit_rate"]["by_tier"]["tier3_topic"] == 1
    assert agg["hit_rate"]["avg_injected_chars"] == pytest.approx(1000.0)
    assert agg["hit_rate"]["budget_utilization_ratio"] == pytest.approx(0.25)

    assert agg["guardrails"]["total_events"] == 3
    assert agg["guardrails"]["by_guardrail"]["bulk_delete_restored"] == 2
    assert agg["guardrails"]["by_guardrail"]["secret_detected"] == 1
    assert agg["guardrails"]["false_positive_overrides"] == 1
    assert agg["guardrails"]["false_positive_rate"] == pytest.approx(1 / 3, abs=1e-4)

    assert agg["tidy_up"]["runs_total"] == 2
    assert agg["tidy_up"]["runs_applied"] == 1
    assert agg["tidy_up"]["runs_skipped"] == 1
    assert agg["tidy_up"]["actions_total"]["merge"] == 2
    assert agg["tidy_up"]["actions_total"]["operator_chat_add"] == 1
    assert agg["tidy_up"]["batches_applied"] == 1
    assert agg["tidy_up"]["batches_undone"] == 1
    assert agg["tidy_up"]["undo_rate"] == pytest.approx(1.0)


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_intelligence_loop_end_to_end_pg(tmp_path: Path) -> None:
    async def run() -> None:
        async with fresh_schema() as pool:
            async with pool.acquire() as conn:
                await connection.ensure_schema(conn)
            now = datetime.now(timezone.utc)
            runtime_root = tmp_path / "runtime"
            repo_root = tmp_path / "repo"
            runtime_root.mkdir()
            repo_root.mkdir()

            await pool.execute(
                "INSERT INTO projects (id, name, work_dir) VALUES ($1, $2, $3)",
                "proj-il",
                "Intelligence Loop Project",
                str(repo_root),
            )
            await pool.execute(
                """
                INSERT INTO tasks (id, requirement, status, error, project_id, updated_at)
                VALUES ($1, $2, $3, $4, $5, $6)
                """,
                "task-fail-1",
                "Fix parser failure at /Users/alice/work/parser.py with Bearer secret_abc123456789",
                "failed",
                "AssertionError in /tmp/run.log from user@example.org",
                "proj-il",
                now - timedelta(hours=1),
            )
            await pool.execute(
                """
                INSERT INTO step_attempts (
                    task_id, step_key, task_run_no, attempt, trigger,
                    run_outcome, review_outcome, decision, failure_kind, started_at, decided_at
                )
                VALUES
                    ('task-fail-1', 'step-a', 1, 1, 'first', 'reported_failed', 'none', 'retry', 'check_failed', $1, $2),
                    ('task-fail-1', 'step-a', 1, 2, 'retry', 'completed', 'passed', 'accept', NULL, $2, $3)
                """,
                now - timedelta(hours=2),
                now - timedelta(hours=1, minutes=30),
                now - timedelta(hours=1),
            )
            await pool.execute(
                """
                INSERT INTO routing_circuit_breaks (
                    break_id, project_id, use_id, state, from_profile_id, fallback_profile_id,
                    trigger_reason, window_days, sample_size, routed_retry_rate, baseline_retry_rate,
                    sample_task_ids_json, eval_lead_status, opened_at
                )
                VALUES (
                    'rcb_001122334455', 'proj-il', 'worker', 'open', 'prof-fast', 'prof-deep',
                    'cost_inversion', 14, 15, 0.35, 0.12,
                    '["task-fail-1"]'::jsonb, 'pending', $1
                )
                """,
                now - timedelta(hours=1),
            )

            # Bot memory write + prompt inject + guardrail telemetry + operator override
            await bot_memory.write_bot_memory(
                "bot-obs",
                "MEMORY.md",
                "# Bot Obs\n- [protected] Never drop production tables\n- Prefers concise summaries\n",
                actor="operator",
                reason="seed memory",
                runtime_root=runtime_root,
                pool=pool,
            )
            rendered, ver = await bot_memory.render_bot_memory_section("bot-obs", pool=pool)
            assert rendered and ver >= 1

            # Trigger secret guardrail (blocked -> telemetry recorded)
            with pytest.raises(Exception):
                await bot_memory.write_bot_memory(
                    "bot-obs",
                    "MEMORY.md",
                    "- token: sk-proj-supersecretkey1234567890",
                    actor="agent",
                    runtime_root=runtime_root,
                    pool=pool,
                )

            # Export task-fail-1 to repo_evals and verify redaction + ledger
            exported = await eval_flywheel.export_task_case(
                runtime_root,
                task_id="task-fail-1",
                target_mode="repo_evals",
                case_id="case-task-fail-1",
                repo_root=repo_root,
                pool=pool,
            )
            assert exported["export"]["case_id"] == "case-task-fail-1"
            assert exported["export"]["target_mode"] == "repo_evals"
            assert exported["export"]["ci_gate_status"] == "passed"
            repo_case_file = repo_root / "evals" / "prompt_regression" / "flywheel_cases" / "case-task-fail-1.json"
            assert repo_case_file.is_file()
            raw_exported = repo_case_file.read_text(encoding="utf-8")
            assert not eval_flywheel.scan_privacy_violations(raw_exported)

            # Export circuit break lead and verify eval_lead_status flips to exported
            cb_export = await eval_flywheel.export_task_case(
                runtime_root,
                circuit_break_id="rcb_001122334455",
                target_mode="local_only",
                case_id="case-cb-1",
                pool=pool,
            )
            assert cb_export["export"]["source_kind"] == "routing_circuit_break"
            lead_status = await pool.fetchval(
                "SELECT eval_lead_status FROM routing_circuit_breaks WHERE break_id = 'rcb_001122334455'"
            )
            assert lead_status == "exported"

            # Compute unified intelligence_loop metrics
            summary = await il_metrics.compute_intelligence_loop(
                days=7,
                project_id="proj-il",
                bot_id="bot-obs",
                runtime_root=runtime_root,
                now=datetime.now(timezone.utc) + timedelta(seconds=1),
                pool=pool,
            )
            assert summary["bot_memory"]["hit_rate"]["injected_turns"] >= 1
            assert summary["bot_memory"]["guardrails"]["by_guardrail"]["secret_detected"] >= 1
            assert summary["smart_routing_health"]["active_open_circuits"] == 1
            assert summary["eval_flywheel"]["exported_repo_cases_total"] == 1
            assert summary["eval_flywheel"]["pending_circuit_break_leads"] == 0
            assert len(summary["eval_flywheel"]["candidates"]) >= 1

            exports_list = await db_il.list_eval_flywheel_exports(pool=pool)
            assert len(exports_list) == 2

    asyncio.run(asyncio.wait_for(run(), 45))
