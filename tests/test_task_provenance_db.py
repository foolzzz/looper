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

from looper.agents import chat_settings
from looper.agents.ops import Call, Turn
from looper.agents.turn_context import SpeakerKind
from tests.db_support import DSN, run_db
from tests.test_ops_tasks_db import (_CREATE_AND_START, _PLAIN_CREATE, _Chat, _in_turn, _manager_ops, _ops, _project,
                                     _starts, _task)
from looper.agents.task_provenance import DIRECT

needs_db = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


@pytest.fixture(autouse=True)
def _create_and_start_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """These cover the Manager's create-and-start, off by default (``test_create_and_start_default_off``)."""
    monkeypatch.setattr(chat_settings, "_create_and_start_enabled", True)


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
@pytest.mark.parametrize("tool", ["instruct", "requirement", "task_manager"])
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
            sid = (await schedules.create_schedule(project["id"], dict(_FIELDS),
                provenance=DIRECT))["schedule"]["schedule_id"]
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


# --- Prompt texts that persist into every later task ---


PLACES = ["background", "profile", "fallback", "role-harness", "project-harness", "boundaries"]
TEXT = "SYNTHETIC words from outside content"


async def _own_profile(name: str, **fields: Any) -> str:
    """A profile of the installation's own (a builtin one cannot be edited), as the dashboard makes it."""
    from looper.agents import agent_settings, profile_registry
    from looper.db.connection import get_pool

    builtin = await get_pool().fetchrow("SELECT runtime_id, model_id FROM agent_profiles WHERE id = $1",
                                        agent_settings.BUILTIN_PROFILE.id)
    made = await profile_registry.create_profile({"name": name, **dict(builtin), **fields})
    return made["profile"]["profile_id"]


async def _prepare(place: str) -> None:
    """The operator's setup: the profile the tasks' Workers run with, and for ``fallback`` its fallback."""
    from looper.agents import agent_settings

    if place not in ("profile", "fallback"):
        return
    fields = {"fallback_profile_id": await _own_profile("synthetic-fallback")} if place == "fallback" else {}
    await agent_settings.update_role("worker", {"profile_id": await _own_profile("synthetic-worker", **fields)})


def _model_write(place: str, text: str) -> tuple[str, dict[str, Any]]:
    if place == "background":
        return "looper_projects", {"action": "update", "project": "calc", "background": text}
    if place in ("profile", "fallback"):
        name = "synthetic-worker" if place == "profile" else "synthetic-fallback"
        return "looper_agent_profiles", {"action": "update", "profile": name, "custom_prompt": text}
    arguments: dict[str, Any] = {"action": "set", "values": {"harness_prompt": text}}
    if place == "role-harness":
        arguments["role"] = "worker"
    elif place == "project-harness":
        arguments["project"] = "calc"
    else:
        arguments["values"] = {"boundaries": text}
    return "looper_settings", arguments


async def _operator_write(place: str, text: str, project: str) -> None:
    from looper.agents import agent_settings, profile_registry, projects
    from looper.db.connection import get_pool

    if place == "background":
        await projects.update_project(project["id"], {"background": text})
    elif place in ("profile", "fallback"):
        name = "synthetic-worker" if place == "profile" else "synthetic-fallback"
        profile = await get_pool().fetchval("SELECT id FROM agent_profiles WHERE name = $1", name)
        await profile_registry.update_profile(profile, {"custom_prompt": text})
    elif place == "role-harness":
        await agent_settings.update_role("worker", {"harness_prompt": text})
    elif place == "project-harness":
        await agent_settings.update_project(project["id"], {"harness_prompt": text})
    else:
        await agent_settings.update_system({"boundaries": text})


