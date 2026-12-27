"""Unit and PostgreSQL integration tests for M3 Track A 4-cause ``unpriced_runs`` diagnosis."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from looper.agents import intelligence_loop_metrics as il_metrics
from looper.db import connection
from tests.db_support import DSN, fresh_schema


def test_classify_unpriced_runs_covers_all_four_causes_deterministically() -> None:
    now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
    catalog = {
        "providers": [
            {"id": "prov-api", "vendor_type": "anthropic", "auth": "api_key", "oauth_runtime_type": None, "enabled": True},
            {"id": "prov-oauth", "vendor_type": "claude-subscription", "auth": "oauth", "oauth_runtime_type": "claude-code", "enabled": True},
        ],
        "models": [
            {
                "id": "model-custom",
                "provider_id": "prov-api",
                "protocol": "anthropic-messages",
                "name": "custom-enterprise-v1",
                "input_usd_per_mtok": None,
                "output_usd_per_mtok": None,
                "cache_read_usd_per_mtok": None,
                "cache_write_usd_per_mtok": None,
            },
            {
                "id": "model-sonnet",
                "provider_id": "prov-api",
                "protocol": "anthropic-messages",
                "name": "claude-sonnet-5-5",
                "input_usd_per_mtok": 2.0,
                "output_usd_per_mtok": 10.0,
                "cache_read_usd_per_mtok": 0.2,
                "cache_write_usd_per_mtok": 2.5,
            },
        ],
        "profiles": [],
        "aliases": [],
    }
    rows = [
        # 1. aborted_no_result: failed with zero reported tokens
        {
            "id": 101,
            "agent_id": "worker-1",
            "task_id": "task-1",
            "status": "interrupted",
            "model": "claude-sonnet-5-5",
            "input_tokens": None,
            "output_tokens": None,
            "cache_read_tokens": None,
            "cache_creation_tokens": None,
            "error": "Killed before result with Bearer secret_token_12345678",
            "metadata": {"provider_id": "prov-api"},
            "run_kind": "worker",
            "created_at": now.isoformat(),
        },
        # 2. subscription_oauth: OAuth provider
        {
            "id": 102,
            "agent_id": "worker-2",
            "task_id": "task-2",
            "status": "completed",
            "model": "sonnet",
            "input_tokens": 1200,
            "output_tokens": 300,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
            "error": None,
            "metadata": {"provider_id": "prov-oauth"},
            "run_kind": "worker",
            "created_at": now.isoformat(),
        },
        # 3. model_alias_mismatch: gateway prefix + date suffix
        {
            "id": 103,
            "agent_id": "planner-1",
            "task_id": "task-3",
            "status": "completed",
            "model": "openrouter/claude-sonnet-5-5-20261201",
            "input_tokens": 2000,
            "output_tokens": 500,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
            "error": None,
            "metadata": {"provider_id": "prov-api"},
            "run_kind": "planner",
            "created_at": now.isoformat(),
        },
        # 4. missing_catalog_price: API account with unpriced custom model
        {
            "id": 104,
            "agent_id": "reviewer-1",
            "task_id": "task-4",
            "status": "completed",
            "model": "custom-enterprise-v1",
            "input_tokens": 3000,
            "output_tokens": 800,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
            "error": None,
            "metadata": {"provider_id": "prov-api"},
            "run_kind": "reviewer",
            "created_at": now.isoformat(),
        },
    ]

    diag = il_metrics.build_unpriced_diagnosis(
        rows,
        catalog,
        total_ended_runs=20,
        days=7,
        start=now - timedelta(days=7),
        end=now,
    )
    assert diag["unpriced_total"] == 4
    assert diag["unpriced_rate"] == pytest.approx(0.2)
    assert diag["by_cause"] == {
        "missing_catalog_price": 1,
        "subscription_oauth": 1,
        "aborted_no_result": 1,
        "model_alias_mismatch": 1,
    }
    by_name = {c["cause"]: c for c in diag["causes"]}
    assert by_name["model_alias_mismatch"]["recent_records"][0]["suggested_model"] == "claude-sonnet-5-5"
    assert "secret_token_12345678" not in by_name["aborted_no_result"]["recent_records"][0]["error_summary"]
    assert by_name["missing_catalog_price"]["target_hash"] == "#settings/providers"


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_diagnose_unpriced_runs_pg_integration() -> None:
    async def run() -> None:
        async with fresh_schema() as pool:
            async with pool.acquire() as conn:
                await connection.ensure_schema(conn)
            now = datetime.now(timezone.utc)
            await pool.execute(
                "INSERT INTO projects (id, name, work_dir) VALUES ($1, $2, $3)",
                "proj-unpriced",
                "Unpriced Project",
                "/tmp/proj-unpriced",
            )
            await pool.execute(
                "INSERT INTO tasks (id, requirement, status, project_id) VALUES ($1, $2, $3, $4)",
                "task-u1",
                "Diagnose unpriced runs",
                "completed",
                "proj-unpriced",
            )
            # 1 priced run
            await pool.execute(
                """
                INSERT INTO llm_records (agent_id, task_id, status, model, input_tokens, output_tokens, cost_usd, created_at)
                VALUES ('worker-ok', 'task-u1', 'completed', 'claude-sonnet-5-5', 1000, 200, 0.012, $1)
                """,
                now - timedelta(hours=2),
            )
            # 1 aborted unpriced run
            await pool.execute(
                """
                INSERT INTO llm_records (agent_id, task_id, status, model, error, cost_usd, created_at)
                VALUES ('worker-abort', 'task-u1', 'interrupted', 'claude-sonnet-5-5', 'process killed', NULL, $1)
                """,
                now - timedelta(hours=1),
            )
            # 1 alias mismatch unpriced run
            await pool.execute(
                """
                INSERT INTO llm_records (agent_id, task_id, status, model, input_tokens, output_tokens, cost_usd, metadata, created_at)
                VALUES ('worker-alias', 'task-u1', 'completed', 'gateway/claude-sonnet-5-5-20261201', 500, 100, NULL, $2::jsonb, $1)
                """,
                now - timedelta(minutes=30),
                json.dumps({}),
            )

            diag = await il_metrics.diagnose_unpriced_runs(
                days=7,
                project_id="proj-unpriced",
                now=now,
                pool=pool,
            )
            assert diag["total_ended_runs"] == 3
            assert diag["unpriced_total"] == 2
            assert diag["by_cause"]["aborted_no_result"] == 1
            assert diag["by_cause"]["model_alias_mismatch"] == 1
            assert sum(diag["by_cause"].values()) == diag["unpriced_total"]

    asyncio.run(asyncio.wait_for(run(), 30))
