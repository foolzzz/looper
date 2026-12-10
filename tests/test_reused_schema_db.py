"""The schema a worker reuses between tests starts every test as the template's rows and nothing else.

``run_db`` gives a test the worker's one reused schema unless it asks for a schema of its own
(``fresh=True`` / ``migrate=True`` / ``before``). These tests pin what that must never weaken: a row, a sequence
position or a structure change made by one test is gone for the next, whatever order they run in.
"""

import asyncio

import pytest

from tests import schema_template
from tests.db_support import DSN, fresh_connection, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")


async def _schema(pool):
    return await pool.fetchval("SELECT current_schema()")


async def _baseline():
    await schema_template.unsupported(DSN)  # builds the template
    return schema_template._baselines[(DSN, schema_template.fingerprint())]


def test_consecutive_tests_share_one_schema_and_the_second_starts_empty():
    seen = {}

    async def first(pool):
        seen["first"] = await _schema(pool)
        await pool.execute("INSERT INTO projects (id, name) VALUES ('p_leftover', 'Leftover')")

    async def second(pool):
        seen["second"] = await _schema(pool)
        assert await pool.fetchval("SELECT count(*) FROM projects WHERE id = 'p_leftover'") == 0
        assert await schema_template.leftovers(pool, await _baseline()) == []

    run_db(first)
    run_db(second)
    assert seen["first"] == seen["second"], "the second test did not reuse the first one's schema"
    assert seen["first"].startswith(schema_template._REUSE_PREFIX)


def test_a_test_that_asks_for_its_own_schema_does_not_get_the_reused_one():
    seen = {}

    async def record(key, pool):
        seen[key] = await _schema(pool)

    run_db(lambda pool: record("reused", pool))
    run_db(lambda pool: record("fresh", pool), fresh=True)
    run_db(lambda pool: record("migrate", pool), migrate=True)
    run_db(lambda pool: record("before", pool), before="SELECT 1")
    assert seen["reused"].startswith(schema_template._REUSE_PREFIX)
    for key in ("fresh", "migrate", "before"):
        assert not seen[key].startswith(schema_template._REUSE_PREFIX), key


def test_sequences_start_over_in_the_next_test():
    values = []

    async def take(pool):
        names = [row["relname"] for row in await pool.fetch(
            "SELECT c.relname FROM pg_class c WHERE c.relkind = 'S' AND c.relnamespace = current_schema()::regnamespace "
            "ORDER BY 1")]
        assert names, "the schema has sequences for this test to cover"
        values.append([await pool.fetchval("SELECT nextval($1::regclass)", name) for name in names])

    run_db(take)
    run_db(take)
    assert values[0] == values[1], "a sequence kept its position across tests"


def test_a_test_that_changes_the_schema_does_not_change_the_next_one():
    seen = {}

    async def alter(pool):
        seen["schema"] = await _schema(pool)
        await pool.execute("ALTER TABLE projects ADD COLUMN leaked_by_a_test text")
        await pool.execute("CREATE TABLE leaked_table (id int)")
        await pool.execute("DROP TABLE schema_migrations CASCADE")

    async def after(pool):
        assert await pool.fetchval("SELECT count(*) FROM information_schema.columns WHERE table_schema = "
                                   "current_schema() AND table_name = 'projects' "
                                   "AND column_name = 'leaked_by_a_test'") == 0
        assert await _schema(pool) != seen["schema"], "a schema a test altered was handed out again"
        assert await pool.fetchval("SELECT to_regclass('leaked_table')") is None
        assert await pool.fetchval("SELECT count(*) FROM schema_migrations") > 0, "the migration record is back"
        assert await schema_template.leftovers(pool, await _baseline()) == []

    run_db(alter)
    run_db(after)


@pytest.mark.parametrize("ddl", [
    "ALTER TABLE projects RENAME TO projects_renamed",
    "ALTER TABLE projects RENAME COLUMN name TO name_renamed",
    "ALTER TABLE projects RENAME CONSTRAINT projects_pkey TO projects_pkey_renamed",
    "ALTER INDEX projects_pkey RENAME TO projects_pkey_renamed",
    "ALTER TABLE projects ALTER COLUMN name DROP NOT NULL",
    "ALTER TABLE projects ALTER COLUMN name SET DEFAULT 'x'",
], ids=["table", "column", "constraint", "index", "not-null", "default"])
def test_a_rename_or_a_changed_column_makes_the_next_test_get_a_rebuilt_schema(ddl):
    """DDL that keeps every object's oid (a rename, a default) still counts as a change of the structure."""
    seen = {}

    async def alter(pool):
        seen["schema"] = await _schema(pool)
        await pool.execute(ddl)

    async def after(pool):
        assert await _schema(pool) != seen["schema"], "a schema a test altered was handed out again"
        assert await pool.fetchval("SELECT to_regclass('projects')") is not None

    run_db(alter)
    run_db(after)


