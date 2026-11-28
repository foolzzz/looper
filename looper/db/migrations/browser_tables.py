"""Browser profiles, sessions and actions.

New tables only. An installation that never opens a browser is unchanged: nothing reads or writes these
tables until a later change does, and no existing row is rewritten. The check constraints are created
with the tables. There is no online step.

2190 and 2200 are reserved by other unmerged migrations, so this one is 2210. ``rollback_ddl`` drops the
tables for a test; startup does not run it. Restoring a database means restoring its backup.
"""

name = "browser_tables"
order = 2210
pending_order = 2210
fresh_ddl = """\
CREATE TABLE IF NOT EXISTS browser_profiles (
    id               TEXT PRIMARY KEY,
    directory        TEXT NOT NULL,
    login_state      TEXT NOT NULL CHECK (login_state IN ('never', 'logged_in', 'login_required')),
    login_url        TEXT,
    login_hosts      TEXT[] NOT NULL DEFAULT '{}',
    allowed_hosts    TEXT[] NOT NULL DEFAULT '{}',
    write_hosts      TEXT[] NOT NULL DEFAULT '{}',
    write_policy     TEXT NOT NULL DEFAULT 'read_only' CHECK (write_policy IN ('read_only', 'confirm_each', 'allowlist')),
    external_web     BOOLEAN NOT NULL DEFAULT false,
    logged_in_at     TIMESTAMPTZ,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS browser_sessions (
    id               BIGSERIAL PRIMARY KEY,
    mode             TEXT NOT NULL CHECK (mode IN ('profile', 'user_chrome', 'desktop')),
    profile_id       TEXT REFERENCES browser_profiles(id) ON DELETE SET NULL,
    initiator        TEXT NOT NULL CHECK (initiator IN ('manager_turn', 'worker', 'planner', 'reviewer')),
    record_id        BIGINT REFERENCES llm_records(id) ON DELETE SET NULL,
    task_id          TEXT REFERENCES tasks(id) ON DELETE CASCADE,
    state            TEXT NOT NULL CHECK (state IN ('open', 'closed')),
    end_reason       TEXT CHECK (end_reason IN ('run_ended', 'released', 'idle', 'login_expired', 'operator',
                                                'server', 'error', 'limit_actions', 'limit_duration')),
    actions          INTEGER NOT NULL DEFAULT 0,
    screenshots      INTEGER NOT NULL DEFAULT 0,
    snapshot_chars   BIGINT NOT NULL DEFAULT 0,
    started_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_action_at   TIMESTAMPTZ,
    ended_at         TIMESTAMPTZ,
    CHECK ((state = 'closed') = (ended_at IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS browser_actions (
    id               BIGSERIAL PRIMARY KEY,
    session_id       BIGINT NOT NULL REFERENCES browser_sessions(id) ON DELETE CASCADE,
    seq              INTEGER NOT NULL,
    tool             TEXT NOT NULL,
    arguments        JSONB NOT NULL,
    url              TEXT,
    target           JSONB,
    kind             TEXT NOT NULL CHECK (kind IN ('read', 'write')),
    effect           TEXT NOT NULL CHECK (effect IN ('read', 'navigate_query', 'input', 'submit', 'activate')),
    purpose          TEXT,
    level            TEXT NOT NULL,
    decision         TEXT NOT NULL CHECK (decision IN ('allowed', 'confirmed', 'refused', 'blocked', 'declined',
                                                       'expired', 'pending')),
    review_id        BIGINT,
    confirmation_id  TEXT,
    result           TEXT NOT NULL,
    screenshots      TEXT[] NOT NULL DEFAULT '{}',
    referenced_in    TEXT,
    duration_ms      INTEGER,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (session_id, seq)
);
"""
rollback_ddl = "DROP TABLE IF EXISTS browser_actions, browser_sessions, browser_profiles"


async def pending(conn) -> bool:
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return not await conn.fetchval(
        "SELECT to_regclass('browser_profiles') IS NOT NULL "
        "AND to_regclass('browser_sessions') IS NOT NULL "
        "AND to_regclass('browser_actions') IS NOT NULL")


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(fresh_ddl)
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1)", name)
    return True
