"""Task-level advisor & advice_check profile lifecycle, Planner initialization tool, v1 APIs, and guards on PostgreSQL.

Covers design sections 5.1-5.8, 6, 7, and 8.1:
- Planner tool ``looper_task_advisor_init`` read/write, compatibility filtering, and user-precedence refusal.
- Consult profile snapshotting on ``agent_spawns`` (advisor + advice_check) vs legacy NULL tasks.
- Unset plan finalization under ``UNSET_POLICY`` (``off``) and an explicit ``defaulted`` row, plus decline.
- Contract rejection of ``advise`` while ``pending`` or ``off`` (zero ``agent_spawns`` rows).
- Entry-point negative cases across tool, ``tasks.advisor_profile``, ``tasks.create``, ``tasks.agents``,
  ``looper_task_update``, import, ``open_consult``/``_ask``/``_judge``, checkpoints, and ``start_over``.
- Operator-only project default (``advisor_project_default.get/update``) and config export/import round-trip.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from looper import child_env
from tests.db_support import DSN, run_db, v1_api
from tests.fake_claude import fake_claude
from tests.test_advice import _request

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

_STAND_IN = r'''
import json, os, sys
turn = json.loads(sys.stdin.readline())["message"]["content"]
system = open(sys.argv[sys.argv.index("--system-prompt-file") + 1]).read()
judge = "You check a request" in system
model = sys.argv[sys.argv.index("--model") + 1]
canonical = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5", "fable": "claude-fable-5-2",
             "haiku": "claude-haiku-5-5"}.get(model, model)
with open(os.environ["ADVISOR_TP_SEEN"], "a") as seen:
    seen.write(json.dumps({"as": "judge" if judge else "advisor", "model": model, "argv": sys.argv[1:]}) + "\n")
def emit(event):
    print(json.dumps(event), flush=True)
emit({"type": "system", "subtype": "init", "session_id": "s", "model": canonical, "tools": [], "mcp_servers": []})
if judge:
    text, cost = json.dumps({"standalone": True, "leaks": [], "answerable": 0.9, "missing": []}), 0.001
else:
    text = json.dumps({
        "status": "answered",
        "answers": [{"question_id": "q1", "conclusion": "Use a bounded cache.", "basis": ["repeat"], "confidence": "med"}],
        "next_steps": [{"id": "s1", "action": "cache for 1s", "verify": "P99 < 50ms"}],
    })
    cost = 0.04
usage = {"input_tokens": 20, "output_tokens": 8, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
emit({"type": "assistant", "session_id": "s", "message": {"id": "m", "role": "assistant", "model": canonical,
      "content": [{"type": "text", "text": text}], "usage": usage}})
emit({"type": "result", "subtype": "success", "is_error": False, "result": text, "session_id": "s",
      "stop_reason": "end_turn", "total_cost_usd": cost, "usage": usage, "modelUsage": {canonical: {"costUSD": cost}}})
'''


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ADVISOR_TP_SEEN", str(tmp_path / "seen.jsonl"))
    monkeypatch.setattr(child_env, "_allowed", child_env._allowed | {"ADVISOR_TP_SEEN"})


def _seen(tmp_path: Path) -> list[dict[str, Any]]:
    path = tmp_path / "seen.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


async def _seed(pool: Any) -> None:
    from looper.agents.serve import seed_role_configs

    await seed_role_configs(pool)


async def _make_project(pool: Any, tmp_path: Path, *, name: str = "AdvProj", advisor: str | None = "on") -> dict[str, Any]:
    from looper.db import projects as db_projects

    execution = {"advisor": advisor} if advisor is not None else {}
    return await db_projects.create_project(name=name, work_dir=str(tmp_path), execution=execution, pool=pool)


async def _make_task(
    pool: Any, tmp_path: Path, project_id: str, *, advisor_profile_id: str | None = None, legacy: bool = False,
) -> str:
    from looper.agents import projects as service
    from looper.db import tasks as db_tasks

    if legacy:
        tid = "task-legacy-1"
        await db_tasks.create_task(
            task_id=tid, requirement="Legacy task", project_id=project_id, work_dir=str(tmp_path),
            status="running", pool=pool,
        )
        return tid
    data: dict[str, Any] = {"project_id": project_id, "requirement": "Run advisor task"}
    if advisor_profile_id is not None:
        data["advisor_profile_id"] = advisor_profile_id
    created = await service.create_task_core(data)
    return created["task_id"]


def _planner_ops(task_id: str) -> tuple[Any, str]:
    from looper.agents.ops.planner import PlannerOps

    ops = PlannerOps(SimpleNamespace(worker_pool=None), url="http://127.0.0.1:0")
    token = ops.issue(task_id)
    ops.begin_turn(token)
    return ops, f"Bearer {token}"


def test_planner_init_sets_profile_snapshots_consult_and_user_wins(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """8.1.1 & 8.1.2 & 5.5: Planner reads compatible list, writes ``planner``, consult snapshots and runs that
    profile; user override switches state to ``user``, blocks Planner overwrite with ``forbidden``, and applies
    only to the next consult (in-flight consult keeps its snapshot)."""
    from looper.agents import advisor
    from looper.db import agent_spawns, llm_records, tasks as db_tasks

    async def test(pool: Any) -> None:
        proj = await _make_project(pool, tmp_path, advisor="on")
        task_id = await _make_task(pool, tmp_path, proj["id"])
        row = await db_tasks.get_task(task_id)
        assert row["advisor_profile_state"] == "pending" and row["advisor_profile_id"] is None

        ops, header = _planner_ops(task_id)
        listed = [t["name"] for t in await ops.listing(header)]
        assert "looper_task_advisor_init" in listed

        # Read call returns compatible profiles, budgets, judge info, and suggested default.
        read_res = await ops.call(header, "looper_task_advisor_init", {})
        assert read_res["status"] == "ok", read_res
        payload = read_res["result"]
        names = {p["name"] for p in payload["profiles"]}
        assert "claude-code/opus" in names and "claude-code/fable-5-2" in names
        assert payload["empty_reason"] is None
        assert payload["limits"]["consult_budget_usd"] == 1.0
        assert payload["judge"]["name"] == "claude-code/sonnet-5-5"
        assert payload["suggested"]["name"] == "claude-code/fable-5-2" and payload["suggested"]["source"] == "builtin"

        # Write call initializes task to ``planner`` with claude-code/opus (distinct from built-in fable).
        write_res = await ops.call(
            header, "looper_task_advisor_init",
            {"profile_id": "claude-code/opus", "reason": "opus fits the per-consult budget"},
        )
        assert write_res["status"] == "ok", write_res
        assert write_res["result"]["state"] == "planner"
        assert write_res["result"]["profile_id"] == "agent-claude-code-opus"
        # Once initialized, tool is no longer listed.
        assert "looper_task_advisor_init" not in [t["name"] for t in await ops.listing(header)]

        # Open a consult: snapshots claude-code/opus on agent_spawns.profile_id.
        await pool.execute("INSERT INTO task_steps (id, task_id, step_index, step_key, instruction) "
                           "VALUES ('s1', $1, 0, 's1', 'Do work')", task_id)
        planner_rec = await llm_records.start_record(agent_id=f"planner-{task_id}", task_id=task_id)
        spawn1 = await advisor.open_consult(advisor.Brief(task_id, "s1", 1, advisor.Source.OPTIONAL, planner_rec),
                                            budget_usd=1.0)
        assert (await agent_spawns.get(spawn1))["profile_id"] == "agent-claude-code-opus"

        # User changes task advisor profile to claude-code/sonnet-5-5 WHILE spawn1 is in progress.
        async with v1_api(tmp_path, pool) as call:
            status, body = await call("tasks.advisor_profile", {
                "task_id": task_id, "profile_id": "claude-code/sonnet-5-5", "reason": "user prefers sonnet",
            })
        assert status == 200, body
        assert body["result"]["agents"]["advisor"]["state"] == "user"
        assert body["result"]["agents"]["advisor"]["profile"]["profile_id"] == "agent-claude-code-sonnet-5-5"

        # Planner attempt to overwrite user choice is refused with forbidden (user_pinned) and leaves row untouched.
        refused = await ops.call(
            header, "looper_task_advisor_init",
            {"profile_id": "claude-code/fable-5-2", "reason": "try overwrite"},
        )
        assert refused["status"] == "error" and refused["error"]["code"] == "forbidden"
        assert refused["error"]["details"]["reason"] == "user_pinned"
        assert (await db_tasks.get_task(task_id))["advisor_profile_id"] == "agent-claude-code-sonnet-5-5"
        assert (await db_tasks.get_task(task_id))["advisor_profile_state"] == "user"

        # In-flight consult spawn1 STILL runs the snapshotted opus profile!
        ended1 = await advisor.submit(spawn1, _request(), runtime_root=tmp_path / "rt",
                                      claude_bin=fake_claude(tmp_path / "claude", _STAND_IN))
        assert ended1.state.value == "answered"
        runs1 = _seen(tmp_path)
        assert runs1[0]["as"] == "judge" and runs1[0]["model"] == "claude-sonnet-5-5"
        assert runs1[1]["as"] == "advisor" and runs1[1]["model"] == "opus"

        # Next consult snapshots the user's sonnet profile!
        spawn2 = await advisor.open_consult(advisor.Brief(task_id, "s1", 2, advisor.Source.OPTIONAL, planner_rec),
                                            budget_usd=1.0)
        assert (await agent_spawns.get(spawn2))["profile_id"] == "agent-claude-code-sonnet-5-5"
        ended2 = await advisor.submit(spawn2, _request(), runtime_root=tmp_path / "rt",
                                      claude_bin=fake_claude(tmp_path / "claude", _STAND_IN))
        assert ended2.state.value == "answered"
        runs2 = _seen(tmp_path)[2:]
        assert runs2[1]["as"] == "advisor" and runs2[1]["model"] == "claude-sonnet-5-5"

    run_db(test, monkeypatch, setup=_seed)


def test_incompatible_profiles_excluded_and_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """8.1.3: Profiles failing no_tools, gateway_translated, price_blocks_cap, runtime_excludes_role, or
    project_allowed_profiles are omitted from read list and rejected on write without leaving ``pending``."""
    from looper.db import projects as db_projects, tasks as db_tasks

    async def test(pool: Any) -> None:
        proj = await _make_project(pool, tmp_path, advisor="on")
        task_id = await _make_task(pool, tmp_path, proj["id"])
        rt_claude = await pool.fetchval("SELECT id FROM agent_runtimes WHERE type = 'claude-code' LIMIT 1")
        rt_codex = await pool.fetchval("SELECT id FROM agent_runtimes WHERE type = 'codex' LIMIT 1")
        if rt_codex is None:
            rt_codex = "rt-codex-test"
            await pool.execute(
                "INSERT INTO agent_runtimes (id, name, type, capabilities) "
                "VALUES ($1, 'codex-test', 'codex', ARRAY['run', 'resident_session'])", rt_codex
            )
        # 1) Create an API-key provider with an unpriced model (triggers price_blocks_cap) + stored API key.
        await pool.execute(
            "INSERT INTO llm_providers (id, name, auth, vendor_type) VALUES ('prov-unpriced', 'Unpriced', 'api_key', 'custom')"
        )
        await pool.execute("INSERT INTO llm_provider_secrets (provider_id, api_key) VALUES ('prov-unpriced', 'sk-test')")
        await pool.execute(
            "INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url) "
            "VALUES ('prov-unpriced', 'anthropic-messages', 'https://api.example.test')"
        )
        await pool.execute(
            "INSERT INTO llm_models (id, provider_id, protocol, name) "
            "VALUES ('model-unpriced', 'prov-unpriced', 'anthropic-messages', 'unpriced-model')"
        )
        await pool.execute(
            "INSERT INTO agent_profiles (id, name, runtime_id, model_id) "
            "VALUES ('agent-unpriced', 'unpriced/adv', $1, 'model-unpriced')", rt_claude
        )
        # 2) Create a translated profile (claude-code + openai-chat protocol -> gateway_translated).
        await pool.execute(
            "INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url) "
            "VALUES ('prov-unpriced', 'openai-chat', 'https://api.example.test/v1')"
        )
        await pool.execute(
            "INSERT INTO llm_models (id, provider_id, protocol, name, input_usd_per_mtok, output_usd_per_mtok, "
            "cache_read_usd_per_mtok, cache_write_usd_per_mtok) "
            "VALUES ('model-trans', 'prov-unpriced', 'openai-chat', 'trans-model', 1, 2, 0.1, 0.2)"
        )
        await pool.execute(
            "INSERT INTO agent_profiles (id, name, runtime_id, model_id) "
            "VALUES ('agent-trans', 'trans/adv', $1, 'model-trans')", rt_claude
        )
        # 3) Create a profile whose runtime lacks NO_TOOLS (codex built-in runtime lacks no_tools).
        await pool.execute(
            "INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url) "
            "VALUES ('prov-unpriced', 'openai-responses', 'https://api.example.test/resp')"
        )
        await pool.execute(
            "INSERT INTO llm_models (id, provider_id, protocol, name, input_usd_per_mtok, output_usd_per_mtok, "
            "cache_read_usd_per_mtok, cache_write_usd_per_mtok) "
            "VALUES ('model-codex', 'prov-unpriced', 'openai-responses', 'codex-model', 1, 2, 0.1, 0.2)"
        )
        await pool.execute(
            "INSERT INTO agent_profiles (id, name, runtime_id, model_id) "
            "VALUES ('agent-codex-notools', 'codex/notools', $1, 'model-codex')", rt_codex
        )

        ops, header = _planner_ops(task_id)
        listed_ids = {p["profile_id"] for p in (await ops.call(header, "looper_task_advisor_init", {}))["result"]["profiles"]}
        assert "agent-unpriced" not in listed_ids
        assert "agent-trans" not in listed_ids
        assert "agent-codex-notools" not in listed_ids

        # Each incompatible profile is refused with typed reasons and task stays pending.
        r1 = await ops.call(header, "looper_task_advisor_init", {"profile_id": "agent-unpriced", "reason": "try"})
        assert r1["status"] == "error" and "price_blocks_cap" in r1["error"]["details"]["reasons"]

        r2 = await ops.call(header, "looper_task_advisor_init", {"profile_id": "agent-trans", "reason": "try"})
        assert r2["status"] == "error" and "gateway_translated" in r2["error"]["details"]["reasons"]

        r3 = await ops.call(header, "looper_task_advisor_init", {"profile_id": "agent-codex-notools", "reason": "try"})
        assert r3["status"] == "error" and "runtime_lacks_no_tools" in r3["error"]["details"]["reasons"]

        # Project allow-list restriction: only claude-code/opus allowed -> fable-5-2 gets not_allowed.
        await db_projects.set_allowed_profiles(proj["id"], ["agent-claude-code-opus"])
        r4 = await ops.call(header, "looper_task_advisor_init", {"profile_id": "agent-claude-code-fable-5-2", "reason": "try"})
        assert r4["status"] == "error" and r4["error"]["code"] == "forbidden"
        assert "not_allowed" in r4["error"]["details"]["reasons"]

        # Project allow-list containing only an incompatible profile -> empty compatible list with none_compatible.
        await db_projects.set_allowed_profiles(proj["id"], ["agent-codex-notools"])
        empty_read = await ops.call(header, "looper_task_advisor_init", {})
        assert empty_read["status"] == "ok"
        assert empty_read["result"]["profiles"] == [] and empty_read["result"]["empty_reason"] == "none_compatible"

        # Task stayed pending with NULL profile_id throughout all refusals.
        row = await db_tasks.get_task(task_id)
        assert row["advisor_profile_state"] == "pending" and row["advisor_profile_id"] is None

    run_db(test, monkeypatch, setup=_seed)


def test_unset_plan_finalization_both_policies_and_decline_and_advise_refusal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """8.1.4 & 8.1.5:
    - Saving a plan while ``pending`` finalizes via ``UNSET_POLICY`` (``off``). ``advise`` is then refused with
      ``advisor_off`` and no ``agent_spawns`` row. Flipping ``UNSET_POLICY`` back to ``DEFAULTED`` fails this check.
    - An explicit ``DEFAULTED`` policy still stores ``defaulted`` and resolves the visible default chain, for rows
      import can restore and rows already stored that way.
    - A rejected choice under the active policy stores ``off``/``incompatible``, skips checkpoints, blocks
      ``advise``, and writes a typed summary line without mislabeling skipped checkpoints.
    - Explicit ``profile_id: null`` decline moves to ``off``/``declined``.
    - ``advise`` while ``pending`` (``advisor_profile_unset``) is rejected with zero ``agent_spawns`` rows.
    """
    from looper.agents import advisor, advisor_profile
    from looper.agents.advisor_profile import AdvisorUnsetPolicy, finalize_unset_advisor_profile
    from looper.agents.ops import OpError
    from looper.agents.tiers.planner import PlannerAgent, PlanStep, TaskPlan
    from looper.agents.tiers.planner_protocol import ProtocolError, parse_plan
    from looper.db import tasks as db_tasks

    async def test(pool: Any) -> None:
        proj = await _make_project(pool, tmp_path, advisor="on")

        # 1) advise rejected while pending (advisor_profile_unset) + open_consult refused + zero agent_spawns rows.
        t_pend = await _make_task(pool, tmp_path, proj["id"])
        agent = PlannerAgent(task_id=t_pend, runtime_root=tmp_path)
        plan = TaskPlan("p1", "g1", "req", str(tmp_path), project_id=proj["id"])
        agent._plan = plan
        await agent._refresh_project(plan)
        assert agent._advisor_profile_state == "pending" and agent._advisor_init_pending is True
        checked = await agent._asking(plan, None, lambda text: parse_plan(text, advisor=True, advise=True))
        advise_reply = f"```json\n{json.dumps({'advise': {'advice_request': _request()}})}\n```"
        with pytest.raises(ProtocolError, match="advisor_profile_unset"):
            checked(advise_reply)
        with pytest.raises(OpError):
            await advisor.open_consult(advisor.Brief(t_pend, None, 1, advisor.Source.OPTIONAL), budget_usd=1.0)
        assert await pool.fetchval("SELECT count(*) FROM agent_spawns WHERE task_id = $1", t_pend) == 0

        # 2) Active policy (OFF) transitions pending -> off/not_chosen. advise is advisor_off and spawns nothing.
        #    This fails if UNSET_POLICY is flipped back to DEFAULTED.
        fin_off = await finalize_unset_advisor_profile(t_pend)
        assert fin_off is not None and fin_off["state"] == "off" and fin_off["code"] == "not_chosen"
        row_off = await db_tasks.get_task(t_pend)
        assert row_off["advisor_profile_state"] == "off" and row_off["advisor_profile_id"] is None
        await agent._refresh_project(plan)
        checked_saved = await agent._asking(plan, None, lambda text: parse_plan(text, advisor=True, advise=True))
        with pytest.raises(ProtocolError, match="advisor_off"):
            checked_saved(advise_reply)
        with pytest.raises(OpError) as exc_saved:
            await advisor.open_consult(advisor.Brief(t_pend, None, 1, advisor.Source.OPTIONAL), budget_usd=1.0)
        assert exc_saved.value.details and exc_saved.value.details.get("reason") == "advisor_off"
        assert await pool.fetchval("SELECT count(*) FROM agent_spawns WHERE task_id = $1", t_pend) == 0

        # Explicit DEFAULTED still stores defaulted and resolves the visible default chain (import / existing rows).
        t_def = await _make_task(pool, tmp_path, proj["id"])
        fin_b = await finalize_unset_advisor_profile(t_def, policy=AdvisorUnsetPolicy.DEFAULTED)
        assert fin_b is not None and fin_b["state"] == "defaulted" and fin_b["code"] == "not_chosen"
        row_b = await db_tasks.get_task(t_def)
        assert row_b["advisor_profile_state"] == "defaulted" and row_b["advisor_profile_id"] is None
        snap_adv, _ = await advisor_profile.snapshot_profiles_for_consult(t_def)
        assert snap_adv == "agent-claude-code-fable-5-2"

        # 3) A rejected choice under the active policy stores off/incompatible; checkpoints skip the advisor,
        #    advise is rejected with advisor_off, and the summary states off.
        t_off = await _make_task(pool, tmp_path, proj["id"])
        fin_a = await finalize_unset_advisor_profile(
            t_off, last_rejected=("bad-prof", ("price_blocks_cap",)),
        )
        assert fin_a is not None and fin_a["state"] == "off" and fin_a["code"] == "incompatible"
        agent_off = PlannerAgent(task_id=t_off, runtime_root=tmp_path)
        plan_off = TaskPlan("p2", "g2", "req", str(tmp_path), project_id=proj["id"],
                            status="executing",
                            steps=[PlanStep("s-crit", 0, "Critical work", key="s1", difficulty="critical")])
        agent_off._plan = plan_off
        await agent_off._refresh_project(plan_off)
        assert await agent_off._advice_offer(plan_off, plan_off.steps[0]) is None
        reached: list[str] = []

        async def _unexpected_checkpoint(plan_arg: Any, step_arg: Any) -> None:
            reached.append(step_arg.step_id)

        monkeypatch.setattr(agent_off, "_checkpoint", _unexpected_checkpoint)
        await agent_off._checkpoints(plan_off)
        assert reached == []
        assert await pool.fetchval("SELECT count(*) FROM agent_spawns WHERE task_id = $1", t_off) == 0
        checked_off = await agent_off._asking(plan_off, None, lambda text: parse_plan(text, advisor=True, advise=True))
        with pytest.raises(ProtocolError, match="advisor_off"):
            checked_off(advise_reply)
        with pytest.raises(OpError):
            await advisor.open_consult(advisor.Brief(t_off, None, 1, advisor.Source.OPTIONAL), budget_usd=1.0)
        summary = await agent_off._advisor_summary()
        assert "未启用顾问" in summary and "incompatible" in summary and "检查点请教未完成" not in summary

        # User selecting a profile on an off task enables advisor again (state -> user).
        async with v1_api(tmp_path, pool) as call:
            st, body = await call("tasks.advisor_profile", {"task_id": t_off, "profile_id": "claude-code/opus"})
        assert st == 200 and body["result"]["agents"]["advisor"]["state"] == "user"
        assert await agent_off._advice_offer(plan_off, plan_off.steps[0]) is not None

        # 4) Explicit decline (profile_id: null) via Planner tool moves pending -> off/declined.
        t_dec = await _make_task(pool, tmp_path, proj["id"])
        ops, header = _planner_ops(t_dec)
        dec_res = await ops.call(header, "looper_task_advisor_init", {"profile_id": None, "reason": "no compatible profile"})
        assert dec_res["status"] == "ok" and dec_res["result"]["state"] == "off"
        row_dec = await db_tasks.get_task(t_dec)
        assert (row_dec["advisor_profile_state"], row_dec["advisor_profile_code"]) == ("off", "declined")

    run_db(test, monkeypatch, setup=_seed)


def test_legacy_null_task_and_project_default_and_advice_check_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """8.1.6 & section 6 & project default:
    - Legacy NULL tasks keep built-in fable even when project default is set; agent_spawns.profile_id stays NULL.
    - Project default is operator-only, appears in Planner ``suggested``, and is used by ``defaulted`` tasks.
    - ``advice_check`` user override runs the overridden judge profile and snapshots ``judge_profile_id``.
    """
    from looper.agents import advisor, advisor_profile
    from looper.db import agent_spawns, llm_records

    async def test(pool: Any) -> None:
        proj = await _make_project(pool, tmp_path, advisor="on")
        legacy_id = await _make_task(pool, tmp_path, proj["id"], legacy=True)
        new_id = await _make_task(pool, tmp_path, proj["id"])

        # Operator sets project default to claude-code/opus; API client is refused (403).
        async with v1_api(tmp_path, pool) as call:
            st_client, _ = await call("advisor_project_default.update",
                                      {"project_id": proj["id"], "profile_id": "claude-code/opus"}, client=True)
            assert st_client == 403
            st_op, body_op = await call("advisor_project_default.update",
                                        {"project_id": proj["id"], "profile_id": "claude-code/opus"})
            assert st_op == 200 and body_op["result"]["advisor_default_profile_id"] == "agent-claude-code-opus"

            # Planner init read sees project default as ``suggested``.
            ops, header = _planner_ops(new_id)
            read_res = await ops.call(header, "looper_task_advisor_init", {})
            assert read_res["result"]["suggested"]["profile_id"] == "agent-claude-code-opus"
            assert read_res["result"]["suggested"]["source"] == "project"

            # Legacy NULL task ignores project default and keeps built-in fable + NULL agent_spawns.profile_id!
            await pool.execute("INSERT INTO task_steps (id, task_id, step_index, step_key, instruction) "
                               "VALUES ('s-leg', $1, 0, 's1', 'Work')", legacy_id)
            planner_rec = await llm_records.start_record(agent_id=f"planner-{legacy_id}", task_id=legacy_id)
            spawn_leg = await advisor.open_consult(advisor.Brief(legacy_id, "s-leg", 1, advisor.Source.OPTIONAL, planner_rec),
                                                   budget_usd=1.0)
            assert (await agent_spawns.get(spawn_leg))["profile_id"] is None
            assert (await agent_spawns.get(spawn_leg))["judge_profile_id"] is None
            ended = await advisor.submit(spawn_leg, _request(), runtime_root=tmp_path / "rt",
                                         claude_bin=fake_claude(tmp_path / "claude", _STAND_IN))
            assert ended.state.value == "answered"
            seen = _seen(tmp_path)
            assert seen[0]["as"] == "judge" and seen[0]["model"] == "claude-sonnet-5-5"
            assert seen[1]["as"] == "advisor" and seen[1]["model"] == "claude-fable-5-2"

            # A stored defaulted row (not the active unset policy) uses the project default (opus).
            await advisor_profile.finalize_unset_advisor_profile(new_id, policy=advisor_profile.AdvisorUnsetPolicy.DEFAULTED)
            st_j, body_j = await call("tasks.advisor_profile", {
                "task_id": new_id, "role": "advice_check", "profile_id": "claude-code/opus",
            })
            assert st_j == 200 and body_j["result"]["agents"]["advisor"]["advice_check"]["source"] == "user"
        await pool.execute("INSERT INTO task_steps (id, task_id, step_index, step_key, instruction) "
                           "VALUES ('s-new', $1, 0, 's1', 'Work')", new_id)
        planner_rec2 = await llm_records.start_record(agent_id=f"planner-{new_id}", task_id=new_id)
        spawn_new = await advisor.open_consult(advisor.Brief(new_id, "s-new", 1, advisor.Source.OPTIONAL, planner_rec2),
                                               budget_usd=1.0)
        sp_row = await agent_spawns.get(spawn_new)
        assert sp_row["profile_id"] == "agent-claude-code-opus"
        assert sp_row["judge_profile_id"] == "agent-claude-code-opus"
        ended2 = await advisor.submit(spawn_new, _request(), runtime_root=tmp_path / "rt",
                                      claude_bin=fake_claude(tmp_path / "claude", _STAND_IN))
        assert ended2.state.value == "answered"
        seen2 = _seen(tmp_path)[2:]
        assert seen2[0]["as"] == "judge" and seen2[0]["model"] == "opus"
        assert seen2[1]["as"] == "advisor" and seen2[1]["model"] == "opus"

    run_db(test, monkeypatch, setup=_seed)


def test_entry_point_refusals_advisor_off_import_and_start_over(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """8.1.7, 8.1.8, 8.1.9, 8.1.10, 5.6:
    - Advisor off: tool unlisted & forbidden, tasks.create with advisor_profile_id refused with zero rows,
      tasks.advisor_profile refused, agents_view omits ``advisor``.
    - tasks.agents & looper_task_update still reject ``profiles.advisor``.
    - tasks.advisor_profile rejects ``source=planner`` and non-advisor roles.
    - Import cannot fabricate ``planner`` unless exported state is ``planner`` and profile is compatible.
    - ``start_over`` preserves ``user`` and ``NULL``, resets ``planner``/``off``/``defaulted`` to ``pending``.
    """
    from looper.agents import advisor_profile, config_transfer, projects as service
    from looper.agents.advisor_profile import AdvisorProfileCaller, set_task_advisor_profile
    from looper.agents.ops import OpError, check_arguments
    from looper.agents.ops.tasks import TOOLS as TASK_TOOLS
    from looper.db import tasks as db_tasks

    async def test(pool: Any) -> None:
        proj_off = await _make_project(pool, tmp_path, name="OffProj", advisor="off")
        proj_on = await _make_project(pool, tmp_path, name="OnProj", advisor="on")

        # 8.1.9: tasks.create with advisor_profile_id while project advisor is off -> 400 and zero rows created.
        async with v1_api(tmp_path, pool) as call:
            st, _ = await call("tasks.create", {
                "project_id": proj_off["id"], "requirement": "Fail create",
                "advisor_profile_id": "claude-code/opus",
            })
            assert st == 400
            assert await pool.fetchval("SELECT count(*) FROM tasks WHERE project_id = $1", proj_off["id"]) == 0

            # Normal create in off project -> NULL state, no advisor key in agents_view, tool unlisted & forbidden.
            st_ok, created_off = await call("tasks.create", {"project_id": proj_off["id"], "requirement": "Off task"})
            assert st_ok == 200
            tid_off = created_off["result"]["task_id"]
            assert (await db_tasks.get_task(tid_off))["advisor_profile_state"] is None
            assert "advisor" not in await service.agents_view(await db_tasks.get_task(tid_off))

            # Direct tasks.advisor_profile call when project advisor is off -> refused (400).
            st_adv_off, _ = await call("tasks.advisor_profile", {"task_id": tid_off, "profile_id": "claude-code/opus"})
            assert st_adv_off == 400
            assert (await db_tasks.get_task(tid_off))["advisor_profile_state"] is None

            ops_off, hdr_off = _planner_ops(tid_off)
            assert "looper_task_advisor_init" not in [t["name"] for t in await ops_off.listing(hdr_off)]
            assert (await ops_off.call(hdr_off, "looper_task_advisor_init", {}))["error"]["code"] == "forbidden"

            # Task created pending while advisor is on, then project turns advisor off -> tool unlisted & forbidden.
            proj_flip = await _make_project(pool, tmp_path, name="FlipProj", advisor="on")
            tid_flip = await _make_task(pool, tmp_path, proj_flip["id"])
            assert (await db_tasks.get_task(tid_flip))["advisor_profile_state"] == "pending"
            await pool.execute("UPDATE projects SET advisor = 'off' WHERE id = $1", proj_flip["id"])
            ops_flip, hdr_flip = _planner_ops(tid_flip)
            assert "looper_task_advisor_init" not in [t["name"] for t in await ops_flip.listing(hdr_flip)]
            assert (await ops_flip.call(hdr_flip, "looper_task_advisor_init", {}))["error"]["code"] == "forbidden"

            # Create with user choice in on project -> state 'user', tool unlisted.
            st_u, created_u = await call("tasks.create", {
                "project_id": proj_on["id"], "requirement": "User task", "advisor_profile_id": "claude-code/opus",
            })
            assert st_u == 200
            tid_u = created_u["result"]["task_id"]
            assert (await db_tasks.get_task(tid_u))["advisor_profile_state"] == "user"
            ops_u, hdr_u = _planner_ops(tid_u)
            assert "looper_task_advisor_init" not in [t["name"] for t in await ops_u.listing(hdr_u)]

            # 8.1.8: tasks.agents & looper_task_update reject profiles.advisor; tasks.advisor_profile rejects
            # source="planner" and role="worker".
            assert (await call("tasks.agents", {"task_id": tid_u, "profiles": {"advisor": "claude-code/opus"}}))[0] == 400
            assert (await call("tasks.advisor_profile", {
                "task_id": tid_u, "profile_id": "claude-code/opus", "source": "planner",
            }))[0] == 400
            assert (await call("tasks.advisor_profile", {
                "task_id": tid_u, "role": "worker", "profile_id": "claude-code/opus",
            }))[0] == 400

        # Manager tool looper_task_update rejects profiles.advisor as well.
        update_tool = next(t for t in TASK_TOOLS if t.name == "looper_task_update")
        with pytest.raises(OpError):
            check_arguments(update_tool.schema, {"task_id": tid_u, "profiles": {"advisor": "claude-code/opus"}})

        # 8.1.10: Import cannot write planner unless exported_state == 'planner' AND profile is compatible.
        tid_imp = await _make_task(pool, tmp_path, proj_on["id"])
        with pytest.raises(OpError):
            await set_task_advisor_profile(
                tid_imp, caller=AdvisorProfileCaller.IMPORT, profile_id="claude-code/opus", exported_state="user_fake",
            )
        # Compatible planner export is preserved.
        res_imp = await set_task_advisor_profile(
            tid_imp, caller=AdvisorProfileCaller.IMPORT, profile_id="claude-code/opus", exported_state="planner",
            reason="from export",
        )
        assert res_imp["state"] == "planner" and res_imp["profile_id"] == "agent-claude-code-opus"
        # An exported defaulted row is restored as defaulted. The active unset policy does not write this state.
        tid_imp_def = await _make_task(pool, tmp_path, proj_on["id"])
        res_def = await set_task_advisor_profile(
            tid_imp_def, caller=AdvisorProfileCaller.IMPORT, profile_id=None, exported_state="defaulted",
            exported_code="not_chosen", reason="from export",
        )
        assert res_def["state"] == "defaulted" and res_def["code"] == "not_chosen"
        assert (await db_tasks.get_task(tid_imp_def))["advisor_profile_state"] == "defaulted"
        # Incompatible profile with exported_state == 'planner' is refused.
        await pool.execute(
            "INSERT INTO llm_providers (id, name, auth, vendor_type) VALUES ('p-bad', 'Bad', 'api_key', 'custom')"
        )
        await pool.execute("INSERT INTO llm_provider_secrets (provider_id, api_key) VALUES ('p-bad', 'sk-x')")
        await pool.execute(
            "INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url) "
            "VALUES ('p-bad', 'anthropic-messages', 'https://api.example.test')"
        )
        await pool.execute(
            "INSERT INTO llm_models (id, provider_id, protocol, name) "
            "VALUES ('model-bad-imp', 'p-bad', 'anthropic-messages', 'bad-imp')"
        )
        rt_claude = await pool.fetchval("SELECT id FROM agent_runtimes WHERE type = 'claude-code' LIMIT 1")
        await pool.execute(
            "INSERT INTO agent_profiles (id, name, runtime_id, model_id) "
            "VALUES ('agent-bad-imp', 'bad/imp', $1, 'model-bad-imp')", rt_claude
        )
        with pytest.raises(OpError):
            await set_task_advisor_profile(
                tid_imp, caller=AdvisorProfileCaller.IMPORT, profile_id="agent-bad-imp", exported_state="planner",
            )

        # 5.6 start_over: user & NULL stay; planner, off, defaulted reset to pending.
        tid_legacy = await _make_task(pool, tmp_path, proj_on["id"], legacy=True)
        tid_plan = await _make_task(pool, tmp_path, proj_on["id"])
        tid_off_s = await _make_task(pool, tmp_path, proj_on["id"])
        tid_def_s = await _make_task(pool, tmp_path, proj_on["id"])
        ops_p, hdr_p = _planner_ops(tid_plan)
        await ops_p.call(hdr_p, "looper_task_advisor_init", {"profile_id": "claude-code/opus", "reason": "ok"})
        ops_o, hdr_o = _planner_ops(tid_off_s)
        await ops_o.call(hdr_o, "looper_task_advisor_init", {"profile_id": None, "reason": "skip"})
        await advisor_profile.finalize_unset_advisor_profile(
            tid_def_s, policy=advisor_profile.AdvisorUnsetPolicy.DEFAULTED,
        )
        for tid in (tid_u, tid_legacy, tid_plan, tid_off_s, tid_def_s):
            await pool.execute("UPDATE tasks SET status = 'stopped' WHERE id = $1", tid)
            assert await db_tasks.reset_task_for_restart(tid, keep_steps=False, expected_status="stopped", notify=False)
        assert (await db_tasks.get_task(tid_u))["advisor_profile_state"] == "user"
        assert (await db_tasks.get_task(tid_u))["advisor_profile_id"] == "agent-claude-code-opus"
        assert (await db_tasks.get_task(tid_legacy))["advisor_profile_state"] is None
        for tid in (tid_plan, tid_off_s, tid_def_s):
            r = await db_tasks.get_task(tid)
            assert (r["advisor_profile_state"], r["advisor_profile_id"], r["advisor_profile_code"]) == ("pending", None, None)

        # Config transfer round-trip of project advisor_default_profile (omitted when NULL, exported when set).
        async with pool.acquire() as conn:
            chunks = [c async for c in config_transfer.export_chunks(conn, include_projects=True, include_secrets=False)]
        exported = json.loads("".join(chunks))
        on_entry = next(p for p in exported["projects"] if p["name"] == "OnProj")
        assert "advisor_default_profile" not in on_entry["execution"]
        await pool.execute("UPDATE projects SET advisor_default_profile_id = 'agent-claude-code-opus' WHERE id = $1",
                           proj_on["id"])
        async with pool.acquire() as conn:
            chunks2 = [c async for c in config_transfer.export_chunks(conn, include_projects=True, include_secrets=False)]
        exported2 = json.loads("".join(chunks2))
        on_entry2 = next(p for p in exported2["projects"] if p["name"] == "OnProj")
        assert on_entry2["execution"]["advisor_default_profile"] == "claude-code/opus"
        await pool.execute("UPDATE projects SET advisor_default_profile_id = NULL WHERE id = $1", proj_on["id"])
        async with pool.acquire() as conn:
            await config_transfer.run_import(conn, exported2, apply=True)
        restored = await pool.fetchval("SELECT advisor_default_profile_id FROM projects WHERE id = $1", proj_on["id"])
        assert restored == "agent-claude-code-opus"

    run_db(test, monkeypatch, setup=_seed)


def test_all_task_creation_entry_points_initialize_advisor_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Blocker 1: projects.create_task_core, Scheduler._create_task, and TaskRouter._handle_task_request
    all initialize advisor_profile_state identically (pending when advisor=on, NULL when advisor=off),
    so new tasks from every entry point expose looper_task_advisor_init to the Planner."""
    from datetime import datetime, timezone

    from looper.agents import projects as service
    from looper.agents.message import MessageEnvelope, MessageType, TASK_ROUTER_ADDRESS
    from looper.agents.scheduler import Firing, Scheduler, Trigger
    from looper.agents.tiers.task import TaskRouter
    from looper.db import schedules as db_schedules, tasks as db_tasks

    async def test(pool: Any) -> None:
        proj_on = await _make_project(pool, tmp_path, name="AllEntryOn", advisor="on")
        proj_off = await _make_project(pool, tmp_path, name="AllEntryOff", advisor="off")

        # 1) projects.create_task_core
        t_proj_on = (await service.create_task_core({"project_id": proj_on["id"], "requirement": "Core on"}))["task_id"]
        t_proj_off = (await service.create_task_core({"project_id": proj_off["id"], "requirement": "Core off"}))["task_id"]
        assert (await db_tasks.get_task(t_proj_on))["advisor_profile_state"] == "pending"
        assert (await db_tasks.get_task(t_proj_off))["advisor_profile_state"] is None

        # 2) Scheduler._create_task
        sched_fields = {
            "name": "Daily", "cron": "0 9 * * *", "timezone": "UTC",
            "requirement": "Run scheduled job", "work_dir": str(tmp_path),
            "enabled": True, "overlap": "skip", "notify": "never",
            "kind": "agent", "manager_id": "manager",
        }
        sid_on = await db_schedules.create_schedule(pool, project_id=proj_on["id"], fields=sched_fields, profiles={})
        sid_off = await db_schedules.create_schedule(pool, project_id=proj_off["id"], fields=sched_fields, profiles={})
        scheduler = Scheduler(bus=SimpleNamespace(), runtime_root=tmp_path)
        now = datetime.now(timezone.utc)
        firing = Firing(Trigger.MANUAL, now)
        async with pool.acquire() as conn, conn.transaction():
            sched_on = await db_schedules.get_schedule(sid_on, pool=conn)
            sched_off = await db_schedules.get_schedule(sid_off, pool=conn)
            t_sched_on, _ = await scheduler._create_task(conn, sched_on, firing, run_id=None, gate_output=None, carried=[])
            t_sched_off, _ = await scheduler._create_task(conn, sched_off, firing, run_id=None, gate_output=None, carried=[])
        assert t_sched_on and (await db_tasks.get_task(t_sched_on))["advisor_profile_state"] == "pending"
        assert t_sched_off and (await db_tasks.get_task(t_sched_off))["advisor_profile_state"] is None

        # 3) TaskRouter._handle_task_request
        router = TaskRouter(runtime_root=tmp_path)
        env_on = MessageEnvelope.create(
            source="manager", target=TASK_ROUTER_ADDRESS, message_type=MessageType.TASK_REQUEST,
            payload={"task_id": "task-router-on", "project_id": proj_on["id"],
                     "requirement": "Bus on", "work_dir": str(tmp_path)},
        )
        env_off = MessageEnvelope.create(
            source="manager", target=TASK_ROUTER_ADDRESS, message_type=MessageType.TASK_REQUEST,
            payload={"task_id": "task-router-off", "project_id": proj_off["id"],
                     "requirement": "Bus off", "work_dir": str(tmp_path)},
        )
        await router._handle_task_request(env_on)
        await router._handle_task_request(env_off)
        assert (await db_tasks.get_task("task-router-on"))["advisor_profile_state"] == "pending"
        assert (await db_tasks.get_task("task-router-off"))["advisor_profile_state"] is None

        # Planner gets looper_task_advisor_init on every advisor-on entry point, never on advisor-off.
        for tid in (t_proj_on, t_sched_on, "task-router-on"):
            ops, hdr = _planner_ops(tid)
            assert "looper_task_advisor_init" in [t["name"] for t in await ops.listing(hdr)]
        for tid in (t_proj_off, t_sched_off, "task-router-off"):
            ops, hdr = _planner_ops(tid)
            assert "looper_task_advisor_init" not in [t["name"] for t in await ops.listing(hdr)]

    run_db(test, monkeypatch, setup=_seed)


