"""Browser and desktop tables, plus tasks.initiator, are schema only and stay out of task JSON.

The tables and the nullable column follow the browser computer-use data model. An installation that
does not use them sees the same task JSON: the column is null on existing rows and is not a key.
"""

import asyncio
import json

import asyncpg
import pytest

from looper.agents.projects import task_detail
from looper.db import connection, migrations, tasks
from looper.db.migrations import browser_tables, desktop_app_grants, task_research, tasks_initiator
from tests.db_support import DSN, fresh_schema

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")

# task_research adds a column to tasks after tasks_initiator. Leaving it in the old schema would
# record that column before initiator, which a fresh database never does.
_NEW = ("browser_tables", "desktop_app_grants", "tasks_initiator", "task_research")
_ORDERS = {"browser_tables": 2210, "desktop_app_grants": 2220, "tasks_initiator": 2230}
_TABLES = ("browser_profiles", "browser_sessions", "browser_actions", "desktop_app_grants")

# information_schema shape of the RFC tables: (udt, nullable, default prefix or None).
_PROFILE_COLUMNS = {
    "id": ("text", "NO", None),
    "directory": ("text", "NO", None),
    "login_state": ("text", "NO", None),
    "login_url": ("text", "YES", None),
    "login_hosts": ("_text", "NO", "'{}'::text[]"),
    "allowed_hosts": ("_text", "NO", "'{}'::text[]"),
    "write_hosts": ("_text", "NO", "'{}'::text[]"),
    "write_policy": ("text", "NO", "'read_only'::text"),
    "external_web": ("bool", "NO", "false"),
    "logged_in_at": ("timestamptz", "YES", None),
    "updated_at": ("timestamptz", "NO", "now()"),
}
_SESSION_COLUMNS = {
    "id": ("int8", "NO", "nextval("),
    "mode": ("text", "NO", None),
    "profile_id": ("text", "YES", None),
    "initiator": ("text", "NO", None),
    "record_id": ("int8", "YES", None),
    "task_id": ("text", "YES", None),
    "state": ("text", "NO", None),
    "end_reason": ("text", "YES", None),
    "actions": ("int4", "NO", "0"),
    "screenshots": ("int4", "NO", "0"),
    "snapshot_chars": ("int8", "NO", "0"),
    "started_at": ("timestamptz", "NO", "now()"),
    "last_action_at": ("timestamptz", "YES", None),
    "ended_at": ("timestamptz", "YES", None),
}
_ACTION_COLUMNS = {
    "id": ("int8", "NO", "nextval("),
    "session_id": ("int8", "NO", None),
    "seq": ("int4", "NO", None),
    "tool": ("text", "NO", None),
    "arguments": ("jsonb", "NO", None),
    "url": ("text", "YES", None),
    "target": ("jsonb", "YES", None),
    "kind": ("text", "NO", None),
    "effect": ("text", "NO", None),
    "purpose": ("text", "YES", None),
    "level": ("text", "NO", None),
    "decision": ("text", "NO", None),
    "review_id": ("int8", "YES", None),
    "confirmation_id": ("text", "YES", None),
    "result": ("text", "NO", None),
    "screenshots": ("_text", "NO", "'{}'::text[]"),
    "referenced_in": ("text", "YES", None),
    "duration_ms": ("int4", "YES", None),
    "created_at": ("timestamptz", "NO", "now()"),
}
_GRANT_COLUMNS = {
    "id": ("int8", "NO", "nextval("),
    "session_id": ("int8", "NO", None),
    "bundle_id": ("text", "NO", None),
    "scope": ("text", "NO", None),
    "turn_id": ("text", "YES", None),
    "granted_at": ("timestamptz", "YES", None),
    "revoked_at": ("timestamptz", "YES", None),
}
_EXPECTED_COLUMNS = {
    "browser_profiles": _PROFILE_COLUMNS,
    "browser_sessions": _SESSION_COLUMNS,
    "browser_actions": _ACTION_COLUMNS,
    "desktop_app_grants": _GRANT_COLUMNS,
}

