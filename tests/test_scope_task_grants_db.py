"""A scoped session's granted task tools are checked at call time: capability, ceiling, visibility, speaker."""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from looper.agents import chat_scopes as scopes, session_visibility
from looper.agents.bus import MessageBus
from looper.agents.ops import Turn, TurnOrigin, session_tools
from looper.agents.ops.service import DEFAULT_SCOPE, ManagerOps, Platform
from looper.agents.session_routing import SessionKey, SessionKind
from looper.db.tasks import TaskFilter
from tests.db_support import DSN, run_db
from tests.test_chat_scopes import SHARED, SUPPORTED, _definition

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
CHAT = "synthetic-team"
CHAT_KEY = f"group:channel-lark:{CHAT}"
OTHER_CHAT_KEY = "group:channel-lark:synthetic-elsewhere"
OPERATOR, MEMBER, OTHER = "synthetic-operator", "synthetic-member", "synthetic-other"
CREATE = {"title": "Shared task", "requirement": "Do the work", "project": "Synthetic"}


def _items(name: str, **changes: Any):
    kind, tasks = scopes.BUILTIN_VERSIONS[name][1]
    return (kind, replace(tasks, **changes)) if changes else (kind, tasks)


def _scope(name: str = "task_entry", items=None):
    items = items if items is not None else scopes.BUILTIN_VERSIONS[name][1]
    resolved = scopes.Resolved(name, SHARED, scopes.PrincipalKind.PERSON, False)
    return scopes.session_scope(resolved, 1, scopes.to_json(items), _definition(), supported=SUPPORTED,
                                inputs_version=3)


async def _rig(monkeypatch, pool, tmp_path, name="task_entry", items=None, scope=None, bus=None):
    """An ops with one scoped session of ``name`` registered the way routing registers it; returns (ops, key)."""
    async def operator(_): return OPERATOR
    monkeypatch.setattr(session_tools, "operator_sender_id", operator)
    await pool.execute("INSERT INTO projects (id,name,work_dir) VALUES ('synthetic-project','Synthetic',$1)",
                       str(tmp_path))
    session = _scope(name, items)
    key = SessionKey(SessionKind.GROUP, "channel-lark", CHAT, scope_fingerprint=session.fingerprint).text
    monkeypatch.setattr(session_visibility, "_SCOPED", {**session_visibility._SCOPED})
    ops = ManagerOps(Platform(bus=bus, task_router=SimpleNamespace(has_planner=lambda _: True)),
                     url="http://127.0.0.1:9", token="synthetic", scope=scope)
    session_visibility.register_scoped(ops._scope.manager_id, key, session_visibility.inputs_for(session))
    return ops, key


_BINDINGS = iter(range(10 ** 6))


async def _call(ops, key, sender, tool, arguments, *, origin=TurnOrigin.USER):
    binding = f"synthetic-binding-{next(_BINDINGS)}"
    turn = Turn(channel="lark", channel_id="channel-lark", chat=CHAT, group=True, message_id=f"m-{binding}",
                sender=sender, origin=origin)
    ops.begin_turn(turn, binding=binding, session_key=key)
    return await ops.call(tool, arguments, binding=binding, session_key=key)


async def _task(pool, task_id, *, chat_key, sender=None, status="init", session=None):
    await pool.execute(
        "INSERT INTO tasks (id, requirement, project_id, work_dir, status, manager_id, title, origin_session, "
        "origin_chat, origin_sender, work_dir_real, workspace_dir_real) "
        "VALUES ($1,'req','synthetic-project','/tmp',$2,'manager',$1,$3,$4,$5,'/tmp','/tmp')",
        task_id, status, session or chat_key, chat_key, sender)


def _ids(answer):
    assert answer["status"] == "ok", answer
    return {row["task_id"] for row in answer["result"]["tasks"]}


