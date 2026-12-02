"""Every activity row carries the category its writer means; the work list never reads it back from ``kind``."""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from typing import Any

import pytest

from looper.agents.tiers import planner as planner_module
from looper.agents.tiers.planner import PlannerAgent
from looper.db.activity import NOTIFYING_CATEGORIES, ActivityCategory
from tests.test_planner_agent import FINAL_RESULT, WORK_OK, always, decide, drive, plan, step
from tests.test_planner_waits import GATE, _hold
from tests.test_planner_agent import WORK_FAILED
from looper.agents.message import MessageEnvelope, MessageType, planner_address
from tests.test_planner_agent import WEB, reply
from tests.test_planner_gates import _gate, _write, gate_reply, gates_on  # noqa: F401  (a fixture)
from tests.test_task_done_notify import _passed_on, _router, _status, _task

ROOT = Path(__file__).resolve().parent.parent / "looper"


def _rows(agent_db: Any) -> dict[str, str]:
    """Summary prefix -> category of every activity the code under test wrote."""
    return {str(call.kwargs.get("summary")): call.kwargs["category"] for call in agent_db.insert_activity.await_args_list}


def _category(agent_db: Any, prefix: str) -> ActivityCategory:
    found = {c for summary, c in _rows(agent_db).items() if summary.startswith(prefix)}
    assert len(found) == 1, (prefix, _rows(agent_db))
    return found.pop()


def test_the_notifying_categories_are_every_category_but_progress() -> None:
    assert set(NOTIFYING_CATEGORIES) == {"message", "gate_opened", "step_finished", "step_failed"}
    assert ActivityCategory.PROGRESS.value not in NOTIFYING_CATEGORIES


# The module-level helpers of these two files write one fixed category themselves and take none.
_FIXED_HELPERS = {"agents/ops/planner.py", "agents/ops/vault.py"}
_WRITERS = {"insert_activity", "_activity"}