# printed_check of each RFC predicate. Literals stay quoted; whitespace and ::text are folded away.
_CHECKS = {
    "browser_profiles": {
        "check((login_state=any(array['never','logged_in','login_required'])))",
        "check((write_policy=any(array['read_only','confirm_each','allowlist'])))",
    },
    "browser_sessions": {
        "check((mode=any(array['profile','user_chrome','desktop'])))",
        "check((initiator=any(array['manager_turn','worker','planner','reviewer'])))",
        "check((state=any(array['open','closed'])))",
        "check((end_reason=any(array['run_ended','released','idle','login_expired','operator',"
        "'server','error','limit_actions','limit_duration'])))",
        "check(((state='closed')=(ended_atisnotnull)))",
    },
    "browser_actions": {
        "check((kind=any(array['read','write'])))",
        "check((effect=any(array['read','navigate_query','input','submit','activate'])))",
        "check((decision=any(array['allowed','confirmed','refused','blocked','declined','expired','pending'])))",
    },
    "desktop_app_grants": {
        "check((scope=any(array['read','control'])))",
    },
    "tasks": {
        "check((initiator=any(array['operator','schedule','colleague','client','manager'])))",
    },
}


def test_browser_migrations_take_the_next_free_orders():
    discovered = migrations.discover()
    modules = {item.name: item for item in discovered}
    for name, order in _ORDERS.items():
        module = modules[name]
        assert (module.order, module.pending_order) == (order, order)
        assert not getattr(module, "online", ())
        assert sum(getattr(item, "order", None) == order for item in discovered) == 1
        assert sum(getattr(item, "pending_order", None) == order for item in discovered) == 1
    assert modules["browser_tables"].order < modules["desktop_app_grants"].order < modules["tasks_initiator"].order
    baseline = connection.SCHEMA_PATH.read_text(encoding="utf-8")
    for table in _TABLES:
        assert table not in baseline