def test_reader_create_refused(monkeypatch, tmp_path):
    async def body(pool):
        ops, key = await _rig(monkeypatch, pool, tmp_path, "task_reader")
        answer = await _call(ops, key, MEMBER, "looper_chat_task_create", CREATE)
        assert answer["error"]["reason"] == "out_of_scope" and answer["error"]["capability"] == "tasks.create"
        assert await pool.fetchval("SELECT count(*) FROM tasks") == 0
        assert await pool.fetchval("SELECT status FROM manager_actions WHERE tool='looper_chat_task_create'") == "error"
        assert [t["name"] for t in await ops.current_listing(session_key=key)] == ["looper_chat_tasks"]
    run_db(body, monkeypatch)


def test_entry_create_records_origin(monkeypatch, tmp_path):
    async def body(pool):
        ops, key = await _rig(monkeypatch, pool, tmp_path)
        answer = await _call(ops, key, MEMBER, "looper_chat_task_create", CREATE)
        assert answer["status"] == "ok", answer
        row = await pool.fetchrow("SELECT * FROM tasks WHERE id=$1", answer["result"]["task_id"])
        assert row["origin_chat"] == CHAT_KEY and row["origin_sender"] == MEMBER and row["origin_session"] == key
        assert key != CHAT_KEY and key.startswith(CHAT_KEY + "~")  # the chat is recorded without the fingerprint
    run_db(body, monkeypatch)


def test_background_turn_cannot_write_with_a_grant(monkeypatch, tmp_path):
    async def body(pool):
        ops, key = await _rig(monkeypatch, pool, tmp_path)
        answer = await _call(ops, key, MEMBER, "looper_chat_task_create", CREATE, origin=TurnOrigin.OWN)
        assert answer["error"]["code"] == "needs_user_turn", answer
        assert await pool.fetchval("SELECT count(*) FROM tasks") == 0
    run_db(body, monkeypatch)


def test_chat_visibility_hides_other_chat(monkeypatch, tmp_path):
    async def body(pool):
        ops, key = await _rig(monkeypatch, pool, tmp_path, "task_reader")
        await _task(pool, "task-here", chat_key=CHAT_KEY, session=key)
        await _task(pool, "task-there", chat_key=OTHER_CHAT_KEY)
        assert _ids(await _call(ops, key, MEMBER, "looper_chat_tasks", {"action": "list"})) == {"task-here"}
        assert (await _call(ops, key, MEMBER, "looper_chat_tasks", {"action": "get", "task_id": "task-here"}))["status"] == "ok"
        hidden = await _call(ops, key, MEMBER, "looper_chat_tasks", {"action": "get", "task_id": "task-there"})
        assert hidden["error"]["code"] == "not_found", hidden
    run_db(body, monkeypatch)


def test_own_visibility(monkeypatch, tmp_path):
    async def body(pool):
        items = _items("task_reader", visibility=scopes.TaskVisibility.OWN)
        ops, key = await _rig(monkeypatch, pool, tmp_path, "set-own", items)
        await _task(pool, "task-mine", chat_key=CHAT_KEY, sender=MEMBER)
        await _task(pool, "task-theirs", chat_key=CHAT_KEY, sender=OTHER)
        await _task(pool, "task-old", chat_key=CHAT_KEY, sender=None)  # a task from before senders were recorded
        assert _ids(await _call(ops, key, MEMBER, "looper_chat_tasks", {"action": "list"})) == {"task-mine"}
        denied = await _call(ops, key, MEMBER, "looper_chat_tasks", {"action": "get", "task_id": "task-theirs"})
        assert denied["error"]["code"] == "not_found", denied
        assert _ids(await _call(ops, key, OTHER, "looper_chat_tasks", {"action": "list"})) == {"task-theirs"}
    run_db(body, monkeypatch)


@pytest.mark.parametrize("action", ["cancel", "start_over"])
def test_task_entry_cancel_refused(monkeypatch, tmp_path, action):
    async def body(pool):
        ops, key = await _rig(monkeypatch, pool, tmp_path)
        await _task(pool, "task-run", chat_key=CHAT_KEY, session=key, status="executing")
        answer = await _call(ops, key, MEMBER, "looper_chat_task_control", {"task_id": "task-run", "action": action})
        assert answer["error"]["message"] == session_tools.HIGH_REFUSAL, answer
        assert await pool.fetchval("SELECT status FROM tasks WHERE id='task-run'") == "executing"
        assert not ops._pending
    run_db(body, monkeypatch)


