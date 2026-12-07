"""The operator creates, renames, archives and restores named dashboard sessions of the default Manager.

Each operation runs with the operator principal (200 and the stored row) and with an API client's token (403, and
the registry is unchanged). Name rules, the case-folded duplicate rule, the 20-active cap and the action record are
read back from PostgreSQL. Runs against disposable PostgreSQL.
"""

from __future__ import annotations

import json

import pytest

from looper.agents import api_v1
from looper.agents.action_levels import ActionLevel
from looper.agents.operator_sessions import MAX_ACTIVE_OPERATOR_SESSIONS, InvalidName, normalize_name
from looper.agents.session_routing import operator_key
from looper.db import operator_sessions
from tests.db_support import DSN, run_db
from tests.test_api_v1_chat_session_controls_db import _api, _manager
from tests.test_manager_sessions_api_db import _Resident
from tests.test_task_agents_db import _profiles

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

NEW = ("manager_sessions.create", "manager_sessions.rename", "manager_sessions.archive", "manager_sessions.restore")
MISSING = "op-" + "f" * 32


def _json(value):
    return json.loads(value) if isinstance(value, str) else value


def _reason(answer: dict) -> str | None:
    return (answer["error"].get("details") or {}).get("reason")


async def _snapshot(pool) -> list[tuple]:
    return [tuple(row) for row in await pool.fetch(
        "SELECT thread_id, name, name_key, state, selected_profile_id, name_updated_at, archived_at "
        "FROM operator_sessions ORDER BY thread_id")]


async def _make(call, name: str, **extra) -> dict:
    status, answer = await call("manager_sessions.create", {"name": name, **extra})
    assert status == 200, answer
    return answer["result"]


def test_the_four_operations_are_declared_operator_only_writes_with_the_trail_on():
    for name in NEW:
        operation = api_v1.find("POST", "/api/v1/" + name.replace(".", "/"))
        assert operation is not None and operation.operator_only and operation.tool is None
        assert operation.risk == "write" and operation.confirms is False and operation.audit_operator is True
        assert operation.level is ActionLevel.INSIDE and operation.level_of is None
        assert operation.description.startswith(operation.summary) and len(operation.summary) <= 120
        assert operation.request["additionalProperties"] is False


@pytest.mark.parametrize(("raw", "reason"), [
    ("", "name_empty"), ("   ", "name_empty"), ("x" * 41, "name_too_long"),
    ("a​b", "name_invalid_character"),  # zero-width space (Cf)
    ("a\nb", "name_invalid_character"), ("a\tb", "name_invalid_character"),
    ("‮abc", "name_invalid_character"),  # bidi override (Cf)
    ("ab", "name_invalid_character"),  # private use (Co)
    ("Main", "name_reserved"), (" MAIN ", "name_reserved"), ("主会话", "name_reserved"),
])
def test_name_rules_reject(raw, reason):
    with pytest.raises(InvalidName) as caught:
        normalize_name(raw)
    assert caught.value.reason.value == reason


def test_name_normalization_and_limits():
    assert normalize_name("  Release  ") == ("Release", "release")
    assert normalize_name("é") == ("é", "é")  # NFC
    assert normalize_name("Straße")[1] == normalize_name("STRASSE")[1]  # case-folded
    assert normalize_name("x" * 40)[0] == "x" * 40
    assert normalize_name("名" * 40)[0] == "名" * 40  # code points, not bytes