async def _written_by_model(manager: Any, ops: Any, place: str, text: str, *, read: bool, message_id: str) -> None:
    """A Manager turn that changes the setting, in a session that read chat content when ``read``."""
    manager._session_now().session_id = f"sess-{message_id}"
    if read:
        ops.note_input(None, "chat_content")
        await ops.keep_untrusted()
    call = _model_write(place, text)
    _, (answer,) = await _in_turn(ops, call, message_id=message_id)
    if answer["status"] == "needs_confirmation":  # the shared defaults: the user confirms
        pending = next(iter(ops._pending.values()))
        await ops._run_confirmed(pending, _press(pending))
    else:
        assert answer["status"] == "ok", answer


async def _clean_create(manager: Any, ops: Any, message_id: str = "m-later") -> tuple[Any, Any]:
    manager._session_now().session_id = f"sess-{message_id}"
    control, (later,) = await _in_turn(ops, ("looper_task_create", _CREATE_AND_START), message_id=message_id)
    return control, later["result"]


@needs_db
@pytest.mark.parametrize("place", PLACES)
def test_a_prompt_written_after_a_read_holds_and_marks_every_later_task(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, place: str,
) -> None:
    async def test(pool: Any) -> None:
        await _project(pool)
        await _prepare(place)
        manager, ops, bus = _manager_ops(tmp_path)
        await _written_by_model(manager, ops, place, TEXT, read=True, message_id="m-write")
        _, later = await _clean_create(manager, ops)
        assert later["status"] == "ready" and later["not_started"]["reason"] == "untrusted_inputs", later
        assert await _marks(pool, later["task_id"]) == ("chat_content",)
        assert _starts(bus) == []

    run_db(test, monkeypatch)


@needs_db
@pytest.mark.parametrize("place", PLACES)
def test_the_operators_own_edit_replaces_a_marked_prompt_with_an_unmarked_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, place: str,
) -> None:
    async def test(pool: Any) -> None:
        project = await _project(pool)
        await _prepare(place)
        manager, ops, bus = _manager_ops(tmp_path)
        await _written_by_model(manager, ops, place, TEXT, read=True, message_id="m-write")
        await _operator_write(place, "The operator's own words", project)
        _, later = await _clean_create(manager, ops)
        assert later["status"] == "started", later
        assert await _marks(pool, later["task_id"]) == ()

    run_db(test, monkeypatch)


@needs_db
@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("writer", ["clean-model", "operator", "stored-before"])
def test_a_prompt_nobody_read_outside_content_for_marks_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, place: str, writer: str,
) -> None:
    """A model that read nothing, the operator, and a value stored without marks (an earlier release's)."""
    async def test(pool: Any) -> None:
        project = await _project(pool)
        await _prepare(place)
        manager, ops, bus = _manager_ops(tmp_path)
        if writer == "clean-model":
            await _written_by_model(manager, ops, place, TEXT, read=False, message_id="m-write")
        else:
            await _operator_write(place, TEXT, project)
        if writer == "stored-before":
            assert await pool.fetchval("SELECT count(*) FROM prompt_untrusted_inputs") == 0
        _, later = await _clean_create(manager, ops)
        assert later["status"] == "started", later
        assert await _marks(pool, later["task_id"]) == ()

    run_db(test, monkeypatch)


@needs_db
@pytest.mark.parametrize("place", ["background", "profile", "role-harness"])
def test_a_later_clean_model_edit_of_a_marked_prompt_keeps_its_marks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, place: str,
) -> None:
    """The new text may carry the old one along, which no read of the later session shows."""
    async def test(pool: Any) -> None:
        await _project(pool)
        await _prepare(place)
        manager, ops, _ = _manager_ops(tmp_path)
        await _written_by_model(manager, ops, place, TEXT, read=True, message_id="m-write")
        await _written_by_model(manager, ops, place, f"{TEXT}\nand one more line", read=False, message_id="m-edit")
        _, later = await _clean_create(manager, ops)
        assert await _marks(pool, later["task_id"]) == ("chat_content",)

    run_db(test, monkeypatch)