def test_capability_is_checked_per_action(monkeypatch, tmp_path):
    async def body(pool):
        items = _items("task_entry", actions=frozenset({scopes.TaskAction.READ, scopes.TaskAction.START}))
        ops, key = await _rig(monkeypatch, pool, tmp_path, "set-startonly", items)
        await _task(pool, "task-run", chat_key=CHAT_KEY, session=key, status="executing")
        # control is listed (start is granted), but stop is not
        assert "looper_chat_task_control" in {t["name"] for t in await ops.current_listing(session_key=key)}
        answer = await _call(ops, key, MEMBER, "looper_chat_task_control", {"task_id": "task-run", "action": "stop"})
        assert answer["error"]["reason"] == "out_of_scope" and answer["error"]["capability"] == "tasks.stop", answer
        assert await pool.fetchval("SELECT status FROM tasks WHERE id='task-run'") == "executing"
    run_db(body, monkeypatch)


def test_create_outside_ceiling_refused(monkeypatch, tmp_path):
    async def body(pool):
        scope = replace(DEFAULT_SCOPE, tasks=TaskFilter(project_ids=("some-other-project",)))
        ops, key = await _rig(monkeypatch, pool, tmp_path, scope=scope)
        answer = await _call(ops, key, MEMBER, "looper_chat_task_create", CREATE)
        assert answer["error"]["code"] == "forbidden", answer
        assert await pool.fetchval("SELECT count(*) FROM tasks") == 0
    run_db(body, monkeypatch)


def test_create_outside_the_grants_own_projects_refused(monkeypatch, tmp_path):
    async def body(pool):
        items = _items("task_entry", projects=("some-other-project",))
        ops, key = await _rig(monkeypatch, pool, tmp_path, "set-narrow", items)
        answer = await _call(ops, key, MEMBER, "looper_chat_task_create", CREATE)
        assert answer["error"]["code"] == "forbidden", answer
        assert await pool.fetchval("SELECT count(*) FROM tasks") == 0
    run_db(body, monkeypatch)


def test_scope_change_keeps_chat_tasks(monkeypatch, tmp_path):
    async def body(pool):
        entry, key_entry = await _rig(monkeypatch, pool, tmp_path)
        made = await _call(entry, key_entry, MEMBER, "looper_chat_task_create", CREATE)
        assert made["status"] == "ok", made
        # The group default moves to the reader set: another fingerprint, another session, the same chat.
        reader = _scope("task_reader")
        key_reader = SessionKey(SessionKind.GROUP, "channel-lark", CHAT, scope_fingerprint=reader.fingerprint).text
        assert key_reader != key_entry
        session_visibility.register_scoped(entry._scope.manager_id, key_reader, session_visibility.inputs_for(reader))
        assert _ids(await _call(entry, key_reader, OTHER, "looper_chat_tasks", {"action": "list"})) == {
            made["result"]["task_id"]}
    run_db(body, monkeypatch)


def test_instruct_from_a_member_is_not_marked_as_the_operator(monkeypatch, tmp_path):
    async def body(pool):
        bus = MessageBus(tmp_path)

        async def publish(envelope): pass
        monkeypatch.setattr(bus, "publish", publish)
        ops, key = await _rig(monkeypatch, pool, tmp_path, bus=bus)
        await _task(pool, "task-run", chat_key=CHAT_KEY, session=key, status="executing")
        for sender, expected in ((MEMBER, False), (OPERATOR, True)):
            answer = await _call(ops, key, sender, "looper_chat_task_instruct", {"task_id": "task-run", "text": "More"})
            assert answer["status"] == "ok", answer
            assert await pool.fetchval("SELECT from_operator FROM task_journal WHERE task_id='task-run' "
                                       "ORDER BY id DESC LIMIT 1") is expected
    run_db(body, monkeypatch)