def test_fresh_and_upgraded_databases_match_and_task_json_gains_no_key(monkeypatch):
    async def check():
        async with fresh_schema() as upgraded, fresh_schema() as fresh:
            previous = tuple(module for module in connection._MIGRATIONS if module.name not in _NEW)
            monkeypatch.setattr(connection, "_MIGRATIONS", previous)
            monkeypatch.setattr(connection, "_PENDING_MIGRATIONS", migrations.pending_migrations(previous))
            monkeypatch.setattr(connection, "_ONLINE_STEPS", migrations.online_steps(previous))
            await connection.ensure_schema(upgraded)
            assert await upgraded.fetchval("SELECT to_regclass('browser_actions') IS NULL")
            assert await upgraded.fetchval("SELECT to_regclass('browser_profiles') IS NULL")
            assert await upgraded.fetchval("SELECT to_regclass('browser_sessions') IS NULL")
            assert await upgraded.fetchval("SELECT to_regclass('desktop_app_grants') IS NULL")
            assert not await upgraded.fetchval(
                "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'tasks' AND column_name = 'initiator')")
            await upgraded.execute("INSERT INTO projects (id, name) VALUES ('project-one', 'One')")
            # The research column is one of the migrations under test, so this row is written without it.
            await upgraded.execute(
                "INSERT INTO tasks (id, requirement, project_id) VALUES ('task-old', 'keep the old row', 'project-one')")
            monkeypatch.setattr(connection, "_pool", upgraded)
            before = await tasks.get_task("task-old", pool=upgraded)
            before_detail = await task_detail("task-old")
            before_compact = await task_detail("task-old", compact=True)
            assert "initiator" not in before
            assert "initiator" not in json.dumps(before_detail, default=str)
            assert "initiator" not in json.dumps(before_compact, default=str)

            monkeypatch.setattr(connection, "_MIGRATIONS", migrations.discover())
            discovered = connection._MIGRATIONS
            monkeypatch.setattr(connection, "_PENDING_MIGRATIONS", migrations.pending_migrations(discovered))
            monkeypatch.setattr(connection, "_ONLINE_STEPS", migrations.online_steps(discovered))
            assert await browser_tables.pending(upgraded)
            assert await desktop_app_grants.pending(upgraded)
            assert await tasks_initiator.pending(upgraded)
            await connection.ensure_schema(upgraded)
            await connection.ensure_schema(fresh)
            assert await _shape(upgraded) == await _shape(fresh)

            row = await upgraded.fetchrow("SELECT * FROM tasks WHERE id = $1", "task-old")
            assert row["initiator"] is None
            after = await tasks.get_task("task-old", pool=upgraded)
            after_detail = await task_detail("task-old")
            after_compact = await task_detail("task-old", compact=True)
            assert set(after) - {"research"} == set(before)
            assert "research" not in before and after["research"] is None
            assert "initiator" not in after
            assert "initiator" not in json.dumps(after_detail, default=str)
            assert "initiator" not in json.dumps(after_compact, default=str)
            assert set(after_detail) == set(before_detail)
            assert set(after_compact) == set(before_compact)
            created = await tasks.create_task(task_id="task-new", requirement="still null", project_id="project-one",
                                              pool=upgraded)
            assert created["task_id"] == "task-new"
            assert (await upgraded.fetchrow("SELECT initiator FROM tasks WHERE id = 'task-new'"))["initiator"] is None

            await _assert_catalog(upgraded)
            await _assert_constraints(upgraded)

            assert not await browser_tables.pending(upgraded)
            assert not await desktop_app_grants.pending(upgraded)
            assert not await tasks_initiator.pending(upgraded)
            assert await browser_tables.apply(upgraded, sql="", state="current") is False
            assert await desktop_app_grants.apply(upgraded, sql="", state="current") is False
            assert await tasks_initiator.apply(upgraded, sql="", state="current") is False
            saved = await _shape(upgraded)
            await connection.ensure_schema(upgraded)
            assert await _shape(upgraded) == saved

            # The migration row stays after the objects are dropped, so they are not pending and ensure
            # does not recreate them.
            await upgraded.execute(desktop_app_grants.rollback_ddl)
            await upgraded.execute(browser_tables.rollback_ddl)
            await upgraded.execute(tasks_initiator.rollback_ddl)
            await upgraded.execute(task_research.rollback_ddl)
            assert await _new_objects_absent(upgraded)
            assert not await browser_tables.pending(upgraded)
            assert not await desktop_app_grants.pending(upgraded)
            assert not await tasks_initiator.pending(upgraded)
            await connection.ensure_schema(upgraded)
            assert await _new_objects_absent(upgraded)

            # Without that row, missing objects are pending and the next ensure restores them.
            await upgraded.execute("DELETE FROM schema_migrations WHERE name = ANY($1::text[])", list(_NEW))
            assert await browser_tables.pending(upgraded)
            assert await desktop_app_grants.pending(upgraded)
            assert await tasks_initiator.pending(upgraded)
            await connection.ensure_schema(upgraded)
            assert not await browser_tables.pending(upgraded)
            assert await _shape(upgraded) == saved
            assert (await upgraded.fetchrow("SELECT initiator FROM tasks WHERE id = 'task-old'"))["initiator"] is None

            # A table or column that is already present short-circuits even without its migration row.
            await upgraded.execute("DELETE FROM schema_migrations WHERE name = ANY($1::text[])", list(_NEW))
            assert not await browser_tables.pending(upgraded)
            assert not await desktop_app_grants.pending(upgraded)
            assert not await tasks_initiator.pending(upgraded)

    asyncio.run(check())


def _use_migrations(monkeypatch, modules):
    monkeypatch.setattr(connection, "_MIGRATIONS", modules)
    monkeypatch.setattr(connection, "_PENDING_MIGRATIONS", migrations.pending_migrations(modules))
    monkeypatch.setattr(connection, "_ONLINE_STEPS", migrations.online_steps(modules))


def _migrations_without_new():
    return tuple(module for module in migrations.discover() if module.name not in _NEW)


