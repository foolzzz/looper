"""Only authentic bridge databases cross the schema upgrade boundary."""
import ast
import asyncio
import json
from urllib.parse import urlsplit, urlunsplit
import uuid

import pytest

from looper.db import bridge_upgrade, connection
from tests.bridge_schema_support import (
    bridge_source as bridge_source, snapshot_bridge_source as snapshot_bridge_source,
    initialize_bridge, run_bridge, structure, witness,
)
from tests.db_support import DSN, fresh_connection, fresh_schema

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")

_COMMAND_RUN_DEFAULTS = {
    "started_at": None, "exit_code": None, "exit_signal": None, "log_path": None, "log_bytes": None,
    "log_truncated": False, "log_tail": None, "runner_pid": None, "runner_started": None,
    "missed_since": None,
    "deferred_by_drain": False,
    "planner_context_tokens": None, "planner_cost_usd": None, "planner_session_action": None,
    "planner_session_reason": None, "planner_session_before_tokens": None,
    "planner_session_after_tokens": None, "failure_kind": None,
}


def run(test):
    asyncio.run(asyncio.wait_for(test(), 90))


@pytest.mark.parametrize("locale,expected_order", [
    ("LC_COLLATE 'C' LC_CTYPE 'C'", ["task_steps", "tasks"]),
    ("LOCALE_PROVIDER libc LOCALE 'en_US.utf8'", ["tasks", "task_steps"]),
], ids=["C", "en_US.utf8"])
@pytest.mark.parametrize("source", [None, "bridge_source", "snapshot_bridge_source"],
                         ids=["fresh", "v2.13.165", "v2.13.180"])
def test_schema_admission_is_independent_of_database_locale(request, source, locale, expected_order):
    import asyncpg

    released = request.getfixturevalue(source) if source else None

    async def test():
        name = f"looper_test_locale_{uuid.uuid4().hex}"
        url = urlunsplit(urlsplit(DSN)._replace(path=f"/{name}"))
        admin = await asyncpg.connect(DSN, command_timeout=15)
        try:
            await admin.execute(f'CREATE DATABASE "{name}" TEMPLATE template0 {locale}')
            try:
                conn = await asyncpg.connect(url, command_timeout=15)
                try:
                    # Positive control: these databases really sort catalog names differently.
                    assert await conn.fetchval("""
                        SELECT array_agg(value ORDER BY value COLLATE "default")
                        FROM unnest(ARRAY['tasks', 'task_steps']) AS value
                    """) == expected_order
                    if released:
                        await initialize_bridge(conn, released, url=url)
                    else:
                        await connection.ensure_schema(conn)
                    before, shape = await witness(conn), await structure(conn)
                    assert await connection.schema_change_pending(conn) is bool(released)
                    assert await witness(conn) == before and await structure(conn) == shape
                    await connection.ensure_schema(conn)
                    assert await conn.fetchval("SELECT version FROM registry_schema_version") == 4
                    after, shape = await witness(conn), await structure(conn)
                    await connection.ensure_schema(conn)
                    assert not await connection.schema_change_pending(conn)
                    assert await witness(conn) == after and await structure(conn) == shape
                finally:
                    await conn.close()
            finally:
                await admin.execute(f'DROP DATABASE "{name}"', timeout=60)
        finally:
            await admin.close()
    run(test)