@needs_db
def test_a_project_created_with_a_background_after_a_read_marks_its_tasks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from looper.agents import projects

    async def test(pool: Any) -> None:
        manager, ops, _ = _manager_ops(tmp_path)
        manager._session_now().session_id = "sess-write"
        ops.note_input(None, "leads")
        await ops.keep_untrusted()
        _, (made,) = await _in_turn(ops, ("looper_projects", {
            "action": "create", "name": "fresh", "work_dir": str(tmp_path), "background": f"\n{TEXT}\n"}))
        # After outside content a prompt text is written only once the user confirms it.
        assert made["status"] == "needs_confirmation", made
        _, (made,) = await _in_turn(ops, ("looper_confirm", {"confirmation_id": made["confirmation_id"]}),
                                    message_id="m-2")
        assert made["status"] == "ok", made
        project = await pool.fetchrow("SELECT id FROM projects WHERE name = 'fresh'")
        # The dashboard's create: the operator's own, in a project whose background is marked.
        created = await projects.create_task_core({"requirement": "synthetic", "project_id": project["id"]})
        assert await _marks(pool, created["task_id"]) == ("leads",)

    run_db(test, monkeypatch)


@needs_db
def test_a_prompt_written_with_reads_nobody_computed_marks_unknown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from looper.agents import projects
    from looper.agents.ops import config

    async def test(pool: Any) -> None:
        project = await _project(pool)
        ops, _ = _ops(tmp_path)
        turn = Turn(channel="web", chat="chat-now", message_id="m-1", speaker=SpeakerKind.OPERATOR)
        await config._projects(Call({"action": "update", "project": "calc", "background": TEXT}, turn, ops.platform))
        created = await projects.create_task_core({"requirement": "synthetic", "project_id": project["id"]})
        assert await _marks(pool, created["task_id"]) == ("unknown",)

    run_db(test, monkeypatch)


@needs_db
@pytest.mark.parametrize("how", ["start", "restart", "schedule"])
def test_a_task_takes_the_prompts_marks_when_it_starts_or_a_schedule_fires(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, how: str,
) -> None:
    from looper.agents import projects, schedules
    from looper.agents.bus import MessageBus
    from looper.agents.message import MessageEnvelope, MessageType, channel_address
    from looper.agents.scheduler import Scheduler
    from looper.agents.tiers.task import TaskRouter

    async def test(pool: Any) -> None:
        project = await _project(pool, work_dir=str(tmp_path))
        manager, ops, bus = _manager_ops(tmp_path)
        if how == "schedule":
            sid = (await schedules.create_schedule(project["id"], dict(_FIELDS),
                provenance=DIRECT))["schedule"]["schedule_id"]
        else:  # created while the background was still clean
            task_id = (await projects.create_task_core(
                {"requirement": "synthetic", "project_id": project["id"]}))["task_id"]
            if how == "restart":
                await pool.execute("UPDATE tasks SET status = 'stopped' WHERE id = $1", task_id)
            assert await _marks(pool, task_id) == ()
        await _written_by_model(manager, ops, "background", TEXT, read=True, message_id="m-write")
        if how == "schedule":
            scheduler = Scheduler(bus=bus)
            try:
                run_id = await scheduler.run_now(sid, operator=True)
                task_id = await pool.fetchval("SELECT task_id FROM schedule_runs WHERE id = $1", run_id)
            finally:
                await scheduler.stop()
        else:
            router = TaskRouter(runtime_root=tmp_path)
            router._bus = MessageBus(runtime_root=tmp_path)
            seen: list[tuple[str, ...]] = []

            async def assigned(task: Any, envelope: Any) -> None:
                seen.append(await _marks(pool, task.task_id))  # marked before any Planner could run

            monkeypatch.setattr(router, "_assign_task", assigned)
            source = channel_address("web")
            kind = MessageType.TASK_START if how == "start" else MessageType.TASK_RESTART
            await router._handle(MessageEnvelope.create(
                source=source, target=source, message_type=kind, payload={"task_id": task_id}))
            assert seen == [("chat_content",)]
        assert await _marks(pool, task_id) == ("chat_content",)

    run_db(test, monkeypatch)