ZERO = {"text": "''", "character varying": "''", "integer": "0", "bigint": "0", "smallint": "0", "boolean": "false",
        "double precision": "0", "numeric": "0", "real": "0", "jsonb": "'{}'", "json": "'{}'", "uuid": "gen_random_uuid()",
        "bytea": "''::bytea", "interval": "'0'", "date": "now()", "ARRAY": "'{}'",
        "timestamp with time zone": "now()", "timestamp without time zone": "now()"}


def test_reuse_empties_every_table_the_test_wrote_to():
    """Write a row into as many tables as can take one, then the next test finds only the template's rows."""
    filled = []

    async def fill(pool):
        async with pool.acquire() as conn:
            await conn.execute("SET session_replication_role = replica")  # rows only: no key or trigger is in the way
            for table in [row["relname"] for row in await conn.fetch(
                    "SELECT relname FROM pg_class WHERE relkind = 'r' AND relnamespace = current_schema()::regnamespace")]:
                columns = await conn.fetch(
                    "SELECT column_name, data_type FROM information_schema.columns WHERE table_schema = current_schema() "
                    "AND table_name = $1 AND is_nullable = 'NO' AND column_default IS NULL "
                    "AND is_identity = 'NO' AND is_generated = 'NEVER'", table)
                if any(column["data_type"] not in ZERO for column in columns):
                    continue
                names = ", ".join(f'"{column["column_name"]}"' for column in columns)
                values = ", ".join(ZERO[column["data_type"]] for column in columns)
                statement = f'INSERT INTO "{table}" ({names}) VALUES ({values})' if columns \
                    else f'INSERT INTO "{table}" DEFAULT VALUES'
                try:
                    await conn.execute(statement)
                    filled.append(table)
                except Exception:  # a check constraint the zero value breaks
                    pass
        assert len(filled) >= 20, "the test is meant to write to many tables"

    async def check(pool):
        assert await schema_template.leftovers(pool, await _baseline()) == []

    run_db(fill)
    run_db(check)


def test_a_reset_that_skips_a_table_fails_instead_of_handing_out_a_dirty_schema(monkeypatch):
    async def main():
        baseline = await _baseline()
        async with fresh_connection() as conn:
            assert await schema_template.populate(conn, DSN)
            # Pick a table with no FK to any seeded table so TRUNCATE ... CASCADE does not clear it indirectly.
            await conn.execute("INSERT INTO workflows (key, name, definition) VALUES ('wf_left', 'Left', '{}'::jsonb)")
            async def skipping_workflows(conn):
                return [table for table in await schema_template._holding(conn) if table != "workflows"]

            monkeypatch.setattr(schema_template, "_reset_targets", skipping_workflows)
            with pytest.raises(schema_template.ResetError, match="workflows"):
                await schema_template.reset(conn, baseline)

    asyncio.run(main())


def test_the_check_names_a_row_left_in_a_table_the_template_does_not_fill():
    async def main():
        baseline = await _baseline()
        async with fresh_connection() as conn:
            assert await schema_template.populate(conn, DSN)
            assert await schema_template.leftovers(conn, baseline) == []
            await conn.execute("INSERT INTO projects (id, name) VALUES ('p_left', 'Left')")
            assert any(line.startswith("projects") for line in await schema_template.leftovers(conn, baseline))
            await schema_template.reset(conn, baseline)
            assert await schema_template.leftovers(conn, baseline) == []

    asyncio.run(main())


def test_the_check_names_a_template_table_with_a_changed_row_count():
    async def main():
        baseline = await _baseline()
        assert baseline.counts, "the template has rows the reset has to restore"
        table = next(iter(baseline.counts))
        async with fresh_connection() as conn:
            assert await schema_template.populate(conn, DSN)
            await conn.execute("SET session_replication_role = replica")
            await conn.execute(f'DELETE FROM "{table}"')
            assert any(line.startswith(table) for line in await schema_template.leftovers(conn, baseline))

    asyncio.run(main())
