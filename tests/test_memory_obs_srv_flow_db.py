"""The memory path on an obs-srv knowledge vault, end to end around the writer: the closeout routes to proposals, a
confirmation made on the dashboard is written, and the commit-attention notice stays without running git."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import memory_actions, memory_model as model, memory_settings, memory_write as writer, vault
from looper.agents import vault_commit_attention
from looper.agents.tiers import planner
from looper.agents.tiers.planner_protocol import TurnKind
from looper.db import memory as store, projects
from tests import memory_support as sup
from tests.db_support import DSN, run_db
from tests.obs_srv_fake import TOKEN, FakeObs
from tests.test_memory_closeout import RULES, off_config, off_plan
from tests.test_memory_closeout_db import LESSON_TARGETS, _body, _proposals, _rows

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

NOTES = {"mem/lessons/_index.md": "## Index\n", "mem/projects/_index.md": "## Index\n", "mem/AGENTS.md": "rules\n",
         "mem/prefs/_index.md": "## Index\n"}


@pytest.fixture
def obs():
    fake = FakeObs(NOTES)
    yield fake
    fake.close()


async def configure(fake, pool, targets):
    await vault.update_settings({"backend": "obs-srv", "obs_srv_scope": "whole_vault", "obs_srv_url": fake.url, "obs_srv_token": TOKEN,
                                 "writable": []})
    await memory_settings.update_settings(_body(targets), db=pool)


def agent_for(tmp_path, monkeypatch):
    agent = planner.PlannerAgent(task_id="task-off", runtime_root=tmp_path, ops=object())
    agent._token = "planner.test"
    agent._read_execution = AsyncMock(return_value=SimpleNamespace(vault_on=True))
    agent._activity = AsyncMock()
    agent._cap_reached = AsyncMock(return_value=None)
    monkeypatch.setattr(planner.vault, "active", AsyncMock(return_value=off_config()))
    monkeypatch.setattr(planner.vault, "rules_text", AsyncMock(return_value=(RULES, None)))
    return agent, off_plan(tmp_path)


@pytest.mark.parametrize("closeout_on", [True, False])
def test_closeout_on_obs_srv_proposes_memories_and_never_falls_back_when_the_project_is_on(
        tmp_path, monkeypatch, obs, closeout_on):
    async def check(pool):
        project = await projects.create_project(name="Reports", pool=pool)
        if closeout_on:
            await projects.set_memory_closeout(project["id"], "on", pool=pool)
        await configure(obs, pool, LESSON_TARGETS)
        await _rows(pool, project["id"])
        agent, plan = agent_for(tmp_path, monkeypatch)
        plan.project_id = project["id"]
        asked = []

        async def ask(kind, message, parse):
            asked.append((kind, message))
            return parse(_proposals()) if kind is TurnKind.MEMORY else "kept"

        agent._ask = ask
        await agent._vault_closeout(plan, "completed")
        if closeout_on:
            assert [kind for kind, _ in asked] == [TurnKind.MEMORY]
            assert await pool.fetchval("SELECT count(*) FROM memory_candidates") == 2
        else:  # the project switch is off: the unchanged [VAULT] closeout runs, as on the files backend
            assert [kind for kind, _ in asked] == [TurnKind.VAULT]
            assert await pool.fetchval("SELECT count(*) FROM memory_candidates") == 0

    run_db(check, monkeypatch, timeout=40)


def test_a_confirmation_on_the_dashboard_is_written_through_obs_srv(monkeypatch, obs):
    async def check(pool):
        await configure(obs, pool, {"preference": {"shape": "note", "folders": ["prefs"], "index": "prefs/_index.md"}})
        settings, problem = await memory_settings.load(pool)
        assert problem is None
        cid = await sup.candidate(pool, statement="Conclusion first")
        row = (await store.get(cid, db=pool))["candidate"]
        async with store.transaction(pool) as conn:
            revised = await store.add_revision(
                conn, cid, action=model.Action.DRAFT, actor=model.Actor.SYSTEM, via=model.Via.SYSTEM,
                made_by=model.MadeBy.DRAFT, changes=[sup.NOTE, sup.INDEX], title="Conclusion first",
                subject=writer.subject(settings, {**row, "title": "Conclusion first"}), diff_stats={},
                note_path=None, pending_days=7, now=datetime.now(timezone.utc))
        digest = revised["content_hash"]
        result = await memory_actions.act("confirm", model.format_id(cid), content_hash=digest, db=pool)
        assert result["candidate"]["state"] == "confirmed"
        assert await writer.MemoryWriteService(None, db=pool).run_once()
        written = (await store.get(cid, db=pool))["candidate"]
        assert written["state"] == "written" and written["commit_sha"] == obs.commits[-1]["hash"]
        assert obs.notes[sup.NOTE["path"]] == sup.NOTE["content"]

    run_db(check, monkeypatch, timeout=40)


def test_the_commit_attention_does_not_run_git_for_an_obs_srv_vault(monkeypatch, obs):
    async def check(pool):
        await vault.update_settings({"backend": "obs-srv", "obs_srv_scope": "whole_vault", "obs_srv_url": obs.url, "obs_srv_token": TOKEN})
        await pool.execute("INSERT INTO system_settings (key, value) VALUES ($1, $2)", "vault_commit.blocked.old",
                           '{"repo": "/nonexistent/repo", "branch": "looper/x", "worktree": "/w", "commit": "", '
                           '"reason": "hook_rejected"}')

        def no_git(*args, **kwargs):
            raise AssertionError("git ran for an obs-srv vault")

        monkeypatch.setattr(vault, "_git", no_git)
        [row] = await vault_commit_attention.pending(db=pool)
        assert row["state"] == "no_local_repository"
        assert row["reason"].startswith("hook_rejected")

    run_db(check, monkeypatch, timeout=40)