@pytest.mark.parametrize("builtin_harness", [False, True])
def test_bridge_normalization_preserves_evidence_and_matches_fresh(bridge_source, builtin_harness):
    async def test():
        async with fresh_connection() as conn, fresh_connection() as fresh:
            await initialize_bridge(conn, bridge_source)
            if builtin_harness:
                from looper.agents.agent_settings import DEFAULT_HARNESS_PROMPT
                await conn.execute("UPDATE agent_setting_layers SET harness_prompt=$1 WHERE scope='system'",
                    " \n" + DEFAULT_HARNESS_PROMPT.replace("the agents Looper runs", "the agents LoopX runs") + "\t")
                await conn.execute("UPDATE agent_setting_layers SET harness_prompt=(SELECT harness_prompt "
                                   "FROM agent_setting_layers WHERE scope='system') WHERE scope='role'")
            before = await witness(conn)
            shape = await structure(conn)
            assert await connection.schema_change_pending(conn)
            assert await witness(conn) == before and await structure(conn) == shape
            await connection.ensure_schema(fresh)
            fresh_rows = await witness(fresh)
            async with conn.transaction():
                upgraded_at = await conn.fetchval("SELECT now()")
                await connection.ensure_schema(conn)
            # Online DDL is deferred until the caller's transaction commits.
            await connection.ensure_schema(conn)
            after = await witness(conn)
            for table in ("task_plans", "system_settings", "library_items", "library_files", "library_installs",
                          "chat_messages", "llm_model_migration_map", "agent_setting_layers", "agent_runtimes",
                          "agent_profiles", "llm_providers", "llm_provider_endpoints", "llm_models", "role_configs",
                          "api_sessions", "api_session_items", "chat_threads", "task_user_gates", "sequence_state"):
                if table == "task_plans":
                    run_by_task = {r["id"]: r.get("run_no") for r in after["tasks"]}
                    assert after[table] == [{**r, "run_no": run_by_task.get(r["task_id"])} for r in before[table]]
                elif table == "agent_setting_layers":
                    expected = [
                        {**r, "profile_chosen_by": None,
                         **({"harness_prompt": DEFAULT_HARNESS_PROMPT} if builtin_harness and r["scope"] == "system" else {})}
                        for r in before[table]
                    ]
                    assert after[table] == expected
                elif table == "agent_runtimes":
                    assert after[table] == [{**r, "launcher": "native"} for r in before[table]]
                elif table == "chat_messages":
                    assert after[table] == [
                        {**r, "manager_session": None, "sender_kind": None, "sender_name": None,
                         "entry_kind": None}
                        for r in before[table]]
                elif table == "library_items":
                    # Machine imports have no project-skill version; every historical field stays intact.
                    # The lifecycle column arrives as active on every existing row.
                    assert after[table] == [
                        {**r, "skill_version": None, "lifecycle": "active"} for r in before[table]]
                elif table == "agent_profiles":
                    # The advisor's, its judge's and the leads check's built-in profiles are added as a fresh
                    # database has them.
                    added = ("agent-claude-code-fable-5-2", "agent-claude-code-sonnet-5-5", "agent-claude-code-haiku-5-5")
                    assert [r for r in after[table] if r["id"] not in added] == [
                        {**r, "fallback_profile_id": None, "web_search": True, "engine_options": "{}"} for r in before[table]]
                    assert [{**r, "created_at": None, "updated_at": None} for r in after[table] if r["id"] in added] == [
                        {**r, "created_at": None, "updated_at": None} for r in fresh_rows[table] if r["id"] in added]
                elif table == "task_user_gates":
                    # Existing gates retain their discussion purpose, every historical field, and receive unique positive gate_ids.
                    gate_ids = [r["gate_id"] for r in after[table]]
                    assert all(isinstance(gid, int) and gid > 0 for gid in gate_ids)
                    assert len(gate_ids) == len(set(gate_ids))
                    assert [{k: v for k, v in r.items() if k != "gate_id"} for r in after[table]] == [
                        {**r, "purpose": "discussion"} for r in before[table]]
                elif table == "role_configs":
                    assert [row for row in after[table] if row["role"] != "explorer"] == before[table]
                    explorer = [row for row in after[table] if row["role"] == "explorer"]
                    assert len(explorer) == 1
                    assert explorer[0]["max_turns"] == 40 and explorer[0]["timeout_seconds"] == 300
                elif table == "sequence_state":
                    # New audit tables add unused sequences; task_user_gates_gate_id_seq advances by backfilled gates.
                    historical = {row["sequencename"] for row in before[table]}
                    added = [row for row in fresh_rows[table] if row["sequencename"] not in historical]
                    assert all(row["last_value"] is None for row in added)
                    expected_added = [
                        {**row, "last_value": len(before["task_user_gates"]) or None}
                        if row["sequencename"] == "task_user_gates_gate_id_seq" else row
                        for row in added
                    ]
                    assert after[table] == sorted([*before[table], *expected_added],
                                                  key=lambda row: row["sequencename"])
                elif table in ("llm_providers", "llm_provider_endpoints", "llm_models"):
                    # New builtins and additive defaults must leave every historical field intact.
                    key = "id" if table == "llm_providers" else "provider_id"
                    new_providers = {"prov-cursor-login": 5, "prov-coco-login": 0, "prov-agy-login": 0}
                    for provider_id, model_count in new_providers.items():
                        added_rows = [r for r in after[table] if r[key] == provider_id]
                        expected = [r for r in fresh_rows[table] if r[key] == provider_id]
                        assert len(expected) == (model_count if table == "llm_models" else 1)
                        expected = [{**r, "created_at": upgraded_at, "updated_at": upgraded_at}
                                    if "created_at" in r else r for r in expected]
                        assert added_rows == expected, (table, provider_id)
                    historical = [{**r, "enabled": True} for r in before[table]] \
                        if table == "llm_providers" else before[table]
                    if table == "llm_models":
                        historical = [{**r, "chat_dialect": None} for r in historical]
                    if table == "llm_models":
                        # The advisor's, its judge's and the leads check's models join the Claude login's catalog.
                        added_models = [r for r in after[table] if r["builtin"] and r["name"] in (
                            "claude-fable-5-2", "claude-sonnet-5-5", "claude-haiku-5-5")]
                        assert [{**r, "created_at": None, "updated_at": None} for r in added_models] == [
                            {**r, "created_at": None, "updated_at": None} for r in fresh_rows[table]
                            if r["name"] in ("claude-fable-5-2", "claude-sonnet-5-5", "claude-haiku-5-5")]
                        after_rows = [r for r in after[table] if r not in added_models]
                    else:
                        after_rows = after[table]
                    assert [r for r in after_rows if r[key] not in new_providers] == historical, table
                else:
                    assert after[table] == before[table], table
            assert json.loads(after["tasks"][0]["config"]) == {"worker": {"max_turns": 9}}
            assert {r["id"]: r["task_workspaces"] for r in after["projects"]} == {
                "proj-bridge": "in_place", "proj-explicit": "worktree"}
            sessions = {r["agent_id"]: r for r in after["agent_sessions"]}
            original = {r["agent_id"]: r for r in before["agent_sessions"]}
            assert sessions["manager-bridge"]["runtime_type"] == "claude-code"
            assert sessions["manager-bridge"]["provider_id"] == "prov-claude-subscription"
            assert sessions["manager-bridge"]["session_totals"] == original["manager-bridge"]["session_totals"]
            assert sessions["manager-bridge"]["pending_handoff"] == "Keep the handoff"
            for key in ("manager-empty", "manager-codex", "manager-provider"):
                assert sessions[key] == {
                    **original[key],
                    "leads_session_id": None,
                    "context_tokens": None,
                    "last_turn_cost_usd": None,
                    "selected_profile_by_operator": None,
                    "provider_handle_chain": "[]",
                    "context_boundary_seq": 0,
                    "context_receipts": "{}",
                    "compaction_gen": 0,
                }  # no leads search marked it
            for row in after["channel_configs"]:
                assert json.loads(row["config"])["allowed_user_ids"] == ["7", "8"]
            metadata = json.loads(after["llm_records"][0]["metadata"])
            assert metadata["agent"] == metadata["profile"] == {"name": "Original evidence"}
            assert metadata["accounting_basis"] == "subscription_equivalent"
            # A message from before the column: not known whether the operator wrote it.
            assert after["task_user_gate_messages"] == [{**r, "from_operator": None}
                                                        for r in before["task_user_gate_messages"]]
            assert after["task_user_gate_posts"][0] == {**before["task_user_gate_posts"][0], "channel": "telegram"}
            assert {r["name"] for r in before["schema_migrations"]} <= {r["name"] for r in after["schema_migrations"]}
            assert {"schedule_user_gates", "command_schedules", "runtime_launcher", "proactive_deliveries",
                    "channel_outbox"} <= {
                r["name"] for r in after["schema_migrations"]}
            assert await conn.fetchval("SELECT planner_session_runtime FROM schedules") == "claude-code"
            # Added snapshot and command metadata preserve every historical run field.
            runs = [dict(row) for row in after["schedule_runs"]]
            assert len(runs) == 1
            assert all(row.pop("execution_snapshot") is None for row in runs)
            assert runs == [{**row, **_COMMAND_RUN_DEFAULTS} for row in before["schedule_runs"]]
            assert await structure(conn) == await structure(fresh)
            await connection.ensure_schema(conn)
            assert await witness(conn) == after
            assert not await connection.schema_change_pending(conn)
            await run_bridge(bridge_source, DSN, await conn.fetchval("SELECT current_schema()"), refuse=True)
            assert await witness(conn) == after
    run(test)