def _unnamed_writes(source: str, *, helpers: bool = True) -> list[int]:
    """The lines of every activity write (the insert, or a Planner/Worker ``_activity`` helper) with no category,
    by attribute call or by bare name; plus every helper definition that does not require the category."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None
            if name in _WRITERS and not (name == "_activity" and not helpers) \
                    and not any(k.arg == "category" for k in node.keywords):
                found.append(node.lineno)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "_activity" and helpers:
            args = node.args
            names = [a.arg for a in args.kwonlyargs]
            if "category" in names and args.kw_defaults[names.index("category")] is not None:
                found.append(node.lineno)  # a default would let a writer leave it out
    return found


def test_every_activity_write_names_its_category() -> None:
    """A writer that leaves the category out would be read as progress by accident: none does."""
    missing = []
    for path in sorted(ROOT.rglob("*.py")):
        rel = str(path.relative_to(ROOT))
        missing += [f"{rel}:{n}" for n in _unnamed_writes(path.read_text(encoding="utf-8"),
                                                          helpers=rel not in _FIXED_HELPERS)]
    assert not missing
    raw = [p for p in sorted(ROOT.rglob("*.py")) if "INSERT INTO activity" in p.read_text(encoding="utf-8")
           and "category" not in p.read_text(encoding="utf-8")]
    assert not raw


@pytest.mark.parametrize("source", [
    "async def f(db):\n    await db.insert_activity(task_id='t', kind='k')\n",  # attribute call
    "async def f():\n    await insert_activity(task_id='t', kind='k')\n",  # bare name
    "async def f(self):\n    await self._activity('phase', 'x')\n",  # the helper, no category
    "async def f():\n    await _activity('t', 'p', 'x')\n",  # the helper by bare name
    "class A:\n    async def _activity(self, kind, summary, *, category=None): ...\n",  # a default
])
def test_the_gate_turns_red_when_a_write_leaves_the_category_out(source: str) -> None:
    assert _unnamed_writes(source)


def test_the_gate_accepts_named_writes_and_a_required_helper() -> None:
    source = ("class A:\n    async def _activity(self, kind, summary, *, category): ...\n"
              "    async def f(self):\n        await self._activity('p', 'x', category=C.PROGRESS)\n"
              "        await insert_activity(task_id='t', kind='k', category=C.MESSAGE)\n")
    assert _unnamed_writes(source) == []


@pytest.mark.usefixtures("agent_db")
class TestTheRouterStatus:
    @pytest.mark.parametrize(("status", "category"), [
        ("completed", ActivityCategory.STEP_FINISHED), ("failed", ActivityCategory.STEP_FAILED),
        ("executing", ActivityCategory.PROGRESS), ("waiting_user", ActivityCategory.PROGRESS),
    ])
    def test_the_final_status_is_typed_by_its_status_not_its_text(self, tmp_path: Path, agent_db: Any,
                                                                 status: str, category: ActivityCategory) -> None:
        router = _router(tmp_path)
        _task(router, channel="channel-telegram", notify=None)
        # The same text for every status: only the status decides.
        _passed_on(router, _status("task-n1", status, "进度更新: 1/2 完成"))
        assert _category(agent_db, "进度更新: 1/2 完成") is category


class TestThePlanner:
    def test_an_accepted_step_and_the_completed_task_finish(self, planner_claude: Any, agent_db: Any) -> None:
        drive(planner_claude(plan(step("s1")), decide("accept", summary="done")), always(WORK_OK))
        assert _category(agent_db, "Planner decision on step 1 (s1): accept") is ActivityCategory.STEP_FINISHED
        assert _category(agent_db, "All steps verified") is ActivityCategory.STEP_FINISHED
        assert _category(agent_db, "Planner started") is ActivityCategory.PROGRESS
        assert _category(agent_db, "Worker dispatched") is ActivityCategory.PROGRESS

    def test_a_failed_decision_and_the_failed_task_fail(self, planner_claude: Any, agent_db: Any) -> None:
        drive(planner_claude(plan(step("s1")), decide("fail", reason="no API")), always(WORK_FAILED))
        assert _category(agent_db, "Planner decision on step 1 (s1): fail") is ActivityCategory.STEP_FAILED
        assert _category(agent_db, "Task failed") is ActivityCategory.STEP_FAILED

    def test_a_retry_decision_is_progress(self, planner_claude: Any, agent_db: Any) -> None:
        drive(planner_claude(plan(step("s1")), decide("retry", feedback="again"), decide("accept", summary="ok")),
              always(WORK_OK))
        assert _category(agent_db, "Planner decision on step 1 (s1): retry") is ActivityCategory.PROGRESS

    def test_an_opened_gate_notifies(self, planner_claude: Any, agent_db: Any) -> None:
        agent_db.get_task_project.return_value = {"id": "p", "name": "calc", "description": "", "work_dir": "/w",
                                                  "background": "", "user_gates": "on"}

        async def scenario(h: Any) -> None:
            await h.start()
            await h.until(lambda: any(str(c.kwargs.get("summary")).startswith("Gate g1 opened")
                                      for c in agent_db.insert_activity.await_args_list))

        drive(planner_claude(plan(step("s1"), GATE)), _hold, scenario)
        assert _category(agent_db, "Gate g1 opened") is ActivityCategory.GATE_OPENED

    def test_a_planner_answer_in_a_gate_and_to_a_change_are_messages(
        self, planner_claude: Any, agent_db: Any, gates_on: None,
    ) -> None:
        claude = planner_claude(plan(GATE), gate_reply("Postgres is the safer default."),
                                reply({"reply": "Noted, the gate stays open.", "action": "none"}))

        async def scenario(h: Any) -> None:
            await h.start()
            await h.until(lambda: (_gate(agent_db) or {}).get("state") == "open")
            await _write(h, agent_db, "Which one is safer?")
            await h.until(lambda: any(s.startswith("Planner answered in gate") for s in _rows(agent_db)))
            await agent_db.store.add_supplement("t1", "Keep the gate", via="chat")
            await h.bus.publish(MessageEnvelope.create(source=WEB, target=planner_address("t1"),
                                                       message_type=MessageType.TASK_CHANGE, payload={"task_id": "t1"}))
            await h.until(lambda: any(s.startswith("Planner answered a change") for s in _rows(agent_db)))

        drive(claude, always(WORK_OK), scenario)
        assert _category(agent_db, "Planner answered in gate g1") is ActivityCategory.MESSAGE
        assert _category(agent_db, "Planner answered a change") is ActivityCategory.MESSAGE

    def test_the_helper_takes_the_category_it_is_told_and_refuses_none(self, agent_db: Any) -> None:
        agent = object.__new__(PlannerAgent)
        agent._task_id = "t1"

        async def run() -> None:
            await PlannerAgent._activity(agent, "phase", "told", worker="w", category=ActivityCategory.MESSAGE)
            with pytest.raises(TypeError):
                await PlannerAgent._activity(agent, "phase", "plain", worker="w")  # type: ignore[call-arg]

        asyncio.run(run())
        assert _rows(agent_db) == {"told": ActivityCategory.MESSAGE}


class TestTheWorker:
    def test_streamed_worker_text_is_progress_not_a_message(self, tmp_path: Path, agent_db: Any) -> None:
        from looper.agents.tiers.worker import WorkerConfig, WorkerPool
        from tests.test_agent_planner_worker import _MODEL_REQUEST, _fake_claude, _work_item

        async def run() -> None:
            claude = _fake_claude(tmp_path, _MODEL_REQUEST.replace("'working'", "'working on the parser now'") + (
                "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, "
                "'result': json.dumps({'status': 'completed', 'summary': 'ok'}), 'total_cost_usd': 0.1}))\n"))
            envelope = _work_item(tmp_path)
            envelope.payload["parent_task_id"] = "t1"
            await asyncio.wait_for(WorkerPool(config=WorkerConfig(claude_bin=claude), runtime_root=tmp_path)
                                   ._execute(envelope), timeout=10)

        asyncio.run(run())
        rows = [c.kwargs for c in agent_db.insert_activity.await_args_list if c.kwargs.get("kind") == "text"]
        assert [r["summary"] for r in rows] == ["working on the parser now"]
        assert {r["category"] for r in rows} == {ActivityCategory.PROGRESS}


def test_the_decision_table_holds_only_accept_and_fail() -> None:
    assert planner_module._DECISION_CATEGORY == {
        planner_module.Decision.ACCEPT: ActivityCategory.STEP_FINISHED,
        planner_module.Decision.FAIL: ActivityCategory.STEP_FAILED}
