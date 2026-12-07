"""What the PostgreSQL tests share: the disposable database's URL, a schema of its own for a test, and a wait.

Import this module from a test file; do not copy these into it, or import them from another test file. A test
module imports it after ``conftest`` has pointed ``LOOPER_TEST_DATABASE_URL`` at the xdist worker's database, so
``DSN`` is the worker's. ``run_db`` gives a test a copy of a schema the migrations built once per worker
(``tests/schema_template.py``); a test about the migration itself passes ``migrate=True``.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from typing import Any

import pytest

from tests.time_scale_support import time_scale

DSN = os.environ.get("LOOPER_TEST_DATABASE_URL")
# Switches whose missing row is on. Tests that pin another feature's catalog store explicit false.
MESSAGE_SWITCHES_DEFAULT_ON = ("leads.enabled", "intents.enabled", "intents.on_request.enabled")


async def explicit_message_switches_off(pool: Any) -> None:
    """Store ``false`` for the message switches that are on when the row is absent."""
    await pool.execute(
        "INSERT INTO system_settings (key, value) VALUES "
        "('leads.enabled', 'false'), ('intents.enabled', 'false'), "
        "('intents.on_request.enabled', 'false') "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")


async def usable_message_source(pool: Any, source_id: str = "src_gate") -> None:
    """A message source that ingests, without any subscription: recognition does not appear with it alone."""
    await pool.execute("INSERT INTO event_sources (id, kind, name, ingest_mode) VALUES ($1, 'lark_user', 'Gate', "
                       "'collect') ON CONFLICT (id) DO UPDATE SET ingest_mode = 'collect'", source_id)


async def recognition_ready(pool: Any, source_id: str = "src_gate", schedule_id: str = "sched_gate") -> None:
    """A confirmed intents subscription on a message source that ingests: the recognition contract and tool appear in
    a Manager's turn only with one (``message_parts.recognition_state``)."""
    from looper.agents import subscriptions
    from looper.db import subscriptions as db_subs

    await usable_message_source(pool, source_id)
    await pool.execute("INSERT INTO projects (id, name) VALUES ('p_gate', 'Gate project') ON CONFLICT (id) DO NOTHING")
    await pool.execute("INSERT INTO schedules (id, project_id, name, cron, timezone, requirement, kind, run_budget_usd, "
                       "run_timeout_mode, run_timeout_seconds) VALUES ($1, 'p_gate', 'Gate intents', '*/10 * * * *', "
                       "'UTC', 'Synthetic', 'subscription', 0.3, 'seconds', 20) ON CONFLICT (id) DO NOTHING", schedule_id)
    if not await pool.fetchval("SELECT EXISTS(SELECT 1 FROM subscriptions WHERE schedule_id = $1)", schedule_id):
        await db_subs.create(pool, schedule_id, subscriptions.preset("intents", source_id=source_id,
                                                                     zone_name="UTC")["subscription"])
    await pool.execute("UPDATE subscriptions SET target_confirmed_at = now() WHERE schedule_id = $1", schedule_id)


async def stored_lead(pool: Any, source_id: str = "src_lead") -> None:
    """One stored lead on a source that does not ingest: the leads search appears in a Manager's turn with it, and
    recognition (which needs an ingesting source) does not."""
    await pool.execute("INSERT INTO event_sources (id, kind, name, ingest_mode) VALUES ($1, 'lark_user', 'Lead', "
                       "'off') ON CONFLICT (id) DO NOTHING", source_id)
    await pool.execute(
        "INSERT INTO message_leads (source_id, kind, summary, confidence, valid_until, first_sent_at, last_sent_at) "
        "VALUES ($1, 'fact', 'Synthetic lead', 'high', now() + interval '30 days', now(), now())", source_id)

# Schema DDL and DROP SCHEMA get this budget of their own. The caller's ``timeout`` stays on the test body, so a
# migration that stalls under load is not reported as a slow test, and a slow test still fails at its own deadline.
SCHEMA_PHASE_TIMEOUT = 30.0

PROACTIVE_SWITCHES_DEFAULT_ON = (
    "delivery.enabled",
    "morning_brief.enabled",
    "reminders.enabled",
    "status_card.enabled",
    "attention.enabled",
)