@pytest.mark.parametrize("replay_old_bridge", [False, True])
def test_released_bridge_preserves_execution_snapshot(snapshot_bridge_source, bridge_source, replay_old_bridge):
    async def test():
        async with fresh_connection() as conn, fresh_connection() as fresh:
            await initialize_bridge(conn, snapshot_bridge_source)
            snapshot = {"requirement": "Claimed before the schedule edit", "config": {"max_turns": 9}}
            await conn.execute("UPDATE schedule_runs SET execution_snapshot=$1::jsonb", json.dumps(snapshot))
            if replay_old_bridge:
                # The older release rewrites the fingerprint but keeps the newer column and its data.
                await run_bridge(bridge_source, DSN, await conn.fetchval("SELECT current_schema()"))
            before, shape = await witness(conn), await structure(conn)
            assert await conn.fetchval("SELECT version FROM registry_schema_version") == 3
            assert await connection.schema_change_pending(conn)
            assert await witness(conn) == before and await structure(conn) == shape
            await connection.ensure_schema(conn)
            after = await witness(conn)
            assert after["schedule_runs"] == [{**row, **_COMMAND_RUN_DEFAULTS} for row in before["schedule_runs"]]
            assert json.loads(after["schedule_runs"][0]["execution_snapshot"]) == snapshot
            assert await conn.fetchval("SELECT version FROM registry_schema_version") == 4
            await connection.ensure_schema(fresh)
            assert await structure(conn) == await structure(fresh)
            await connection.ensure_schema(conn)
            assert await witness(conn) == after
            assert not await connection.schema_change_pending(conn)
    run(test)