def test_the_operator_runs_the_whole_lifecycle_and_the_rows_are_stored(tmp_path, monkeypatch):
    async def check(pool):
        manager = _manager(tmp_path, monkeypatch)
        async with _api(tmp_path, pool, manager) as (call, _client):
            created = await _make(call, "  发布排查 ")
            thread = created["session_id"]
            assert created["key"] == f"operator:web:{thread}" and created["kind"] == "operator"
            assert created["name"] == "发布排查" and created["state"] == "active" and created["profile_id"] is None
            assert created["resident"] is False and created["cost_usd"] is None and created["last_active_at"] is None
            assert created["context_tokens"] is None and created["scope"] is None and created["retired"] is False
            assert created["name_updated_at"] is None and created["archived_at"] is None and created["created_at"]
            stored = await operator_sessions.get("manager", thread)
            assert stored["name"] == "发布排查" and stored["name_key"] == "发布排查" and stored["state"] == "active"
            assert await pool.fetchval("SELECT manager_id FROM chat_threads WHERE session_id = $1", thread) == "manager"
            assert await pool.fetchval("SELECT client_id FROM chat_threads WHERE session_id = $1", thread) is None

            status, answer = await call("manager_sessions.list")
            assert status == 200, answer
            keys = [row["key"] for row in answer["result"]["sessions"]]
            assert keys == ["main", created["key"]]

            status, answer = await call("manager_sessions.rename", {"session_id": thread, "name": "Weekly notes"})
            assert status == 200, answer
            renamed = answer["result"]
            assert renamed["name"] == "Weekly notes" and renamed["previous_name"] == "发布排查"
            assert renamed["name_updated_at"] is not None and renamed["state"] == "active"
            assert (await operator_sessions.get("manager", thread))["name_key"] == "weekly notes"

            resident = _Resident()
            manager._router.session(operator_key(thread)).claude = resident
            status, answer = await call("manager_sessions.archive", {"session_id": thread})
            assert status == 200, answer
            assert answer["result"]["state"] == "archived" and answer["result"]["archived_at"] is not None
            assert answer["result"]["resident"] is False and resident.started is False  # the process stopped
            stored = await operator_sessions.get("manager", thread)
            assert stored["state"] == "archived" and stored["name"] == "Weekly notes"  # the row is kept
            status, answer = await call("manager_sessions.list")
            archived = [row for row in answer["result"]["sessions"] if row["key"] == created["key"]]
            assert [row["state"] for row in archived] == ["archived"]

            status, answer = await call("manager_sessions.restore", {"session_id": thread})
            assert status == 200, answer
            assert answer["result"]["state"] == "active" and answer["result"]["archived_at"] is None
            assert (await operator_sessions.get("manager", thread))["state"] == "active"

    run_db(check, monkeypatch, timeout=90)


def test_an_api_client_is_refused_on_every_operation_and_nothing_changes(tmp_path, monkeypatch):
    async def check(pool):
        manager = _manager(tmp_path, monkeypatch)
        async with _api(tmp_path, pool, manager) as (call, _client):
            active = (await _make(call, "Active"))["session_id"]
            archived = (await _make(call, "Archived"))["session_id"]
            assert (await call("manager_sessions.archive", {"session_id": archived}))[0] == 200
            before = await _snapshot(pool)
            actions = await pool.fetchval("SELECT count(*) FROM manager_actions")
            bodies = {"manager_sessions.create": {"name": "Client made"},
                      "manager_sessions.rename": {"session_id": active, "name": "Client renamed"},
                      "manager_sessions.archive": {"session_id": active},
                      "manager_sessions.restore": {"session_id": archived}}
            for name in NEW:
                status, answer = await call(name, bodies[name], client=True)
                assert status == 403 and answer["error"]["code"] == "forbidden", (name, answer)
            assert await _snapshot(pool) == before
            assert await pool.fetchval("SELECT count(*) FROM manager_actions") == actions

    run_db(check, monkeypatch, timeout=90)


def test_an_api_client_cannot_open_a_named_dashboard_thread(tmp_path, monkeypatch):
    async def check(pool):
        manager = _manager(tmp_path, monkeypatch)
        async with _api(tmp_path, pool, manager) as (call, _client):
            active = (await _make(call, "Active"))["session_id"]
            for name, body in (
                ("manager_sessions.list", {}),
                ("operator_chat.messages", {"session_id": active}),
                ("operator_chat.send", {"session_id": active, "text": "A client cannot use this session"}),
            ):
                status, answer = await call(name, body, client=True)
                assert status == 403 and answer["error"]["code"] == "forbidden", (name, answer)
            assert await pool.fetchval("SELECT count(*) FROM chat_messages WHERE session_id=$1", active) == 0

    run_db(check, monkeypatch, timeout=90)


@pytest.mark.parametrize(("name", "reason"), [
    ("", "name_empty"), ("  ", "name_empty"), ("y" * 41, "name_too_long"), ("a​b", "name_invalid_character"),
    ("a\nb", "name_invalid_character"), ("‮evil", "name_invalid_character"),
    ("a\u2028b", "name_invalid_character"), ("a\u2029b", "name_invalid_character"), ("main", "name_reserved"),
    ("MAIN", "name_reserved"), ("主会话", "name_reserved"),
])
def test_every_name_rule_refuses_create_and_rename_with_its_reason(tmp_path, monkeypatch, name, reason):
    async def check(pool):
        manager = _manager(tmp_path, monkeypatch)
        async with _api(tmp_path, pool, manager) as (call, _client):
            thread = (await _make(call, "Existing"))["session_id"]
            before = await _snapshot(pool)
            status, answer = await call("manager_sessions.create", {"name": name})
            assert status == 400 and answer["error"]["code"] == "invalid", answer
            assert answer["error"]["field"] == "name" and _reason(answer) == reason
            status, answer = await call("manager_sessions.rename", {"session_id": thread, "name": name})
            assert status == 400 and answer["error"]["field"] == "name" and _reason(answer) == reason
            assert await _snapshot(pool) == before

    run_db(check, monkeypatch, timeout=60)


