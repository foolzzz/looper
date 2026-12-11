"""Authenticated run projections on disposable PostgreSQL, including historical records and transcript cursors."""

import json
from contextlib import asynccontextmanager
from datetime import datetime

import pytest

from looper.agents import api_v1
from looper.db import api_clients, llm_records
from tests.db_support import DSN, run_db
from tests.test_api_v1_auth import _bearer, _send, _serving
from tests.test_operator_auth import TOKEN

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


@asynccontextmanager
async def _api(tmp_path, pool, *, client=True):
    _, token = await api_clients.create("Run records", pool=pool)
    async with _serving(tmp_path, listen=True) as server:
        if client:
            status, _, answer = await _send(server, "GET /api/v1/whoami", _bearer(token))
            assert status == 200 and answer["result"]["principal"] == "client"
        async def call(action, body):
            path = f"/api/v1/runs/{action}"
            if client:
                status, _, answer = await _send(server, f"POST {path}", _bearer(token), json.dumps(body))
                assert status == 403 and answer["error"]["code"] == "forbidden"
            status, _, answer = await _send(server, f"POST {path}", _bearer(TOKEN),
                                             json.dumps(body))
            assert status == 200, answer
            assert answer["status"] == "ok"
            api_v1.validate_arguments(api_v1.find("POST", path).result, answer["result"])
            return answer["result"]
        yield call


async def _record(pool, agent="worker-one", task="task-one", *, at="2026-10-22T12:00:00Z", **values):
    rid = await llm_records.start_record(agent_id=agent, task_id=task, session_id=values.pop("session_id", None),
                                         input_text="Recorded prompt", metadata=values.pop("metadata", None), pool=pool)
    status = values.pop("status", "completed")
    if status != "running":
        await llm_records.finish_record(rid, status=status, **values, pool=pool)
    await pool.execute("UPDATE llm_records SET created_at = $2 WHERE id = $1", rid, datetime.fromisoformat(at))
    return rid


@pytest.mark.parametrize("client", [True, False])
@pytest.mark.parametrize("filters,expected", [
    ({"task_id": "task-one"}, [2, 1, 0]),
    ({"agent_id": "worker-one"}, [3, 2, 0]),
    ({"role": "reviewer"}, [1]),
    ({"task_id": "task-one", "agent_id": "worker-one", "role": "worker", "limit": 1, "offset": 1}, [0]),
])
def test_list_filters_and_paging_read_the_matching_records(tmp_path, monkeypatch, client, filters, expected):
    async def run(pool):
        ids = [await _record(pool, agent, task, at=f"2026-10-22T12:00:0{i}Z",
                             cost_source="runtime" if i % 2 else "provider_price", cost_usd=0.1)
               for i, (agent, task) in enumerate((("worker-one", "task-one"), ("reviewer-one", "task-one"),
                                                  ("worker-one", "task-one"), ("worker-one", "task-two")))]
        async with _api(tmp_path, pool, client=client) as call:
            assert [row["id"] for row in (await call("list", filters))["records"]] == [ids[i] for i in expected]
    run_db(run, monkeypatch, timeout=30)


@pytest.mark.parametrize("profile_key", ["profile", "agent"])
def test_task_rows_keep_profile_and_role_without_record_bodies(tmp_path, monkeypatch, profile_key):
    async def run(pool):
        role = {"id": "specialist", "kind": "work", "version": 2, "role_prompt": "Recorded role prompt"}
        metadata = {"step_id": "step-one", profile_key: {"name": "Example", "source": "project",
                    "runtime": {"type": "codex", "name": "Local"}, "model": "example-model"},
                    "model_choice": {"effort": "high"}, "prompt_layers": {"task_role": role}}
        if profile_key == "profile":
            metadata["agent"] = {"name": "Superseded", "model": "old", "runtime": {"type": "old", "name": "Old"}}
        rid = await _record(pool, metadata=metadata, output_text="Recorded output")
        await _record(pool, "manager", "task-one")
        await llm_records.append_events(rid, [(1, {"text": "Transcript"})], pool=pool)
        async with _api(tmp_path, pool) as call:
            (row,) = (await call("for_task", {"task_id": "task-one"}))["runs"]
            assert row["id"] == rid and row["role"] == "worker" and row["step_id"] == "step-one"
            assert row["profile"] == {"name": "Example", "source": "project"}
            assert row["runtime"] == {"type": "codex", "name": "Local"}
            assert row["model"] == "example-model" and row["effort"] == "high" and row["task_role"] == role
            assert not {"metadata", "input_text", "output_text", "prompt", "events"} & row.keys()
    run_db(run, monkeypatch, timeout=30)