def test_deleted_custom_bot_preserves_gate_posts_and_reply_identity(bridge_source):
    from looper.db import user_gates

    async def test():
        async with fresh_connection() as conn:
            await initialize_bridge(conn, bridge_source)
            await conn.execute("DELETE FROM channel_configs WHERE channel_id='channel-telegram-201'")
            before = await witness(conn)
            assert before["task_user_gate_posts"][0]["channel"] is None
            assert before["task_user_gate_posts"][0]["channel_id"] == "channel-telegram-201"
            assert await connection.schema_change_pending(conn)
            await connection.ensure_schema(conn)
            after = await witness(conn)
            assert after["task_user_gate_posts"] == before["task_user_gate_posts"]
            assert after["task_user_gate_messages"] == [{**r, "from_operator": None}
                                                        for r in before["task_user_gate_messages"]]
            gate = await user_gates.find_reference("telegram", "7", ["11"],
                                                  channel_id="channel-telegram-201", pool=conn)
            assert gate is not None and gate["step_id"] == "step-bridge"
            assert await user_gates.find_reference("telegram", "7", ["11"],
                                                   channel_id="channel-telegram", pool=conn) is None
            await connection.ensure_schema(conn)
            assert await witness(conn) == after
            assert not await connection.schema_change_pending(conn)
    run(test)


