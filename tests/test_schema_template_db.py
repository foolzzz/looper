"""The per-test schema copied from the worker's template is what the migrations build, and never an older one."""

import asyncio
import types

import pytest

from looper.db import connection
from tests import schema_template
from tests.bridge_schema_support import structure
from tests.db_support import DSN, fresh_connection, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")


async def _content(conn):
    """Every table's rows (time columns left out: a default of now() differs between two builds) and every
    sequence's position."""
    tables = [row["table_name"] for row in await conn.fetch(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema() "
        "AND table_type = 'BASE TABLE' ORDER BY 1")]
    rows = {}
    for table in tables:
        times = [row["column_name"] for row in await conn.fetch(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() "
            "AND table_name = $1 AND data_type LIKE 'timestamp%'", table)]
        rows[table] = sorted(row["doc"] for row in await conn.fetch(
            f'SELECT (to_jsonb(t) - $1::text[])::text AS doc FROM "{table}" t', times))
    sequences = {}
    for row in await conn.fetch("SELECT c.relname FROM pg_class c WHERE c.relkind = 'S' "
                                "AND c.relnamespace = current_schema()::regnamespace ORDER BY 1"):
        state = await conn.fetchrow(f'SELECT last_value, is_called FROM "{row["relname"]}"')
        sequences[row["relname"]] = tuple(state)
    return rows, sequences


def test_a_copy_has_the_structure_rows_and_sequence_positions_of_a_migrated_schema():
    async def main():
        assert await schema_template.unsupported(DSN) == []  # the copy is in use, not the fallback
        async with fresh_connection() as migrated, fresh_connection() as copied:
            await connection.ensure_schema(migrated)
            assert await schema_template.populate(copied, DSN)
            assert await structure(copied) == await structure(migrated)
            rows, sequences = await _content(copied)
            assert (rows, sequences) == await _content(migrated)
            assert rows["schema_migrations"], "the migrations record their baseline"
            assert not await connection.schema_change_pending(copied)
            await connection.ensure_schema(copied)  # a copy is a current database: nothing left to migrate
            assert await structure(copied) == await structure(migrated)

    asyncio.run(main())


async def _columns(conn):
    """Every table's columns in order, with the markers information_schema leaves out or rewrites."""
    return [tuple(row) for row in await conn.fetch("""
        SELECT c.relname, a.attnum, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,
               a.attidentity::text, a.attgenerated::text, pg_get_expr(d.adbin, d.adrelid)
        FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
        LEFT JOIN pg_attrdef d ON d.adrelid = c.oid AND d.adnum = a.attnum
        WHERE c.relnamespace = current_schema()::regnamespace AND c.relkind = 'r' ORDER BY 1, 2""")]


def test_every_column_keeps_its_identity_generated_and_default_markers():
    async def main():
        async with fresh_connection() as migrated, fresh_connection() as copied:
            await connection.ensure_schema(migrated)
            assert await schema_template.populate(copied, DSN)
            expected = await _columns(migrated)
            assert {row[5] for row in expected} >= {"", "a"} and {row[6] for row in expected} >= {"", "s"}, \
                "the schema still has identity and stored generated columns for this test to cover"
            # attnum can differ when a migration dropped a column; the order and the markers are what must match.
            strip = lambda rows: [(r[0], r[2], *r[3:]) for r in rows]
            assert strip(await _columns(copied)) == strip(expected)

    asyncio.run(main())


async def _next_serial(conn, sequence):
    return await conn.fetchval("SELECT nextval($1::regclass)", sequence)


def test_copies_are_independent_of_each_other_and_of_the_template():
    async def main():
        async with fresh_connection() as first, fresh_connection() as second:
            assert await schema_template.populate(first, DSN) and await schema_template.populate(second, DSN)
            sequence = await first.fetchval(
                "SELECT pg_get_serial_sequence(table_name, column_name) FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND column_default LIKE 'nextval(%' "
                "ORDER BY table_name, column_name LIMIT 1")
            assert sequence
            before = await _next_serial(first, sequence)
            await first.execute("INSERT INTO projects (id, name) VALUES ('only-in-first', 'First')")
            assert await second.fetchval("SELECT count(*) FROM projects WHERE id = 'only-in-first'") == 0
            # A serial column draws from the sequence of its own schema.
            assert await _next_serial(second, sequence.replace(await first.fetchval("SELECT current_schema()"),
                                                               await second.fetchval("SELECT current_schema()"))) == before
            assert await _next_serial(first, sequence) == before + 1

    asyncio.run(main())