@pytest.mark.parametrize("historical", [False, True])
def test_record_get_preserves_historical_metadata_and_interrupted_status(tmp_path, monkeypatch, historical):
    async def run(pool):
        metadata = {"profile": {"name": "Legacy profile"}, "historical": {"nested": [None, {"value": 3}]},
                    "prompt_layers": {"task_role": {"id": "specialist", "kind": "work", "version": 1}}}
        if historical:
            # Seed a row from before interrupted usage markers existed, without today's settlement logic.
            rid = await pool.fetchval(
                "INSERT INTO llm_records (agent_id, status, metadata, error, finished_at) "
                "VALUES ('worker-one', 'interrupted', $1::jsonb, 'Stopped before completion', now()) RETURNING id",
                json.dumps(metadata))
        else:
            rid = await _record(pool, status="interrupted", metadata=metadata, error="Stopped before completion")
        before = await llm_records.get_record(rid, pool=pool)
        assert before["metadata"].get("usage_status") == (None if historical else "unreported")
        async with _api(tmp_path, pool) as call:
            row = (await call("get", {"record_id": rid}))["record"]
            assert row["status"] == "interrupted" and row["metadata"] == before["metadata"]
            assert row["task_role"] == metadata["prompt_layers"]["task_role"]
            assert row["cost_source"] is None and row["context_tokens"] is None and row["compactions"] is None
            assert {key: row[key] for key in before} == before
        assert await llm_records.get_record(rid, pool=pool) == before
    run_db(run, monkeypatch, timeout=30)


def test_list_summaries_bound_large_record_payload_and_get_keeps_full_text(tmp_path, monkeypatch):
    async def run(pool):
        prompt, output = "提示🙂" * 24_000, "Result " * 11_000
        ids = await pool.fetch(
            """INSERT INTO llm_records (agent_id, input_text, output_text, input_summary, output_summary, metadata)
               SELECT 'worker-large', $1, $2, 'old input summary', 'old output summary', '{"step_id":"step-one"}'
               FROM generate_series(1, 60) RETURNING id""", prompt, output)
        async with _api(tmp_path, pool) as call:
            listed = await call("list", {"agent_id": "worker-large", "limit": 500})
            assert len(listed["records"]) == 60
            assert len(json.dumps(listed, ensure_ascii=False).encode()) < 120_000
            for row in listed["records"]:
                assert not {"input_text", "output_text"} & row.keys()
                assert (row["input_summary"], row["output_summary"]) == (prompt[:200], output[:200])
                assert (row["input_chars"], row["output_chars"]) == (len(prompt), len(output))
            full = (await call("get", {"record_id": ids[0]["id"]}))["record"]
            summary = next(row for row in listed["records"] if row["id"] == full["id"])
            assert full["input_text"] == prompt and full["output_text"] == output
            assert full["metadata"]["presentation"]["system_prompt"].pop("text") is None
            changed = {"input_text", "output_text", "input_summary", "output_summary"}
            assert {key: value for key, value in full.items() if key not in changed} == {
                key: value for key, value in summary.items() if key not in changed | {"input_chars", "output_chars"}}
    run_db(run, monkeypatch, timeout=30)


