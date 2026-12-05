"""A migrated schema built once per worker database, and a copy of it for each test.

``run_db`` used to run ``ensure_schema`` into every test's new schema. The template is built the same way once
(``looper_tmpl_<fingerprint>``, next to the test schemas in the worker's database); a test schema is then filled by
one precomputed DDL script that recreates every object of the template and copies its rows.

The script is derived from the catalog, not from the migration sources: functions, sequences (with their current
values), tables, constraints, indexes, triggers and the rows the migrations and seeds leave behind. Names are
printed with the template's schema on the search path, so the script holds no schema name and runs against whatever
schema is on the connection's path. Extensions live in ``public`` and are not copied.

A template is keyed by a fingerprint of the migration code (the import closure of ``looper/db`` within the
repository, plus the live registry),
so a change to a migration, to the registry, or to the schema file builds another template. If the template holds
an object kind the script cannot recreate, ``unsupported`` says so and ``run_db`` keeps the migration path; the
structure test then fails until the script learns the kind.
"""

from __future__ import annotations

import ast
import hashlib
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PREFIX = "looper_tmpl_"
_BUILD_LOCK = 0x6C6F6F7074706C  # "looptpl": database-wide, taken only around building a template
_sources: str | None = None
_scripts: dict[tuple[str, str], tuple[str, ...]] = {}  # (dsn, fingerprint) -> (script, *unsupported reasons)
_baselines: dict[tuple[str, str], "Baseline"] = {}  # (dsn, fingerprint) -> what a reused schema is reset to
_swept: set[str] = set()


@dataclass(frozen=True)
class Baseline:
    """What the template holds besides its structure: the rows the migrations leave (one INSERT per table, reading
    the template), how many each table has, and one statement putting every sequence back where it stands."""

    seeds: tuple[str, ...]
    counts: dict[str, int]
    sequences: str


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _module_file(root: Path, name: str) -> Path | None:
    base = root.joinpath(*name.split("."))
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def _imported_names(path: Path, root: Path) -> set[str]:
    """Every ``looper`` module a file names in an import statement, wherever the statement sits."""
    relative = path.relative_to(root).with_suffix("")
    package = list(relative.parts if path.name == "__init__.py" else relative.parts[:-1])
    if path.name == "__init__.py":
        package = package[:-1]
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_bytes())):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package[: len(package) - node.level + 1] if node.level > 1 else package
                module = ".".join([*base, *([node.module] if node.module else [])])
            else:
                module = node.module or ""
            names.add(module)
            names.update(f"{module}.{alias.name}" for alias in node.names)  # a submodule imported by name
    return {n for n in names if n == "looper" or n.startswith("looper.")}


def source_closure(root: Path, start: Path) -> list[Path]:
    """The repository files the schema build can import: ``start``'s ``.py`` files and, transitively, every
    ``looper`` module they import (with the packages' ``__init__`` files, which run on import)."""
    seen: dict[Path, None] = {}
    pending = sorted(start.rglob("*.py"))
    while pending:
        path = pending.pop()
        if path in seen:
            continue
        seen[path] = None
        for name in _imported_names(path, root):
            parts = name.split(".")
            for end in range(1, len(parts) + 1):  # the module and every package above it
                found = _module_file(root, ".".join(parts[:end]))
                if found is not None and found not in seen:
                    pending.append(found)
    return sorted(seen)


def source_digest(root: Path, start: Path) -> str:
    digest = hashlib.sha256()
    for path in source_closure(root, start):
        digest.update(f"\0{path.relative_to(root)}\0".encode() + path.read_bytes())
    for path in sorted(start.rglob("*.sql")):
        digest.update(f"\0{path.relative_to(root)}\0".encode() + path.read_bytes())
    return digest.hexdigest()


def _source_digest() -> str:
    """The import closure of ``looper/db``, read once: the files do not change while a test run is going."""
    global _sources
    if _sources is None:
        from looper.db import connection

        start = Path(connection.__file__).resolve().parent
        _sources = source_digest(start.parent.parent, start)
    return _sources