def test_a_duplicate_among_active_sessions_is_refused_after_case_folding_and_normalization(tmp_path, monkeypatch):
    async def check(pool):
        manager = _manager(tmp_path, monkeypatch)
        async with _api(tmp_path, pool, manager) as (call, _client):
            first = (await _make(call, "Release"))["session_id"]
            other = (await _make(call, "Other"))["session_id"]
            for twin in ("RELEASE", " release ", "ReLeAsE"):
                status, answer = await call("manager_sessions.create", {"name": twin})
                assert status == 409 and answer["error"]["code"] == "conflict", (twin, answer)
                assert _reason(answer) == "name_taken" and answer["error"]["field"] == "name"
            await _make(call, "Straße")
            assert (await call("manager_sessions.create", {"name": "STRASSE"}))[0] == 409
            await _make(call, "éclair")
            assert (await call("manager_sessions.create", {"name": "éCLAIR"}))[0] == 409  # NFC + case
            status, answer = await call("manager_sessions.rename", {"session_id": other, "name": "RELEASE"})
            assert status == 409 and _reason(answer) == "name_taken"
            assert (await operator_sessions.get("manager", other))["name"] == "Other"
            status, answer = await call("manager_sessions.rename", {"session_id": first, "name": "RELEASE"})
            assert status == 200 and answer["result"]["name"] == "RELEASE"  # its own name, another case

            # An archived session gives its name up; restoring it then meets the new owner.
            assert (await call("manager_sessions.archive", {"session_id": first}))[0] == 200
            replacement = await _make(call, "release")
            status, answer = await call("manager_sessions.restore", {"session_id": first})
            assert status == 409 and _reason(answer) == "name_taken"
            assert (await operator_sessions.get("manager", first))["state"] == "archived"
            assert (await call("manager_sessions.archive", {"session_id": replacement["session_id"]}))[0] == 200
            assert (await call("manager_sessions.restore", {"session_id": first}))[0] == 200
            # Renaming an archived session works; its name is compared when it is restored.
            status, answer = await call("manager_sessions.rename", {"session_id": replacement["session_id"],
                                                                    "name": "Replacement"})
            assert status == 200 and answer["result"]["state"] == "archived"

    run_db(check, monkeypatch, timeout=120)


def test_the_twenty_active_limit_holds_for_create_and_restore(tmp_path, monkeypatch):
    async def check(pool):
        manager = _manager(tmp_path, monkeypatch)
        async with _api(tmp_path, pool, manager) as (call, _client):
            first = await _make(call, "s0")
            await pool.executemany(
                "INSERT INTO operator_sessions (thread_id, manager_id, name, name_key) VALUES ($1, 'manager', $2, $2)",
                [("op-" + f"{i:032x}", f"s{i}") for i in range(1, MAX_ACTIVE_OPERATOR_SESSIONS)])
            assert await pool.fetchval("SELECT count(*) FROM operator_sessions WHERE state = 'active'") == 20
            status, answer = await call("manager_sessions.create", {"name": "one too many"})
            assert status == 409 and _reason(answer) == "active_limit_reached", answer
            assert await pool.fetchval("SELECT count(*) FROM operator_sessions") == 20
            assert (await call("manager_sessions.archive", {"session_id": first["session_id"]}))[0] == 200
            extra = await _make(call, "nineteen plus one")
            status, answer = await call("manager_sessions.restore", {"session_id": first["session_id"]})
            assert status == 409 and _reason(answer) == "active_limit_reached"
            assert (await operator_sessions.get("manager", first["session_id"]))["state"] == "archived"
            assert (await call("manager_sessions.archive", {"session_id": extra["session_id"]}))[0] == 200
            assert (await call("manager_sessions.restore", {"session_id": first["session_id"]}))[0] == 200

    run_db(check, monkeypatch, timeout=120)