@pytest.mark.parametrize("inline_only", [False, True])
def test_list_omits_system_prompt_and_command_but_get_preserves_them(tmp_path, monkeypatch, inline_only):
    async def run(pool):
        system_prompt = "System instructions " * 320  # More than 6 KB per run.
        command = ["claude", "--append-system-prompt", system_prompt]
        metadata = {"command": command, "step_id": "step-one", "system_prompt_sha256": "stored-hash",
                    "presentation": {"system_prompt": {"text": system_prompt}}}
        if not inline_only:
            metadata.update(system_prompt=system_prompt, system_prompt_mode="replace")
        ids = await pool.fetch(
            """INSERT INTO llm_records (agent_id, input_text, output_text, metadata)
               SELECT 'worker-prompts', 'Run input', 'Run output', $1::jsonb
               FROM generate_series(1, 60) RETURNING id""", json.dumps(metadata))
        async with _api(tmp_path, pool, client=False) as call:
            listed = await call("list", {"agent_id": "worker-prompts", "limit": 60})
            assert len(listed["records"]) == 60
            assert len(json.dumps(listed).encode()) < 200_000
            for row in listed["records"]:
                brief = row["metadata"]
                assert "system_prompt" not in brief and "command" not in brief
                assert "text" not in brief["presentation"]["system_prompt"]
                assert brief["presentation"]["system_prompt"]["mode"] == ("append" if inline_only else "replace")
                assert system_prompt not in json.dumps(row)
                assert brief["step_id"] == "step-one" and brief["system_prompt_sha256"] == "stored-hash"
            full = (await call("get", {"record_id": ids[0]["id"]}))["record"]
            assert full["metadata"] == llm_records.normalize_record_metadata(metadata)
            assert full["metadata"]["command"] == command
            assert full["metadata"]["presentation"]["system_prompt"]["text"] == system_prompt
            if not inline_only:
                assert full["metadata"]["system_prompt"] == system_prompt
    run_db(run, monkeypatch, timeout=30)


@pytest.mark.parametrize("text,stored", [(None, None), (None, "historical " * 30),
                                       ("", None), ("short", None), ("x" * 200, None), ("x" * 201, None)])
def test_list_summary_lengths_and_null_text(tmp_path, monkeypatch, text, stored):
    async def run(pool):
        await pool.execute("""INSERT INTO llm_records (agent_id, input_text, output_text, input_summary, output_summary)
                              VALUES ('worker-short', $1, $1, $2, $2)""", text, stored)
        async with _api(tmp_path, pool, client=False) as call:
            (row,) = (await call("list", {"agent_id": "worker-short"}))["records"]
            summary = text if text is not None else stored
            assert row["input_summary"] == row["output_summary"] == (summary[:200] if summary is not None else None)
            assert row["input_chars"] == row["output_chars"] == len(text or "")
    run_db(run, monkeypatch, timeout=30)


def test_event_cursor_keeps_every_nested_event_and_never_repeats_a_sequence(tmp_path, monkeypatch):
    async def run(pool):
        rid = await _record(pool)
        events = [(seq, {"type": "assistant", "message": {"content": [{"type": "tool_use", "input": {
            "seq": seq, "values": [None, True, {"text": "Transcript detail"}]}}]}, "extra": {"future": seq}})
                  for seq in (1, 3, 7, 9)]
        await llm_records.append_events(rid, list(reversed(events)), pool=pool)
        async with _api(tmp_path, pool) as call:
            rows, after = [], 0
            for _ in range(3):
                page = (await call("events", {"record_id": rid, "after": after, "limit": 2}))["events"]
                if page:
                    assert all(row["seq"] > after for row in page)
                    after = page[-1]["seq"]
                rows.extend(page)
            assert [(row["seq"], row["event"]) for row in rows] == events
            assert all(set(row) == {"seq", "event", "created_at"} for row in rows)
            assert (await call("events", {"record_id": rid + 100}))["events"] == []
    run_db(run, monkeypatch, timeout=30)


@pytest.mark.parametrize("cost,context,compactions", [(0.25, 120, [{"trigger": "auto", "extra": [1]}]),
                                                      (None, None, None), (0.0, 0, [])])
