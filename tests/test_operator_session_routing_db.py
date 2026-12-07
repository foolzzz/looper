"""A dashboard thread registered as an operator session runs in that session; every other message keeps its route.

The runtimes are stand-ins (``_Resident``) put in place before the first turn. Rows of ``operator_sessions`` are
written by the tests directly: nothing in the product creates one yet. Each routing scenario runs with session routing
off (the default) and on. Runs only when LOOPER_TEST_DATABASE_URL points at a disposable database.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from looper.agents import chat_settings, completion_events, lanes_settings, operator_identity, session_routing
from looper.agents.completion_service import CompletionService
from looper.agents.message import MANAGER_ADDRESS, TASK_ROUTER_ADDRESS, MessageEnvelope, MessageType
from looper.agents.session_routing import SessionKey, SessionKind
from looper.agents.tiers.manager_routing import (ARCHIVED_ORIGIN_NOTE, OPERATOR_ARCHIVED_REPLY,
                                                 REGISTRY_READ_ATTEMPTS, CompletionFallback, SessionRouter)
from looper.db import manager_sessions, operator_sessions, projects, tasks
from tests.db_support import DSN, until
from tests.lark_cli_stand_in import OPEN_ID, OTHER
from tests.test_manager_client_sessions_db import _client, _client_resident, _run, _sent, _thread
from tests.test_manager_session_routing_db import LARK, WEB, _Resident, _Rig, _web
from tests.test_task_agents_db import _profiles

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

THREAD_A, THREAD_B, THREAD_C = ("op-" + c * 32 for c in "abc")
OPERATOR_MARKER = "MARKER_OPERATOR_SESSION_c41e"


@pytest.fixture(params=[False, True], ids=["routing_off", "routing_on"])
def mode(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    async def operator(channel_id: str) -> str | None:
        return OPEN_ID if channel_id == LARK.agent_id else None

    monkeypatch.setattr(session_routing, "_routing_enabled", request.param)
    monkeypatch.setattr(session_routing, "_max_resident", 2)
    monkeypatch.setattr(operator_identity, "operator_sender_id", operator)
    return monkeypatch


async def _register(pool: Any, thread: str, state: str = "active", *, name: str | None = None) -> None:
    await pool.execute(
        "INSERT INTO operator_sessions (thread_id, manager_id, name, name_key, state, archived_at) "
        "VALUES ($1, 'manager', $2, $3, $4, CASE WHEN $4 = 'archived' THEN now() END)",
        thread, name or f"session {thread[3:6]}", f"session {thread[3:6]}", state)


def _operator_resident(rig: _Rig, thread: str, resident: _Resident) -> _Resident:
    rig.manager._router.session(session_routing.operator_key(thread)).claude = resident
    return resident


def _on(text: str, thread: str, *, source: Any = WEB, chat_type: str = "p2p", sender: str = OPEN_ID,
        client: dict[str, str] | None = None) -> MessageEnvelope:
    """A message whose chat id is ``thread``, from ``source``."""
    context: dict[str, Any] = {"session_id": thread} if source == WEB else {
        "chat_id": thread, "chat_type": chat_type, "sender_id": sender, "message_id": f"om_{text}"}
    if client is not None:
        context["client"] = client
    return MessageEnvelope.create(source=source, target=MANAGER_ADDRESS, message_type=MessageType.USER_MESSAGE,
                                  payload={"text": text, "channel_context": context},
                                  metadata={"origin_channel_id": source.agent_id})


def _operator_text(thread: str) -> str:
    return session_routing.operator_key(thread).text


def test_a_registered_active_thread_runs_in_its_operator_session(mode: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(rig: _Rig, pool: Any) -> None:
        await _register(pool, THREAD_A)
        a = _operator_resident(rig, THREAD_A, _Resident("sess-op-a"))
        assert await rig.reply(await _sent(rig, pool, _on(f"hello {OPERATOR_MARKER}", THREAD_A))) == "sess-op-a 回复 1"
        assert any(OPERATOR_MARKER in turn for turn in a.turns) and rig.main.turns == []
        row = await manager_sessions.get("manager", _operator_text(THREAD_A))
        assert row is not None and row["kind"] == "operator" and row["session_id"] == "sess-op-a"
        assert (row["channel_id"], row["chat"]) == ("web", THREAD_A)
        # Main still answers the ordinary dashboard chat, in its own session.
        assert await rig.reply(await _sent(rig, pool, _web("main chat"))) == "sess-main 回复 1"
        assert len(a.turns) == 1

    _run(test, mode, tmp_path)


def test_named_reset_stores_the_profile_and_launches_the_next_turn_with_it(
        mode: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(rig: _Rig, pool: Any) -> None:
        await _profiles(pool)
        await _register(pool, THREAD_A)
        resident = _operator_resident(rig, THREAD_A, _Resident("sess-op-a"))
        await rig.reply(await _sent(rig, pool, _on("before reset", THREAD_A)))

        reset = _on("/new", THREAD_A)
        reset.payload["new_session_profile_id"] = "agent-sonnet"
        await rig.reply(await _sent(rig, pool, reset))
        assert (await operator_sessions.get("manager", THREAD_A))["selected_profile_id"] == "agent-sonnet"
        saved = await manager_sessions.get("manager", _operator_text(THREAD_A))
        assert saved["session_id"] is None and saved["clean_start"]

        await rig.reply(await _sent(rig, pool, _on("after reset", THREAD_A)))
        launched = await manager_sessions.get("manager", _operator_text(THREAD_A))
        assert launched["profile_id"] == "agent-sonnet"
        assert len(resident.starts) == 2
        command = resident.starts[-1]
        assert "--resume" not in command and command[command.index("--model") + 1] == "sonnet"

    _run(test, mode, tmp_path)


@pytest.mark.parametrize("profile_id", ["no-such-profile", "agent-one-off"])
def test_named_reset_refuses_the_same_profiles_as_main_without_resetting(
        mode: pytest.MonkeyPatch, tmp_path: Path, profile_id: str) -> None:
    async def test(rig: _Rig, pool: Any) -> None:
        await _profiles(pool)
        await _register(pool, THREAD_A)
        await operator_sessions.select_profile("manager", THREAD_A, "agent-sonnet")

        async def reset_result(message: MessageEnvelope) -> dict[str, Any]:
            message.payload["new_session_profile_id"] = profile_id
            await rig.reply(await _sent(rig, pool, message))
            return rig.replies[message.message_id][-1].payload

        main = await reset_result(_web("/new"))
        _operator_resident(rig, THREAD_A, _Resident("sess-op-a"))
        await rig.reply(await _sent(rig, pool, _on("before reset", THREAD_A)))
        registry_before = await operator_sessions.get("manager", THREAD_A)
        session_before = await manager_sessions.get("manager", _operator_text(THREAD_A))
        named = await reset_result(_on("/new", THREAD_A))
        assert main["error"] and named["error"] == main["error"]
        assert named["outcome"] == main["outcome"] == "failed"
        assert await operator_sessions.get("manager", THREAD_A) == registry_before
        assert await manager_sessions.get("manager", _operator_text(THREAD_A)) == session_before

    _run(test, mode, tmp_path)


def test_an_unregistered_op_thread_goes_to_main_and_makes_no_session(mode: pytest.MonkeyPatch,
                                                                    tmp_path: Path) -> None:
    async def test(rig: _Rig, pool: Any) -> None:
        assert await rig.reply(await _sent(rig, pool, _on("hello", THREAD_C))) == "sess-main 回复 1"
        assert _operator_text(THREAD_C) not in rig.manager._sessions
        assert await manager_sessions.get("manager", _operator_text(THREAD_C)) is None

    _run(test, mode, tmp_path)


def test_a_thread_archived_between_send_and_dispatch_is_answered_by_the_router_and_main_gets_nothing(
        mode: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(rig: _Rig, pool: Any) -> None:
        await _register(pool, THREAD_A, "archived")
        a = _operator_resident(rig, THREAD_A, _Resident("sess-op-a"))
        assert await rig.reply(await _sent(rig, pool, _on("late message", THREAD_A))) == OPERATOR_ARCHIVED_REPLY
        assert rig.main.turns == [] and a.turns == [] and not a.started
        assert await manager_sessions.get("manager", _operator_text(THREAD_A)) is None
        # Restored (the row turned active): the same thread now runs in its session.
        await pool.execute("UPDATE operator_sessions SET state = 'active', archived_at = NULL WHERE thread_id = $1",
                           THREAD_A)
        assert await rig.reply(await _sent(rig, pool, _on("again", THREAD_A))) == "sess-op-a 回复 1"
        assert rig.main.turns == []

    _run(test, mode, tmp_path)


def test_items_queued_before_the_archive_do_not_start_the_process(mode: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The row is read again when the worker takes an item: a message queued while the session was active is
    answered with the archived reply, a completion is told in main, and no process starts."""
    mode.setattr(chat_settings, "_completion_turns", chat_settings.CompletionTurns.DM_ONLY)
    original = SessionRouter._archived_while_queued

    async def test(rig: _Rig, pool: Any) -> None:
        async def archive_first(self: SessionRouter, item: Any) -> bool:
            # The archive lands after the item was queued and before the worker takes it.
            await pool.execute("UPDATE operator_sessions SET state = 'archived', archived_at = now() "
                               "WHERE thread_id = $1 AND state = 'active'", THREAD_A)
            return await original(self, item)

        mode.setattr(SessionRouter, "_archived_while_queued", archive_first)
        await _register(pool, THREAD_A)
        a = _operator_resident(rig, THREAD_A, _Resident("sess-op-a"))
        assert await rig.reply(await _sent(rig, pool, _on("queued, then archived", THREAD_A))) == OPERATOR_ARCHIVED_REPLY
        assert a.turns == [] and not a.started and rig.main.turns == []
        # A completion queued for the active session, archived before its turn.
        await pool.execute("UPDATE operator_sessions SET state = 'active', archived_at = NULL WHERE thread_id = $1",
                           THREAD_A)
        await _task(pool, tmp_path, THREAD_A)
        reply = await _complete(rig, THREAD_A)
        assert reply.payload["chat_session_id"] == THREAD_A
        assert a.turns == [] and not a.started
        assert len(rig.main.turns) == 1 and rig.main.turns[0].count(ARCHIVED_ORIGIN_NOTE) == 1

    _run(test, mode, tmp_path)


