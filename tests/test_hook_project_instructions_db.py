"""A step's Worker run of a task with outside content, on a real PostgreSQL: with the outbound review's hook it still
gets the project's instructions, and its run record names what it was given.

Runs only when LOOPER_TEST_DATABASE_URL points at a disposable database.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from looper import child_env
from tests.db_support import DSN, run_db, until
from tests.fake_claude import fake_claude
from tests.test_outbound_db import _setup

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

_BODY = '''
import json, os, sys
prompt = open(sys.argv[sys.argv.index("--append-system-prompt-file") + 1], encoding="utf-8").read()
open(os.environ["SEEN"], "w").write(json.dumps({"argv": sys.argv[1:], "prompt": prompt}))
print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                  "result": json.dumps({"status": "completed", "changed_files": {}, "summary": "done"})}), flush=True)
'''


@pytest.fixture(autouse=True)
def _switch_forgotten() -> Any:
    from looper.agents import outbound_hook

    outbound_hook._known = False
    yield
    outbound_hook._known = False


@pytest.mark.parametrize("review", [True, False])
def test_a_workers_run_is_given_the_projects_instructions_with_or_without_the_hook(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, review: bool,
) -> None:
    from looper.agents import outbound_hook
    from looper.agents.bus import MessageBus
    from looper.agents.message import MessageEnvelope, MessageType, planner_address, worker_address
    from looper.agents.ops.room import RoomOps
    from looper.agents.room import RoomService
    from looper.agents.tiers.worker import WorkerConfig, WorkerPool
    from tests.test_room_db import _room_task

    seen = tmp_path / "seen.json"
    monkeypatch.setenv("SEEN", str(seen))
    monkeypatch.setattr(child_env, "_allowed", child_env._allowed | {"SEEN"})

    async def test(pool: Any) -> None:
        await _room_task(pool, room="off", operator_notes="off")
        await pool.execute("UPDATE tasks SET untrusted_inputs = '{leads}' WHERE id = 'task-r'")
        outbound_hook._known = review
        work = tmp_path / "work"
        (work / ".git").mkdir(parents=True)
        (work / "CLAUDE.md").write_text("Always run the linter.\n", encoding="utf-8")
        bus = MessageBus(runtime_root=tmp_path)
        workers = WorkerPool(config=WorkerConfig(claude_bin=fake_claude(tmp_path / "claude", _BODY)),
                             runtime_root=tmp_path / "runtime")
        workers.room_ops = RoomOps(RoomService(worker_pool=workers), url="http://127.0.0.1:9")
        results: list[MessageEnvelope] = []
        bus.subscribe_topic(MessageType.WORK_RESULT, results.append)
        await workers.start(bus)
        await asyncio.sleep(0)
        payload = {"task_id": "step-s2", "parent_task_id": "task-r", "step_key": "s2", "instruction": "do it",
                   "context": {"work_dir": str(work)}}
        try:
            await bus.publish(MessageEnvelope.create(
                source=planner_address("task-r"), target=worker_address("worker-2"), message_type=MessageType.WORK_ITEM,
                payload=payload))
            await until(lambda: results, "the run's result", timeout=30)
        finally:
            await workers.stop()
            await bus.shutdown()
        assert results[0].payload["status"] == "completed", results[0].payload
        run = json.loads(seen.read_text())
        assert run["argv"][run["argv"].index("--setting-sources") + 1] == ("" if review else "project")
        # With the hook Looper gives the file's text; without it Claude Code reads the file itself.
        assert ("Always run the linter." in run["prompt"]) is review
        metadata = await pool.fetchval("SELECT metadata FROM llm_records WHERE agent_id = 'worker-2' "
                                       "ORDER BY id DESC LIMIT 1")
        metadata = json.loads(metadata) if isinstance(metadata, str) else metadata
        given = metadata["project_instructions"]
        assert [(entry["path"], entry["delivery"]) for entry in given] == [
            ("CLAUDE.md", "injected" if review else "native")]

    run_db(test, monkeypatch, setup=_setup)