@pytest.mark.parametrize("current,damage,match", [(False, damage,
    "upgrade to v2.13.165 or a later 2.13 release first, start it once, then upgrade to this version")
    for damage in [
        "UPDATE registry_schema_version SET version=2",
        "UPDATE schema_fingerprint SET sha256='unknown'",
        "DELETE FROM registry_schema_version",
        "DROP TABLE registry_schema_version",
        "DELETE FROM schema_fingerprint",
        "DROP TABLE schema_fingerprint",
        "DELETE FROM schema_migrations WHERE name='file_state_import'",
        "UPDATE role_configs SET default_prompt='previous recommendation' WHERE role='worker'",
    ]
] + [
    (True, "UPDATE registry_schema_version SET version=5", "exceeds supported"),
    (True, "DELETE FROM schema_migrations WHERE name='post_bridge_baseline'", "post_bridge_baseline"),
    (True, "UPDATE registry_schema_version SET version=3", "v2.13.165"),
])
def test_partial_or_unsupported_identity_is_refused_without_mutation(bridge_source, current, damage, match):
    async def test():
        async with fresh_connection() as conn:
            if current:
                await connection.ensure_schema(conn)
            else:
                await initialize_bridge(conn, bridge_source)
            await conn.execute(damage)
            before, shape = await witness(conn), await structure(conn)
            for operation in (connection.schema_change_pending, connection.ensure_schema):
                with pytest.raises(connection.RegistrySchemaVersionError, match=match):
                    await operation(conn)
                assert await witness(conn) == before and await structure(conn) == shape
    run(test)


def test_failed_upgrade_rolls_back_all_rows_and_constraints(bridge_source, monkeypatch):
    original = bridge_upgrade.upgrade_from_bridge

    async def fail(conn):
        await original(conn)
        raise ValueError("injected failure after normalization")

    async def test():
        async with fresh_connection() as conn:
            await initialize_bridge(conn, bridge_source)
            before, shape = await witness(conn), await structure(conn)
            monkeypatch.setattr(bridge_upgrade, "upgrade_from_bridge", fail)
            with pytest.raises(ValueError, match="injected failure"):
                await connection.ensure_schema(conn)
            assert await witness(conn) == before and await structure(conn) == shape
            assert await conn.fetchval("SELECT EXISTS (SELECT 1 FROM pg_constraint "
                "WHERE conrelid='task_user_gate_posts'::regclass "
                "AND conname='task_user_gate_posts_channel_chat_external_id_key')")
    run(test)


def test_concurrent_bridge_starts_are_serialized_and_second_start_is_invariant(bridge_source):
    async def test():
        async with fresh_schema() as pool:
            await initialize_bridge(pool, bridge_source)
            await asyncio.gather(connection.ensure_schema(pool), connection.ensure_schema(pool))
            before, shape = await witness(pool), await structure(pool)
            await asyncio.gather(connection.ensure_schema(pool), connection.ensure_schema(pool))
            assert await witness(pool) == before and await structure(pool) == shape
    run(test)


def test_visible_installation_cannot_be_shadowed_by_an_empty_schema():
    async def test():
        async with fresh_connection() as conn:
            await connection.ensure_schema(conn)
            owner = await conn.fetchval("SELECT current_schema()")
            await conn.execute('CREATE SCHEMA shadow_gate; SET search_path TO shadow_gate, "' + owner + '"')
            try:
                with pytest.raises(connection.RegistrySchemaVersionError, match="namespaces"):
                    await connection.ensure_schema(conn)
                assert not await conn.fetchval("SELECT EXISTS (SELECT 1 FROM pg_class WHERE relnamespace='shadow_gate'::regnamespace)")
            finally:
                await conn.execute('SET search_path TO "' + owner + '"; DROP SCHEMA shadow_gate')
    run(test)


def test_current_baseline_does_not_replay_pruned_history():
    async def test():
        async with fresh_connection() as conn:
            await connection.ensure_schema(conn)
            assert await conn.fetchval("SELECT array_agg(name) FROM schema_migrations") == [bridge_upgrade.BASELINE]
            await conn.execute("DELETE FROM schema_migrations WHERE name <> 'post_bridge_baseline'; "
                               "UPDATE agent_profiles SET agent_teams=false")
            before = await witness(conn)
            queries = []
            with conn.query_logger(lambda q: queries.append(q.query)):
                await connection.ensure_schema(conn)
            assert not any(verb in query.upper() for query in queries for verb in
                           ("CREATE TABLE", "ALTER TABLE", "DROP TABLE", "CREATE INDEX", "CREATE SEQUENCE",
                            "CREATE FUNCTION", "CREATE OR REPLACE", "CREATE TRIGGER"))
            assert await witness(conn) == before
            assert not await conn.fetchval("SELECT bool_or(agent_teams) FROM agent_profiles")
    run(test)


