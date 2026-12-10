"""A research task does not receive the knowledge vault, even when its project has the vault on.

The ordinary task on the same project still lists the tools and can write.
Runs only when LOOPER_TEST_DATABASE_URL points at a disposable database.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from looper.agents import research, vault
from looper.agents.ops.planner import PlannerOps
from looper.db import projects, tasks
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

MARKER = research.marker(source_kind="intent", source_id="I-0001", budget_usd=3, created_via="test")
VAULT_TOOLS = {"looper_vault_search", "looper_vault_read", "looper_vault_write"}


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "vault"
    (root / "codex-mem").mkdir(parents=True)
    return root


def test_a_research_task_cannot_list_or_write_the_vault(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        project = await projects.create_project(name="vault-research", pool=pool)
        await pool.execute("UPDATE projects SET vault = 'on', agent_room = 'off' WHERE id = $1", project["id"])
        await tasks.create_task(task_id="task-r", requirement="Keep a note.", project_id=project["id"],
                                work_dir="/w", status="running", pool=pool)
        root = _root(tmp_path)
        await vault.update_settings({
            "path": str(root), "writable": ["codex-mem"], "generated_folders": ["codex-mem"],
        })
        await tasks.create_task(task_id="task-research", requirement="Read the notes.", project_id=project["id"],
                                work_dir="/w", status="running", research=MARKER, pool=pool)
        ops = PlannerOps(SimpleNamespace(), url="http://127.0.0.1:9")
        research_token = ops.issue("task-research")
        ordinary_token = ops.issue("task-r")
        research_header = f"Bearer {research_token}"
        ordinary_header = f"Bearer {ordinary_token}"
        listed = {tool["name"] for tool in await ops.listing(research_header)}
        assert VAULT_TOOLS.isdisjoint(listed)
        ops.begin_turn(research_token)
        refused = await ops.call(research_header, "looper_vault_write", {
            "path": "codex-mem/note.md", "content": "do not keep", "reason": "research note"})
        assert refused["error"]["code"] == "forbidden"
        assert not (root / "codex-mem" / "note.md").exists()

        ordinary = {tool["name"] for tool in await ops.listing(ordinary_header)}
        assert VAULT_TOOLS <= ordinary
        ops.begin_turn(ordinary_token)
        written = await ops.call(ordinary_header, "looper_vault_write", {
            "path": "codex-mem/kept.md", "content": "keep", "reason": "ordinary note"})
        assert written["status"] == "ok", written
        assert (root / "codex-mem" / "kept.md").read_text(encoding="utf-8") == "keep"

    run_db(test, monkeypatch)