def test_run_db_hands_the_test_a_copy_and_keeps_the_migration_path_when_asked(monkeypatch):
    async def check(pool):
        schemas = await pool.fetch("SELECT nspname FROM pg_namespace WHERE nspname LIKE 'looper_tmpl_%'")
        assert schemas, "the worker's template sits next to the test schemas"
        assert await pool.fetchval("SELECT current_schema() LIKE 'looper_test_%'")
        assert await pool.fetchval("SELECT count(*) FROM schema_migrations") >= 1

    calls = []
    real = schema_template.populate

    async def spy(target, dsn):
        calls.append(await real(target, dsn))
        return calls[-1]

    monkeypatch.setattr(schema_template, "populate", spy)
    run_db(check, monkeypatch, timeout=30, fresh=True)  # a test that wants a schema of its own gets a copy
    assert calls == [True]
    run_db(check, monkeypatch, timeout=30, migrate=True)  # a test about the migration keeps ensure_schema
    assert calls == [True]
    run_db(check, monkeypatch, timeout=30, before="SELECT 1")
    assert calls == [True]


def _temp_migration(order: int):
    migration = types.ModuleType("looper.db.migrations.template_probe")
    migration.name, migration.order, migration.pending_order = "template_probe", order, None
    migration.fresh_ddl = "CREATE TABLE IF NOT EXISTS template_probe (id INT PRIMARY KEY);\n"

    async def apply(conn, *, sql, state):
        return False

    migration.apply = apply
    return migration


def test_a_changed_migration_registry_gets_its_own_template(monkeypatch):
    before = schema_template.fingerprint()
    probe = _temp_migration(order=999_999)
    monkeypatch.setattr(connection, "_MIGRATIONS", (*connection._MIGRATIONS, probe))
    assert schema_template.fingerprint() != before

    async def has_probe(pool):
        assert await pool.fetchval("SELECT to_regclass('template_probe') IS NOT NULL")

    run_db(has_probe, monkeypatch, timeout=30)
    monkeypatch.undo()
    assert schema_template.fingerprint() == before

    async def lacks_probe(pool):
        assert not await pool.fetchval("SELECT to_regclass('template_probe') IS NOT NULL")

    run_db(lacks_probe, monkeypatch, timeout=30)  # the old template is not served for the new migrations, nor back


def test_a_changed_schema_file_or_migration_code_changes_the_fingerprint(monkeypatch, tmp_path):
    before = schema_template.fingerprint()
    changed = tmp_path / "schema.sql"
    changed.write_text(connection.SCHEMA_PATH.read_text(encoding="utf-8") + "\nCREATE TABLE IF NOT EXISTS x (id INT);\n")
    monkeypatch.setattr(connection, "SCHEMA_PATH", changed)
    assert schema_template.fingerprint() != before
    monkeypatch.undo()

    target = next(m for m in connection._MIGRATIONS if hasattr(getattr(m, "apply", None), "__code__"))

    async def other(conn, *, sql, state):
        return True

    monkeypatch.setattr(target, "apply", other)
    assert schema_template.fingerprint() != before
    monkeypatch.undo()
    assert schema_template.fingerprint() == before


def test_a_replaced_ensure_schema_is_used_by_run_db(monkeypatch):
    seen = []

    async def ensure(pool):
        seen.append(True)

    monkeypatch.setattr(connection, "ensure_schema", ensure)

    async def check(pool):
        assert await pool.fetchval("SELECT to_regclass('schema_migrations') IS NULL")

    run_db(check, timeout=30)
    assert seen == [True]