def fingerprint() -> str:
    """What the migrations would build, as of now: the live registry and every file that can change the result."""
    from looper.db import connection, migrations

    digest = hashlib.sha256()
    digest.update(migrations.schema_sql(connection.SCHEMA_PATH.read_text(encoding="utf-8"),
                                        connection._MIGRATIONS).encode())
    digest.update(connection.SEEDS_PATH.read_bytes())
    digest.update(str(connection.REGISTRY_SCHEMA_VERSION).encode())
    for migration in connection._MIGRATIONS:
        digest.update(f"\0{migration.name}\0{migration.order}".encode())
        for attribute in ("apply", "pending"):
            function = getattr(migration, attribute, None)
            code = getattr(function, "__code__", None)
            if code is not None:  # a patched function differs in its own code, not only in the files below
                digest.update(f"\0{function.__module__}.{function.__qualname__}\0{code.co_filename}".encode())
                digest.update(code.co_code)
    # What ensure_schema also reads from the registry; tests replace these to build an older shape.
    digest.update(repr([(m.name, m.order) for m in connection._PENDING_MIGRATIONS]).encode())
    digest.update(repr(connection._ONLINE_STEPS).encode())
    digest.update(_source_digest().encode())
    return digest.hexdigest()


async def _unsupported(conn: Any, schema: str) -> list[str]:
    """Object kinds in ``schema`` that the script does not recreate."""
    reasons = []
    checks = {
        "relation kind, persistence, options, row security or inheritance": """
            SELECT count(*) FROM pg_class c WHERE c.relnamespace = $1::text::regnamespace AND (
              c.relkind NOT IN ('r', 'S', 'i') OR c.relpersistence <> 'p' OR c.reloptions IS NOT NULL
              OR c.relrowsecurity OR c.relhassubclass OR c.relispartition OR c.relacl IS NOT NULL
              OR EXISTS (SELECT 1 FROM pg_inherits WHERE inhrelid = c.oid))""",
        "type": """
            SELECT count(*) FROM pg_type t WHERE t.typnamespace = $1::text::regnamespace
              AND (t.typtype IN ('e', 'd', 'r', 'm') OR (t.typtype = 'c'
                   AND NOT EXISTS (SELECT 1 FROM pg_class c WHERE c.oid = t.typrelid AND c.relkind IN ('r', 'S'))))""",
        "comment": """
            SELECT count(*) FROM pg_description d JOIN pg_class c ON d.classoid = 'pg_class'::regclass
              AND d.objoid = c.oid WHERE c.relnamespace = $1::text::regnamespace""",
        "rule, policy or statistics object": """
            SELECT (SELECT count(*) FROM pg_rewrite r JOIN pg_class c ON c.oid = r.ev_class
                     WHERE c.relnamespace = $1::text::regnamespace)
                 + (SELECT count(*) FROM pg_policy p JOIN pg_class c ON c.oid = p.polrelid
                     WHERE c.relnamespace = $1::text::regnamespace)
                 + (SELECT count(*) FROM pg_statistic_ext WHERE stxnamespace = $1::text::regnamespace)""",
        "column storage, compression, options or access list": """
            SELECT string_agg(c.relname || '.' || a.attname || ' storage=' || a.attstorage::text || '/' || t.typstorage::text
                              || ' compression=' || a.attcompression::text || ' options=' || coalesce(a.attoptions::text, '')
                              || ' acl=' || coalesce(a.attacl::text, ''), '; ')
            FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_type t ON t.oid = a.atttypid
            WHERE c.relnamespace = $1::text::regnamespace AND c.relkind = 'r'
              AND a.attnum > 0 AND NOT a.attisdropped AND (a.attstorage <> t.typstorage
                   OR a.attcompression::text <> '' OR a.attacl IS NOT NULL
                   -- pg_attver is stamped by the server itself on some builds, not set by a migration
                   OR EXISTS (SELECT 1 FROM unnest(a.attoptions) AS option WHERE option NOT LIKE 'pg_attver=%'))""",
        "function that is not a plain function": """
            SELECT count(*) FROM pg_proc WHERE pronamespace = $1::text::regnamespace AND (prokind <> 'f' OR proacl IS NOT NULL)""",
        "constraint kind": """
            SELECT count(*) FROM pg_constraint WHERE connamespace = $1::text::regnamespace
              AND (conrelid = 0 OR contype NOT IN ('p', 'u', 'c', 'f', 'x', 'n') OR conparentid <> 0)""",
        "invalid or clustered index": """
            SELECT count(*) FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
              WHERE c.relnamespace = $1::text::regnamespace AND (NOT i.indisvalid OR NOT i.indisready OR i.indisclustered)""",
        "disabled trigger": """
            SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
              WHERE c.relnamespace = $1::text::regnamespace AND NOT t.tgisinternal AND t.tgenabled <> 'O'""",
    }
    for what, query in checks.items():
        found = await conn.fetchval(query, schema)
        if found:
            reasons.append(what if found is True or isinstance(found, int) else f"{what}: {found}"[:400])
    return reasons