def test_historical_migration_entry_points_are_absent():
    assert not hasattr(connection, "_schema_phases")
    assert "registry-phase:" not in connection.SCHEMA_PATH.read_text()
    for name in ("registry_migration", "task_concurrency"):
        assert not (connection.SCHEMA_PATH.parent / f"{name}.py").exists()
    package = connection.SCHEMA_PATH.parents[1]
    assert not (package / "agents" / "layer_effort.py").exists()
    retired = {
        *(f"looper.db.{name}" for name in ("registry_migration", "task_concurrency")),
        "looper.agents.layer_effort",
    }
    for path in package.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                modules = {alias.name for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                parents = ("looper", *path.relative_to(package).parent.parts)
                base = ".".join(parents[:len(parents) - node.level + 1]) if node.level else ""
                module = ".".join(filter(None, (base, node.module)))
                modules = {module, *(f"{module}.{alias.name}" for alias in node.names)}
            else:
                continue
            assert not modules & retired, path.relative_to(package)


@pytest.mark.parametrize("table", ["agents", "agent_configs", "task_agent_overrides", "llm_profiles", "project_skills"])
def test_historical_table_alone_is_never_fresh(table):
    async def test():
        async with fresh_connection() as conn:
            await conn.execute(f"CREATE TABLE {table} (id text PRIMARY KEY)")
            before, shape = await witness(conn), await structure(conn)
            for operation in (connection.schema_change_pending, connection.ensure_schema):
                with pytest.raises(connection.RegistrySchemaVersionError, match="v2.13.165"):
                    await operation(conn)
                assert await witness(conn) == before and await structure(conn) == shape
    run(test)


@pytest.mark.parametrize("origin,owner,error", [
    ("project", None, "CheckViolationError"), ("machine", "proj-owner", "CheckViolationError"),
    ("project", "missing-project", "ForeignKeyViolationError"),
])
def test_fresh_catalog_owner_constraints(origin, owner, error):
    import asyncpg

    async def test():
        async with fresh_connection() as conn:
            await connection.ensure_schema(conn)
            await conn.execute("INSERT INTO projects (id, name) VALUES ('proj-owner', 'Owner')")
            sql = ("INSERT INTO library_items (id, kind, name, sha256, size_bytes, file_count, origin, owner_project_id) "
                   "VALUES ($1, 'skill', 'Owned skill', 'synthetic-hash', 0, 0, $2, $3)")
            await conn.execute(sql, "valid-owned", "project", "proj-owner")
            await conn.execute(sql, "valid-global", "machine", None)
            with pytest.raises(getattr(asyncpg, error)):
                await conn.execute(sql, "invalid", origin, owner)
    run(test)


@pytest.mark.parametrize("layers", [3, 6, 7, 9])
def test_nested_task_config_keeps_bridge_reading(bridge_source, caplog, layers):
    from looper.db.tasks import get_task

    async def test():
        async with fresh_connection() as conn:
            await initialize_bridge(conn, bridge_source)
            value = {"worker": {"max_turns": 12}}
            for _ in range(layers):
                value = json.dumps(value)
            await conn.execute("UPDATE tasks SET config=$1::jsonb WHERE id='task-bridge'", json.dumps(value))
            await connection.ensure_schema(conn)
            assert (await get_task("task-bridge", pool=conn))["config"] == (
                {"worker": {"max_turns": 12}} if layers < 7 else {})
            warnings = [r for r in caplog.records if r.levelname == "WARNING" and "task-bridge" in r.message]
            assert len(warnings) == (0 if layers < 7 else 1)
            before = await witness(conn)
            await connection.ensure_schema(conn)
            assert await witness(conn) == before
    run(test)


@pytest.mark.parametrize("damage,identity,table,column", [
    ("ALTER TABLE tasks DROP COLUMN config", "tasks.config", "tasks", "config"),
    ("DROP TABLE channel_configs CASCADE", "channel_configs", "channel_configs", None),
])
def test_missing_bridge_precondition_is_refused_before_ddl(bridge_source, damage, identity, table, column):
    async def test():
        async with fresh_connection() as conn:
            await initialize_bridge(conn, bridge_source)
            await conn.execute(damage)
            before, shape = await witness(conn), await structure(conn)
            for operation in (connection.schema_change_pending, connection.ensure_schema):
                queries = []
                with conn.query_logger(lambda q: queries.append(q.query)):
                    with pytest.raises(connection.RegistrySchemaVersionError, match=identity):
                        await operation(conn)
                assert all(q.lstrip().split()[0] in {"SELECT", "BEGIN;", "COMMIT;", "ROLLBACK;"} for q in queries)
                assert await witness(conn) == before and await structure(conn) == shape
            assert not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM information_schema.columns "
                "WHERE table_schema=current_schema() AND table_name=$1 AND column_name=$2)", table, column)
    run(test)