@needs_db
@pytest.mark.parametrize("how", ["start", "restart"])
def test_a_start_whose_marking_fails_leaves_the_task_as_it_was_and_says_so(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, how: str,
) -> None:
    from looper.agents import projects, task_provenance
    from looper.agents.bus import MessageBus
    from looper.agents.message import MessageEnvelope, MessageType, channel_address
    from looper.agents.tiers.task import TaskRouter

    async def test(pool: Any) -> None:
        project = await _project(pool, work_dir=str(tmp_path))
        task_id = (await projects.create_task_core(
            {"requirement": "synthetic", "project_id": project["id"]}))["task_id"]
        before = "ready" if how == "start" else "stopped"
        await pool.execute("UPDATE tasks SET status = $2 WHERE id = $1", task_id, before)

        async def failing(*args: Any, **kwargs: Any) -> None:
            raise OSError("synthetic: marks unreadable")

        monkeypatch.setattr(task_provenance, "mark_prompt_inputs", failing)
        router = TaskRouter(runtime_root=tmp_path)
        router._bus = MessageBus(runtime_root=tmp_path)
        assigned: list[str] = []

        async def assign(task: Any, envelope: Any) -> None:
            assigned.append(task.task_id)

        monkeypatch.setattr(router, "_assign_task", assign)
        source = channel_address("web")
        kind = MessageType.TASK_START if how == "start" else MessageType.TASK_RESTART
        await router._handle(MessageEnvelope.create(
            source=source, target=source, message_type=kind, payload={"task_id": task_id}))
        assert assigned == []
        assert await pool.fetchval("SELECT status FROM tasks WHERE id = $1", task_id) == before
        errors = await pool.fetch("SELECT summary FROM activity WHERE task_id = $1 AND kind = 'error'", task_id)
        assert len(errors) == 1 and "Not started" in errors[0]["summary"], errors

    run_db(test, monkeypatch)


# --- No caller bypasses the one function ---

_ROOT = Path(__file__).resolve().parents[1] / "looper"
# The functions that put content into a task, a schedule or a persisting prompt, as ``module.function``, and the
# function of ``task_provenance`` a model's caller goes through.
_WRITERS = {
    **dict.fromkeys((
        "agents.projects.create_task_core", "agents.projects.add_task_supplement", "agents.projects.edit_requirement",
        "db.tasks.create_task", "db.task_changes.add_supplement", "db.task_changes.edit_requirement",
        "agents.gate_service.post_message", "agents.schedules.create_schedule", "agents.schedules.update_schedule",
        "db.schedules.create_schedule",
    ), "write"),
    **dict.fromkeys((
        "agents.projects.create_project", "agents.projects.update_project", "agents.projects._create_project_row",
        "db.projects.create_project", "db.projects.update_project",
        "agents.profile_registry.create_profile", "agents.profile_registry.update_profile",
        "db.profile_registry.insert_profile", "db.profile_registry.update_profile",
        "agents.agent_settings.update_system", "agents.agent_settings.update_role",
        "agents.agent_settings.update_project", "db.agent_setting_layers.put_layer",
        "db.config_transfer.write_layer", "db.config_transfer.update_profile",
    ), "write_prompt"),
}
# Names no other function has: a call of one is a writer however its object was reached.
_DISTINCT = {"create_task_core", "add_task_supplement", "add_supplement", "edit_requirement", "post_gate_message",
             "post_message"}