async def _script(conn: Any, schema: str) -> tuple[str, "Baseline"]:
    """The DDL and row copy that rebuild ``schema`` in any schema on the path, and what a reused copy is reset to.
    ``conn`` has ``schema`` on its path."""
    strip = (_q(schema) + ".", schema + ".")

    def bare(text: str) -> str:
        for prefix in strip:
            text = text.replace(prefix, "")
        return text

    statements: list[str] = ["SET LOCAL check_function_bodies = off"]
    for row in await conn.fetch("SELECT pg_get_functiondef(oid) AS definition FROM pg_proc "
                                "WHERE pronamespace = $1::text::regnamespace ORDER BY proname, oid", schema):
        statements.append(bare(row["definition"]))

    sequences = await conn.fetch("""
        SELECT c.relname, format_type(s.seqtypid, NULL) AS type, s.seqstart, s.seqincrement, s.seqmax, s.seqmin,
               s.seqcache, s.seqcycle, d.deptype::text AS deptype, owner.relname AS owner, a.attname AS owner_column
        FROM pg_sequence s JOIN pg_class c ON c.oid = s.seqrelid
        LEFT JOIN pg_depend d ON d.objid = c.oid AND d.classid = 'pg_class'::regclass
            AND d.refclassid = 'pg_class'::regclass AND d.deptype IN ('a', 'i')
        LEFT JOIN pg_class owner ON owner.oid = d.refobjid
        LEFT JOIN pg_attribute a ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid
        WHERE c.relnamespace = $1::text::regnamespace ORDER BY c.relname""", schema)
    for seq in sequences:
        if seq["deptype"] == "i":  # an identity column's own sequence comes with the column
            continue
        statements.append(
            f"CREATE SEQUENCE {_q(seq['relname'])} AS {seq['type']} INCREMENT BY {seq['seqincrement']} "
            f"MINVALUE {seq['seqmin']} MAXVALUE {seq['seqmax']} START WITH {seq['seqstart']} "
            f"CACHE {seq['seqcache']} {'' if seq['seqcycle'] else 'NO '}CYCLE")

    columns = await conn.fetch("""
        SELECT c.relname AS tbl, a.attname, format_type(a.atttypid, a.atttypmod) AS type, a.attnotnull,
               a.attidentity::text AS attidentity, a.attgenerated::text AS attgenerated, pg_get_expr(d.adbin, d.adrelid) AS expr,
               CASE WHEN a.attcollation <> t.typcollation THEN
                    (SELECT quote_ident(n.nspname) || '.' || quote_ident(co.collname) FROM pg_collation co
                     JOIN pg_namespace n ON n.oid = co.collnamespace WHERE co.oid = a.attcollation) END AS collation
        FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
        JOIN pg_type t ON t.oid = a.atttypid LEFT JOIN pg_attrdef d ON d.adrelid = c.oid AND d.adnum = a.attnum
        WHERE c.relnamespace = $1::text::regnamespace AND c.relkind = 'r' ORDER BY c.relname, a.attnum""", schema)
    constraints = await conn.fetch("""
        SELECT c.relname AS tbl, k.conname, k.contype::text AS contype, pg_get_constraintdef(k.oid) AS definition
        FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid
        WHERE k.connamespace = $1::text::regnamespace AND k.contype <> 'n' ORDER BY c.relname, k.contype, k.conname""", schema)
    tables: dict[str, list[str]] = {}
    generated: dict[str, set[str]] = {}
    identity: set[str] = set()
    for col in columns:
        parts = [_q(col["attname"]), col["type"]]
        if col["collation"]:
            parts.append(f"COLLATE {col['collation']}")
        if col["attidentity"] in ("a", "d"):  # cast to text in the query: asyncpg returns a "char" as bytes
            parts.append(f"GENERATED {'ALWAYS' if col['attidentity'] == 'a' else 'BY DEFAULT'} AS IDENTITY")
            identity.add(col["tbl"])
        elif col["attgenerated"] == "s":
            parts.append(f"GENERATED ALWAYS AS ({col['expr']}) STORED")
            generated.setdefault(col["tbl"], set()).add(col["attname"])
        elif col["expr"] is not None:
            parts.append(f"DEFAULT {col['expr']}")
        if col["attnotnull"]:
            parts.append("NOT NULL")
        tables.setdefault(col["tbl"], []).append(" ".join(parts))
    after_data: list[str] = []
    for key in constraints:
        definition = bare(key["definition"])
        if key["contype"] == "f" or definition.rstrip().upper().endswith("NOT VALID"):
            after_data.append(f"ALTER TABLE {_q(key['tbl'])} ADD CONSTRAINT {_q(key['conname'])} {definition}")
        else:
            tables[key["tbl"]].append(f"CONSTRAINT {_q(key['conname'])} {definition}")
    for table, lines in tables.items():
        statements.append(f"CREATE TABLE {_q(table)} (\n  " + ",\n  ".join(lines) + "\n)")
    for seq in sequences:
        if seq["deptype"] == "a":
            statements.append(f"ALTER SEQUENCE {_q(seq['relname'])} OWNED BY "
                              f"{_q(seq['owner'])}.{_q(seq['owner_column'])}")

    seeds: list[str] = []
    seeded: dict[str, int] = {}
    for table in tables:
        count = await conn.fetchval(f"SELECT count(*) FROM {_q(schema)}.{_q(table)}")
        if count:
            names = ", ".join(_q(col["attname"]) for col in columns
                              if col["tbl"] == table and col["attname"] not in generated.get(table, ()))
            override = " OVERRIDING SYSTEM VALUE" if table in identity else ""
            seeds.append(f"INSERT INTO {_q(table)} ({names}){override} "
                         f"SELECT {names} FROM {_q(schema)}.{_q(table)}")
            seeded[table] = count
    statements.extend(seeds)

    for row in await conn.fetch("""
            SELECT pg_get_indexdef(i.indexrelid) AS definition FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
            WHERE c.relnamespace = $1::text::regnamespace AND NOT EXISTS (
                SELECT 1 FROM pg_constraint k WHERE k.conindid = i.indexrelid AND k.contype IN ('p', 'u', 'x'))
            ORDER BY c.relname""", schema):
        statements.append(bare(row["definition"]))
    statements.extend(after_data)
    for row in await conn.fetch("""
            SELECT pg_get_triggerdef(t.oid) AS definition FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
            WHERE c.relnamespace = $1::text::regnamespace AND NOT t.tgisinternal ORDER BY c.relname, t.tgname""", schema):
        statements.append(bare(row["definition"]))
    positions: list[str] = []
    for seq in sequences:
        state = await conn.fetchrow(f"SELECT last_value, is_called FROM {_q(schema)}.{_q(seq['relname'])}")
        positions.append(f"setval('{_q(seq['relname'])}'::regclass, {state['last_value']}, "
                         f"{'true' if state['is_called'] else 'false'})")
        if state["is_called"]:
            statements.append(f"SELECT setval('{_q(seq['relname'])}'::regclass, {state['last_value']}, true)")
    return ";\n".join(statements), Baseline(tuple(seeds), seeded, "SELECT " + ", ".join(positions) if positions else "")