def test_a_failure_in_the_last_migration_rolls_the_three_back(monkeypatch):
    async def check():
        async with fresh_schema() as conn:
            _use_migrations(monkeypatch, _migrations_without_new())
            await connection.ensure_schema(conn)
            await conn.execute("INSERT INTO projects (id, name) VALUES ('project-one', 'One')")
            _use_migrations(monkeypatch, migrations.discover())
            original = tasks_initiator.apply

            async def fail(db, *, sql, state):
                await original(db, sql=sql, state=state)
                raise RuntimeError("injected failure in tasks_initiator")

            monkeypatch.setattr(tasks_initiator, "apply", fail)
            with pytest.raises(RuntimeError, match="injected failure in tasks_initiator"):
                await connection.ensure_schema(conn)
            assert await _new_objects_absent(conn)
            assert await conn.fetchval(
                "SELECT count(*) FROM schema_migrations WHERE name = ANY($1::text[])", list(_NEW)) == 0
            assert await conn.fetchval("SELECT name FROM projects WHERE id = 'project-one'") == "One"
            monkeypatch.setattr(tasks_initiator, "apply", original)
            await connection.ensure_schema(conn)
            assert not await browser_tables.pending(conn)
            assert not await desktop_app_grants.pending(conn)
            assert not await tasks_initiator.pending(conn)
            await _assert_catalog(conn)

    asyncio.run(check())


def test_a_partial_browser_table_set_is_completed(monkeypatch):
    """One of the three browser tables already exists, and the migration marker does not."""

    async def check():
        async with fresh_schema() as conn:
            _use_migrations(monkeypatch, _migrations_without_new())
            await connection.ensure_schema(conn)
            profiles = [part.strip() for part in browser_tables.fresh_ddl.split(";") if part.strip()][0]
            await conn.execute(profiles)
            assert await conn.fetchval("SELECT to_regclass('browser_profiles') IS NOT NULL")
            assert await conn.fetchval("SELECT to_regclass('browser_sessions') IS NULL")
            assert await conn.fetchval("SELECT to_regclass('browser_actions') IS NULL")
            _use_migrations(monkeypatch, migrations.discover())
            assert await browser_tables.pending(conn)
            await connection.ensure_schema(conn)
            assert not await browser_tables.pending(conn)
            assert await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = 'browser_tables')")
            await _assert_catalog(conn)

    asyncio.run(check())


async def _new_objects_absent(conn) -> bool:
    absent = (
        await conn.fetchval("SELECT to_regclass('browser_profiles') IS NULL")
        and await conn.fetchval("SELECT to_regclass('browser_sessions') IS NULL")
        and await conn.fetchval("SELECT to_regclass('browser_actions') IS NULL")
        and await conn.fetchval("SELECT to_regclass('desktop_app_grants') IS NULL")
        and not await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'tasks' AND column_name = 'initiator')"))
    return bool(absent)


async def _columns(conn, table):
    rows = await conn.fetch(
        "SELECT column_name, udt_name, is_nullable, column_default FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = $1 ORDER BY ordinal_position", table)
    return {row["column_name"]: (row["udt_name"], row["is_nullable"], row["column_default"]) for row in rows}


async def _assert_catalog(conn):
    for table, expected in _EXPECTED_COLUMNS.items():
        found = await _columns(conn, table)
        assert list(found) == list(expected), table
        for name, (udt, nullable, default) in expected.items():
            got_udt, got_null, got_default = found[name]
            assert (got_udt, got_null) == (udt, nullable), (table, name, found[name])
            if default is None:
                assert got_default is None, (table, name, got_default)
            else:
                assert got_default is not None and got_default.startswith(default), (table, name, got_default)
    initiator = (await _columns(conn, "tasks"))["initiator"]
    assert initiator[0] == "text" and initiator[1] == "YES" and initiator[2] is None
    indexes = await conn.fetch(
        "SELECT t.relname AS table_name, pg_get_indexdef(i.indexrelid) AS definition, i.indisprimary, i.indisunique "
        "FROM pg_index i JOIN pg_class t ON t.oid = i.indrelid "
        "WHERE t.relnamespace = current_schema()::regnamespace AND t.relname = ANY($1::text[])", list(_TABLES))
    by_table = {}
    for row in indexes:
        by_table.setdefault(row["table_name"], []).append(row)
    assert len(by_table["browser_profiles"]) == 1 and by_table["browser_profiles"][0]["indisprimary"]
    assert len(by_table["browser_sessions"]) == 1 and by_table["browser_sessions"][0]["indisprimary"]
    action_defs = " ".join(row["definition"] for row in by_table["browser_actions"])
    assert len(by_table["browser_actions"]) == 2
    assert "session_id" in action_defs and "seq" in action_defs
    grant_defs = " ".join(row["definition"] for row in by_table["desktop_app_grants"])
    assert len(by_table["desktop_app_grants"]) == 2
    assert "session_id" in grant_defs and "bundle_id" in grant_defs and "scope" in grant_defs
    assert not await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM pg_index i JOIN pg_class t ON t.oid = i.indrelid "
        "JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = ANY(i.indkey) "
        "WHERE t.relname = 'tasks' AND a.attname = 'initiator')")
    checks = await _check_text(conn)
    for table, expected in _CHECKS.items():
        assert checks[table] == expected, (table, checks[table])
    fks = await conn.fetch(
        "SELECT c.relname AS table_name, pg_get_constraintdef(k.oid) AS definition "
        "FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid "
        "WHERE k.connamespace = current_schema()::regnamespace AND k.contype = 'f' "
        "AND c.relname = ANY($1::text[])", ["browser_sessions", "browser_actions", "desktop_app_grants"])
    text = " ".join(row["definition"].lower() for row in fks)
    assert "references browser_profiles(id) on delete set null" in text
    assert "references llm_records(id) on delete set null" in text
    assert "references tasks(id) on delete cascade" in text
    assert "references browser_sessions(id) on delete cascade" in text
    grant_fk = " ".join(row["definition"].lower() for row in fks if row["table_name"] == "desktop_app_grants")
    assert "foreign key (session_id) references browser_sessions(id) on delete cascade" in grant_fk