def test_unknown_sessions_and_repeated_state_changes_are_typed_conflicts(tmp_path, monkeypatch):
    async def check(pool):
        manager = _manager(tmp_path, monkeypatch)
        async with _api(tmp_path, pool, manager) as (call, _client):
            thread = (await _make(call, "Only"))["session_id"]
            for name in ("rename", "archive", "restore"):
                for bad in (MISSING, "session-123", "op-ABC", "main", ""):
                    body = {"session_id": bad, **({"name": "Whatever"} if name == "rename" else {})}
                    status, answer = await call(f"manager_sessions.{name}", body)
                    assert status == 404 and answer["error"]["code"] == "not_found", (name, bad, answer)
                    assert _reason(answer) == "session_not_found"
            status, answer = await call("manager_sessions.restore", {"session_id": thread})
            assert status == 409 and _reason(answer) == "already_active"
            assert answer["error"]["details"]["state"] == "active"
            assert (await call("manager_sessions.archive", {"session_id": thread}))[0] == 200
            status, answer = await call("manager_sessions.archive", {"session_id": thread})
            assert status == 409 and _reason(answer) == "already_archived"
            assert answer["error"]["details"]["state"] == "archived"
            status, answer = await call("manager_sessions.create", {"name": "Bad", "extra": 1})
            assert status == 400  # a closed request

    run_db(check, monkeypatch, timeout=60)


def test_create_with_a_profile_stores_it_and_an_unknown_profile_is_refused(tmp_path, monkeypatch):
    async def check(pool):
        await _profiles(pool)
        manager = _manager(tmp_path, monkeypatch)
        async with _api(tmp_path, pool, manager) as (call, _client):
            made = await _make(call, "With profile", profile_id="agent-sonnet")
            assert made["profile_id"] == "agent-sonnet"
            assert (await operator_sessions.get("manager", made["session_id"]))["selected_profile_id"] == "agent-sonnet"
            before = await _snapshot(pool)
            status, answer = await call("manager_sessions.create", {"name": "Nope", "profile_id": "no-such-profile"})
            assert status == 400 and _reason(answer) == "profile_not_found" and answer["error"]["field"] == "profile_id"
            assert await _snapshot(pool) == before
            assert (await _make(call, "Explicit null", profile_id=None))["profile_id"] is None

    run_db(check, monkeypatch, timeout=60)


def test_create_refuses_a_profile_that_cannot_run_the_manager_like_select_profile_does(tmp_path, monkeypatch):
    async def check(pool):
        await _profiles(pool)  # agent-one-off exists but its runtime runs one-off runs only
        manager = _manager(tmp_path, monkeypatch)
        async with _api(tmp_path, pool, manager) as (call, _client):
            thread = (await _make(call, "Existing"))["session_id"]
            before = await _snapshot(pool)
            status, selected = await call("manager_session.select_profile",
                                          {"session_id": thread, "profile_id": "agent-one-off"})
            assert status == 400, selected
            status, answer = await call("manager_sessions.create", {"name": "Cannot run", "profile_id": "agent-one-off"})
            assert status == 400 and answer["error"]["field"] == "profile_id", answer
            assert _reason(answer) == "profile_not_found"
            assert answer["error"]["message"] == selected["error"]["message"]  # the same rule, the same words
            assert await _snapshot(pool) == before  # nothing was written
            assert (await _make(call, "Can run", profile_id="agent-sonnet"))["profile_id"] == "agent-sonnet"

    run_db(check, monkeypatch, timeout=60)


def _settings_in(manager, thread):
    """The agent settings the Manager would launch ``thread``'s session with (None: main)."""
    async def read():
        session = manager._sessions["main"] if thread is None else manager._router.session(operator_key(thread))
        token = manager._current.set(session)
        try:
            return await manager._load_agent_settings(fallback=False, wait=False)
        finally:
            manager._current.reset(token)
    return read()