def test_bound_group_scoped_grant_not_blocked_by_group_chat_only(monkeypatch, tmp_path):
    async def body(pool):
        ops, key = await _rig(monkeypatch, pool, tmp_path, "task_entry")
        await pool.execute("INSERT INTO channel_configs(channel_id,channel_type) VALUES ('channel-lark','lark') "
                           "ON CONFLICT DO NOTHING")
        await pool.execute(
            "INSERT INTO manager_chat_bindings(channel_id,chat_id,manager_id,default_scope,legacy_allowed) "
            "VALUES ('channel-lark',$1,'manager','task_entry',false)", CHAT)
        # In the scoped session, a member's granted task tools are listed and callable even though the group is bound.
        turn = Turn(channel="lark", channel_id="channel-lark", chat=CHAT, group=True, message_id="m-scoped",
                    sender=MEMBER, origin=TurnOrigin.USER)
        ops.begin_turn(turn, binding="b-scoped", session_key=key)
        assert {t["name"] for t in await ops.current_listing(session_key=key)} == {
            "looper_chat_tasks", "looper_chat_task_create", "looper_chat_task_control", "looper_chat_task_instruct"}
        created = await ops.call("looper_chat_task_create", CREATE, binding="b-scoped", session_key=key)
        assert created["status"] == "ok", created
        # An unscoped main session in the same non-legacy bound group remains blocked by _group_chat_only.
        main_turn = Turn(channel="lark", channel_id="channel-lark", chat=CHAT, group=True, message_id="m-main",
                         sender=MEMBER, origin=TurnOrigin.USER)
        ops.begin_turn(main_turn, binding="b-main")
        assert await ops.current_listing() == []
        refused = await ops.call("looper_tasks", {"action": "list"}, binding="b-main")
        assert refused["status"] == "error" and refused["error"]["code"] == "forbidden", refused
    run_db(body, monkeypatch)


def test_migration_adds_sets_and_backfills_the_chat_without_touching_bindings():
    import asyncio

    from looper.db import connection
    from looper.db.migrations import chat_scope_task_grants
    from tests.db_support import fresh_connection

    async def check():
        async with fresh_connection() as conn:
            await connection.ensure_schema(conn)
            assert not await chat_scope_task_grants.pending(conn)
            await conn.execute(chat_scope_task_grants.rollback_ddl)
            await conn.execute("DELETE FROM schema_migrations WHERE name = $1", chat_scope_task_grants.name)
            await conn.execute("INSERT INTO projects (id,name,work_dir) VALUES ('p','P','/tmp')")
            await conn.execute("INSERT INTO managers(id,name,system_prompt,tools) VALUES ('manager-beta','Beta','x','tasks')")
            await conn.execute("INSERT INTO channel_configs(channel_id,channel_type) VALUES ('channel-lark','lark')")
            await conn.execute("INSERT INTO manager_chat_bindings(channel_id,chat_id,manager_id,default_scope,legacy_allowed) "
                               "VALUES ('channel-lark','oc_beta','manager-beta','legacy',true)")
            for task_id, session in (("task-fp", "group:channel-lark:oc_beta~0123456789abcdef"),
                                     ("task-plain", "dm:channel-lark:oc_user"), ("task-none", None)):
                await conn.execute(
                    "INSERT INTO tasks (id,requirement,project_id,work_dir,status,manager_id,origin_session,"
                    "work_dir_real,workspace_dir_real) VALUES ($1,'r','p','/tmp','init','manager',$2,'/tmp','/tmp')",
                    task_id, session)
            assert await chat_scope_task_grants.pending(conn)
            await connection.ensure_schema(conn)
            rows = await conn.fetch("SELECT id, origin_chat, origin_sender FROM tasks ORDER BY id")
            assert [tuple(r) for r in rows] == [("task-fp", "group:channel-lark:oc_beta", None),
                                                ("task-none", None, None), ("task-plain", "dm:channel-lark:oc_user", None)]
            assert [r["id"] for r in await conn.fetch(
                "SELECT id FROM capability_sets WHERE id IN ('task_reader','task_entry') ORDER BY id")] == [
                    "task_entry", "task_reader"]
            # the binding keeps what it had; only the display suggestion changes
            assert tuple(await conn.fetchrow(
                "SELECT default_scope, legacy_allowed, suggested_scope FROM manager_chat_bindings")) == (
                    "legacy", True, "task_entry")
            assert not await connection.schema_change_pending(conn)
            assert await chat_scope_task_grants.apply(conn, sql="", state="current") is False
    asyncio.run(check())