def test_usage_totals_session_and_utc_days_preserve_unpriced_and_null_values(
        tmp_path, monkeypatch, cost, context, compactions):
    async def run(pool):
        first = await _record(pool, "planner-one", session_id="session-one", cost_usd=cost,
                              context_tokens=context, compactions=compactions, at="2026-10-22T23:30:00-07:00")
        second = await _record(pool, "planner-one", status="running", at="2026-10-24T00:30:00Z")
        await _record(pool, "worker-other", cost_usd=100)
        async with _api(tmp_path, pool) as call:
            usage = await call("usage", {"agent_id": "planner-one"})
            assert usage["total"] == {"cost_usd": cost or 0, "runs": 2, "running": 1,
                                      "unpriced_runs": int(cost is None), "compactions": len(compactions or [])}
            assert [(row["session_id"], row["cost_usd"], row["runs"]) for row in usage["by_session"]] == [
                (None, 0, 1), ("session-one", cost or 0, 1)]
            assert usage["by_day"] == [{"day": "2026-10-24", "cost_usd": 0, "runs": 1},
                                       {"day": "2026-10-23", "cost_usd": cost or 0, "runs": 1}]
            assert usage["by_session"][1]["first_at"] == usage["by_session"][1]["last_at"] == "2026-10-23T06:30:00+00:00"
            assert [row["id"] for row in usage["turns"]] == [first, second]
            assert usage["turns"][0]["compactions"] == compactions
            assert usage["turns"][0]["context_tokens"] == context
            assert usage["turns"][1]["session_id"] is None and usage["turns"][1]["cost_usd"] is None
            assert usage["latest_context_tokens"] == context
            limited = await call("usage", {"agent_id": "planner-one", "turns": 1})
            assert [row["id"] for row in limited["turns"]] == [second]
            assert limited["latest_context_tokens"] is None and limited["total"] == usage["total"]
    run_db(run, monkeypatch, timeout=30)


def test_run_models_round_trip_as_separate_facts(tmp_path, monkeypatch):
    async def run(pool):
        record_id = await _record(pool, model="reported-model", metadata={
            "model_choice": {"model": "requested-model"}, "model_reported": "reported-model"})
        async with _api(tmp_path, pool, client=False) as call:
            record = (await call("get", {"record_id": record_id}))["record"]
            listed = (await call("list", {"task_id": "task-one"}))["records"][0]
            for row in (record, listed):
                assert row["model_requested"] == "requested-model"
                assert row["model_reported"] == "reported-model"
    run_db(run, monkeypatch, timeout=30)


def test_mode_selection_round_trips_across_run_read_endpoints(tmp_path, monkeypatch):
    from looper.agents import model_modes
    from looper.agents.agent_settings import AgentType, Launch, load_agent_settings
    from looper.agents.claude_cli import ClaudeRunRecorder
    from looper.agents.projects import set_task_agents
    from looper.db import projects

    async def check(pool):
        project = await projects.create_project(name="Outside mode", pool=pool)
        await pool.execute("INSERT INTO tasks(id, project_id, requirement, status) VALUES('task-mode', $1, 'Test', 'running')",
                           project["id"])
        await model_modes.switch_mode("claude", acknowledge=True)
        await model_modes.update_mode("claude", strict=True)
        chosen = model_modes.CLAUDE["explorer"]
        await set_task_agents("task-mode", {"profiles": {"worker": chosen}})
        settings = await load_agent_settings(AgentType.WORKER, project["id"], "task-mode", static=True)
        recorder = ClaudeRunRecorder(agent_id="worker-mode", task_id="task-mode", command=[], cwd=".",
                                     input_text="sample", launch=Launch(settings, role=AgentType.WORKER, use_id="worker"))
        await recorder.start()
        async with _api(tmp_path, pool) as call:
            (listed,) = (await call("list", {"outside_mode": True}))["records"]
            detail = (await call("get", {"record_id": recorder.record_id}))["record"]
            (task_run,) = (await call("for_task", {"task_id": "task-mode"}))["runs"]
            for row in (listed, detail, task_run):
                assert row["mode_selection"] == {
                    "outside_mode": True, "mode_id": "claude", "use_id": "worker",
                    "assigned_profile_id": model_modes.CLAUDE["worker"], "chosen_profile_id": chosen,
                    "source": "operator", "runtime_differs": False, "provider_differs": False,
                }
        await recorder.end_left_open()

    run_db(check, monkeypatch)