async def explicit_proactive_switches_off(pool: Any) -> None:
    """Store ``false`` for the proactive-message switches that are on when the row is absent.

    Tests that freeze the Manager's tool list or prompts against the pre-default-on shape call this so their
    expectations keep matching an installation that explicitly opted out.
    """
    await pool.execute(
        "INSERT INTO system_settings (key, value) VALUES "
        "('delivery.enabled', 'false'), ('morning_brief.enabled', 'false'), "
        "('reminders.enabled', 'false'), ('status_card.enabled', 'false'), "
        "('attention.enabled', 'false') "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")


@contextmanager
def fresh_database_without_recording(admin_url: str) -> Iterator[tuple[str, float]]:
    """Keep unrelated serve/doctor tests free of the default-on detached recorder.

    Seed the real setting before startup; callers keep their file, process and
    health assertions. Recorder lifecycle tests use ``fresh_database`` directly.
    """
    import asyncpg

    from evals.prompt_regression.runner import fresh_database
    from looper.db.connection import ensure_schema

    async def configure(url: str) -> None:
        conn = await asyncpg.connect(url, timeout=10 * time_scale(), command_timeout=30 * time_scale())
        try:
            await ensure_schema(conn)
            await conn.execute("INSERT INTO system_settings (key, value) VALUES ('llmrec.enabled', 'false')")
        finally:
            await conn.close()

    with fresh_database(admin_url) as database:
        asyncio.run(configure(database[0]))
        yield database


@pytest.fixture
def previous_login_schema() -> str:
    """Current registry baseline with the released, pre-Cursor provider checks."""
    from looper.db import connection

    previous = (Path(__file__).parent / "fixtures" / "llm_providers_before_cursor_login.sql").read_text()
    sql, count = re.subn(r"CREATE TABLE IF NOT EXISTS llm_providers \(.*?\n\);",
                         lambda _: previous, connection.SCHEMA_PATH.read_text(), count=1, flags=re.S)
    assert count == 1
    return sql


@asynccontextmanager
async def fresh_schema(*, max_size: int = 3) -> AsyncIterator[Any]:
    """A pool whose tables live in a new, empty schema, dropped afterwards."""
    import asyncpg

    schema = f"looper_test_{uuid.uuid4().hex[:12]}"
    admin = await asyncpg.connect(DSN, server_settings={"application_name": f"looper test schema {schema}"})
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    pool = await asyncpg.create_pool(DSN, min_size=1, max_size=max_size, server_settings={"search_path": schema})
    try:
        yield pool
    finally:
        await pool.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


@asynccontextmanager
async def fresh_connection(*, command_timeout: float = 15) -> AsyncIterator[Any]:
    """A direct connection in a fresh schema, for migration and constraint tests."""
    import asyncpg

    conn = await asyncpg.connect(DSN, command_timeout=command_timeout * time_scale())
    schema = f"looper_test_{uuid.uuid4().hex}"
    await conn.execute(f'CREATE SCHEMA "{schema}"')
    await conn.execute(f'SET search_path TO "{schema}"')
    try:
        yield conn
    finally:
        await conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await conn.close()


async def _phase_deadline(timeout: float) -> None:
    """Wait out one phase budget. Budget tests replace this so a simulated stall does not sleep."""
    await asyncio.sleep(timeout)


async def _close(task: asyncio.Task) -> None:
    if not task.done():
        task.cancel()
    with suppress(asyncio.CancelledError):
        await task


async def _bounded(awaitable: Awaitable[Any], timeout: float | None, *, phase: str) -> Any:
    """Run ``awaitable`` until ``timeout`` seconds. A timeout names ``phase`` and leaves an exception from the
    awaitable itself unchanged, including a ``TimeoutError`` the test raised."""
    if timeout is None:
        return await awaitable
    work = asyncio.ensure_future(awaitable)
    deadline = asyncio.ensure_future(_phase_deadline(timeout))
    try:
        done, _pending = await asyncio.wait({work, deadline}, return_when=asyncio.FIRST_COMPLETED)
    except asyncio.CancelledError:
        await _close(deadline)
        await _close(work)
        raise
    if work in done:
        await _close(deadline)
        return work.result()
    deadline_error = deadline.exception() if deadline.done() and not deadline.cancelled() else None
    await _close(work)
    if not deadline.done():
        await _close(deadline)
    if deadline_error is not None:
        raise deadline_error
    raise TimeoutError(f"{phase} exceeded {timeout:g}s")


def _template_enabled() -> bool:
    """Whether schemas are copied from the worker's template: not when a test replaced ``ensure_schema`` or the
    switch is off."""
    from looper.db import connection

    ensure = connection.ensure_schema
    return not (os.environ.get("LOOPER_TEST_SCHEMA_TEMPLATE") == "0"
                or getattr(ensure, "__module__", None) != connection.__name__ or not asyncio.iscoroutinefunction(ensure))


async def _copy_template(pool: Any) -> bool:
    """Fill the new schema from the worker's template. False when this run must use the migrations."""
    from tests import schema_template

    return _template_enabled() and await schema_template.populate(pool, DSN)


@asynccontextmanager
async def reused_schema(*, max_size: int = 3) -> AsyncIterator[Any]:
    """A pool on the worker's one schema, emptied back to the migrated template before the test and kept after it.

    Creating and dropping a schema per test is what bloats the catalog (see ``tests/schema_template.py``). A test
    that changes the schema with DDL does not break the next one: the schema is rebuilt when its structure differs
    from the template's. Where the template cannot be copied this is a fresh migrated schema, dropped afterwards.
    """
    from looper.db import connection
    from tests import schema_template

    pool = await schema_template.reuse(DSN, max_size) if _template_enabled() else None
    if pool is None:
        async with fresh_schema(max_size=max_size) as pool:
            await connection.ensure_schema(pool)
            yield pool
        return
    try:
        yield pool
    finally:
        await pool.close()


def run_db(
    test: Callable[[Any], Awaitable[None]], monkeypatch: pytest.MonkeyPatch | None = None, *,
    before: str | Callable[[Any], Awaitable[None]] | None = None, setup: Callable[[Any], Awaitable[None]] | None = None,
    timeout: float | None = None, max_size: int = 3, migrate: bool = False, fresh: bool = False,
) -> None:
    """Run ``test(pool)`` on a migrated schema that holds only the template's rows. With ``monkeypatch`` the pool is
    also the server's pool.

    By default the schema is the worker's one reused schema, emptied before the test (``reused_schema``). A test that
    needs a schema of its own says so: ``fresh=True`` for a new copy of the template (the test alters the schema
    itself, or looks at what the schema's creation leaves), ``migrate=True`` to run ``ensure_schema`` into a new schema
    (the test is about the migration itself). A ``before`` (the migration then meets a database that already has
    tables), a replaced ``ensure_schema`` and ``LOOPER_TEST_SCHEMA_TEMPLATE=0`` also give a schema of its own.

    ``before`` (SQL, or a coroutine function of the pool) runs ahead of the migration, ``setup(pool)`` after it and
    ahead of the test. ``timeout`` bounds ``setup`` and the test body only. Opening the schema, ``before``, and
    ``ensure_schema`` share a 30s base budget (scaled by ``LOOPER_TEST_TIME_SCALE``), and dropping the schema has its
    own 30s base budget. A timeout names the phase, so a slow migration is schema setup and a slow body is still the
    test.
    """
    if not DSN:
        pytest.skip("LOOPER_TEST_DATABASE_URL is not set")
    from looper.db import connection

    reuse = not (migrate or fresh or before) and _template_enabled()

    async def _main() -> None:
        schema = reused_schema(max_size=max_size) if reuse else fresh_schema(max_size=max_size)
        entered = False

        async def open_schema():
            nonlocal entered
            pool = await schema.__aenter__()
            entered = True
            if callable(before):
                await before(pool)
            elif before:
                await pool.execute(before)
            if not reuse and (migrate or before or not await _copy_template(pool)):
                await connection.ensure_schema(pool)
            return pool

        try:
            pool = await _bounded(open_schema(), SCHEMA_PHASE_TIMEOUT * time_scale(), phase="schema setup")

            async def exercise() -> None:
                if monkeypatch is not None:
                    monkeypatch.setattr(connection, "_pool", pool)
                if setup is not None:
                    await setup(pool)
                await test(pool)

            await _bounded(exercise(), None if timeout is None else timeout * time_scale(), phase="test body")
        finally:
            if entered:
                await _bounded(schema.__aexit__(None, None, None), SCHEMA_PHASE_TIMEOUT * time_scale(),
                               phase="schema teardown")

    asyncio.run(_main())


def run_with_channel_configs(test: Callable[[Any], Awaitable[None]], monkeypatch: pytest.MonkeyPatch) -> None:
    """``run_db`` on a schema seeded the way ``looper serve`` seeds the channel configs."""
    from looper.agents.serve import seed_channel_configs

    run_db(test, monkeypatch, setup=seed_channel_configs)


def run_with_models(test: Callable[[Any], Awaitable[None]], monkeypatch: pytest.MonkeyPatch) -> None:
    """Run a registry test with two accounts and their protocol endpoints."""
    from looper.agents import profile_registry as service

    async def setup(pool):
        monkeypatch.setattr(service, "_login_modules", lambda: {})
        await pool.execute("""
            INSERT INTO llm_providers (id, name, vendor_type, auth) VALUES
              ('prov-test', 'Test account', 'custom', 'api_key'),
              ('prov-other', 'Other account', 'custom', 'api_key');
            INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url) VALUES
              ('prov-test', 'anthropic-messages', 'https://messages.example.invalid'),
              ('prov-test', 'openai-chat', 'https://chat.example.invalid'),
              ('prov-other', 'anthropic-messages', 'https://other.example.invalid');
        """)

    run_db(test, monkeypatch, setup=setup, timeout=30)


@asynccontextmanager
async def dropped_tables(conn: Any, *tables: str) -> AsyncIterator[None]:
    """Drop ``tables`` for the block, in one statement, as a database from before them lacks them; when the block
    ends, also by an error, put back the foreign keys other tables had into them.

    A table added later may point at one an upgrade test drops. Its migration is not the one under test, so it stays:
    only its foreign keys into ``tables`` are set aside, and a new table never has to join an older test's list. End
    the block once the upgrade has recreated the tables. Keep an identical key the upgrade already restored. A key
    no longer fitting its recreated table fails there; one into a table still missing stays out. After an error in
    the block, that error is the one reported.
    """
    keys = await conn.fetch(
        "SELECT conrelid::regclass::text AS dependent, confrelid::regclass::text AS referenced, conname, "
        "pg_get_constraintdef(oid) AS definition FROM pg_constraint WHERE contype = 'f' "
        "AND confrelid = ANY(SELECT to_regclass(name) FROM unnest($1::text[]) AS name) "
        "AND conrelid <> ALL(SELECT to_regclass(name) FROM unnest($1::text[]) AS name) "
        "ORDER BY 1, 3", list(tables))
    for key in keys:
        await conn.execute(f'ALTER TABLE {key["dependent"]} DROP CONSTRAINT "{key["conname"]}"')
    await conn.execute(f"DROP TABLE {', '.join(tables)}")
    raised = True
    try:
        yield
        raised = False
    finally:
        for key in keys:
            try:
                if await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", key["referenced"]):
                    restored = await conn.fetchval("SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                        "WHERE conrelid=to_regclass($1) AND conname=$2", key["dependent"], key["conname"])
                    if restored is None:
                        await conn.execute(
                            f'ALTER TABLE {key["dependent"]} ADD CONSTRAINT "{key["conname"]}" {key["definition"]}')
                    elif restored != key["definition"]:
                        raise RuntimeError(f'upgrade changed foreign key {key["dependent"]}.{key["conname"]}')
            except Exception:
                if not raised:
                    raise


async def until(check: Callable[[], Any], what: str = "the condition", timeout: float = 15.0) -> None:
    """Wait until ``check()`` holds, looking every 10 ms; fail after ``timeout`` seconds."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout * time_scale()
    while not check():
        assert loop.time() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.01)


async def call_v1(server, path, body):
    """Exercise v1 dispatch on existing service fixtures; retain their decoded legacy assertions."""
    import json
    from looper.agents import api_v1
    from looper.agents.ops.clients import ClientOps
    from looper.agents.ops.service import Platform

    if server._client_ops is None:
        server._client_ops = ClientOps(Platform(bus=getattr(server._supervisor, "bus", None), task_router=server._task_router))
    status, answer = await server._answer_v1("POST", path, api_v1.find("POST", path), {},
                                             json.dumps(body).encode(), api_v1.OPERATOR)
    return int(status.split()[0]), answer.get("result", {"error": answer.get("error", {}).get("message", "")})


@asynccontextmanager
async def v1_api(tmp_path, pool):
    """Authenticated v1 HTTP calls on a disposable loopback server, with both caller identities."""
    from types import SimpleNamespace

    import httpx

    from looper.agents.bus import MessageBus
    from looper.agents.http_server import AgentHTTPServer
    from looper.agents.message import channel_address
    from looper.agents.ops.clients import ClientOps
    from looper.agents.ops.service import Platform
    from looper.agents.tiers.task import TaskRouter
    from looper.db import api_clients

    _, client_token = await api_clients.create("v1 validation", pool=pool)
    operator_token = uuid.uuid4().hex
    bus = MessageBus(runtime_root=tmp_path)
    router = TaskRouter(runtime_root=tmp_path)
    server = AgentHTTPServer(host="127.0.0.1", port=0, operator_token=operator_token,
        static_dir=tmp_path, runtime_root=tmp_path, supervisor=SimpleNamespace(bus=bus),
        web_adapter=SimpleNamespace(_address=channel_address("web")), task_router=router,
        channels=SimpleNamespace(start_checks=lambda: [], catchup_checks=lambda: [], list_channels=lambda: [],
                                 get=lambda _: None))
    server._client_ops = ClientOps(Platform(bus=bus, task_router=router, runtime_root=tmp_path))
    await server.start()
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{server._port}", timeout=10 * time_scale(),
                                     limits=httpx.Limits(max_keepalive_connections=0)) as transport:
            async def call(action, body=None, *, client=False):
                path = action if action.startswith("/") else "/api/v1/" + action.replace(".", "/")
                response = await transport.post(path, json=body or {}, headers={
                    "Authorization": f"Bearer {client_token if client else operator_token}",
                    "X-Looper-Session": "v1-validation"})
                return response.status_code, response.json()
            yield call
    finally:
        await server.stop()


def complete_records(text: str) -> list[Any]:
    """Parse the JSON records of a log another process is still appending to.

    Only newline-terminated records count: the last piece is either empty or a record still being written.
    """
    import json
    return [json.loads(line) for line in text.split("\n")[:-1] if line]