async def _check_text(conn):
    rows = await conn.fetch(
        "SELECT c.relname AS table_name, pg_get_constraintdef(k.oid) AS definition "
        "FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid "
        "WHERE k.connamespace = current_schema()::regnamespace AND k.contype = 'c' "
        "AND c.relname = ANY($1::text[]) AND k.convalidated",
        [*_TABLES, "tasks"])
    found = {table: set() for table in (*_TABLES, "tasks")}
    for row in rows:
        folded = migrations.printed_check(row["definition"])
        if row["table_name"] == "tasks" and "initiator" not in folded:
            continue
        found[row["table_name"]].add(folded)
    return found


async def _assert_constraints(conn):
    profile = await conn.fetchval(
        "INSERT INTO browser_profiles (id, directory, login_state) VALUES ('profile-a', 'browser/profile-a', 'never') "
        "RETURNING id")
    assert profile == "profile-a"
    with pytest.raises(asyncpg.CheckViolationError):
        await conn.execute(
            "INSERT INTO browser_profiles (id, directory, login_state) VALUES ('profile-bad', 'x', 'other')")
    with pytest.raises(asyncpg.CheckViolationError):
        await conn.execute(
            "INSERT INTO browser_profiles (id, directory, login_state, write_policy) "
            "VALUES ('profile-bad', 'x', 'never', 'open')")
    session = await conn.fetchval(
        "INSERT INTO browser_sessions (mode, profile_id, initiator, state) "
        "VALUES ('profile', 'profile-a', 'manager_turn', 'open') RETURNING id")
    with pytest.raises(asyncpg.CheckViolationError):
        await conn.execute(
            "INSERT INTO browser_sessions (mode, initiator, state, ended_at) "
            "VALUES ('profile', 'manager_turn', 'open', now())")
    with pytest.raises(asyncpg.CheckViolationError):
        await conn.execute(
            "INSERT INTO browser_sessions (mode, initiator, state) VALUES ('profile', 'manager_turn', 'closed')")
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await conn.execute(
            "INSERT INTO browser_sessions (mode, profile_id, initiator, state) "
            "VALUES ('profile', 'missing', 'worker', 'open')")
    await conn.execute(
        "INSERT INTO browser_actions (session_id, seq, tool, arguments, kind, effect, level, decision, result) "
        "VALUES ($1, 1, 'browser_status', '{}'::jsonb, 'read', 'read', 'observe', 'allowed', 'ok')", session)
    with pytest.raises(asyncpg.UniqueViolationError):
        await conn.execute(
            "INSERT INTO browser_actions (session_id, seq, tool, arguments, kind, effect, level, decision, result) "
            "VALUES ($1, 1, 'browser_status', '{}'::jsonb, 'read', 'read', 'observe', 'allowed', 'ok')", session)
    with pytest.raises(asyncpg.CheckViolationError):
        await conn.execute(
            "INSERT INTO browser_actions (session_id, seq, tool, arguments, kind, effect, level, decision, result) "
            "VALUES ($1, 2, 'browser_click', '{}'::jsonb, 'write', 'other', 'observe', 'allowed', 'ok')", session)
    await conn.execute(
        "INSERT INTO desktop_app_grants (session_id, bundle_id, scope, turn_id, granted_at) "
        "VALUES ($1, 'example.app', 'read', NULL, now())", session)
    await conn.execute(
        "INSERT INTO desktop_app_grants (session_id, bundle_id, scope, turn_id, granted_at) "
        "VALUES ($1, 'example.app', 'control', 'turn-1', now())", session)
    with pytest.raises(asyncpg.UniqueViolationError):
        await conn.execute(
            "INSERT INTO desktop_app_grants (session_id, bundle_id, scope) "
            "VALUES ($1, 'example.app', 'read')", session)
    with pytest.raises(asyncpg.CheckViolationError):
        await conn.execute(
            "INSERT INTO desktop_app_grants (session_id, bundle_id, scope) VALUES ($1, 'example.app', 'admin')",
            session)
    with pytest.raises(asyncpg.NotNullViolationError):
        await conn.execute("INSERT INTO desktop_app_grants (bundle_id, scope) VALUES ('example.app', 'read')")
    with pytest.raises(asyncpg.NotNullViolationError):
        await conn.execute("INSERT INTO desktop_app_grants (session_id, scope) VALUES ($1, 'read')", session)
    with pytest.raises(asyncpg.NotNullViolationError):
        await conn.execute(
            "INSERT INTO desktop_app_grants (session_id, bundle_id) VALUES ($1, 'example.app')", session)
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await conn.execute(
            "INSERT INTO desktop_app_grants (session_id, bundle_id, scope) VALUES (0, 'example.app', 'read')")
    await conn.execute("DELETE FROM browser_sessions WHERE id = $1", session)
    assert await conn.fetchval("SELECT count(*) FROM desktop_app_grants") == 0
    await conn.execute("UPDATE tasks SET initiator = 'operator' WHERE id = 'task-old'")
    assert await conn.fetchval("SELECT initiator FROM tasks WHERE id = 'task-old'") == "operator"
    await conn.execute("UPDATE tasks SET initiator = NULL WHERE id = 'task-old'")
    with pytest.raises(asyncpg.CheckViolationError):
        await conn.execute("UPDATE tasks SET initiator = 'worker' WHERE id = 'task-old'")