def test_defaulted_resolution_preserves_failure_and_never_starts_wrong_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Blocker 2:
    - An unresolvable or incompatible project default does NOT fall through to the role/built-in layer.
    - A role/built-in static resolution error keeps its error instead of snapshotting a fallback ID (e.g. opus).
    - task_advisor_view surfaces typed incompatibility/error details on the task page.
    - open_consult refuses with typed OpError and never starts a different model."""
    from looper.agents import advisor, advisor_profile
    from looper.agents.agent_settings import AgentSettings, AgentType, Layer
    from looper.agents.ops import OpError
    from looper.agents.profile_registry import builtin_resolved_profile
    from looper.db import projects as db_projects, tasks as db_tasks

    async def test(pool: Any) -> None:
        proj = await _make_project(pool, tmp_path, name="DefFailProj", advisor="on")
        task_id = await _make_task(pool, tmp_path, proj["id"])
        await advisor_profile.finalize_unset_advisor_profile(task_id, policy=advisor_profile.AdvisorUnsetPolicy.DEFAULTED)

        # Case A1: Project default points to an unresolvable/missing profile -> must NOT fall through to role/built-in!
        default_missing = await advisor_profile.resolve_default_advisor(
            {**proj, "advisor_default_profile_id": "agent-deleted-default"},
        )
        assert default_missing["source"] == "project"
        assert default_missing["profile_id"] is None
        assert default_missing["error"] and "agent-deleted-default" in default_missing["error"]
        assert "unknown_profile" in default_missing["reasons"]

        # Case A2: Project default points to a real DB profile whose provider later became disabled / unpriced ->
        # must NOT fall through to built-in fable and must surface typed incompatibility on task page & open_consult!
        rt_claude = await pool.fetchval("SELECT id FROM agent_runtimes WHERE type = 'claude-code' LIMIT 1")
        await pool.execute(
            "INSERT INTO llm_providers (id, name, auth, vendor_type, enabled) "
            "VALUES ('prov-def-bad', 'DefBad', 'api_key', 'custom', false)"
        )
        await pool.execute(
            "INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url) "
            "VALUES ('prov-def-bad', 'anthropic-messages', 'https://api.example.test')"
        )
        await pool.execute(
            "INSERT INTO llm_models (id, provider_id, protocol, name) "
            "VALUES ('model-def-bad', 'prov-def-bad', 'anthropic-messages', 'def-bad-model')"
        )
        await pool.execute(
            "INSERT INTO agent_profiles (id, name, runtime_id, model_id) "
            "VALUES ('agent-def-bad', 'def/bad', $1, 'model-def-bad')", rt_claude
        )
        await pool.execute(
            "UPDATE projects SET advisor_default_profile_id = 'agent-def-bad' WHERE id = $1", proj["id"],
        )
        proj_row = await db_projects.get_project(proj["id"])
        default_a = await advisor_profile.resolve_default_advisor(proj_row)
        assert default_a["source"] == "project"
        assert default_a["profile_id"] is None
        assert default_a["error"] and "def/bad" in default_a["error"]
        assert "provider_disabled" in default_a["reasons"]

        view_a = await advisor_profile.task_advisor_view(await db_tasks.get_task(task_id), proj_row)
        assert view_a["source"] == "project"
        assert view_a["error"] and "provider_disabled" in view_a["reasons"]
        assert view_a["default_error"] and "provider_disabled" in view_a["default_reasons"]

        with pytest.raises(OpError) as exc_a:
            await advisor.open_consult(advisor.Brief(task_id, None, 1, advisor.Source.OPTIONAL), budget_usd=1.0)
        assert exc_a.value.details and exc_a.value.details.get("source") == "project"
        assert await pool.fetchval("SELECT count(*) FROM agent_spawns WHERE task_id = $1", task_id) == 0

        # Case B: Project default is cleared; built-in fable-5-2 is deleted -> must keep error and NOT snapshot/start opus!
        await pool.execute("UPDATE projects SET advisor_default_profile_id = NULL WHERE id = $1", proj["id"])
        await pool.execute("DELETE FROM agent_profiles WHERE id = 'agent-claude-code-fable-5-2'")
        proj_row_b = await db_projects.get_project(proj["id"])
        default_b = await advisor_profile.resolve_default_advisor(proj_row_b)
        assert default_b["source"] == "builtin"
        assert default_b["profile_id"] is None
        assert default_b["error"] and "missing" in default_b["error"]
        assert default_b["reasons"]

        view_b = await advisor_profile.task_advisor_view(await db_tasks.get_task(task_id), proj_row_b)
        assert view_b["error"] and "missing" in view_b["error"]
        assert view_b["default_error"] and view_b["default_reasons"]

        with pytest.raises(OpError) as exc_b:
            await advisor.open_consult(advisor.Brief(task_id, None, 1, advisor.Source.OPTIONAL), budget_usd=1.0)
        assert exc_b.value.details and exc_b.value.details.get("source") == "builtin"
        assert await pool.fetchval("SELECT count(*) FROM agent_spawns WHERE task_id = $1", task_id) == 0

        # Case C: Static settings error returning builtin_resolved_profile() (opus) -> must NOT snapshot or launch opus!
        async def _broken_settings(role: Any, **kwargs: Any) -> AgentSettings:
            return AgentSettings(
                profile=builtin_resolved_profile(),
                profile_source=Layer.ROLE,
                error="cannot read the agent settings (RuntimeError)",
            )

        monkeypatch.setattr(advisor_profile, "load_agent_settings", _broken_settings)
        default_c = await advisor_profile.resolve_default_advisor(proj_row_b)
        assert default_c["profile_id"] is None and default_c["profile"] is None
        assert default_c["error"] and "cannot read the agent settings" in default_c["error"]
        with pytest.raises(OpError):
            await advisor.open_consult(advisor.Brief(task_id, None, 1, advisor.Source.OPTIONAL), budget_usd=1.0)
        assert _seen(tmp_path) == []

    run_db(test, monkeypatch, setup=_seed)


def test_legacy_open_consult_second_turn_survives_task_state_change(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Blocker 3: A pre-upgrade consult already opened with NULL snapshot stays on its original
    resolution path across a second turn even if the task later changes advisor state (e.g. to off/pending),
    while opening a NEW consult is still refused in off/pending."""
    from looper.agents import advisor
    from looper.agents.ops import OpError
    from looper.db import agent_spawns, llm_records

    two_turn_stand_in = r'''
import json, os, sys
turn = json.loads(sys.stdin.readline())["message"]["content"]
system = open(sys.argv[sys.argv.index("--system-prompt-file") + 1]).read()
judge = "You check a request" in system
model = sys.argv[sys.argv.index("--model") + 1]
canonical = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5", "fable": "claude-fable-5-2"}.get(model, model)
with open(os.environ["ADVISOR_TP_SEEN"], "a") as seen:
    seen.write(json.dumps({"as": "judge" if judge else "advisor", "model": model}) + "\n")
def emit(event):
    print(json.dumps(event), flush=True)
emit({"type": "system", "subtype": "init", "session_id": "s", "model": canonical, "tools": [], "mcp_servers": []})
if judge:
    text, cost = json.dumps({"standalone": True, "leaks": [], "answerable": 0.9, "missing": []}), 0.001
else:
    counter = os.environ["ADVISOR_TP_SEEN"] + ".n"
    n = int(open(counter).read()) if os.path.exists(counter) else 0
    open(counter, "w").write(str(n + 1))
    if n == 0:
        text = json.dumps({"status": "needs_info", "answers": [],
                           "needs_info": [{"id": "n1", "question": "What is the hit rate?", "why": "sizing"}]})
    else:
        text = json.dumps({
            "status": "answered",
            "answers": [{"question_id": "q1", "conclusion": "Second turn succeeded.", "basis": ["data"], "confidence": "high"}],
            "next_steps": [{"id": "s1", "action": "deploy", "verify": "ok"}],
        })
    cost = 0.04
usage = {"input_tokens": 20, "output_tokens": 8, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
emit({"type": "assistant", "session_id": "s", "message": {"id": "m", "role": "assistant", "model": canonical,
      "content": [{"type": "text", "text": text}], "usage": usage}})
emit({"type": "result", "subtype": "success", "is_error": False, "result": text, "session_id": "s",
      "stop_reason": "end_turn", "total_cost_usd": cost, "usage": usage, "modelUsage": {canonical: {"costUSD": cost}}})
'''

    async def test(pool: Any) -> None:
        proj = await _make_project(pool, tmp_path, name="LegacyTurnProj", advisor="on")
        legacy_id = await _make_task(pool, tmp_path, proj["id"], legacy=True)
        await pool.execute("INSERT INTO task_steps (id, task_id, step_index, step_key, instruction) "
                           "VALUES ('s-leg2', $1, 0, 's1', 'Work')", legacy_id)
        planner_rec = await llm_records.start_record(agent_id=f"planner-{legacy_id}", task_id=legacy_id)
        spawn = await advisor.open_consult(
            advisor.Brief(legacy_id, "s-leg2", 1, advisor.Source.OPTIONAL, planner_rec), budget_usd=1.0,
        )
        assert (await agent_spawns.get(spawn))["profile_id"] is None

        claude_bin = fake_claude(tmp_path / "claude-2turn", two_turn_stand_in)
        r1 = await advisor.submit(spawn, _request(), runtime_root=tmp_path / "rt", claude_bin=claude_bin)
        assert r1.state.value == "needs_info"

        # Task's advisor state changes AFTER consult opened (to off, and even pending):
        await pool.execute(
            "UPDATE tasks SET advisor_profile_state = 'off', advisor_profile_id = NULL, "
            "advisor_profile_code = 'declined' WHERE id = $1", legacy_id,
        )

        # Second turn on the ALREADY-OPEN legacy consult MUST succeed on its original resolution path (fable-5-2)!
        r2 = await advisor.submit(spawn, _request(), runtime_root=tmp_path / "rt", claude_bin=claude_bin)
        assert r2.state.value == "answered", r2
        adv_runs = [item for item in _seen(tmp_path) if item["as"] == "advisor"]
        assert len(adv_runs) == 2 and all(r["model"] == "claude-fable-5-2" for r in adv_runs)

        # A NEW consult opened now while the task is off MUST be refused!
        with pytest.raises(OpError):
            await advisor.open_consult(
                advisor.Brief(legacy_id, "s-leg2", 2, advisor.Source.OPTIONAL, planner_rec), budget_usd=1.0,
            )

    run_db(test, monkeypatch, setup=_seed)