def test_an_operator_session_launches_on_its_own_profile_and_no_other_session_follows_it(tmp_path, monkeypatch):
    async def check(pool):
        await _profiles(pool)
        manager = _manager(tmp_path, monkeypatch)
        async with _api(tmp_path, pool, manager) as (call, _client):
            chosen = (await _make(call, "Chosen"))["session_id"]
            other = (await _make(call, "Other"))["session_id"]
            created = (await _make(call, "Born with it", profile_id="agent-sonnet"))["session_id"]
            main_before = await _settings_in(manager, None)
            assert main_before.profile.id != "agent-sonnet"  # the control: the others do not run on it
            # Created with a profile: its first launch already uses it.
            assert (await _settings_in(manager, created)).profile.id == "agent-sonnet"
            assert (await _settings_in(manager, created)).profile_source.value == "session"
            # Selected afterwards: the next launch uses it; main and the other session stay on the settings.
            assert (await _settings_in(manager, chosen)).profile.id == main_before.profile.id
            status, answer = await call("manager_session.select_profile",
                                        {"session_id": chosen, "profile_id": "agent-sonnet"})
            assert status == 200, answer
            launch = await _settings_in(manager, chosen)
            assert launch.profile.id == "agent-sonnet" and launch.profile_source.value == "session"
            assert (await _settings_in(manager, None)).profile.id == main_before.profile.id
            assert (await _settings_in(manager, other)).profile.id == main_before.profile.id
            assert (await pool.fetchval("SELECT count(*) FROM agent_sessions WHERE selected_profile_id IS NOT NULL")) == 0
            # The view answers with the session's own effective profile, not main's.
            status, answer = await call("manager_session.get", {"session_id": chosen})
            assert answer["result"]["effective"]["profile"]["profile_id"] == "agent-sonnet"
            assert answer["result"]["effective"]["source"] == "session"
            for session_id in (other, None):
                status, answer = await call("manager_session.get", {} if session_id is None else {"session_id": session_id})
                assert answer["result"]["effective"]["profile"]["profile_id"] == main_before.profile.id
                assert answer["result"]["effective"]["source"] != "session"
            # A view of another session does not replace the cached settings of the session that runs.
            assert (await _settings_in(manager, other)).profile.id == main_before.profile.id
            # Back to the settings: the next launch follows them again.
            status, answer = await call("manager_session.select_profile", {"session_id": chosen, "profile_id": None})
            assert status == 200, answer
            assert (await _settings_in(manager, chosen)).profile.id == main_before.profile.id

    run_db(check, monkeypatch, timeout=90)


def test_every_place_that_selects_a_profile_for_runs_is_listed_and_runs(tmp_path, monkeypatch):
    from looper.db import profile_registry

    async def check(pool):
        assert "SELECT selected_profile_id FROM operator_sessions" in profile_registry._PROFILE_SELECTIONS
        for query in profile_registry._PROFILE_SELECTIONS:
            await pool.fetch(query)  # each one is valid SQL on the migrated schema

    run_db(check, monkeypatch, timeout=60)


def test_the_action_record_holds_the_arguments_and_the_previous_name(tmp_path, monkeypatch):
    async def check(pool):
        manager = _manager(tmp_path, monkeypatch)
        async with _api(tmp_path, pool, manager) as (call, _client):
            thread = (await _make(call, "Before"))["session_id"]
            status, answer = await call("manager_sessions.rename", {"session_id": thread, "name": "After"})
            assert status == 200 and answer["result"]["previous_name"] == "Before"
            row = await pool.fetchrow(
                "SELECT tool, status, arguments, result FROM manager_actions "
                "WHERE tool = 'manager_sessions.rename' ORDER BY id DESC LIMIT 1")
            assert row is not None, "the rename was not recorded in the operator action trail"
            arguments, result = _json(row["arguments"]), _json(row["result"])
            assert row["status"] == "ok"
            assert arguments["name"] == "After" and arguments["session_id"] == thread
            assert result["previous_name"] == "Before" and result["name"] == "After"
            created = await pool.fetchval("SELECT count(*) FROM manager_actions WHERE tool = 'manager_sessions.create'")
            assert created == 1
            # A refusal is recorded too, with its code.
            assert (await call("manager_sessions.rename", {"session_id": thread, "name": "main"}))[0] == 400
            refused = await pool.fetchrow("SELECT status, error_code FROM manager_actions "
                                          "WHERE tool = 'manager_sessions.rename' ORDER BY id DESC LIMIT 1")
            assert (refused["status"], refused["error_code"]) == ("error", "invalid")

    run_db(check, monkeypatch, timeout=60)