@pytest.mark.parametrize("archived", [False, True], ids=["row_active", "row_archived"])
def test_a_deadline_expiring_during_the_registry_read_falls_back_once_and_starts_no_turn(
        mode: pytest.MonkeyPatch, tmp_path: Path, archived: bool) -> None:
    """The worker awaits the registry row before it starts a completion. If the queue deadline expires the batch
    during that await, the batch falls back once and neither a turn nor a second redispatch follows."""
    mode.setattr(chat_settings, "_completion_turns", chat_settings.CompletionTurns.DM_ONLY)
    mode.setattr(lanes_settings, "enabled", lambda: True)
    original = SessionRouter._archived_while_queued

    async def test(rig: _Rig, pool: Any) -> None:
        router: SessionRouter = rig.manager._router
        fallbacks: list[str] = []
        fall_back = rig.manager._fall_back_completion

        async def count(batch: Any, reason: str, state: Any, **kwargs: Any) -> Any:
            fallbacks.append(reason)
            return await fall_back(batch, reason, state, **kwargs)

        async def expire_during_read(self: SessionRouter, item: Any) -> bool:
            if archived:
                await pool.execute("UPDATE operator_sessions SET state = 'archived', archived_at = now() "
                                   "WHERE thread_id = $1", THREAD_A)
            self._expire_completion(self.session(session_routing.operator_key(THREAD_A)), item)
            return await original(self, item)

        mode.setattr(rig.manager, "_fall_back_completion", count)
        mode.setattr(SessionRouter, "_archived_while_queued", expire_during_read)
        await _register(pool, THREAD_A)
        a = _operator_resident(rig, THREAD_A, _Resident("sess-op-a"))
        await _task(pool, tmp_path, THREAD_A)
        await _complete(rig, THREAD_A)
        await until(lambda: len(fallbacks) >= 1, timeout=30)
        await asyncio.sleep(0.5)  # a second fall-back or a turn would have shown up by now
        assert fallbacks == ["queue_deadline"]
        assert a.turns == [] and not a.started and rig.main.turns == []
        assert router.queued_count(router.session(session_routing.operator_key(THREAD_A))) == 0

    _run(test, mode, tmp_path)


