"""Unit, contract, HTTP dispatch, CLI, and SQL tests for POST /api/v1/costs/analytics."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper import loopercli
from looper.agents import api_v1
from looper.agents.action_levels import ActionLevel
from looper.agents.ops import ErrorCode, OpError
from looper.agents.v1_domains import costs as costs_domain
from looper.db import llm_records as db_llm_records
from tests.test_api_v1_auth import CLIENT_TOKEN, _bearer, _send, _serving, clients as clients
from tests.test_loopercli import Server, _send as _cli_send, write_client_file


def _metrics(
    *,
    runs: int = 0,
    running: int = 0,
    unpriced_runs: int = 0,
    provider_priced_usd: float = 0.0,
    equivalent_usd: float = 0.0,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
    cache_reported_runs: int = 0,
    cache_hit_prompt_tokens: int = 0,
    cache_hit_read_tokens: int = 0,
) -> dict[str, Any]:
    return {
        "runs": runs,
        "running": running,
        "unpriced_runs": unpriced_runs,
        "cost_status": "unknown" if unpriced_runs > 0 else "known",
        "provider_priced_usd": round(provider_priced_usd, 6),
        "equivalent_usd": round(equivalent_usd, 6),
        "total_usd": round(round(provider_priced_usd, 6) + round(equivalent_usd, 6), 6),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_creation_tokens": cache_creation_tokens,
        "total_tokens": input_tokens + output_tokens + cache_read_tokens + cache_creation_tokens,
        "cache_reported_runs": cache_reported_runs,
        "cache_hit_prompt_tokens": cache_hit_prompt_tokens,
        "cache_hit_read_tokens": cache_hit_read_tokens,
    }


def _sample_analytics_payload() -> dict[str, Any]:
    proj_a = _metrics(
        runs=4, running=1, unpriced_runs=0,
        provider_priced_usd=1.25, equivalent_usd=2.5,
        input_tokens=1000, output_tokens=400, cache_read_tokens=5000, cache_creation_tokens=200,
        cache_reported_runs=4, cache_hit_prompt_tokens=6200, cache_hit_read_tokens=5000,
    )
    unassigned = _metrics(
        runs=2, running=0, unpriced_runs=1,
        provider_priced_usd=0.0, equivalent_usd=0.35,
        input_tokens=300, output_tokens=100, cache_read_tokens=0, cache_creation_tokens=0,
        cache_reported_runs=1, cache_hit_prompt_tokens=300, cache_hit_read_tokens=0,
    )
    total = _metrics(
        runs=6, running=1, unpriced_runs=1,
        provider_priced_usd=1.25, equivalent_usd=2.85,
        input_tokens=1300, output_tokens=500, cache_read_tokens=5000, cache_creation_tokens=200,
        cache_reported_runs=5, cache_hit_prompt_tokens=6500, cache_hit_read_tokens=5000,
    )
    return {
        "total": total,
        "unassigned": unassigned,
        "projects": [{
            "project_id": "proj-alpha",
            "project_name": "Alpha",
            "project_task_budget_usd": 10.0,
            "tasks_count": 1,
            **proj_a,
        }],
        "tasks": [{
            "task_id": "task-1",
            "name": "Ship analytics",
            "status": "executing",
            "project_id": "proj-alpha",
            "project_name": "Alpha",
            "last_run_at": "2026-12-17T06:28:00+00:00",
            "task_budget_usd": 10.0,
            "own_budget_usd": None,
            "all_time_spent_usd": 4.25,
            **proj_a,
        }],
        "total_tasks": 1,
        "more_tasks": 0,
    }


# --- OpenAPI & Contract ---


def test_cost_analytics_openapi_contract_and_legacy_costs_preserved():
    op = api_v1.find("POST", "/api/v1/costs/analytics")
    assert op is not None
    assert op.operation_id == "cost_analytics"
    assert op.risk == "read"
    assert op.level is ActionLevel.INSIDE
    assert not op.confirms
    assert not op.operator_only
    assert op.cli is True

    doc = api_v1.document()
    post = doc["paths"]["/costs/analytics"]["post"]
    assert post["operationId"] == "cost_analytics"
    assert post["requestBody"]["content"]["application/json"]["schema"] == costs_domain.ANALYTICS_REQUEST
    assert "202" not in post["responses"]
    result_schema = post["responses"]["200"]["content"]["application/json"]["schema"]["allOf"][1]["properties"]["result"]
    assert result_schema == costs_domain.ANALYTICS_RESULT

    # Existing /api/v1/ops/costs contract remains intact.
    legacy = api_v1.find("POST", "/api/v1/ops/costs")
    assert legacy is not None and legacy.operation_id == "costs"
    assert len(legacy.result["oneOf"]) == 3

    # Full payload validates strictly against ANALYTICS_RESULT.
    sample = {
        "since": "2026-12-10T00:00:00+00:00",
        "until": None,
        "project_id": None,
        "project_name": None,
        **_sample_analytics_payload(),
    }
    assert api_v1.validate_arguments(costs_domain.ANALYTICS_RESULT, sample) == sample


# --- Period & Range Parsing ---


def test_analytics_range_periods_and_default(monkeypatch):
    fixed_midnight = datetime(2026, 12, 17, 0, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(costs_domain, "local_midnight", lambda: fixed_midnight)

    # Default (no period / since / until) -> 7d.
    since, until = costs_domain._analytics_range({})
    assert since is not None and until is None
    assert since.date() == (fixed_midnight - timedelta(days=7)).date()
    assert since.hour == 0 and since.minute == 0

    # today
    since, until = costs_domain._analytics_range({"period": "today"})
    assert since == fixed_midnight and until is None

    # 30d
    since, until = costs_domain._analytics_range({"period": "30d"})
    assert since is not None and until is None
    assert since.date() == (fixed_midnight - timedelta(days=30)).date()

    # this_month
    since, until = costs_domain._analytics_range({"period": "this_month"})
    assert since is not None and until is None
    assert (since.year, since.month, since.day) == (2026, 12, 1)

    # all
    assert costs_domain._analytics_range({"period": "all"}) == (None, None)

    # 24h
    before = datetime.now().astimezone() - timedelta(hours=24, seconds=5)
    since, until = costs_domain._analytics_range({"period": "24h"})
    after = datetime.now().astimezone() - timedelta(hours=24) + timedelta(seconds=5)
    assert since is not None and until is None
    assert before <= since <= after


def test_analytics_range_explicit_dates_and_errors():
    since, until = costs_domain._analytics_range({"since": "2026-12-01", "until": "2026-12-01"})
    assert since is not None and until is not None
    # A date-only until counts the whole day, so same-day [Dec 1 00:00, Dec 2 00:00) is valid.
    assert until - since == timedelta(days=1)

    since_iso, until_iso = costs_domain._analytics_range({
        "since": "2026-12-01T08:00:00+00:00",
        "until": "2026-12-01T12:00:00+00:00",
    })
    assert since_iso == datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
    assert until_iso == datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

    with pytest.raises(OpError) as exc:
        costs_domain._analytics_range({"period": "7d", "since": "2026-12-01"})
    assert exc.value.code is ErrorCode.INVALID

    with pytest.raises(OpError) as exc:
        costs_domain._analytics_range({"period": "all", "until": "2026-12-01"})
    assert exc.value.code is ErrorCode.INVALID

    with pytest.raises(OpError) as exc:
        costs_domain._analytics_range({"since": "2026-12-10", "until": "2026-12-01"})
    assert exc.value.code is ErrorCode.INVALID

    with pytest.raises(OpError) as exc:
        costs_domain._analytics_range({
            "since": "2026-12-10T12:00:00+00:00",
            "until": "2026-12-10T12:00:00+00:00",
        })
    assert exc.value.code is ErrorCode.INVALID

    with pytest.raises(OpError) as exc:
        costs_domain._analytics_range({"since": "not-a-date"})
    assert exc.value.code is ErrorCode.INVALID


# --- HTTP v1 Dispatch ---


def test_http_v1_costs_analytics_dispatch_and_validation(tmp_path, monkeypatch, clients):
    sample = _sample_analytics_payload()
    mock_spend = AsyncMock(return_value=sample)
    monkeypatch.setattr(costs_domain.db_llm_records, "spend_analytics", mock_spend)
    monkeypatch.setattr(
        costs_domain.db_projects,
        "get_project",
        AsyncMock(side_effect=lambda pid: {"id": pid, "name": "Alpha"} if pid == "proj-alpha" else None),
    )
    monkeypatch.setattr(
        costs_domain,
        "project_named",
        AsyncMock(return_value={"id": "proj-alpha", "name": "Alpha"}),
    )

    async def run():
        async with _serving(tmp_path) as server:
            # 1. Default body with API client token
            status, _, body = await _send(
                server, "POST /api/v1/costs/analytics", _bearer(CLIENT_TOKEN), "{}",
            )
            assert status == 200 and body["status"] == "ok"
            api_v1.validate_arguments(costs_domain.ANALYTICS_RESULT, body["result"])
            assert body["result"]["project_id"] is None
            assert body["result"]["since"] is not None
            assert body["result"]["until"] is None
            assert mock_spend.await_args.kwargs == {
                "project_id": None, "search": None, "sort_by": "cost", "limit": 50, "offset": 0,
            }

            # 2. Filter by project name + search/sort/pagination
            status, _, body = await _send(
                server,
                "POST /api/v1/costs/analytics",
                _bearer(CLIENT_TOKEN),
                json.dumps({
                    "period": "all",
                    "project": "Alpha",
                    "search": "analytics",
                    "sort_by": "tokens",
                    "limit": 20,
                    "offset": 5,
                }),
            )
            assert status == 200 and body["status"] == "ok"
            assert body["result"]["since"] is None and body["result"]["until"] is None
            assert body["result"]["project_id"] == "proj-alpha"
            assert body["result"]["project_name"] == "Alpha"
            assert mock_spend.await_args.args == (None, None)
            assert mock_spend.await_args.kwargs == {
                "project_id": "proj-alpha", "search": "analytics", "sort_by": "tokens", "limit": 20, "offset": 5,
            }

            # 3. Filter by project_id (found and not found)
            status, _, body = await _send(
                server, "POST /api/v1/costs/analytics", _bearer(CLIENT_TOKEN),
                json.dumps({"project_id": "proj-alpha"}),
            )
            assert status == 200 and body["result"]["project_name"] == "Alpha"

            status, _, body = await _send(
                server, "POST /api/v1/costs/analytics", _bearer(CLIENT_TOKEN),
                json.dumps({"project_id": "proj-missing"}),
            )
            assert status == 404 and body["error"]["code"] == "not_found"

            # 4. Mutually exclusive project_id + project
            status, _, body = await _send(
                server, "POST /api/v1/costs/analytics", _bearer(CLIENT_TOKEN),
                json.dumps({"project_id": "proj-alpha", "project": "Alpha"}),
            )
            assert status == 400 and body["error"]["code"] == "invalid"

            # 5. Invalid period + since combination
            status, _, body = await _send(
                server, "POST /api/v1/costs/analytics", _bearer(CLIENT_TOKEN),
                json.dumps({"period": "7d", "since": "2026-12-01"}),
            )
            assert status == 400 and body["error"]["code"] == "invalid"

            # 6. Schema violations (limit out of range, bad sort_by, extra field)
            for bad in ({"limit": 0}, {"limit": 201}, {"offset": -1}, {"sort_by": "bogus"}, {"extra": 1}):
                status, _, body = await _send(
                    server, "POST /api/v1/costs/analytics", _bearer(CLIENT_TOKEN), json.dumps(bad),
                )
                assert status == 400 and body["error"]["code"] == "invalid"

    asyncio.run(run())


# --- loopercli cost-analytics & non-collision with loopercli costs ---


@pytest.mark.parametrize("args,expected_body", [
    ([], {}),
    (["--period", "30d", "--sort-by", "tokens", "--limit", "25", "--offset", "10"],
     {"period": "30d", "sort_by": "tokens", "limit": 25, "offset": 10}),
    (["--since", "2026-12-01", "--until", "2026-12-10", "--project", "Alpha", "--search", "review"],
     {"since": "2026-12-01", "until": "2026-12-10", "project": "Alpha", "search": "review"}),
    (["--project-id", "proj-alpha", "--period", "24h"],
     {"project_id": "proj-alpha", "period": "24h"}),
])
def test_loopercli_cost_analytics_argument_parsing(tmp_path, capsys, args, expected_body):
    result = {
        "since": "2026-12-10T00:00:00+00:00",
        "until": None,
        "project_id": None,
        "project_name": None,
        **_sample_analytics_payload(),
    }

    def respond(handler, request):
        _cli_send(handler, 200, api_v1.document() if request[1].endswith("openapi.json")
                  else {"status": "ok", "result": result})

    server = Server(respond)
    try:
        client = tmp_path / "client.json"
        write_client_file(client, server.url)
        assert loopercli.main(["--client-file", str(client), "--json", "cost-analytics", *args]) == 0
        method, path, _, sent = server.requests[-1]
        assert (method, path, sent) == ("POST", "/api/v1/costs/analytics", expected_body)
        assert json.loads(capsys.readouterr().out) == {"status": "ok", "result": result}

        # Existing `loopercli costs` still parses cleanly alongside `cost-analytics`.
        assert loopercli.main(["--client-file", str(client), "--json", "costs", "--task-id", "task-1"]) == 0
        method, path, _, sent = server.requests[-1]
        assert (method, path, sent) == ("POST", "/api/v1/ops/costs", {"task_id": "task-1"})
    finally:
        server.close()


# --- DB spend_analytics SQL & Reconciliation ---


class _FakePool:
    def __init__(self, *, fetchrow_results: list[Any], fetch_results: list[Any], fetchval_results: list[Any]):
        self.calls: list[tuple[str, str, tuple[Any, ...]]] = []
        self._fetchrow = list(fetchrow_results)
        self._fetch = list(fetch_results)
        self._fetchval = list(fetchval_results)

    async def fetchrow(self, query: str, *args: Any) -> Any:
        self.calls.append(("fetchrow", query, args))
        return self._fetchrow.pop(0)

    async def fetch(self, query: str, *args: Any) -> Any:
        self.calls.append(("fetch", query, args))
        return self._fetch.pop(0)

    async def fetchval(self, query: str, *args: Any) -> Any:
        self.calls.append(("fetchval", query, args))
        return self._fetchval.pop(0)


def _db_metric_row(
    *,
    runs: int,
    running: int = 0,
    unpriced_runs: int = 0,
    provider_priced_usd: float | Decimal = 0.0,
    equivalent_usd: float | Decimal = 0.0,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
    cache_reported_runs: int = 0,
    cache_hit_prompt_tokens: int = 0,
    cache_hit_read_tokens: int = 0,
) -> dict[str, Any]:
    return {
        "runs": runs,
        "running": running,
        "unpriced_runs": unpriced_runs,
        "provider_priced_usd": provider_priced_usd,
        "equivalent_usd": equivalent_usd,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_creation_tokens": cache_creation_tokens,
        "cache_reported_runs": cache_reported_runs,
        "cache_hit_prompt_tokens": cache_hit_prompt_tokens,
        "cache_hit_read_tokens": cache_hit_read_tokens,
    }


def test_spend_analytics_global_sql_reconciliation_and_budget_readback():
    since = datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc)
    until = datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc)
    last_run = datetime(2026, 12, 16, 18, 30, tzinfo=timezone.utc)

    p1 = _db_metric_row(
        runs=3, running=0, unpriced_runs=0,
        provider_priced_usd=Decimal("1.1111114"), equivalent_usd=Decimal("2.2222224"),
        input_tokens=1000, output_tokens=200, cache_read_tokens=4000, cache_creation_tokens=100,
        cache_reported_runs=3, cache_hit_prompt_tokens=5100, cache_hit_read_tokens=4000,
    )
    p2 = _db_metric_row(
        runs=2, running=1, unpriced_runs=0,
        provider_priced_usd=Decimal("0.50"), equivalent_usd=Decimal("0.00"),
        input_tokens=500, output_tokens=100, cache_read_tokens=0, cache_creation_tokens=0,
        cache_reported_runs=1, cache_hit_prompt_tokens=500, cache_hit_read_tokens=0,
    )
    unassigned = _db_metric_row(
        runs=1, running=0, unpriced_runs=1,
        provider_priced_usd=Decimal("0.0"), equivalent_usd=Decimal("0.25"),
        input_tokens=250, output_tokens=50, cache_read_tokens=100, cache_creation_tokens=0,
        cache_reported_runs=1, cache_hit_prompt_tokens=350, cache_hit_read_tokens=100,
    )
    total = _db_metric_row(
        runs=6, running=1, unpriced_runs=1,
        provider_priced_usd=Decimal("1.611111"), equivalent_usd=Decimal("2.472222"),
        input_tokens=1750, output_tokens=350, cache_read_tokens=4100, cache_creation_tokens=100,
        cache_reported_runs=5, cache_hit_prompt_tokens=5950, cache_hit_read_tokens=4100,
    )

    pool = _FakePool(
        fetchrow_results=[total, unassigned],
        fetch_results=[
            [
                {"project_id": "proj-1", "project_name": "Alpha", "project_task_budget_usd": Decimal("5.0"),
                 "tasks_count": 2, **p1},
                {"project_id": "proj-2", "project_name": "Beta", "project_task_budget_usd": None,
                 "tasks_count": 1, **p2},
            ],
            [
                {
                    "task_id": "task-1", "title": None, "goal_id": "", "requirement": "Fix 100% _bug",
                    "status": "executing", "project_id": "proj-1", "project_name": "Alpha",
                    "last_run_at": last_run, "task_budget_usd": Decimal("8.0"), "own_budget_usd": Decimal("8.0"),
                    **p1,
                },
            ],
            [{"task_id": "task-1", "spent_usd": Decimal("6.5432109")}],
        ],
        fetchval_results=[3],
    )

    result = asyncio.run(db_llm_records.spend_analytics(
        since,
        until,
        search="100% _bug",
        sort_by="tokens",
        limit=1,
        offset=1,
        pool=pool,  # type: ignore[arg-type]
    ))

    # Reconciliation: sum(projects) + unassigned == total
    for key in ("runs", "running", "unpriced_runs", "input_tokens", "output_tokens",
                "cache_read_tokens", "cache_creation_tokens", "total_tokens",
                "cache_reported_runs", "cache_hit_prompt_tokens", "cache_hit_read_tokens"):
        assert sum(p[key] for p in result["projects"]) + result["unassigned"][key] == result["total"][key]
    for key in ("provider_priced_usd", "equivalent_usd", "total_usd"):
        assert round(sum(p[key] for p in result["projects"]) + result["unassigned"][key], 6) == result["total"][key]

    assert result["total"]["cost_status"] == "unknown"
    assert result["projects"][0]["cost_status"] == "known"
    assert result["projects"][0]["project_task_budget_usd"] == 5.0
    assert result["projects"][1]["project_task_budget_usd"] is None

    # Task row formatting, task_name fallback, budget & all-time spend
    assert result["total_tasks"] == 3
    assert result["more_tasks"] == 1  # total 3 - (offset 1 + len 1)
    task = result["tasks"][0]
    assert task["task_id"] == "task-1"
    assert task["name"] == "Fix 100% _bug"
    assert task["last_run_at"] == last_run.isoformat()
    assert task["task_budget_usd"] == 8.0
    assert task["own_budget_usd"] == 8.0
    assert task["all_time_spent_usd"] == 6.543211

    # Verify SQL queries & bound params
    assert len(pool.calls) == 6
    # 1: total
    assert pool.calls[0][0] == "fetchrow"
    assert pool.calls[0][2] == (since, until, None)
    # 2: projects
    assert pool.calls[1][0] == "fetch"
    assert "p.task_budget_usd" in pool.calls[1][1]
    assert pool.calls[1][2] == (since, until, None)
    # 3: unassigned
    assert pool.calls[2][0] == "fetchrow"
    assert "r.task_id IS NULL OR t.project_id IS NULL" in pool.calls[2][1]
    # 4: total_tasks count with escaped ILIKE pattern
    assert pool.calls[3][0] == "fetchval"
    assert pool.calls[3][2] == (since, until, None, r"%100\% \_bug%")
    # 5: paginated tasks using t.budget_usd (not t.task_budget_usd) and tokens ordering
    assert pool.calls[4][0] == "fetch"
    assert "COALESCE(t.budget_usd, p.task_budget_usd)" in pool.calls[4][1]
    assert "t.task_budget_usd" not in pool.calls[4][1]
    assert "LIMIT $5 OFFSET $6" in pool.calls[4][1]
    assert pool.calls[4][2] == (since, until, None, r"%100\% \_bug%", 1, 1)
    # 6: all-time spent query for page task_ids
    assert pool.calls[5][0] == "fetch"
    assert "WHERE task_id = ANY($1::text[])" in pool.calls[5][1]
    assert pool.calls[5][2] == (["task-1"],)

    # Response matches ANALYTICS_RESULT schema strictly
    wrapped = {"since": since.isoformat(), "until": until.isoformat(), "project_id": None, "project_name": None, **result}
    api_v1.validate_arguments(costs_domain.ANALYTICS_RESULT, wrapped)


def test_spend_analytics_project_scoped_skips_unassigned_and_clamps_bounds():
    pool = _FakePool(
        fetchrow_results=[_db_metric_row(runs=0)],
        fetch_results=[[]],
        fetchval_results=[0],
    )
    result = asyncio.run(db_llm_records.spend_analytics(
        None,
        None,
        project_id="proj-empty",
        manager_id="manager-1",
        sort_by="invalid_sort",
        limit=999,
        offset=-5,
        pool=pool,  # type: ignore[arg-type]
    ))

    # Only 3 queries ran: total, projects, total_tasks (unassigned skipped, empty page skips tasks + all-time).
    assert len(pool.calls) == 3
    assert pool.calls[0][2] == (None, None, "proj-empty", "manager-1")
    assert result["unassigned"] == _metrics()
    assert result["projects"] == []
    assert result["tasks"] == []
    assert result["total_tasks"] == 0
    assert result["more_tasks"] == 0