def _strip_schema(text, schema):
    return text.replace(f'"{schema}".', "").replace(f"{schema}.", "")


async def _shape(conn):
    schema = await conn.fetchval("SELECT current_schema()")
    columns = [(_strip_schema(str(value), schema) if isinstance(value, str) else value) for row in await conn.fetch(
        "SELECT table_name, column_name, udt_name, is_nullable, column_default FROM information_schema.columns "
        "WHERE table_schema = current_schema() ORDER BY table_name, column_name") for value in row]
    # Keep row grouping: each row is five fields.
    grouped = [tuple(columns[index:index + 5]) for index in range(0, len(columns), 5)]
    # Physical order follows which ADD COLUMN ran first. This two-phase setup adds a later
    # column before an excluded earlier one, so compare columns by name.
    grouped.sort(key=lambda item: (item[0], item[1]))
    constraints = [tuple(_strip_schema(str(value), schema) if isinstance(value, str) else value for value in row)
                   for row in await conn.fetch(
        "SELECT c.relname, k.contype::text, pg_get_constraintdef(k.oid), k.convalidated "
        "FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid "
        "WHERE k.connamespace = current_schema()::regnamespace ORDER BY 1, 2, 3")]
    indexes = [tuple(_strip_schema(str(value), schema) if isinstance(value, str) else value for value in row)
               for row in await conn.fetch(
        "SELECT t.relname, pg_get_indexdef(i.indexrelid), i.indisvalid, i.indisprimary, i.indisunique "
        "FROM pg_index i JOIN pg_class ix ON ix.oid = i.indexrelid JOIN pg_class t ON t.oid = i.indrelid "
        "WHERE ix.relnamespace = current_schema()::regnamespace ORDER BY 1, 2")]
    return (grouped, constraints, indexes)
