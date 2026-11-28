"""The record of direct sessions' repositories and the profile denies, from PostgreSQL."""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import asyncpg
import pytest

from looper.agents import git_confinement, git_jail, task_conversations_settings
from looper.agents.tiers import task_manager as tm
from looper.db import tasks
from looper.db.migrations import task_manager_direct_roots as migration
from evals.prompt_regression import runner
from tests.db_support import DSN, fresh_database_without_recording, run_db
from tests.runner_support import require_disposable_database
from tests.task_manager_support import NativeTaskManager, submit_and_wait
from tests.test_task_manager_refs_db import init_repo


@pytest.fixture
def native(monkeypatch, tmp_path):
    return NativeTaskManager(monkeypatch, tmp_path)


@pytest.fixture(autouse=True)
def unread(monkeypatch):
    monkeypatch.setattr(git_confinement, "_roots", None)
    monkeypatch.setattr(git_jail, "_session_denies", set())


def test_a_direct_turn_is_recorded_before_its_process_and_stays(monkeypatch, tmp_path, native):
    async def check(db):
        directory = init_repo(tmp_path / "repository")
        elsewhere = init_repo(tmp_path / "elsewhere")
        task_id, _, _ = await native.create(db, path=directory, git=False)
        await git_confinement.load()
        monkeypatch.setattr(task_conversations_settings, "_manager_answers", False)
        assert not git_confinement.required(directory)
        monkeypatch.setattr(task_conversations_settings, "_manager_answers", True)
        recorded_at_launch: list[int] = []
        pool = tm.TaskManagerPool(tmp_path / "runtime", native.executable, max_resident=lambda: 2)
        agent = pool.agent(task_id)
        real_start = agent.resident.start

        async def start(*args, **kwargs):
            recorded_at_launch.append(await db.fetchval("SELECT count(*) FROM task_manager_direct_roots"))
            await real_start(*args, **kwargs)

        monkeypatch.setattr(agent.resident, "start", start)
        try:
            await submit_and_wait(pool, task_id)
        finally:
            await pool.shutdown()
        assert recorded_at_launch == [1]
        row = await db.fetchrow("SELECT * FROM task_manager_direct_roots")
        assert (row["work_dir"], row["task_id"]) == (os.path.realpath(directory), task_id)
        assert row["inode"] == os.stat(directory).st_ino
        # The switch off, the task deleted and the process restarted: still recorded.
        monkeypatch.setattr(task_conversations_settings, "_manager_answers", False)
        assert await tasks.delete_task(task_id, pool=db)
        git_confinement.set_roots(None)
        await git_confinement.load()
        assert git_confinement.required(directory) and not git_confinement.required(elsewhere)
        assert await db.fetchval("SELECT count(*) FROM pg_constraint WHERE conrelid = "
                                 "'task_manager_direct_roots'::regclass AND contype = 'f'") == 0
    run_db(check, monkeypatch, timeout=60)


def test_an_orchestrated_turn_records_nothing(monkeypatch, tmp_path, native):
    async def check(db):
        directory = init_repo(tmp_path / "repository")
        task_id, _, _ = await native.create(db, path=directory, git=False)
        await tasks.update_task_status(task_id, "running", pool=db)
        pool = tm.TaskManagerPool(tmp_path / "runtime", native.executable, max_resident=lambda: 2)
        try:
            await submit_and_wait(pool, task_id)
        finally:
            await pool.shutdown()
        assert await db.fetchval("SELECT count(*) FROM task_manager_direct_roots") == 0
    run_db(check, monkeypatch, timeout=60)


def test_a_projects_other_directories_count_and_an_upgrade_records_past_turns(monkeypatch, tmp_path, native):
    async def check(db):
        directory = init_repo(tmp_path / "repository")
        second = init_repo(tmp_path / "second")
        task_id, _, _ = await native.create(db, path=directory, git=False)
        await db.execute("INSERT INTO task_manager_branches (task_id, branch, recorded_by) "
                         "VALUES ($1, 'main', 'first_enable')", task_id)
        await db.execute("DROP TABLE task_manager_direct_roots")
        await db.execute("DELETE FROM schema_migrations WHERE name = $1", migration.name)
        async with db.acquire() as conn, conn.transaction():
            assert await migration.apply(conn, sql="", state="current")
            assert not await migration.apply(conn, sql="", state="current")
        await db.execute("UPDATE projects SET work_dir = $1 WHERE id = (SELECT project_id FROM tasks WHERE id = $2)",
                         str(second), task_id)
        await git_confinement.load()
        monkeypatch.setattr(task_conversations_settings, "_manager_answers", False)
        assert git_confinement.required(directory) and git_confinement.required(second)
        assert not git_confinement.required(init_repo(tmp_path / "unrelated"))
    run_db(check, monkeypatch, timeout=60)


_SERVE_REPORTING_DENIES = '''
import json, sys
from pathlib import Path
from looper.cli import main
from looper.agents import git_confinement, git_jail
original = git_confinement.load_profile_denies

async def reporting(runtime_root, config_file=None):
    await original(runtime_root, config_file)
    Path(runtime_root, "denies.json").write_text(json.dumps(git_jail.read_deny()))

git_confinement.load_profile_denies = reporting
sys.exit(main(["serve", "--host", "127.0.0.1", "--port", sys.argv[1], "--runtime-root", sys.argv[2]]))
'''


def test_a_restarted_serve_denies_the_profiles_paths_before_any_session(tmp_path, monkeypatch):
    if not DSN:
        pytest.skip("LOOPER_TEST_DATABASE_URL is not set")
    require_disposable_database(str(DSN), served=False)
    monkeypatch.setattr(runner, "_SERVE", _SERVE_REPORTING_DENIES)
    runtime, home, bin_dir = (tmp_path / name for name in ("runtime", "home", "bin"))
    home.mkdir()
    bin_dir.mkdir()
    for name in ("claude", "codex", "omp", "pi", "dsh", "grok", "cursor-agent", "agent", "ttadk", "lark-cli", "coco"):
        (bin_dir / name).write_text(f"#!{sys.executable}\nimport sys\nsys.exit(76)\n")
        (bin_dir / name).chmod(0o755)
    provider_path, layer_path = tmp_path / "provider-claude", tmp_path / "layer-config"

    async def configure(url: str) -> None:
        conn = await asyncpg.connect(url, timeout=10, command_timeout=30)
        try:
            await conn.execute("UPDATE llm_providers SET env = $1::jsonb WHERE id IN (SELECT m.provider_id "
                               "FROM agent_profiles a JOIN llm_models m ON m.id = a.model_id)",
                               json.dumps([{"key": "CLAUDE_CONFIG_DIR", "value": str(provider_path)}]))
            await conn.execute("INSERT INTO agent_setting_layers (scope, env) VALUES ('system', $1::jsonb)",
                               json.dumps([{"key": "XDG_CONFIG_HOME", "value": str(layer_path)}]))
        finally:
            await conn.close()

    with fresh_database_without_recording(str(DSN)) as (url, _):
        asyncio.run(configure(url))
        with runner.running_server(database_url=url, runtime_root=runtime, bin_dir=bin_dir, home=home,
                                   notes_root=home / "notes", env={"LOOPER_TELEGRAM_BOT_TOKEN": ""},
                                   startup_timeout=60, log_path=tmp_path / "serve.log") as api:
            assert api.request("GET", "/api/v1/whoami")["status"] == "ok"
            denied = json.loads((runtime / "denies.json").read_text())
    assert os.path.realpath(provider_path) in denied
    assert os.path.realpath(layer_path / "gh") in denied