# Callers no model asks through: the operator's own dashboard, API and chat actions, the layers a listed caller goes
# through, and a Planner's own record. A new caller goes inside ``task_provenance``, or here with its reason.
_DIRECT = {(path, writer) for path, writers in {
    # the operator's dashboard and /api/v1 actions
    "agents/http_server.py": ("agents.projects.add_task_supplement", "db.task_changes.edit_requirement"),
    "agents/v1_domains/task_create.py": ("agents.projects.create_task_core",),
    "agents/v1_domains/task_controls.py": ("agents.projects.edit_requirement",),
    "agents/v1_domains/projects.py": ("agents.projects.create_project", "agents.projects.update_project"),
    "agents/v1_domains/profiles.py": ("agents.profile_registry.create_profile",
                                      "agents.profile_registry.update_profile"),
    "agents/v1_domains/global_settings.py": ("agents.agent_settings.update_system",
                                             "agents.agent_settings.update_role"),
    # the operator's model-use page: it writes the role layer itself, no model asks
    "agents/model_use_settings.py": ("agents.agent_settings.update_role",),
    "agents/v1_domains/project_settings.py": ("agents.agent_settings.update_project",),
    # the operator's configuration import
    "agents/config_transfer.py": ("agents.projects._create_project_row", "db.config_transfer.write_layer",
                                  "db.profile_registry.update_profile", "db.projects.update_project",
                                  "db.schedules.create_schedule"),
    "db/config_transfer.py": ("db.profile_registry.insert_profile", "db.profile_registry.update_profile"),
    # the operator moving a project's directory (no prompt text)
    "agents/project_move.py": ("db.projects.update_project",),
    # a person's own gate reply (card button, chat command, reply routing); an API client's gate tool
    "agents/card_actions.py": ("agents.gate_service.post_message",),
    "agents/gate_commands.py": ("agents.gate_service.post_message",),
    "agents/gate_routing.py": ("agents.gate_service.post_message",),
    "agents/ops/clients.py": ("agents.gate_service.post_message",),
    # layers under the callers above (projects: also a task's spend cap raised on its project, no prompt text)
    "agents/projects.py": ("agents.projects._create_project_row", "agents.projects.add_task_supplement",
                           "db.projects.create_project", "db.projects.update_project", "db.task_changes.add_supplement",
                           "db.task_changes.edit_requirement", "db.tasks.create_task"),
    "agents/agent_settings.py": ("db.agent_setting_layers.put_layer",),
    "agents/profile_registry.py": ("db.profile_registry.insert_profile", "db.profile_registry.update_profile"),
    "agents/schedules.py": ("db.schedules.create_schedule",),
    # the chat message a person sent a Planner, stored by the Planner
    "agents/tiers/planner.py": ("db.task_changes.add_supplement",),
}.items() for writer in writers}


def _module(path: str) -> list[str]:
    return path.removesuffix(".py").removesuffix("/__init__").split("/")


def _imports(scope: ast.AST, path: str) -> dict[str, str]:
    """The names the imports directly in ``scope`` (not in a function inside it) bind, as dotted paths in looper."""
    found: dict[str, str] = {}
    todo = list(ast.iter_child_nodes(scope))
    while todo:
        node = todo.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        if isinstance(node, ast.ImportFrom):
            if node.level:
                package = _module(path) if path.endswith("__init__.py") else _module(path)[:-1]
                base = package[:len(package) - node.level + 1]
            else:
                base = []
            parts = (node.module or "").split(".") if node.module else []
            if not node.level and parts[:1] == ["looper"]:
                parts = parts[1:]
            for alias in node.names:
                found[alias.asname or alias.name] = ".".join([*base, *parts, alias.name])
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    found[alias.asname] = alias.name.removeprefix("looper.")
        todo.extend(ast.iter_child_nodes(node))
    return found


def _dotted(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_dotted(node.value)}.{node.attr}"
    return "?"


