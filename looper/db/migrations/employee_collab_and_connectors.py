"""Inter-Employee Collaboration, Host Connector Vault & Ledger Heartbeat schema additions (migration 2730).

Adds three tables supporting Digital Employee DE-4:
- ``employee_collab_requests``: typed cross-employee collaboration requests
  (``question``, ``handoff``, ``status``) with caller tier, hop depth loop
  guard, and monotonically intersected capabilities;
- ``host_connector_credentials``: host-managed encrypted connector credentials
  with safe redacted hints, per-manager allowlists, and action policy gates;
- ``ledger_heartbeat_runs``: quiet ``HEARTBEAT_OK`` / ``ESCALATED`` Work Ledger
  patrol run history.
"""

from __future__ import annotations

import asyncpg

name = "employee_collab_and_connectors"
order = pending_order = 2730

_EMPLOYEE_COLLAB_REQUESTS_DDL = """\
CREATE TABLE IF NOT EXISTS employee_collab_requests (
    collab_id                   TEXT PRIMARY KEY,
    from_manager_id             TEXT NOT NULL,
    to_manager_id               TEXT NOT NULL,
    collab_kind                 TEXT NOT NULL
                                CHECK (collab_kind IN ('question', 'handoff', 'status')),
    caller_tier                 TEXT NOT NULL
                                CHECK (caller_tier IN ('operator', 'manager', 'planner', 'worker')),
    hop_depth                   INTEGER NOT NULL DEFAULT 0
                                CHECK (hop_depth >= 0),
    subject                     TEXT NOT NULL,
    payload_json                JSONB NOT NULL DEFAULT '{}'::jsonb,
    effective_capabilities_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    state                       TEXT NOT NULL DEFAULT 'open'
                                CHECK (state IN ('open', 'answered', 'accepted', 'rejected', 'logged')),
    response_text               TEXT NOT NULL DEFAULT '',
    created_at                  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at                  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_employee_collab_to_state_created
    ON employee_collab_requests (to_manager_id, state, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_employee_collab_from_created
    ON employee_collab_requests (from_manager_id, created_at DESC);
"""

_HOST_CONNECTOR_CREDENTIALS_DDL = """\
CREATE TABLE IF NOT EXISTS host_connector_credentials (
    credential_id         TEXT PRIMARY KEY,
    connector_kind        TEXT NOT NULL,
    display_name          TEXT NOT NULL,
    secret_digest         TEXT NOT NULL,
    secret_ciphertext     TEXT NOT NULL,
    secret_hint           TEXT NOT NULL,
    allowed_managers_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    action_policy         TEXT NOT NULL DEFAULT 'ask'
                          CHECK (action_policy IN ('allow', 'ask', 'off')),
    rotated_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_host_connector_credentials_kind_created
    ON host_connector_credentials (connector_kind, created_at DESC);
"""

_LEDGER_HEARTBEAT_RUNS_DDL = """\
CREATE TABLE IF NOT EXISTS ledger_heartbeat_runs (
    run_id          TEXT PRIMARY KEY,
    manager_id      TEXT NULL,
    checked_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    due_count       INTEGER NOT NULL DEFAULT 0
                    CHECK (due_count >= 0),
    escalated_count INTEGER NOT NULL DEFAULT 0
                    CHECK (escalated_count >= 0),
    outcome         TEXT NOT NULL
                    CHECK (outcome IN ('HEARTBEAT_OK', 'ESCALATED')),
    details_json    JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS idx_ledger_heartbeat_runs_manager_checked
    ON ledger_heartbeat_runs (manager_id, checked_at DESC);
CREATE INDEX IF NOT EXISTS idx_ledger_heartbeat_runs_checked
    ON ledger_heartbeat_runs (checked_at DESC);
"""

_TABLES = (
    "employee_collab_requests",
    "host_connector_credentials",
    "ledger_heartbeat_runs",
)

fresh_ddl = (
    _EMPLOYEE_COLLAB_REQUESTS_DDL
    + "\n"
    + _HOST_CONNECTOR_CREDENTIALS_DDL
    + "\n"
    + _LEDGER_HEARTBEAT_RUNS_DDL
)

rollback_ddl = """\
DROP TABLE IF EXISTS ledger_heartbeat_runs;
DROP TABLE IF EXISTS host_connector_credentials;
DROP TABLE IF EXISTS employee_collab_requests;
"""


async def _missing_tables(conn: asyncpg.Connection) -> bool:
    for table in _TABLES:
        if not bool(await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", table)):
            return True
    return False


async def pending(conn: asyncpg.Connection) -> bool:
    if await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name
    ):
        return False
    return await _missing_tables(conn)


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(_EMPLOYEE_COLLAB_REQUESTS_DDL)
    await conn.execute(_HOST_CONNECTOR_CREDENTIALS_DDL)
    await conn.execute(_LEDGER_HEARTBEAT_RUNS_DDL)
    await conn.execute(
        "INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name
    )
    return True