def test_reset_takes_an_active_operator_session_and_refuses_an_archived_one(tmp_path, monkeypatch):
    async def check(pool):
        manager = _manager(tmp_path, monkeypatch)
        async with _api(tmp_path, pool, manager) as (call, _client):
            thread = (await _make(call, "Resettable"))["session_id"]
            key = f"operator:web:{thread}"
            bystander = (await _make(call, "Bystander"))["session_id"]
            resident = _Resident()
            manager._router.session(operator_key(thread)).claude = resident
            bystander_resident = _Resident()
            manager._router.session(operator_key(bystander)).claude = bystander_resident
            main_resident = _Resident()
            manager._sessions["main"].claude = main_resident
            manager._sessions["main"].session_id = "sess-main-synthetic"
            main_session_id_before = manager._sessions["main"].session_id
            await pool.execute("INSERT INTO agent_sessions (agent_id, session_id) VALUES ('manager', 'sess-main-synthetic') "
                               "ON CONFLICT (agent_id) DO UPDATE SET session_id = EXCLUDED.session_id")
            main_row = "sess-main-synthetic"
            registry_before = await _snapshot(pool)
            status, answer = await call("manager_sessions.reset", {"key": key})
            assert status == 200, answer
            assert answer["result"]["key"] == key and answer["result"]["kind"] == "operator"
            assert resident.started is False
            # Negative: main and another operator session are untouched by the reset.
            assert main_resident.started is True and bystander_resident.started is True
            assert manager._sessions["main"].claude is main_resident
            assert main_session_id_before == manager._sessions["main"].session_id
            assert await pool.fetchval("SELECT session_id FROM agent_sessions WHERE agent_id = 'manager'") == main_row
            assert await _snapshot(pool) == registry_before
            assert (await call("manager_sessions.archive", {"session_id": thread}))[0] == 200
            status, answer = await call("manager_sessions.reset", {"key": key})
            assert status == 409 and _reason(answer) == "session_archived"
            assert answer["error"]["details"]["state"] == "archived"
            status, answer = await call("manager_sessions.reset", {"key": f"operator:web:{MISSING}"})
            assert status == 404 and _reason(answer) == "session_not_found", answer
            for bad in (f"operator:web:{MISSING}", "operator:lark:" + "op-" + "a" * 32, "operator:web:nope", "operator:"):
                status, _ = await call("manager_sessions.reset", {"key": bad})
                assert status in (400, 404), bad

    run_db(check, monkeypatch, timeout=60)


def test_the_session_profile_operations_take_an_operator_session_id(tmp_path, monkeypatch):
    async def check(pool):
        await _profiles(pool)
        manager = _manager(tmp_path, monkeypatch)
        async with _api(tmp_path, pool, manager) as (call, _client):
            thread = (await _make(call, "Profiled"))["session_id"]
            archived = (await _make(call, "Gone"))["session_id"]
            assert (await call("manager_sessions.archive", {"session_id": archived}))[0] == 200
            before = await _snapshot(pool)
            # A client token: 403 before any read or write.
            status, answer = await call("manager_session.get", {"session_id": thread}, client=True)
            assert status == 403, answer
            status, answer = await call("manager_session.select_profile",
                                        {"session_id": thread, "profile_id": "agent-sonnet"}, client=True)
            assert status == 403, answer
            assert await _snapshot(pool) == before
            # The operator: unknown ids are 404, an archived session refuses the write.
            for name, body in (("manager_session.get", {}), ("manager_session.select_profile", {"profile_id": None})):
                status, answer = await call(name, {**body, "session_id": MISSING})
                assert status == 404 and _reason(answer) == "session_not_found", (name, answer)
                status, answer = await call(name, {**body, "session_id": "not-a-thread"})
                assert status == 404, (name, answer)
            status, answer = await call("manager_session.select_profile",
                                        {"session_id": archived, "profile_id": "agent-sonnet"})
            assert status == 409 and _reason(answer) == "session_archived", answer
            assert (await operator_sessions.get("manager", archived))["selected_profile_id"] is None
            status, answer = await call("manager_session.get", {"session_id": thread})
            assert status == 200 and answer["result"]["selected"] is None, answer
            status, answer = await call("manager_session.select_profile",
                                        {"session_id": thread, "profile_id": "agent-sonnet"})
            assert status == 200, answer
            assert answer["result"]["selected"]["profile_id"] == "agent-sonnet"
            assert (await operator_sessions.get("manager", thread))["selected_profile_id"] == "agent-sonnet"
            status, answer = await call("manager_session.get", {"session_id": thread})
            assert answer["result"]["selected"]["profile_id"] == "agent-sonnet"
            # Main's own choice is untouched; the call without a session id still answers for main.
            status, answer = await call("manager_session.get")
            assert status == 200 and answer["result"]["selected"] is None

    run_db(check, monkeypatch, timeout=90)