def test_config_import_validates_project_advisor_default_compatibility(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Blocker 4: config_transfer project advisor_default_profile import enforces the same compatibility
    checks as advisor_project_default.update, skipping incompatible defaults without writing them."""
    from looper.agents import config_transfer

    async def test(pool: Any) -> None:
        proj = await _make_project(pool, tmp_path, name="ImportCompatProj", advisor="on")
        rt_claude = await pool.fetchval("SELECT id FROM agent_runtimes WHERE type = 'claude-code' LIMIT 1")
        # Create an incompatible unpriced API-key profile (fails price_blocks_cap).
        await pool.execute(
            "INSERT INTO llm_providers (id, name, auth, vendor_type) "
            "VALUES ('prov-imp-bad', 'ImpBad', 'api_key', 'custom')"
        )
        await pool.execute("INSERT INTO llm_provider_secrets (provider_id, api_key) VALUES ('prov-imp-bad', 'sk-imp')")
        await pool.execute(
            "INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url) "
            "VALUES ('prov-imp-bad', 'anthropic-messages', 'https://api.example.test')"
        )
        await pool.execute(
            "INSERT INTO llm_models (id, provider_id, protocol, name) "
            "VALUES ('model-imp-bad', 'prov-imp-bad', 'anthropic-messages', 'imp-bad-model')"
        )
        await pool.execute(
            "INSERT INTO agent_profiles (id, name, runtime_id, model_id) "
            "VALUES ('agent-imp-bad', 'imp/bad-unpriced', $1, 'model-imp-bad')", rt_claude
        )

        # Operator API rejects it.
        async with v1_api(tmp_path, pool) as call:
            st, _ = await call("advisor_project_default.update", {
                "project_id": proj["id"], "profile_id": "imp/bad-unpriced",
            })
            assert st == 400

        # Config import with the same incompatible profile as advisor_default_profile must ALSO reject/skip it!
        async with pool.acquire() as conn:
            chunks = [c async for c in config_transfer.export_chunks(conn, include_projects=True, include_secrets=False)]
        exported = json.loads("".join(chunks))
        target_proj = next(p for p in exported["projects"] if p["name"] == "ImportCompatProj")
        target_proj["execution"]["advisor_default_profile"] = "imp/bad-unpriced"

        async with pool.acquire() as conn:
            preview = await config_transfer.run_import(conn, exported, apply=False)
            applied = await config_transfer.run_import(conn, exported, apply=True)
        skipped_preview = [e for e in preview.changes if e.section == "projects" and e.key == "ImportCompatProj"]
        assert skipped_preview and skipped_preview[0].action is config_transfer.Action.SKIPPED
        assert "price_blocks_cap" in (skipped_preview[0].reason or "")
        skipped_apply = [e for e in applied.changes if e.section == "projects" and e.key == "ImportCompatProj"]
        assert skipped_apply and skipped_apply[0].action is config_transfer.Action.SKIPPED
        stored = await pool.fetchval("SELECT advisor_default_profile_id FROM projects WHERE id = $1", proj["id"])
        assert stored is None

    run_db(test, monkeypatch, setup=_seed)


def test_plan_save_failure_rolls_back_advisor_finalization_for_recovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Blocker 5: Planner's unset advisor finalization and plan save commit atomically as ONE transaction.
    If saving the plan fails, advisor_profile_state remains 'pending' so a restarted Planner still gets
    looper_task_advisor_init; once save succeeds, both plan and finalized state persist together."""
    from looper.agents import advisor, advisor_profile
    from looper.agents.message import MessageEnvelope, MessageType
    from looper.agents.ops import OpError
    from looper.agents.tiers.planner import PlannerAgent, TaskPlan
    from looper.agents.tiers.planner_protocol import PlanReply, ProtocolError, StepSpec, parse_plan
    from looper.db import plans as db_plans, tasks as db_tasks

    async def test(pool: Any) -> None:
        proj = await _make_project(pool, tmp_path, name="AtomicPlanProj", advisor="on")
        task_id = await _make_task(pool, tmp_path, proj["id"])
        assert (await db_tasks.get_task(task_id))["advisor_profile_state"] == "pending"

        dispatched: list[str] = []
        published: list[MessageEnvelope] = []

        async def _record_dispatch(p: TaskPlan) -> None:
            dispatched.append(p.plan_id)

        async def _record_publish(env_msg: MessageEnvelope) -> None:
            published.append(env_msg)

        async def _noop_async(*args: Any, **kwargs: Any) -> None:
            return None

        agent = PlannerAgent(task_id=task_id, runtime_root=tmp_path)
        agent._bus = SimpleNamespace(publish=_record_publish)
        monkeypatch.setattr(agent, "_dispatch_ready", _record_dispatch)
        monkeypatch.setattr(agent, "_report_progress", _noop_async)
        plan = TaskPlan("plan-1", "goal-1", "req", str(tmp_path), project_id=proj["id"])
        agent._plan = plan
        await agent._refresh_project(plan)
        reply = PlanReply(steps=(StepSpec(id="s1", instruction="Write output", depends_on=(), review=False,
                                          acceptance_criteria=("output exists",)),))
        env = MessageEnvelope.create(source="router", target=agent.agent_address, message_type=MessageType.TASK_REQUEST, payload={})

        # 1) Plan write fails -> NO plan saved, NO TASK_ACCEPTED, NO dispatch, AND advisor_profile_state stays 'pending'!
        orig_write = db_plans.write

        async def _failing_write(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("simulated plan write failure")

        empty_changes = SimpleNamespace(empty=True)
        monkeypatch.setattr(db_plans, "write", _failing_write)
        await agent._planned(plan, reply, empty_changes, env)
        assert await db_plans.load(task_id) is None
        assert (await db_tasks.get_task(task_id))["advisor_profile_state"] == "pending"
        assert not dispatched
        assert not any(msg.message_type is MessageType.TASK_ACCEPTED for msg in published)

        # Restarted Planner still sees looper_task_advisor_init!
        ops, hdr = _planner_ops(task_id)
        assert "looper_task_advisor_init" in [t["name"] for t in await ops.listing(hdr)]

        # 2a) Direct atomic transaction check: if after_write raises, db_plans.save rolls back the plan write too.
        monkeypatch.setattr(db_plans, "write", orig_write)
        orig_finalize = advisor_profile.finalize_unset_advisor_profile

        async def _failing_finalize(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("simulated finalize failure")

        with pytest.raises(RuntimeError, match="simulated finalize failure"):
            await db_plans.save(
                task_id,
                plan=TaskPlan("plan-tx", "goal-1", "req", str(tmp_path), project_id=proj["id"], status="executing").row(),
                steps=[{"id": "step-tx", "index": 0, "instruction": "Write output", "status": "pending"}],
                after_write=_failing_finalize,
            )
        assert await db_plans.load(task_id) is None
        assert (await db_tasks.get_task(task_id))["advisor_profile_state"] == "pending"

        # 2b) Through _planned: finalize fails -> executing plan/steps roll back, planning fails cleanly without
        #     TASK_ACCEPTED or dispatch, and advisor_profile_state remains 'pending' for retry.
        monkeypatch.setattr(advisor_profile, "finalize_unset_advisor_profile", _failing_finalize)
        plan2 = TaskPlan("plan-2", "goal-1", "req", str(tmp_path), project_id=proj["id"])
        agent._plan = plan2
        await agent._planned(plan2, reply, empty_changes, env)
        loaded2 = await db_plans.load(task_id)
        assert loaded2 is None or (loaded2["plan"]["status"] == "failed" and loaded2["steps"] == [])
        assert (await db_tasks.get_task(task_id))["advisor_profile_state"] == "pending"
        assert not dispatched
        assert not any(msg.message_type is MessageType.TASK_ACCEPTED for msg in published)

        # 3) Recovery: when both succeed, BOTH plan and off advisor state commit together.
        #    advise is refused with advisor_off and no agent_spawns row.
        monkeypatch.setattr(advisor_profile, "finalize_unset_advisor_profile", orig_finalize)
        plan3 = TaskPlan("plan-3", "goal-1", "req", str(tmp_path), project_id=proj["id"])
        agent._plan = plan3
        await agent._planned(plan3, reply, empty_changes, env)
        assert dispatched == ["plan-3"]
        assert any(msg.message_type is MessageType.TASK_ACCEPTED for msg in published)
        loaded = await db_plans.load(task_id)
        assert loaded is not None and loaded["plan"]["plan_id"] == "plan-3"
        row = await db_tasks.get_task(task_id)
        assert (row["advisor_profile_state"], row["advisor_profile_code"]) == ("off", "not_chosen")
        checked = await agent._asking(plan3, None, lambda text: parse_plan(text, advisor=True, advise=True))
        advise_reply = f"```json\n{json.dumps({'advise': {'advice_request': _request()}})}\n```"
        with pytest.raises(ProtocolError, match="advisor_off"):
            checked(advise_reply)
        with pytest.raises(OpError) as exc_off:
            await advisor.open_consult(advisor.Brief(task_id, None, 1, advisor.Source.OPTIONAL), budget_usd=1.0)
        assert exc_off.value.details and exc_off.value.details.get("reason") == "advisor_off"
        assert await pool.fetchval("SELECT count(*) FROM agent_spawns WHERE task_id = $1", task_id) == 0

    run_db(test, monkeypatch, setup=_seed)


def test_unavailable_default_checkpoint_dispatches_and_ordinary_consult_decides_without_advisor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """When the effective advisor default is unavailable, ``open_consult`` raises
    ``advisor_default_unavailable``.
    - A real checkpoint control flow (``_dispatch_ready`` -> ``_checkpoints`` -> ``_checkpoint`` ->
      ``_start_consult``) consumes the refusal, records the named compatibility error, starts no advisor model,
      and proceeds with normal Worker dispatch.
    - An ordinary step consult (``_start_consult`` with ``checkpoint=False``) routes to the no-advisor
      ``[DECISION]`` turn naming the compatibility error and completes the decision without starting any advisor."""
    from looper.agents import advisor_profile
    from looper.agents.message import MessageType
    from looper.agents.tiers.planner import PlannerAgent, PlanStep, TaskPlan, _Consult
    from looper.agents.tiers.planner_protocol import DecisionContext, ResultKind
    from looper.db import projects as db_projects, tasks as db_tasks

    async def test(pool: Any) -> None:
        proj = await _make_project(pool, tmp_path, name="DefFailCheckpointProj", advisor="on")
        task_id = await _make_task(pool, tmp_path, proj["id"])
        await advisor_profile.finalize_unset_advisor_profile(task_id, policy=advisor_profile.AdvisorUnsetPolicy.DEFAULTED)

        rt_claude = await pool.fetchval("SELECT id FROM agent_runtimes WHERE type = 'claude-code' LIMIT 1")
        await pool.execute(
            "INSERT INTO llm_providers (id, name, auth, vendor_type, enabled) "
            "VALUES ('prov-cp-bad', 'CpBad', 'api_key', 'custom', false)"
        )
        await pool.execute(
            "INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url) "
            "VALUES ('prov-cp-bad', 'anthropic-messages', 'https://api.example.test')"
        )
        await pool.execute(
            "INSERT INTO llm_models (id, provider_id, protocol, name) "
            "VALUES ('model-cp-bad', 'prov-cp-bad', 'anthropic-messages', 'cp-bad-model')"
        )
        await pool.execute(
            "INSERT INTO agent_profiles (id, name, runtime_id, model_id) "
            "VALUES ('agent-cp-bad', 'cp/bad', $1, 'model-cp-bad')", rt_claude,
        )
        await pool.execute(
            "UPDATE projects SET advisor_default_profile_id = 'agent-cp-bad' WHERE id = $1", proj["id"],
        )

        # 1) Real checkpoint control flow: model reply replaced by a fixed advise/plan_review request.
        published: list[Any] = []

        async def _record_publish(env: Any) -> None:
            published.append(env)

        agent = PlannerAgent(task_id=task_id, runtime_root=tmp_path)
        agent._bus = SimpleNamespace(publish=_record_publish)
        crit = PlanStep("step-cp-1", 0, "Critical implementation", key="s1", difficulty="critical")
        opt = PlanStep("step-opt-1", 1, "Ordinary follow-up", key="s2", status="deciding", depends_on=["step-cp-1"])
        plan = TaskPlan("plan-cp", "goal-cp", "req", str(tmp_path), project_id=proj["id"],
                        status="executing", steps=[crit, opt])
        agent._plan = plan
        await agent._refresh_project(plan)
        await agent._save(plan, plan_row=True)

        prompts: list[str] = []

        async def _scripted_ask(kind: Any, message: str, parse: Any, **kwargs: Any) -> Any:
            prompts.append(message)
            if len(prompts) == 1:
                body = json.dumps({
                    "decision": "advise",
                    "reason": "review critical step plan",
                    "advice_request": _request("plan_review"),
                })
                return parse(f"```json\n{body}\n```")
            body = json.dumps({
                "decision": "accept",
                "reason": "continue without advisor",
            })
            return parse(f"```json\n{body}\n```")

        monkeypatch.setattr(agent, "_ask", _scripted_ask)

        await agent._dispatch_ready(plan)

        work_items = [env for env in published if env.message_type is MessageType.WORK_ITEM]
        assert len(work_items) == 1
        assert work_items[0].payload["task_id"] == "step-cp-1"
        assert "advisor_consult" not in work_items[0].payload
        assert crit.status == "dispatched"
        assert await pool.fetchval("SELECT count(*) FROM agent_spawns WHERE task_id = $1", task_id) == 0
        assert _seen(tmp_path) == []

        # The named compatibility error is recorded in task activity and visible in task_advisor_view.
        from looper.db import activity as db_activity

        activities = await db_activity.list_activity(task_id)
        assert any(
            row["kind"] == "error" and "provider_disabled" in (row["summary"] or "") and "cp/bad" in (row["summary"] or "")
            for row in activities
        ), activities
        view = await advisor_profile.task_advisor_view(
            await db_tasks.get_task(task_id), await db_projects.get_project(proj["id"]),
        )
        assert view["error"] and "provider_disabled" in view["reasons"]

        # 2) Ordinary decision consult: resumes as a no-advisor decision with the compatibility error shown.
        opt_ctx = DecisionContext(step=opt.label, result=ResultKind.WORK, succeeded=True, review_required=False,
                                  retries=0, max_retries=2, advise=True)
        await agent._start_consult(
            plan, opt, _request(), None, _Consult.about(opt, opt_ctx, ["Worker finished cleanly"]),
        )
        assert len(prompts) == 2
        assert "unavailable" in prompts[1] and "provider_disabled" in prompts[1] and "cp/bad" in prompts[1]
        assert "Allowed decisions now:" in prompts[1] and "advise" not in prompts[1].split("Allowed decisions now:")[1]
        assert opt.status == "verified"
        assert await pool.fetchval("SELECT count(*) FROM agent_spawns WHERE task_id = $1", task_id) == 0
        assert _seen(tmp_path) == []

    run_db(test, monkeypatch, setup=_seed)


def test_partial_project_config_import_uses_target_provider_key_presence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """A partial project-only config import (omitting ``providers``) seeds provider
    key-presence from the target database, so a compatible priced API-key profile whose provider already has
    a key on target previews and applies CHANGED (not SKIPPED/api_key_missing), while a provider genuinely
    without a key (or whose key is cleared by the import) still reports ``api_key_missing``."""
    from looper.agents import config_transfer

    async def test(pool: Any) -> None:
        proj = await _make_project(pool, tmp_path, name="PartialImpProj", advisor="on")
        rt_claude = await pool.fetchval("SELECT id FROM agent_runtimes WHERE type = 'claude-code' LIMIT 1")

        # Priced custom API-key provider WITH a saved key on target.
        await pool.execute(
            "INSERT INTO llm_providers (id, name, auth, vendor_type) "
            "VALUES ('prov-imp-keyed', 'ImpKeyed', 'api_key', 'custom')"
        )
        await pool.execute("INSERT INTO llm_provider_secrets (provider_id, api_key) VALUES ('prov-imp-keyed', 'sk-target')")
        await pool.execute(
            "INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url) "
            "VALUES ('prov-imp-keyed', 'anthropic-messages', 'https://api.example.test')"
        )
        await pool.execute(
            "INSERT INTO llm_models (id, provider_id, protocol, name, "
            "input_usd_per_mtok, output_usd_per_mtok, cache_read_usd_per_mtok, cache_write_usd_per_mtok) "
            "VALUES ('model-imp-keyed', 'prov-imp-keyed', 'anthropic-messages', 'imp-keyed-model', 3.0, 15.0, 0.3, 3.75)"
        )
        await pool.execute(
            "INSERT INTO agent_profiles (id, name, runtime_id, model_id) "
            "VALUES ('agent-imp-keyed', 'imp/priced-with-key', $1, 'model-imp-keyed')", rt_claude,
        )

        # Priced custom API-key provider genuinely WITHOUT a key on target.
        await pool.execute(
            "INSERT INTO llm_providers (id, name, auth, vendor_type) "
            "VALUES ('prov-imp-nokey', 'ImpNoKey', 'api_key', 'custom')"
        )
        await pool.execute(
            "INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url) "
            "VALUES ('prov-imp-nokey', 'anthropic-messages', 'https://api.example.test')"
        )
        await pool.execute(
            "INSERT INTO llm_models (id, provider_id, protocol, name, "
            "input_usd_per_mtok, output_usd_per_mtok, cache_read_usd_per_mtok, cache_write_usd_per_mtok) "
            "VALUES ('model-imp-nokey', 'prov-imp-nokey', 'anthropic-messages', 'imp-nokey-model', 3.0, 15.0, 0.3, 3.75)"
        )
        await pool.execute(
            "INSERT INTO agent_profiles (id, name, runtime_id, model_id) "
            "VALUES ('agent-imp-nokey', 'imp/priced-no-key', $1, 'model-imp-nokey')", rt_claude,
        )

        # Setting the keyed profile through the operator API succeeds; setting the keyless one fails api_key_missing.
        async with v1_api(tmp_path, pool) as call:
            st_ok, body_ok = await call("advisor_project_default.update", {
                "project_id": proj["id"], "profile_id": "imp/priced-with-key",
            })
            assert st_ok == 200 and body_ok["result"]["advisor_default_profile_id"] == "agent-imp-keyed"
            st_no, body_no = await call("advisor_project_default.update", {
                "project_id": proj["id"], "profile_id": "imp/priced-no-key",
            })
            assert st_no == 400 and "api_key_missing" in body_no["error"]["details"]["reasons"]

        # Reset project default so the partial project import is a real change.
        await pool.execute("UPDATE projects SET advisor_default_profile_id = NULL WHERE id = $1", proj["id"])

        async with pool.acquire() as conn:
            chunks = [c async for c in config_transfer.export_chunks(conn, include_projects=True, include_secrets=False)]
        exported = json.loads("".join(chunks))
        proj_entry = next(p for p in exported["projects"] if p["name"] == "PartialImpProj")

        # 1) Partial project-only import (no providers section): keyed profile previews and applies CHANGED!
        partial_keyed = {
            "format": exported["format"],
            "projects": [{
                **proj_entry,
                "execution": {**proj_entry["execution"], "advisor_default_profile": "imp/priced-with-key"},
            }],
        }
        async with pool.acquire() as conn:
            preview_ok = await config_transfer.run_import(conn, partial_keyed, apply=False)
            applied_ok = await config_transfer.run_import(conn, partial_keyed, apply=True)
        prev_changes = [e for e in preview_ok.changes if e.section == "projects" and e.key == "PartialImpProj"]
        app_changes = [e for e in applied_ok.changes if e.section == "projects" and e.key == "PartialImpProj"]
        assert prev_changes and prev_changes[0].action is config_transfer.Action.CHANGED, prev_changes
        assert app_changes and app_changes[0].action is config_transfer.Action.CHANGED, app_changes
        assert await pool.fetchval("SELECT advisor_default_profile_id FROM projects WHERE id = $1", proj["id"]) == "agent-imp-keyed"

        # 2) Partial project-only import with a provider genuinely without a key still reports api_key_missing!
        partial_nokey = {
            "format": exported["format"],
            "projects": [{
                **proj_entry,
                "execution": {**proj_entry["execution"], "advisor_default_profile": "imp/priced-no-key"},
            }],
        }
        async with pool.acquire() as conn:
            preview_no = await config_transfer.run_import(conn, partial_nokey, apply=False)
            applied_no = await config_transfer.run_import(conn, partial_nokey, apply=True)
        prev_skip = [e for e in preview_no.changes if e.section == "projects" and e.key == "PartialImpProj"]
        app_skip = [e for e in applied_no.changes if e.section == "projects" and e.key == "PartialImpProj"]
        assert prev_skip and prev_skip[0].action is config_transfer.Action.SKIPPED
        assert "api_key_missing" in (prev_skip[0].reason or "")
        assert app_skip and app_skip[0].action is config_transfer.Action.SKIPPED
        assert "api_key_missing" in (app_skip[0].reason or "")
        assert await pool.fetchval("SELECT advisor_default_profile_id FROM projects WHERE id = $1", proj["id"]) == "agent-imp-keyed"

        # 3) Provider change inside the same import overrides target key-presence:
        #    clearing ImpKeyed's key in the same import makes imp/priced-with-key report api_key_missing.
        await pool.execute("UPDATE projects SET advisor_default_profile_id = NULL WHERE id = $1", proj["id"])
        clear_key_import = {
            "format": exported["format"],
            "providers": [{
                "name": "ImpKeyed", "vendor_type": "custom", "auth": "api_key",
                "endpoints": {"anthropic-messages": {"base_url": "https://api.example.test"}},
                "api_key": None,
            }],
            "projects": [{
                **proj_entry,
                "execution": {**proj_entry["execution"], "advisor_default_profile": "imp/priced-with-key"},
            }],
        }
        async with pool.acquire() as conn:
            preview_cleared = await config_transfer.run_import(conn, clear_key_import, apply=False)
        cleared_skip = [e for e in preview_cleared.changes if e.section == "projects" and e.key == "PartialImpProj"]
        assert cleared_skip and cleared_skip[0].action is config_transfer.Action.SKIPPED
        assert "api_key_missing" in (cleared_skip[0].reason or "")

        #    And supplying a key for ImpNoKey in the same import makes imp/priced-no-key compatible (CHANGED).
        add_key_import = {
            "format": exported["format"],
            "providers": [{
                "name": "ImpNoKey", "vendor_type": "custom", "auth": "api_key",
                "endpoints": {"anthropic-messages": {"base_url": "https://api.example.test"}},
                "api_key": "sk-added-by-import",
            }],
            "projects": [{
                **proj_entry,
                "execution": {**proj_entry["execution"], "advisor_default_profile": "imp/priced-no-key"},
            }],
        }
        async with pool.acquire() as conn:
            preview_added = await config_transfer.run_import(conn, add_key_import, apply=False)
        added_changes = [e for e in preview_added.changes if e.section == "projects" and e.key == "PartialImpProj"]
        assert added_changes and added_changes[0].action is config_transfer.Action.CHANGED, added_changes

    run_db(test, monkeypatch, setup=_seed)


def test_unset_plan_save_turns_advisor_off_end_to_end(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Binding default policy (unset -> off):
    - Saving a plan with a critical step while the task is still ``pending`` atomically stores ``off/not_chosen``.
    - ``_dispatch_ready`` / ``_checkpoints`` skips the checkpoint consult and dispatches the Worker directly with
      zero ``agent_spawns`` rows and zero advisor/judge runs.
    - ``_advice_offer`` returns None, ``_asking`` refuses ``advise`` with ``advisor_off``, ``open_consult`` refuses
      with ``advisor_off``, and ``task_detail`` / ``_advisor_summary`` report the typed ``off`` summary.
    - Clearing a user-selected advisor profile on an active (non-ready/draft) task via ``tasks.advisor_profile``
      follows the same policy and stores ``off/not_chosen`` (never ``defaulted``).
    """
    from looper.agents import advisor, advisor_profile, projects as agent_projects
    from looper.agents.message import MessageEnvelope, MessageType
    from looper.agents.ops import OpError
    from looper.agents.tiers.planner import PlannerAgent, TaskPlan
    from looper.agents.tiers.planner_protocol import PlanReply, ProtocolError, StepSpec, parse_plan
    from looper.db import tasks as db_tasks

    async def test(pool: Any) -> None:
        proj = await _make_project(pool, tmp_path, name="UnsetOffE2EProj", advisor="on")
        task_id = await _make_task(pool, tmp_path, proj["id"])
        assert (await db_tasks.get_task(task_id))["advisor_profile_state"] == "pending"

        published: list[MessageEnvelope] = []

        async def _publish(env_msg: MessageEnvelope) -> None:
            published.append(env_msg)

        async def _noop(*args: Any, **kwargs: Any) -> None:
            return None

        agent = PlannerAgent(task_id=task_id, runtime_root=tmp_path)
        agent._bus = SimpleNamespace(publish=_publish)
        monkeypatch.setattr(agent, "_report_progress", _noop)
        plan = TaskPlan("plan-unset-e2e", "goal-1", "req", str(tmp_path), project_id=proj["id"])
        agent._plan = plan
        await agent._refresh_project(plan)

        reply = PlanReply(steps=(
            StepSpec(
                id="s1",
                instruction="Migrate schema carefully",
                depends_on=(),
                review=False,
                difficulty="critical",
                acceptance_criteria=("migration succeeds",),
            ),
        ))
        env = MessageEnvelope.create(
            source="router", target=agent.agent_address, message_type=MessageType.TASK_REQUEST, payload={},
        )
        # Planner saves plan WITHOUT calling looper_task_advisor_init.
        await agent._planned(plan, reply, SimpleNamespace(empty=True), env)

        row = await db_tasks.get_task(task_id)
        assert row is not None
        assert (row["advisor_profile_state"], row["advisor_profile_code"], row["advisor_profile_id"]) == (
            "off", "not_chosen", None,
        )
        # Critical step bypassed checkpoint consultation and dispatched directly to Worker.
        work_items = [m for m in published if m.message_type is MessageType.WORK_ITEM]
        assert len(work_items) == 1
        assert "advisor_consult" not in work_items[0].payload
        assert await pool.fetchval("SELECT count(*) FROM agent_spawns WHERE task_id = $1", task_id) == 0
        assert _seen(tmp_path) == []

        # No optional advice offer, contract refuses advise, and open_consult refuses with advisor_off.
        assert await agent._advice_offer(plan, plan.steps[0]) is None
        checked = await agent._asking(plan, None, lambda text: parse_plan(text, advisor=True, advise=True))
        advise_reply = f"```json\n{json.dumps({'advise': {'advice_request': _request()}})}\n```"
        with pytest.raises(ProtocolError, match="advisor_off"):
            checked(advise_reply)
        with pytest.raises(OpError) as exc_off:
            await advisor.open_consult(advisor.Brief(task_id, plan.steps[0].step_id, 1, advisor.Source.OPTIONAL),
                                       budget_usd=1.0)
        assert exc_off.value.details and exc_off.value.details.get("reason") == "advisor_off"
        assert await pool.fetchval("SELECT count(*) FROM agent_spawns WHERE task_id = $1", task_id) == 0

        # Typed off summary is surfaced without mislabeling skipped checkpoints.
        summary = await agent._advisor_summary()
        assert "not_chosen" in summary
        detail = await agent_projects.task_detail(task_id)
        assert detail["advisor"]["consults"] == []
        assert "not_chosen" in detail["advisor"]["summary"]

        # Clearing a user-selected profile on an active (running) task via tasks.advisor_profile also stores off/not_chosen.
        await pool.execute("UPDATE tasks SET status = 'running' WHERE id = $1", task_id)
        async with v1_api(tmp_path, pool) as call:
            st_set, body_set = await call("tasks.advisor_profile", {
                "task_id": task_id, "role": "advisor", "profile_id": "claude-code/opus",
            })
            assert st_set == 200 and body_set["result"]["result"]["state"] == "user"
            st_clr, body_clr = await call("tasks.advisor_profile", {
                "task_id": task_id, "role": "advisor", "profile_id": None,
            })
            assert st_clr == 200
            assert body_clr["result"]["result"]["state"] == "off" and body_clr["result"]["result"]["code"] == "not_chosen"
        with pytest.raises(OpError) as exc_clr:
            await advisor.open_consult(advisor.Brief(task_id, plan.steps[0].step_id, 2, advisor.Source.OPTIONAL),
                                       budget_usd=1.0)
        assert exc_clr.value.details and exc_clr.value.details.get("reason") == "advisor_off"
        assert await pool.fetchval("SELECT count(*) FROM agent_spawns WHERE task_id = $1", task_id) == 0

    run_db(test, monkeypatch, setup=_seed)


def test_strict_mode_refuses_planner_advisor_init_and_preserves_refusal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Strict model mode refuses out-of-mode Planner ``looper_task_advisor_init`` calls, persists a
    ``model_mode_refusals`` row across rollback, leaves the task ``pending``, records ``outside_model_mode``
    as last rejected, and still allows direct user selection via ``tasks.advisor_profile``."""
    from looper.agents import advisor_profile, model_modes
    from looper.db import tasks as db_tasks

    async def test(pool: Any) -> None:
        # Activate built-in ``claude`` mode (advisor -> agent-claude-code-fable-5-2) and enable strict enforcement.
        await model_modes.switch_mode("claude")
        await pool.execute("INSERT INTO model_mode_strict (mode_id) VALUES ('claude') ON CONFLICT DO NOTHING")

        proj = await _make_project(pool, tmp_path, name="StrictAdvisorProj", advisor="on")
        task_id = await _make_task(pool, tmp_path, proj["id"])
        ops, header = _planner_ops(task_id)

        # Out-of-mode Planner selection (opus != fable) is refused with outside_model_mode and logged.
        res = await ops.call(header, "looper_task_advisor_init", {
            "profile_id": "claude-code/opus", "reason": "want opus",
        })
        assert res["status"] == "error"
        assert res["error"]["code"] == "forbidden"
        assert res["error"]["reason"] == "outside_model_mode"
        assert res["error"]["allowed_profile_ids"] == ["agent-claude-code-fable-5-2"]
        assert ops.last_advisor_rejected(task_id) == ("claude-code/opus", ("outside_model_mode",))

        row = await db_tasks.get_task(task_id)
        assert row is not None and row["advisor_profile_state"] == "pending" and row["advisor_profile_id"] is None

        refusals = await pool.fetch(
            "SELECT task_id, selection FROM model_mode_refusals WHERE task_id = $1 ORDER BY id", task_id,
        )
        assert len(refusals) == 1
        sel = json.loads(refusals[0]["selection"])
        assert sel["use_id"] == "advisor" and sel["source"] == "planner"
        assert sel["chosen_profile_id"] == "agent-claude-code-opus"
        assert sel["assigned_profile_id"] == "agent-claude-code-fable-5-2"

        # In-mode Planner selection succeeds.
        ok = await ops.call(header, "looper_task_advisor_init", {
            "profile_id": "claude-code/fable-5-2", "reason": "matches active claude mode",
        })
        assert ok["status"] == "ok" and ok["result"]["state"] == "planner"

        # Direct user override to an out-of-mode profile is still allowed under strict mode.
        user_res = await advisor_profile.set_task_advisor_profile(
            task_id, caller=advisor_profile.AdvisorProfileCaller.USER, profile_id="claude-code/opus",
        )
        assert user_res["state"] == "user" and user_res["profile_id"] == "agent-claude-code-opus"

    run_db(test, monkeypatch, setup=_seed)


def test_advisor_consult_propagates_choice_source_to_outside_mode_and_strict_launch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """``_ask`` and ``_judge`` propagate task advisor/judge choice sources (``planner`` / ``user``) so:
    1) Non-strict active mode records accurate ``outside_mode.source`` on ``llm_records`` (not ``operator``).
    2) Enabling strict mode after Planner initialization refuses the out-of-mode Planner advisor launch at
       ``spawn.run_child`` and records a ``model_mode_refusals`` row."""
    from looper.agents import advisor, advisor_profile, model_modes
    from looper.db import llm_records

    async def test(pool: Any) -> None:
        claude = fake_claude(tmp_path / "claude", _STAND_IN)
        # Active claude mode (non-strict): advisor default is fable, advice_check default is sonnet.
        await model_modes.switch_mode("claude")
        proj = await _make_project(pool, tmp_path, name="AttrProj", advisor="on")
        task_id = await _make_task(pool, tmp_path, proj["id"])

        # Planner chooses out-of-mode opus for advisor; User overrides advice_check to out-of-mode haiku.
        ops, header = _planner_ops(task_id)
        init_res = await ops.call(header, "looper_task_advisor_init", {
            "profile_id": "claude-code/opus", "reason": "need opus reasoning",
        })
        assert init_res["status"] == "ok"
        await advisor_profile.set_task_advice_check_profile(task_id, profile_id="claude-code/haiku-5-5")

        planner_rec = await llm_records.start_record(agent_id="planner-attr", task_id=task_id)
        spawn1 = await advisor.open_consult(
            advisor.Brief(task_id, None, 1, advisor.Source.OPTIONAL, planner_rec), budget_usd=1.0,
        )
        ended1 = await advisor.submit(spawn1, _request(), runtime_root=tmp_path, claude_bin=claude)
        assert ended1.state.value == "answered"

        recs = await pool.fetch(
            "SELECT run_kind, mode_selection FROM llm_records WHERE task_id = $1 AND run_kind IN ('advisor', 'advice_check') "
            "ORDER BY id",
            task_id,
        )
        by_kind = {r["run_kind"]: json.loads(r["mode_selection"]) for r in recs}
        assert by_kind["advice_check"]["outside_mode"] is True
        assert by_kind["advice_check"]["use_id"] == "advice_check"
        assert by_kind["advice_check"]["source"] == "user"
        assert by_kind["advisor"]["outside_mode"] is True
        assert by_kind["advisor"]["use_id"] == "advisor"
        assert by_kind["advisor"]["source"] == "planner"

        # Now turn strict mode ON after Planner already initialized opus: launch-side check refuses Planner's advisor!
        await pool.execute("INSERT INTO model_mode_strict (mode_id) VALUES ('claude') ON CONFLICT DO NOTHING")
        spawn2 = await advisor.open_consult(
            advisor.Brief(task_id, None, 2, advisor.Source.OPTIONAL, planner_rec), budget_usd=1.0,
        )
        ended2 = await advisor.submit(spawn2, _request(), runtime_root=tmp_path, claude_bin=claude)
        assert ended2.state.value == "failed" and ended2.failure == "unavailable"
        assert "outside the active model mode" in ended2.detail
        refusals = await pool.fetch(
            "SELECT selection FROM model_mode_refusals WHERE task_id = $1 ORDER BY id", task_id,
        )
        assert len(refusals) == 1
        sel = json.loads(refusals[0]["selection"])
        assert sel["use_id"] == "advisor" and sel["source"] == "planner"
        assert sel["chosen_profile_id"] == "agent-claude-code-opus"

    run_db(test, monkeypatch, setup=_seed)


def test_broken_advice_check_override_surfaces_error_and_short_circuits_judge(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """When ``tasks.advice_check_profile_id`` points to a profile whose provider is disabled (or missing API key),
    ``planner_advisor_init_read`` and ``task_advisor_view`` preserve ``source='user'`` with typed ``error``/``reasons``
    instead of falling back to global default, and ``_judge`` fails early without invoking ``model_call.call``."""
    from looper.agents import advisor, advisor_profile
    from looper.db import llm_records, profile_registry as db_profiles, projects as db_projects, tasks as db_tasks

    async def test(pool: Any) -> None:
        proj = await _make_project(pool, tmp_path, name="BrokenJudgeProj", advisor="on")
        # Create a custom API-key provider + priced model + compatible profile for advice_check.
        rt_claude = await pool.fetchval("SELECT id FROM agent_runtimes WHERE type = 'claude-code' LIMIT 1")
        prov_id = "prov-judge-test"
        model_id = "model-judge-test"
        prof_id = "agent-judge-test"
        await pool.execute(
            "INSERT INTO llm_providers (id, name, auth, vendor_type, enabled) VALUES ($1, $2, 'api_key', 'custom', true)",
            prov_id, "JudgeTestProv",
        )
        await pool.execute(
            "INSERT INTO llm_provider_secrets (provider_id, api_key) VALUES ($1, 'sk-test')",
            prov_id,
        )
        await pool.execute(
            "INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url, use_runtime_default) "
            "VALUES ($1, 'anthropic-messages', 'https://example.invalid/anthropic', false)",
            prov_id,
        )
        await pool.execute(
            "INSERT INTO llm_models (id, provider_id, name, protocol, input_usd_per_mtok, output_usd_per_mtok, "
            "cache_read_usd_per_mtok, cache_write_usd_per_mtok) VALUES ($1, $2, 'claude-sonnet-5-5', "
            "'anthropic-messages', 3.0, 15.0, 0.3, 3.75)",
            model_id, prov_id,
        )
        await pool.execute(
            "INSERT INTO agent_profiles (id, name, runtime_id, model_id) VALUES ($1, $2, $3, $4)",
            prof_id, "judge/test", rt_claude, model_id,
        )

        task_id = await _make_task(pool, tmp_path, proj["id"])
        await advisor_profile.set_task_advice_check_profile(task_id, profile_id=prof_id)

        # Now disable the provider so the stored user override becomes incompatible.
        await pool.execute("UPDATE llm_providers SET enabled = false WHERE id = $1", prov_id)
        task = await db_tasks.get_task(task_id)
        project = await db_projects.get_project(proj["id"])
        assert task is not None and project is not None

        # planner_advisor_init_read preserves source='user' and surfaces provider_disabled error (no fallback!).
        init_read = await advisor_profile.planner_advisor_init_read(task, project)
        assert init_read["judge"]["source"] == "user"
        assert init_read["judge"]["profile_id"] == prof_id
        assert "provider_disabled" in init_read["judge"]["reasons"]
        assert init_read["judge"]["error"]

        # task_advisor_view preserves source='user' and surfaces provider_disabled error (no fallback!).
        view = await advisor_profile.task_advisor_view(task, project)
        assert view["advice_check"]["source"] == "user"
        assert view["advice_check"]["override_profile_id"] == prof_id
        assert "provider_disabled" in view["advice_check"]["reasons"]
        assert view["advice_check"]["error"]

        # _judge short-circuits on settings.profile_error without invoking model_call.call!
        await advisor_profile.set_task_advisor_profile(
            task_id, caller=advisor_profile.AdvisorProfileCaller.USER, profile_id="claude-code/fable-5-2",
        )
        planner_rec = await llm_records.start_record(agent_id="planner-bjudge", task_id=task_id)
        spawn_id = await advisor.open_consult(
            advisor.Brief(task_id, None, 1, advisor.Source.OPTIONAL, planner_rec), budget_usd=1.0,
        )
        called = []

        async def _unexpected_call(*args: Any, **kwargs: Any) -> Any:
            called.append((args, kwargs))
            raise AssertionError("model_call.call must not be invoked when advice_check settings have profile_error")

        monkeypatch.setattr(advisor, "call", _unexpected_call)
        ended = await advisor.submit(spawn_id, _request(), runtime_root=tmp_path, claude_bin="claude")
        assert ended.state.value == "failed" and ended.failure == "judge"
        assert called == []
        assert await db_profiles.get_profile(prof_id) is not None

    run_db(test, monkeypatch, setup=_seed)