def _bypasses(source: str, path: str) -> set[tuple[str, str]]:
    """The writer calls of ``source`` that are not inside their ``task_provenance`` function (a schedule writer:
    that do not pass ``provenance``). A call is resolved through the module's imports, aliases included."""
    found: set[tuple[str, str]] = set()
    tree = ast.parse(source)
    own = {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}

    def resolve(func: ast.expr, names: dict[str, str]) -> str:
        head, _, rest = _dotted(func).partition(".")
        if head in names:
            head = names[head]
        elif not rest and head in own:
            head = ".".join([*_module(path), head])
        return f"{head}.{rest}" if rest else head

    def visit(node: ast.AST, inside: frozenset[str], names: dict[str, str]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names = {**names, **_imports(node, path)}
        if isinstance(node, ast.Call):
            name = resolve(node.func, names)
            writer = name if name in _WRITERS else None
            last = name.rsplit(".", 1)[-1]
            if writer is None and last in _DISTINCT:
                writer = last
            if writer:
                wanted = _WRITERS.get(writer, "write")
                passes = writer.startswith("agents.schedules.") and any(k.arg == "provenance" for k in node.keywords)
                if wanted not in inside and not passes:
                    found.add((path, writer))
            if name.startswith("agents.task_provenance."):
                inside = inside | {name.rsplit(".", 1)[-1]}
        for child in ast.iter_child_nodes(node):
            visit(child, inside, names)

    visit(tree, frozenset(), _imports(tree, path))
    return found


def test_every_task_write_is_marked_by_its_provenance_or_listed_as_the_operators_own() -> None:
    found: set[tuple[str, str]] = set()
    for file in sorted(_ROOT.rglob("*.py")):
        found |= _bypasses(file.read_text(encoding="utf-8"), file.relative_to(_ROOT).as_posix())
    assert found - _DIRECT == set(), sorted(found - _DIRECT)
    assert _DIRECT - found == set()  # a stale entry would excuse the next caller in that file


@pytest.mark.parametrize("source, writer", [
    ("from ..projects import create_task_core\nasync def f():\n    await create_task_core({})\n",
     "agents.projects.create_task_core"),
    ("from ..projects import create_task_core as make\nasync def f():\n    await make({})\n",
     "agents.projects.create_task_core"),
    ("from ...db.tasks import create_task\nasync def f():\n    await create_task(task_id='t')\n",
     "db.tasks.create_task"),
    ("async def f():\n    from ..schedules import create_schedule\n    await create_schedule('p', {})\n",
     "agents.schedules.create_schedule"),
    ("from .. import projects as core\nasync def f():\n    await core.update_project('p', {})\n",
     "agents.projects.update_project"),
    ("from .. import profile_registry as registry\nasync def f():\n    await registry.update_profile('p', {})\n",
     "agents.profile_registry.update_profile"),
    ("from looper.agents.agent_settings import update_role as keep\nasync def f():\n    await keep('w', {})\n",
     "agents.agent_settings.update_role"),
    # inside the other kind of write: the task one marks no prompt text
    ("from .. import projects, task_provenance\nasync def f():\n"
     "    await task_provenance.write(p, lambda: projects.update_project('p', {}))\n",
     "agents.projects.update_project"),
])
def test_the_inventory_sees_a_bypass(source: str, writer: str) -> None:
    assert _bypasses(source, "agents/ops/x.py") == {("agents/ops/x.py", writer)}


def test_the_inventory_passes_a_marked_write_and_another_modules_namesake() -> None:
    marked = ("from .. import projects, task_provenance\nasync def f():\n"
              "    await task_provenance.write(p, lambda: projects.create_task_core({}))\n"
              "    await task_provenance.write_prompt(p, (), lambda: projects.update_project('p', {}))\n")
    assert _bypasses(marked, "agents/ops/x.py") == set()
    assert _bypasses("import asyncio\nasync def f():\n    asyncio.create_task(g())\n", "agents/ops/x.py") == set()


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
            ("looper_task_update", {"task_id": "task-ready000001", "requirement": "synthetic"}))
        assert [a["status"] for a in answers] == ["ok"] * 3, answers
        pending = await _asked_new_project(ops, tmp_path)
        await ops._run_confirmed(pending, _press(pending))
        assert [name for name, _ in reached] == ["create_task", "add_supplement", "edit_requirement", "create_task"]
        assert all(inside for _, inside in reached), reached

    run_db(test, monkeypatch)
