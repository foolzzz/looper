"""Where a task write came from: every write a model asks for takes its turn's reads, and one nobody computed
counts as outside content (``agents.task_provenance``).

Runs only when LOOPER_TEST_DATABASE_URL points at a disposable database, but for the inventory of callers.
"""

from __future__ import annotations

import ast
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from looper.agents.ops import Call, Turn
from looper.agents.turn_context import SpeakerKind
from tests.db_support import DSN, run_db
from tests.test_ops_tasks_db import (_CREATE_AND_START, _PLAIN_CREATE, _Chat, _in_turn, _manager_ops, _ops, _project,
                                     _starts, _task)

needs_db = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


async def _marks(pool: Any, task_id: str) -> tuple[str, ...]:
    from looper.db import tasks

    return await tasks.untrusted_inputs(task_id, pool=pool)


# --- A routed chat session's tools ---


@needs_db
def test_a_routed_sessions_task_takes_what_that_session_read(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The reads are noted in the session's own turn; its tool calls come in outside it, as the endpoint's do."""
    from looper.agents import session_routing, session_tools_settings
    from looper.agents.ops import session_tools

    async def operator(_: Any) -> str:
        return "synthetic-operator"

    monkeypatch.setattr(session_tools_settings, "enabled", lambda: True)
    monkeypatch.setattr(session_tools, "operator_sender_id", operator)

    async def test(pool: Any) -> None:
        await _project(pool, name="Synthetic", work_dir=str(tmp_path))
        manager, ops, bus = _manager_ops(tmp_path)
        manager._session_now().session_id = "sess-main"
        session = manager._router.session(session_routing.SessionKey(
            session_routing.SessionKind.GROUP, "channel-lark", "oc_group"))
        session.session_loaded, session.session_id = True, "sess-group"
        key = session.key

        async def turn_of(message_id: str, *calls: tuple[str, dict[str, Any]], read: bool = False) -> list[Any]:
            turn = Turn(channel="lark", channel_id="channel-lark", chat="oc_group", group=True,
                        message_id=message_id, sender="synthetic-operator")
            ops.begin_turn(turn, binding=message_id, session_key=key)
            if read:  # the turn's input, rendered in the session's own context
                token = manager._current.set(session)
                try:
                    ops.note_input(turn, "chat_content")
                    await ops.keep_untrusted()
                finally:
                    manager._current.reset(token)
            try:
                answers = []
                for name, arguments in calls:
                    if arguments.get("task_id") == "$last":
                        arguments = {**arguments, "task_id": answers[-1]["result"]["task_id"]}
                    answers.append(await ops.call(name, arguments, binding=message_id, session_key=key))
                return answers
            finally:
                ops.end_turn(turn)

        create = ("looper_chat_task_create", {"title": "Shared", "requirement": "MEMBER WORDS",
                                              "project": "Synthetic"})
        start = ("looper_chat_task_control", {"task_id": "$last", "action": "start"})
        (first,) = await turn_of("m-1", create, read=True)
        assert await _marks(pool, first["result"]["task_id"]) == ("chat_content",), first
        # The next turn reads nothing new: the session still carries what it read.
        second, refused = await turn_of("m-2", create, start)
        assert await _marks(pool, second["result"]["task_id"]) == ("chat_content",), second
        assert refused["status"] == "error" and refused["error"]["code"] == "conflict", refused
        assert _starts(bus) == []

    run_db(test, monkeypatch)


# --- Confirmations ---


async def _asked_new_project(ops: Any, tmp_path: Path) -> Any:
    arguments = {**_CREATE_AND_START, "project": "brand-new", "work_dir": str(tmp_path)}
    _, (asked,) = await _in_turn(ops, ("looper_task_create", arguments))
    assert asked["status"] == "needs_confirmation", asked
    return next(iter(ops._pending.values()))


def _press(pending: Any) -> Turn:
    return Turn(channel=pending.asker.channel, chat=pending.asker.chat, message_id="card:synthetic",
                speaker=SpeakerKind.OPERATOR)


@needs_db
@pytest.mark.parametrize("case", ["asked-read", "pressing-session-read", "stored-without-reads"])
def test_a_confirmed_create_takes_the_asking_turns_reads_and_the_current_sessions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str,
) -> None:
    async def test(pool: Any) -> None:
        manager, ops, _ = _manager_ops(tmp_path)
        main = manager._session_now()
        main.session_id = "sess-asker"
        if case == "asked-read":
            ops.note_input(None, "chat_content")
            await ops.keep_untrusted()
        pending = await _asked_new_project(ops, tmp_path)
        main.session_id = "sess-other"  # the main session was replaced before the press
        if case == "pressing-session-read":
            ops.note_input(None, "leads")
            await ops.keep_untrusted()
        if case == "stored-without-reads":  # a confirmation stored by an earlier release
            pending = replace(pending, untrusted=None)
        result = await ops._run_confirmed(pending, _press(pending))
        expected = {"asked-read": ("chat_content",), "pressing-session-read": ("leads",),
                    "stored-without-reads": ("unknown",)}[case]
        assert await _marks(pool, result["task_id"]) == expected

    run_db(test, monkeypatch)


@needs_db
@pytest.mark.parametrize("stored", [True, False], ids=["with-reads", "without-reads"])
def test_a_restored_confirmation_card_keeps_the_asking_turns_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stored: bool,
) -> None:
    from looper.agents import card_actions

    async def enabled(*_: Any) -> bool:
        return True

    monkeypatch.setattr(card_actions, "enabled", enabled)

    async def test(pool: Any) -> None:
        manager, ops, _ = _manager_ops(tmp_path)
        manager._session_now().session_id = "sess-asker"
        ops.note_input(None, "chat_content")
        await ops.keep_untrusted()
        await _asked_new_project(ops, tmp_path)
        if not stored:
            assert await pool.execute("UPDATE card_actions SET payload = payload - 'untrusted'") == "UPDATE 1"
        restarted_manager, restarted, _ = _manager_ops(tmp_path)
        restarted_manager._session_now().session_id = "sess-new"
        assert await restarted.restore_confirmations() == 1
        pending = next(iter(restarted._pending.values()))
        result = await restarted._run_confirmed(pending, _press(pending))
        assert await _marks(pool, result["task_id"]) == (("chat_content",) if stored else ("unknown",))

    run_db(test, monkeypatch)


# --- Not computed ---


@needs_db
def test_a_model_call_whose_reads_were_not_computed_marks_unknown_and_holds_the_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from looper.agents.ops import tasks as task_tools

    async def test(pool: Any) -> None:
        await _project(pool)
        ops, bus = _ops(tmp_path, session="sess-synthetic")
        turn = Turn(channel="web", chat="chat-now", message_id="m-1", speaker=SpeakerKind.OPERATOR)
        created = await task_tools._create(Call(dict(_CREATE_AND_START), turn, ops.platform))
        assert created["status"] == "ready" and created["not_started"]["reason"] == "untrusted_inputs", created
        assert await _marks(pool, created["task_id"]) == ("unknown",)
        assert _starts(bus) == []

    run_db(test, monkeypatch)


@needs_db
@pytest.mark.parametrize("tool", ["instruct", "title", "requirement", "task_manager"])
def test_a_write_to_a_task_whose_reads_were_not_computed_marks_it_unknown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tool: str,
) -> None:
    from looper.agents.ops import task_manager, tasks as task_tools

    async def test(pool: Any) -> None:
        project = await _project(pool)
        await _task(pool, "task-provenance01", "executing" if tool == "instruct" else "init", project)
        ops, _ = _ops(tmp_path)
        turn = Turn(channel="web", chat="chat-now", message_id="m-1", speaker=SpeakerKind.OPERATOR)
        arguments = {"task_id": "task-provenance01"}
        if tool == "instruct":
            await task_tools._instruct(Call({**arguments, "text": "synthetic"}, turn, ops.platform))
        elif tool == "task_manager":
            await task_manager._requirement_set(SimpleNamespace(
                task_id="task-provenance01", arguments={"requirement": "synthetic"}, platform=ops.platform))
        else:
            await task_tools._update(Call({**arguments, tool: "synthetic"}, turn, ops.platform))
        assert await _marks(pool, "task-provenance01") == ("unknown",)

    run_db(test, monkeypatch)


@needs_db
def test_a_replayed_task_request_is_marked_unknown(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from looper.agents.bus import MessageBus
    from looper.agents.message import MessageEnvelope, MessageType, channel_address
    from looper.agents.tiers.task import TaskRouter

    async def test(pool: Any) -> None:
        project = await _project(pool)
        source = channel_address("web")
        router = TaskRouter.__new__(TaskRouter)
        await router._handle_task_request(MessageEnvelope.create(
            source=source, target=source, message_type=MessageType.TASK_REQUEST,
            payload={"task_id": "task-replayed0001", "project_id": project["id"], "requirement": "synthetic"}))
        assert await _marks(pool, "task-replayed0001") == ("unknown",)

    run_db(test, monkeypatch)


# --- Schedules ---


def _schedule_call(action: str, **arguments: Any) -> tuple[str, dict[str, Any]]:
    return "looper_schedules", {"action": action, **arguments}


_FIELDS = {"name": "nightly", "cron": "0 9 * * 1-5", "timezone": "UTC", "requirement": "MEMBER WORDS"}


@needs_db
@pytest.mark.parametrize("case", ["created-after-a-read", "created-clean", "changed-after-a-read",
                                  "created-without-stored-reads"])
def test_a_schedules_tasks_take_what_was_read_when_a_model_wrote_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str,
) -> None:
    from looper.agents import schedules
    from looper.agents.scheduler import Scheduler

    async def test(pool: Any) -> None:
        project = await _project(pool, work_dir=str(tmp_path))
        chat = _Chat(tmp_path)
        if case in ("created-after-a-read", "created-clean"):
            if case == "created-after-a-read":
                chat.ops.note_input(None, "chat_content")
            (made,) = await chat.say("确认", _schedule_call("create", project="calc", fields=_FIELDS))
            assert made["status"] == "ok", made
            sid = made["result"]["schedule"]["schedule_id"]
        else:  # one the dashboard made, or an earlier release: no reads are stored for it
            sid = (await schedules.create_schedule(project["id"], dict(_FIELDS)))["schedule"]["schedule_id"]
            if case == "changed-after-a-read":
                chat.ops.note_input(None, "leads")
                (changed,) = await chat.say("确认", _schedule_call("update", schedule=sid,
                                                                 fields={"requirement": "MORE MEMBER WORDS"}))
                assert changed["status"] == "ok", changed
        scheduler = Scheduler(bus=chat.bus)
        try:
            run_id = await scheduler.run_now(sid, operator=True)
            task_id = await pool.fetchval("SELECT task_id FROM schedule_runs WHERE id = $1", run_id)
            expected = {"created-after-a-read": ("chat_content",), "changed-after-a-read": ("leads",)}.get(case, ())
            assert await _marks(pool, task_id) == expected
            # A schedule's run starts as before, marked or not: enabling or running it was the user's word.
            assert [e.payload["task_id"] for e in chat.sent() if e.message_type.value == "task_start"] == [task_id]
        finally:
            await scheduler.stop()

    run_db(test, monkeypatch)


# --- No caller bypasses the one function ---

_ROOT = Path(__file__).resolve().parents[1] / "looper"
# The functions that put content into a task or a schedule, by how a caller names them.
_WRITERS = {"create_task_core", "add_task_supplement", "add_supplement", "edit_requirement", "rename_task",
            "post_gate_message", "post_message", "db_tasks.create_task", "tasks.create_task",
            "schedules.create_schedule", "schedules.update_schedule"}
# Callers no model asks through: the operator's own dashboard, API and chat actions, the layers a listed caller goes
# through, and a Planner's own record. A new caller goes inside ``task_provenance.write``, or here with its reason.
_DIRECT = {
    # the operator's dashboard and /api/v1 actions
    ("agents/http_server.py", "add_task_supplement"), ("agents/http_server.py", "edit_requirement"),
    ("agents/v1_domains/task_create.py", "create_task_core"),
    ("agents/v1_domains/task_controls.py", "edit_requirement"),
    ("agents/v1_domains/schedule_writes.py", "schedules.create_schedule"),
    ("agents/v1_domains/schedule_writes.py", "schedules.update_schedule"),
    # a person's own gate reply (card button, chat command, reply routing); an API client's gate tool
    ("agents/card_actions.py", "post_message"), ("agents/gate_commands.py", "post_message"),
    ("agents/gate_routing.py", "post_message"), ("agents/ops/clients.py", "post_message"),
    # layers under the callers above
    ("agents/projects.py", "add_supplement"), ("agents/projects.py", "add_task_supplement"),
    ("agents/projects.py", "edit_requirement"), ("agents/projects.py", "db_tasks.create_task"),
    # the chat message a person sent a Planner, stored by the Planner
    ("agents/tiers/planner.py", "add_supplement"),
}


def _name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _name(node.value).rsplit(".", 1)[-1]
        return f"{base}.{node.attr}"
    return ""


def _writer(name: str) -> str | None:
    if name in _WRITERS:
        return name
    last = name.rsplit(".", 1)[-1]
    return last if last in _WRITERS else None


def _bypasses(source: str, path: str) -> set[tuple[str, str]]:
    """The writer calls of ``source`` that are not inside ``task_provenance.write`` (a schedule writer: that do not
    pass ``provenance``)."""
    found: set[tuple[str, str]] = set()

    def visit(node: ast.AST, inside: bool) -> None:
        if isinstance(node, ast.Call):
            name = _name(node.func)
            writer = _writer(name)
            if writer and not inside and not (writer.startswith("schedules.")
                                              and any(k.arg == "provenance" for k in node.keywords)):
                found.add((path, writer))
            inside = inside or name == "task_provenance.write"
        for child in ast.iter_child_nodes(node):
            visit(child, inside)

    visit(ast.parse(source), False)
    return found


def test_every_task_write_is_marked_by_its_provenance_or_listed_as_the_operators_own() -> None:
    found: set[tuple[str, str]] = set()
    for file in sorted(_ROOT.rglob("*.py")):
        found |= _bypasses(file.read_text(encoding="utf-8"), file.relative_to(_ROOT).as_posix())
    assert found - _DIRECT == set()
    assert _DIRECT - found == set()  # a stale entry would excuse the next caller in that file


def test_the_inventory_sees_a_bypass() -> None:
    assert _bypasses("async def f():\n    await projects.create_task_core({})\n", "x.py") == {
        ("x.py", "create_task_core")}
    assert _bypasses("async def f():\n    await task_provenance.write(p, lambda: create_task_core({}))\n",
                     "x.py") == set()


# The low-level inserts, driven through each model caller: reached only inside the one function.
@needs_db
def test_model_callers_reach_the_inserts_only_through_the_one_function(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from looper.agents import task_provenance
    from looper.db import task_changes, tasks

    reached: list[tuple[str, bool]] = []

    def watch(module: Any, name: str) -> None:
        real = getattr(module, name)

        async def watched(*args: Any, **kwargs: Any) -> Any:
            reached.append((name, task_provenance.writing()))
            return await real(*args, **kwargs)

        monkeypatch.setattr(module, name, watched)

    async def test(pool: Any) -> None:
        project = await _project(pool)
        await _task(pool, "task-running0001", "executing", project)
        await _task(pool, "task-ready000001", "init", project)
        for module, name in ((tasks, "create_task"), (task_changes, "add_supplement"),
                             (task_changes, "edit_requirement")):
            watch(module, name)
        ops, _ = _ops(tmp_path, session="sess-synthetic")
        _, answers = await _in_turn(
            ops, ("looper_task_create", _PLAIN_CREATE),
            ("looper_task_instruct", {"task_id": "task-running0001", "text": "synthetic"}),
            ("looper_task_update", {"task_id": "task-ready000001", "requirement": "synthetic"}),
            ("looper_task_update", {"task_id": "task-ready000001", "title": "synthetic"}))
        assert [a["status"] for a in answers] == ["ok"] * 4, answers
        pending = await _asked_new_project(ops, tmp_path)
        await ops._run_confirmed(pending, _press(pending))
        assert [name for name, _ in reached] == ["create_task", "add_supplement", "edit_requirement",
                                                 "add_supplement", "create_task"]
        assert all(inside for _, inside in reached), reached

    run_db(test, monkeypatch)