async def _template(dsn: str) -> tuple[str, ...]:
    """(script, *unsupported) for the migrations as they are now, building the template schema if it is missing."""
    import asyncpg

    from looper.db import connection

    key = (dsn, fingerprint())
    if key in _scripts:
        return _scripts[key]
    schema = PREFIX + key[1][:20]
    admin = await asyncpg.connect(dsn, server_settings={"application_name": f"looper test template {schema}"})
    try:
        await admin.execute("SELECT pg_advisory_lock($1)", _BUILD_LOCK)
        try:
            ready = await admin.fetchval("SELECT obj_description($1::text::regnamespace, 'pg_namespace')", schema) \
                if await admin.fetchval("SELECT to_regnamespace($1) IS NOT NULL", schema) else None
            if dsn not in _swept:  # templates of earlier code stay behind in a database that outlives the run
                _swept.add(dsn)
                for name in await admin.fetch("SELECT nspname FROM pg_namespace WHERE nspname LIKE $1 AND nspname <> $2",
                                              PREFIX + "%", schema):
                    await admin.execute(f"DROP SCHEMA {_q(name['nspname'])} CASCADE")
            if ready != key[1]:
                await admin.execute(f"DROP SCHEMA IF EXISTS {_q(schema)} CASCADE")
                await admin.execute(f"CREATE SCHEMA {_q(schema)}")
                builder = await asyncpg.connect(dsn, server_settings={"search_path": schema})
                try:
                    await connection.ensure_schema(builder)
                finally:
                    await builder.close()
                await admin.execute(f"COMMENT ON SCHEMA {_q(schema)} IS '{key[1]}'")
        finally:
            await admin.execute("SELECT pg_advisory_unlock($1)", _BUILD_LOCK)
        reader = await asyncpg.connect(dsn, server_settings={"search_path": schema})
        try:
            reasons = await _unsupported(reader, schema)
            script, baseline = await _script(reader, schema) if not reasons else ("", Baseline((), {}, ""))
            _scripts[key] = (script, *reasons)
            _baselines[key] = baseline
        finally:
            await reader.close()
    finally:
        await admin.close()
    return _scripts[key]