def test_no_other_entry_point_reaches_a_registered_thread_s_session(mode: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A chat id equal to a registered thread id, from a client, Lark (direct and group) or Telegram, never routes to
    the operator session; each message is answered by the session it would have had without the registry."""
    async def test(rig: _Rig, pool: Any) -> None:
        await _register(pool, THREAD_A)
        operator = _operator_resident(rig, THREAD_A, _Resident("sess-op-a"))
        await _thread(pool, THREAD_A, "client-a")  # the client owns the id as its own thread
        client = _client_resident(rig, "client-a", _Resident("sess-client"))
        assert await rig.reply(await _sent(
            rig, pool, _client("from a client", "client-a", THREAD_A))) == "sess-client 回复 1"
        # Lark direct chat of the operator, a group, another sender's direct chat.
        rig.group(THREAD_A, _Resident("sess-group"))
        rig.manager._router.session(SessionKey(SessionKind.DM, LARK.agent_id, THREAD_A)).claude = _Resident("sess-dm")
        for message in (_on("lark dm", THREAD_A, source=LARK, sender=OPEN_ID),
                        _on("lark group", THREAD_A, source=LARK, chat_type="group", sender=OTHER),
                        _on("lark other dm", THREAD_A, source=LARK, sender=OTHER)):
            await rig.bus.publish(message)
            await rig.reply(message)
        # A Telegram chat id is numeric, so it cannot equal a thread id; the router's lookup is still shut for the channel.
        reads: list[str] = []
        read = operator_sessions.get

        async def spy(manager_id: str, thread_id: str, **kwargs: Any) -> Any:
            reads.append(thread_id)
            return await read(manager_id, thread_id, **kwargs)

        mode.setattr(operator_sessions, "get", spy)
        for channel in ("telegram", "lark", "lark_bot", "api"):
            assert await rig.manager._router._operator_row(_origin(THREAD_A, channel=channel)) is None
        assert reads == []
        assert operator.turns == [] and not operator.started
        assert await manager_sessions.get("manager", _operator_text(THREAD_A)) is None
        assert len(client.turns) == 1

    _run(test, mode, tmp_path)


def test_a_client_message_with_a_registered_thread_id_stays_in_the_clients_session(mode: pytest.MonkeyPatch,
                                                                                  tmp_path: Path) -> None:
    async def test(rig: _Rig, pool: Any) -> None:
        await _register(pool, THREAD_A)
        await _register(pool, THREAD_B, "archived")
        for thread in (THREAD_A, THREAD_B):
            await _thread(pool, thread, "client-a")
        operator = _operator_resident(rig, THREAD_A, _Resident("sess-op-a"))
        client = _client_resident(rig, "client-a", _Resident("sess-client"))
        assert await rig.reply(await _sent(rig, pool, _client("one", "client-a", THREAD_A))) == "sess-client 回复 1"
        # An archived thread's id from a client is not answered with the archived reply either.
        assert await rig.reply(await _sent(rig, pool, _client("two", "client-a", THREAD_B))) == "sess-client 回复 2"
        assert operator.turns == [] and rig.main.turns == [] and len(client.turns) == 2

    _run(test, mode, tmp_path)


def test_operator_sessions_resume_on_demand_within_max_resident(mode: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(rig: _Rig, pool: Any) -> None:
        await _register(pool, THREAD_A)
        await _register(pool, THREAD_B)
        a = _operator_resident(rig, THREAD_A, _Resident("sess-a"))
        b = _operator_resident(rig, THREAD_B, _Resident("sess-b"))
        await rig.reply(await _sent(rig, pool, _web("你好")))  # main holds a process
        assert rig.main.started
        assert await rig.reply(await _sent(rig, pool, _on("one", THREAD_A))) == "sess-a 回复 1"
        assert await rig.reply(await _sent(rig, pool, _on("two", THREAD_B))) == "sess-b 回复 1"
        # The cap is two: main plus one operator session. A was stopped for B.
        started = [session for session in (a, b) if session.started]
        assert len(started) <= 1 and rig.main.started
        # A is resumed on demand, on its own saved session, and B makes room again.
        assert await rig.reply(await _sent(rig, pool, _on("three", THREAD_A))) == "sess-a 回复 2"
        assert len(a.starts) == 2 and len(b.turns) == 1
        row = await manager_sessions.get("manager", _operator_text(THREAD_A))
        assert row is not None and row["session_id"] == "sess-a"
        assert sum(1 for session in (a, b) if session.started) <= 1

    _run(test, mode, tmp_path)


# --- Completions ---

async def _task(pool: Any, root: Path, thread: str, task_id: str = "op-task") -> None:
    project = await projects.create_project(name=f"synthetic-{task_id}", work_dir=str(root), pool=pool)
    await tasks.create_task(task_id=task_id, requirement="r", project_id=project["id"], title="Synthetic task",
                            status="completed", origin_thread=thread, origin_channel_id="channel-web", pool=pool)


def _goal_status(thread: str, task_id: str = "op-task") -> MessageEnvelope:
    return MessageEnvelope.create(
        source=TASK_ROUTER_ADDRESS, target=MANAGER_ADDRESS, message_type=MessageType.GOAL_STATUS,
        payload={"task_id": task_id, "goal_id": "synthetic-goal", "status": "completed", "summary": "Synthetic result"},
        metadata={"origin_thread": thread, "origin_channel_id": "channel-web", "task_title": "Synthetic task"})


async def _complete(rig: _Rig, thread: str) -> MessageEnvelope:
    """End a task started in ``thread`` and let the completion service wake the Manager; the reply is the one
    envelope the web channel receives."""
    queue = rig.bus.get_queue(WEB.agent_id)
    await rig.manager._handle_goal_status(_goal_status(thread))
    service = CompletionService(bus=rig.bus, manager_running=lambda _: True, running_managers=lambda: ["manager"])
    await service.run_once(now=datetime.now(timezone.utc) + timedelta(seconds=61))
    await until(lambda: any(item.message_type is MessageType.AGENT_REPLY for item in list(queue._queue)), timeout=30)
    return next(item for item in list(queue._queue) if item.message_type is MessageType.AGENT_REPLY)


def _origin(thread: str | None, *, channel: str = "web", group: bool = False) -> dict[str, Any]:
    return {"channel": channel, "channel_id": "channel-web", "chat": thread, "sender": None, "group": group}


def test_completion_route_follows_the_registry_and_reads_it_every_time(mode: pytest.MonkeyPatch,
                                                                      tmp_path: Path) -> None:
    async def test(rig: _Rig, pool: Any) -> None:
        router: SessionRouter = rig.manager._router
        await _register(pool, THREAD_A)
        await _register(pool, THREAD_B, "archived")
        route = await router.completion_route(_origin(THREAD_A))
        assert (route.key, route.fallback) == (session_routing.operator_key(THREAD_A), None)
        route = await router.completion_route(_origin(THREAD_B))
        assert (route.key, route.fallback) == (session_routing.MAIN_KEY, CompletionFallback.SESSION_ARCHIVED)
        # No cache: archiving the active row changes the next answer.
        await pool.execute("UPDATE operator_sessions SET state = 'archived', archived_at = now() WHERE thread_id = $1",
                           THREAD_A)
        assert (await router.completion_route(_origin(THREAD_A))).fallback is CompletionFallback.SESSION_ARCHIVED
        # Not registered, an ordinary dashboard thread, and another channel's chat with a registered id: no operator
        # route and no fallback.
        for origin in (_origin(THREAD_C), _origin("session-web-1"), _origin(None),
                       _origin(THREAD_A, channel="lark"), _origin(THREAD_A, channel="telegram"),
                       _origin(THREAD_A, channel="lark", group=True)):
            route = await router.completion_route(origin)
            assert route.fallback is None and route.key.kind is not session_routing.SessionKind.OPERATOR, origin
        assert (await router.completion_key(_origin(THREAD_C))) == session_routing.MAIN_KEY

    _run(test, mode, tmp_path)


def test_a_completion_of_an_active_operator_thread_is_told_in_that_session(mode: pytest.MonkeyPatch,
                                                                          tmp_path: Path) -> None:
    mode.setattr(chat_settings, "_completion_turns", chat_settings.CompletionTurns.DM_ONLY)

    async def test(rig: _Rig, pool: Any) -> None:
        await _register(pool, THREAD_A)
        await _task(pool, tmp_path, THREAD_A)
        a = _operator_resident(rig, THREAD_A, _Resident("sess-op-a"))
        reply = await _complete(rig, THREAD_A)
        assert reply.payload["chat_session_id"] == THREAD_A
        assert len(a.turns) == 1 and "[COMPLETION]" in a.turns[0]
        assert ARCHIVED_ORIGIN_NOTE not in a.turns[0]
        assert rig.main.turns == []

    _run(test, mode, tmp_path)


def test_a_completion_of_an_archived_thread_is_told_in_main_with_the_one_line_note(mode: pytest.MonkeyPatch,
                                                                                  tmp_path: Path) -> None:
    mode.setattr(chat_settings, "_completion_turns", chat_settings.CompletionTurns.DM_ONLY)

    async def test(rig: _Rig, pool: Any) -> None:
        await _register(pool, THREAD_A, "archived", name="Secret archived name")
        await _task(pool, tmp_path, THREAD_A)
        a = _operator_resident(rig, THREAD_A, _Resident("sess-op-a"))
        reply = await _complete(rig, THREAD_A)
        assert reply.payload["chat_session_id"] == THREAD_A  # the reply still goes to the task's thread
        assert a.turns == [] and not a.started
        assert len(rig.main.turns) == 1 and "[COMPLETION]" in rig.main.turns[0]
        assert rig.main.turns[0].count(ARCHIVED_ORIGIN_NOTE) == 1
        assert "Secret archived name" not in rig.main.turns[0]  # the note names no session

    _run(test, mode, tmp_path)


def _failing_registry(mode: pytest.MonkeyPatch, failures: int) -> list[str]:
    """Make the next ``failures`` registry reads raise; the list holds every read's thread."""
    reads: list[str] = []
    read = operator_sessions.get

    async def flaky(manager_id: str, thread_id: str, **kwargs: Any) -> Any:
        reads.append(thread_id)
        if len(reads) <= failures:
            raise ConnectionError("synthetic registry outage")
        return await read(manager_id, thread_id, **kwargs)

    mode.setattr(operator_sessions, "get", flaky)
    mode.setattr(completion_events, "RETRY_SECONDS", 0.0)
    return reads


def test_a_completion_survives_a_short_registry_outage(mode: pytest.MonkeyPatch, tmp_path: Path) -> None:
    mode.setattr(chat_settings, "_completion_turns", chat_settings.CompletionTurns.DM_ONLY)

    async def test(rig: _Rig, pool: Any) -> None:
        await _register(pool, THREAD_A)
        await _task(pool, tmp_path, THREAD_A)
        a = _operator_resident(rig, THREAD_A, _Resident("sess-op-a"))
        reads = _failing_registry(mode, REGISTRY_READ_ATTEMPTS - 1)
        reply = await _complete(rig, THREAD_A)
        assert reply.payload["chat_session_id"] == THREAD_A
        assert len(a.turns) == 1 and rig.main.turns == []
        assert len(reads) > REGISTRY_READ_ATTEMPTS - 1

    _run(test, mode, tmp_path)


def test_a_completion_gives_up_on_an_unreadable_registry_without_telling_main(mode: pytest.MonkeyPatch,
                                                                             tmp_path: Path) -> None:
    """The reads are bounded: after ``REGISTRY_READ_ATTEMPTS`` the claimed events fall back to their notices (no
    session turn, nothing in main) and the task's activity says why."""
    mode.setattr(chat_settings, "_completion_turns", chat_settings.CompletionTurns.DM_ONLY)

    async def test(rig: _Rig, pool: Any) -> None:
        await _register(pool, THREAD_A)
        await _task(pool, tmp_path, THREAD_A)
        a = _operator_resident(rig, THREAD_A, _Resident("sess-op-a"))
        reads = _failing_registry(mode, 50)  # an unbounded loop would outlast the outage and tell the session
        reply = await _complete(rig, THREAD_A)
        assert reply.payload["chat_session_id"] == THREAD_A  # the recorded notice reaches the thread
        assert a.turns == [] and rig.main.turns == []
        assert len(reads) == REGISTRY_READ_ATTEMPTS
        states = await pool.fetch("SELECT state, reason FROM manager_events WHERE task_id = 'op-task'")
        assert [(r["state"], r["reason"]) for r in states] == [("fallback", "turn_failed")]
        activity = await pool.fetchval(
            "SELECT count(*) FROM activity WHERE task_id = 'op-task' AND metadata->>'reason' = "
            "'operator_session_registry_unavailable'")
        assert activity == 1

    _run(test, mode, tmp_path)


# --- Default off ---

def test_with_no_registry_rows_routing_and_completions_are_what_they_were(mode: pytest.MonkeyPatch,
                                                                          tmp_path: Path) -> None:
    """The registry is read only for an ``op-`` thread of the default Manager's web channel; with no rows every
    message and completion goes where it went before."""
    reads: list[str] = []
    read = operator_sessions.get

    async def spy(manager_id: str, thread_id: str, **kwargs: Any) -> Any:
        reads.append(thread_id)
        return await read(manager_id, thread_id, **kwargs)

    mode.setattr(operator_sessions, "get", spy)

    async def test(rig: _Rig, pool: Any) -> None:
        router: SessionRouter = rig.manager._router
        await _thread(pool, "thread-a", "client-a")
        _client_resident(rig, "client-a", _Resident("sess-client"))
        messages = (_web("web"), _on("dm", "oc_dm", source=LARK), _on("group", "oc_group", source=LARK,
                    chat_type="group", sender=OTHER), _client("client", "client-a", "thread-a"))
        for message in messages:
            with_registry = await router.target(message)
            real = SessionRouter._operator_session
            mode.setattr(SessionRouter, "_operator_session", _none)
            try:
                without = await router.target(message)
            finally:
                mode.setattr(SessionRouter, "_operator_session", real)
            assert getattr(with_registry, "key", with_registry) == getattr(without, "key", without)
        for origin in (_origin("session-web-1"), _origin("oc_dm", channel="lark")):
            assert (await router.completion_route(origin)).key == await router._plain_completion_key(origin)
        assert reads == []
        await router.target(_on("op", THREAD_C))
        assert reads == [THREAD_C]  # the one thread shaped like an operator session's reads the registry
        assert not [key for key in rig.manager._sessions if key.startswith("operator:")]

    async def _none(self: Any, envelope: Any) -> None:
        return None

    _run(test, mode, tmp_path)


# --- Isolation and failure ---

MAIN_SECRET, OTHER_THREAD_SECRET = "MARKER_MAIN_CHAT_77aa", "MARKER_OTHER_THREAD_91bc"


async def _seed_web(pool: Any, session: str, text: str) -> None:
    for number, (role, content) in enumerate((("user", text), ("assistant", "noted"))):
        await pool.execute(
            "INSERT INTO chat_messages (session_id, message_id, role, content, channel, created_at) "
            "VALUES ($1, $2, $3, $4, 'web', timestamptz '2026-11-01 10:00:00+00' + make_interval(mins => $5))",
            session, f"seed-{session}-{number}", role, content, number)


def test_a_new_operator_session_s_first_turn_carries_none_of_the_other_chats(mode: pytest.MonkeyPatch,
                                                                            tmp_path: Path) -> None:
    """Named histories stay out of other sessions' briefs; main still starts with legacy dashboard history."""
    async def test(rig: _Rig, pool: Any) -> None:
        await _register(pool, THREAD_A)
        await _register(pool, THREAD_B, name="Other session")
        await _seed_web(pool, "session-web-1", f"the codename is {MAIN_SECRET}")
        await _seed_web(pool, THREAD_B, f"the other codename is {OTHER_THREAD_SECRET}")
        a = _operator_resident(rig, THREAD_A, _Resident("sess-op-a"))
        # Main retains its previous history without drawing from named sessions.
        await rig.reply(await _sent(rig, pool, _web("hello main")))
        assert MAIN_SECRET in rig.main.turns[0]
        assert OTHER_THREAD_SECRET not in rig.main.turns[0]
        await rig.reply(await _sent(rig, pool, _on(f"hello {OPERATOR_MARKER}", THREAD_A)))
        assert len(a.turns) == 1 and OPERATOR_MARKER in a.turns[0]
        assert MAIN_SECRET not in a.turns[0] and OTHER_THREAD_SECRET not in a.turns[0]
        assert "Recent conversations" not in a.turns[0]

    _run(test, mode, tmp_path)


def test_an_unreadable_registry_never_sends_the_message_to_main(mode: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """While the registry cannot be read the router keeps retrying: it neither answers from main nor drops the
    message; once it can be read the thread's own session takes it."""
    from looper.agents import completion_events

    mode.setattr(completion_events, "RETRY_SECONDS", 0.01)
    failing = {"on": True, "reads": 0}
    read = operator_sessions.get

    async def flaky(manager_id: str, thread_id: str, **kwargs: Any) -> Any:
        failing["reads"] += 1
        if failing["on"]:
            raise ConnectionError("registry unavailable")
        return await read(manager_id, thread_id, **kwargs)

    mode.setattr(operator_sessions, "get", flaky)

    async def test(rig: _Rig, pool: Any) -> None:
        await _register(pool, THREAD_A)
        a = _operator_resident(rig, THREAD_A, _Resident("sess-op-a"))
        router: SessionRouter = rig.manager._router
        resolving = asyncio.ensure_future(router.target(_on("while down", THREAD_A)))
        await until(lambda: failing["reads"] >= 3, timeout=30)
        assert not resolving.done()  # never resolved to main (or anything) while the read fails
        assert rig.main.turns == []
        failing["on"] = False
        target = await asyncio.wait_for(resolving, timeout=30)
        assert getattr(target, "key", None) == _operator_text(THREAD_A)
        assert rig.main.turns == [] and a.turns == []

    _run(test, mode, tmp_path)


def test_a_triage_handoff_never_picks_an_operator_session_thread(mode: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Main's triage reply goes to the newest dashboard chat that is not an operator session's thread."""
    from looper.db import chat

    async def test(rig: _Rig, pool: Any) -> None:
        await _register(pool, THREAD_A)
        await _seed_web(pool, "session-web-1", "older ordinary chat")
        await _seed_web(pool, THREAD_A, "newer operator session chat")
        await pool.execute("UPDATE chat_messages SET created_at = created_at + interval '1 day' "
                           "WHERE session_id = $1", THREAD_A)
        assert await chat.latest_main_web_thread(pool) == "session-web-1"

    _run(test, mode, tmp_path)