@pytest.mark.parametrize("damage,table,identity", [
    ("UPDATE tasks SET config='[]'", "tasks", "task-bridge"),
    ("UPDATE llm_records SET metadata='[]'", "llm_records", "1"),
    ("UPDATE channel_configs SET config='[]'", "channel_configs", "channel-telegram"),
    ("UPDATE channel_configs SET config='{\"allowed_user_ids\":[true]}'", "channel_configs", "channel-telegram"),
    ("UPDATE task_user_gate_posts SET channel_id=NULL", "task_user_gate_posts", "1"),
])
def test_unusual_rows_warn_and_keep_bridge_reading(bridge_source, caplog, damage, table, identity):
    async def test():
        async with fresh_connection() as conn:
            await initialize_bridge(conn, bridge_source)
            await conn.execute(damage)
            before = (await witness(conn))[table]
            await connection.ensure_schema(conn)
            after = (await witness(conn))[table]
            if table == "tasks":
                assert json.loads(after[0]["config"]) == {}
            elif table == "llm_records":
                # The run tree's and the failure classes' columns are added and no row is rewritten: older rows have
                # no kind, no parent and no failure class.
                assert after == [{**r, "parent_record_id": None, "run_kind": None, "failure_class": None,
                                  "failure_cause": None, "attempt_id": None, "mode_selection": None} for r in before]
            elif table == "channel_configs":
                assert after == [{
                    **r,
                    "routing_mode": "legacy_bot",
                    "default_admit_mode": "mention_only",
                    "reply_attribution": "prefix",
                    "handoff_context_turns": 0,
                } for r in before]
            else:
                assert after == before
            assert any(r.levelname == "WARNING" and identity in r.message for r in caplog.records)
            assert await conn.fetchval("SELECT version FROM registry_schema_version") == 4
    run(test)


def test_unowned_objects_do_not_make_an_empty_database_nonempty():
    async def test():
        async with fresh_connection() as conn:
            await conn.execute("CREATE TABLE unrelated (id integer); INSERT INTO unrelated VALUES (7)")
            assert not await connection.schema_change_pending(conn)
            await connection.ensure_schema(conn)
            assert await conn.fetchval("SELECT id FROM unrelated") == 7
            assert await conn.fetchval("SELECT version FROM registry_schema_version") == 4
    run(test)


def test_current_marker_does_not_require_a_recorded_text_fingerprint():
    async def test():
        async with fresh_connection() as conn:
            await connection.ensure_schema(conn)
            await conn.execute("DROP TABLE schema_fingerprint")
            assert not await connection.schema_change_pending(conn)
            await connection.ensure_schema(conn)
            assert await conn.fetchval("SELECT version FROM registry_schema_version") == 4
            assert not await conn.fetchval("SELECT to_regclass('schema_fingerprint') IS NOT NULL")
    run(test)