async def unsupported(dsn: str) -> list[str]:
    """Why the template of the current migrations cannot be copied; empty when it can."""
    return list((await _template(dsn))[1:])


async def populate(target: Any, dsn: str) -> bool:
    """Fill the empty schema on ``target``'s search path (a pool or a connection) like the migrations would.

    False, and nothing done, when the template cannot be copied: the caller runs the migrations instead.
    """
    import asyncpg

    script, *reasons = await _template(dsn)
    if reasons:
        return False
    if isinstance(target, asyncpg.Pool):
        async with target.acquire() as conn, conn.transaction():
            await conn.execute(script)
    else:
        async with target.transaction():
            await target.execute(script)
    return True


# --- A schema a worker keeps between tests ---------------------------------------------------------------------
#
# A schema per test means creating and dropping every table, column, constraint and index of the schema each time,
# and every one of those leaves rows behind in the catalog tables that autovacuum has to clear again. Over a shard
# that is gigabytes of dead catalog rows for a database whose user tables stay near empty. A test that does not
# change the schema gets the worker's one reused schema instead: before the test it is emptied back to the template
# (TRUNCATE of the tables that hold data, the template's own rows copied in, sequences put back), then checked.

_REUSE_PREFIX = "looper_reuse_"
_reused: dict[str, tuple[str, str, str]] = {}  # dsn -> (schema, fingerprint, structure of the untouched copy)
_last_test = ""
_denied: set[str] = set()  # dsns where this role may not switch off foreign-key triggers: no reuse there


class ResetError(AssertionError):
    """A reused schema was not empty after the reset. Never silently rebuilt: the reset has a hole."""


_IN_SCHEMA = "current_schema()::regnamespace"
# Every object a test could add, drop or alter with DDL, as one hash. The oids change when an object is recreated.
_STRUCTURE = f"""
SELECT md5(coalesce(string_agg(x, '|' ORDER BY x), '')) FROM (
  SELECT 'r' || c.oid::text || ':' || c.relname || ':' || c.relkind::text || c.relnatts::text || c.relpersistence::text AS x FROM pg_class c
    WHERE c.relnamespace = {_IN_SCHEMA}
  UNION ALL SELECT 'a' || a.attrelid::text || ':' || a.attnum::text || ':' || a.attname || ':' || a.atttypid::text || ':' || a.atttypmod::text
      || ':' || a.attnotnull::text || ':' || a.attisdropped::text || ':' || a.attidentity::text || ':' || a.attgenerated::text
    FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid WHERE c.relnamespace = {_IN_SCHEMA} AND a.attnum > 0
  UNION ALL SELECT 'd' || d.oid::text || md5(d.adbin::text) FROM pg_attrdef d JOIN pg_class c ON c.oid = d.adrelid
    WHERE c.relnamespace = {_IN_SCHEMA}
  UNION ALL SELECT 'k' || k.oid::text || ':' || k.conname || ':' || k.convalidated::text FROM pg_constraint k WHERE k.connamespace = {_IN_SCHEMA}
  UNION ALL SELECT 'i' || i.indexrelid::text || ':' || c.relname || ':' || i.indisvalid::text || i.indisready::text FROM pg_index i
    JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relnamespace = {_IN_SCHEMA}
  UNION ALL SELECT 't' || t.oid::text || ':' || t.tgname || ':' || t.tgenabled::text FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
    WHERE c.relnamespace = {_IN_SCHEMA} AND NOT t.tgisinternal
  UNION ALL SELECT 'p' || p.oid::text || ':' || p.proname || ':' || md5(p.prosrc) FROM pg_proc p WHERE p.pronamespace = {_IN_SCHEMA}
  UNION ALL SELECT 'y' || ty.oid::text || ':' || ty.typname FROM pg_type ty WHERE ty.typnamespace = {_IN_SCHEMA}
) s"""
# A table whose file is not empty has held a row since its last TRUNCATE; the template's own rows count too.
_HOLDING_ROWS = f"""SELECT c.relname FROM pg_class c WHERE c.relnamespace = {_IN_SCHEMA} AND c.relkind = 'r'
                    AND pg_relation_size(c.oid) > 0 ORDER BY 1"""


async def _holding(conn: Any) -> list[str]:
    return [row["relname"] for row in await conn.fetch(_HOLDING_ROWS)]


async def structure(conn: Any) -> str:
    """A hash of the structure of the schema on ``conn``'s path."""
    return await conn.fetchval(_STRUCTURE)


async def leftovers(conn: Any, baseline: Baseline) -> list[str]:
    """What a schema on ``conn``'s path holds beyond the template's rows; empty when it is the template's data."""
    found = []
    held = await _holding(conn)
    found.extend(f"{table}: rows beyond the template's" for table in held if table not in baseline.counts)
    if baseline.counts:
        query = " UNION ALL ".join(f"SELECT '{table}', count(*) FROM {_q(table)}" for table in baseline.counts)
        for table, count in await conn.fetch(query):
            if count != baseline.counts[table]:
                found.append(f"{table}: {count} rows, the template has {baseline.counts[table]}")
    return found


_reset_targets = _holding  # the tables the reset empties; a test replaces it to show the check catches a skipped one


async def reset(conn: Any, baseline: Baseline) -> None:
    """Put the schema on ``conn``'s path back to the template's rows and sequences, then prove it."""
    async with conn.transaction():
        # The template's own script loads rows before it adds foreign keys and triggers; this is the same load.
        await conn.execute("SET LOCAL session_replication_role = replica")
        holding = await _reset_targets(conn)
        if holding:
            await conn.execute(f"TRUNCATE {', '.join(_q(table) for table in holding)} RESTART IDENTITY CASCADE")
        for seed in baseline.seeds:
            await conn.execute(seed)
        if baseline.sequences:
            await conn.execute(baseline.sequences)
    left = await leftovers(conn, baseline)
    if left:
        raise ResetError("a reused schema was not empty after its reset: " + "; ".join(left))


async def _drop(dsn: str, schema: str) -> None:
    import asyncpg

    admin = await asyncpg.connect(dsn)
    try:
        await admin.execute(f"DROP SCHEMA IF EXISTS {_q(schema)} CASCADE")
    finally:
        await admin.close()


async def reuse(dsn: str, max_size: int) -> Any | None:
    """A pool on this process's reusable schema, emptied to the template: rows, sequences, and nothing else.

    None when the template cannot be copied here (the caller migrates a schema of its own). The schema is rebuilt,
    not repaired, when its structure no longer matches the template (an earlier test changed it with DDL). The
    caller closes the pool and does not drop the schema.
    """
    import asyncpg

    script, *reasons = await _template(dsn)
    if reasons or dsn in _denied:
        return None
    fp = fingerprint()
    baseline = _baselines[(dsn, fp)]
    schema, known_fp, expected = _reused.get(dsn, ("", "", ""))
    global _last_test
    handed_to, _last_test = _last_test, os.environ.get("PYTEST_CURRENT_TEST", "")
    if schema:
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=max_size, server_settings={"search_path": schema})
        try:
            async with pool.acquire() as conn:
                if known_fp == fp and await structure(conn) == expected:
                    await reset(conn, baseline)
                    return pool
        except asyncpg.InsufficientPrivilegeError:
            _denied.add(dsn)
        except BaseException:
            await pool.close()
            raise
        await pool.close()
        _reused.pop(dsn, None)
        await _drop(dsn, schema)
        if os.environ.get("LOOPER_TEST_REUSE_LOG"):
            with open(os.environ["LOOPER_TEST_REUSE_LOG"], "a") as log:
                log.write(f"REBUILT after {handed_to}\n")
        if dsn in _denied:
            return None
    schema = f"{_REUSE_PREFIX}{os.getpid()}_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(dsn, server_settings={"application_name": f"looper test reused schema {schema}"})
    try:
        await admin.execute(f"CREATE SCHEMA {_q(schema)}")
    finally:
        await admin.close()
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=max_size, server_settings={"search_path": schema})
    try:
        await populate(pool, dsn)
        async with pool.acquire() as conn:
            _reused[dsn] = (schema, fp, await structure(conn))
            await conn.execute("SET session_replication_role = replica")  # a role that may not fails here, at once
            await conn.execute("RESET session_replication_role")
    except asyncpg.InsufficientPrivilegeError:
        _denied.add(dsn)
        _reused.pop(dsn, None)
        await pool.close()
        await _drop(dsn, schema)
        return None
    except BaseException:
        await pool.close()
        raise
    return pool


def discard_reused() -> None:
    """Drop the reusable schemas this process made, for a database that outlives the run. Best effort."""
    import asyncio

    async def drop_all() -> None:
        for dsn, (schema, _fp, _structure) in list(_reused.items()):
            try:
                await _drop(dsn, schema)
            except Exception:  # the worker's database may be gone already
                pass
        _reused.clear()

    if _reused:
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(drop_all())
        finally:
            loop.close()
