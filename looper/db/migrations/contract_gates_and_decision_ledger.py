"""Add contract gates and decision ledger tables (migration 2860)."""

from __future__ import annotations

import asyncpg

name = "contract_gates_and_decision_ledger"
order = pending_order = 2860

_TABLES = (
    "repo_merge_policies",
    "merge_preapprovals",
    "change_packages",
    "decision_ledger",
)

fresh_ddl = """\
CREATE TABLE IF NOT EXISTS repo_merge_policies (
    repo                 TEXT PRIMARY KEY,
    policy               TEXT NOT NULL DEFAULT 'confirm_each'
                         CHECK (policy IN ('confirm_each', 'preapproved', 'direct')),
    require_ci_green     BOOLEAN NOT NULL DEFAULT true,
    require_review_clean BOOLEAN NOT NULL DEFAULT true,
    protected_paths_json JSONB NOT NULL DEFAULT '[]'::jsonb
                         CHECK (jsonb_typeof(protected_paths_json) = 'array'),
    updated_by           TEXT NOT NULL DEFAULT 'operator',
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS merge_preapprovals (
    preapproval_id       TEXT PRIMARY KEY,
    repo                 TEXT NOT NULL,
    work_item_id         TEXT NULL,
    branch_pattern       TEXT NOT NULL DEFAULT 'codex/*',
    allowed_paths_json   JSONB NOT NULL DEFAULT '[]'::jsonb
                         CHECK (jsonb_typeof(allowed_paths_json) = 'array'
                                AND jsonb_array_length(allowed_paths_json) >= 1),
    acceptance_criteria  TEXT NOT NULL DEFAULT '',
    max_files_changed    INTEGER NOT NULL DEFAULT 50 CHECK (max_files_changed BETWEEN 1 AND 500),
    status               TEXT NOT NULL DEFAULT 'active'
                         CHECK (status IN ('active', 'consumed', 'exceeded', 'revoked')),
    approved_by          TEXT NOT NULL DEFAULT 'operator',
    expires_at           TIMESTAMPTZ NOT NULL,
    consumed_by_pkg_id   TEXT NULL,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_merge_preapprovals_repo_active
    ON merge_preapprovals (repo, status, expires_at DESC)
    WHERE status = 'active';

CREATE TABLE IF NOT EXISTS change_packages (
    package_id               TEXT PRIMARY KEY,
    repo                     TEXT NOT NULL,
    branch                   TEXT NOT NULL,
    head_sha                 TEXT NOT NULL CHECK (head_sha ~ '^[0-9a-f]{7,40}$'),
    pr_number                INTEGER NULL,
    pr_url                   TEXT NULL,
    task_id                  TEXT NULL,
    work_item_id             TEXT NULL,
    preapproval_id           TEXT NULL REFERENCES merge_preapprovals(preapproval_id) ON DELETE SET NULL,
    changed_paths_json       JSONB NOT NULL DEFAULT '[]'::jsonb
                             CHECK (jsonb_typeof(changed_paths_json) = 'array'),
    executed_ci_jobs_count   INTEGER NOT NULL DEFAULT 0 CHECK (executed_ci_jobs_count >= 0),
    ci_green                 BOOLEAN NOT NULL DEFAULT false,
    review_clean             BOOLEAN NOT NULL DEFAULT false,
    open_review_threads      INTEGER NOT NULL DEFAULT 0 CHECK (open_review_threads >= 0),
    behaviour_change         BOOLEAN NOT NULL DEFAULT false,
    security_relevant        BOOLEAN NOT NULL DEFAULT false,
    gate_decision            TEXT NOT NULL DEFAULT 'pending'
                             CHECK (gate_decision IN ('pending', 'allowed', 'needs_you', 'blocked', 'merged')),
    gate_reasons_json        JSONB NOT NULL DEFAULT '[]'::jsonb
                             CHECK (jsonb_typeof(gate_reasons_json) = 'array'),
    created_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at               TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_change_packages_repo_sha
    ON change_packages (repo, head_sha);

CREATE TABLE IF NOT EXISTS decision_ledger (
    decision_id          TEXT PRIMARY KEY,
    manager_id           TEXT NOT NULL DEFAULT 'manager',
    session_key          TEXT NULL,
    work_item_id         TEXT NULL,
    action_class         TEXT NOT NULL,
    requested_level      TEXT NOT NULL
                         CHECK (requested_level IN ('L0_suggest', 'L1_confirm', 'L2_act_notify', 'L3_silent')),
    level_applied        TEXT NOT NULL
                         CHECK (level_applied IN ('L0_suggest', 'L1_confirm', 'L2_act_notify', 'L3_silent')),
    basis_kind           TEXT NOT NULL
                         CHECK (basis_kind IN ('rule', 'grant', 'precedent', 'none')),
    basis_ref            TEXT NOT NULL DEFAULT '',
    demoted              BOOLEAN NOT NULL DEFAULT false,
    demote_reason        TEXT NOT NULL DEFAULT '',
    outcome              TEXT NOT NULL DEFAULT 'pending'
                         CHECK (outcome IN ('pending', 'executed', 'escalated_needs_you', 'denied')),
    payload_summary      JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_decision_ledger_manager_time
    ON decision_ledger (manager_id, created_at DESC);
"""

rollback_ddl = """\
DROP TABLE IF EXISTS decision_ledger;
DROP TABLE IF EXISTS change_packages;
DROP TABLE IF EXISTS merge_preapprovals;
DROP TABLE IF EXISTS repo_merge_policies;
"""


async def pending(conn: asyncpg.Connection) -> bool:
    for table in _TABLES:
        exists = await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", table)
        if not exists:
            return True
    return False


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    del sql, state
    if not await pending(conn):
        return False
    await conn.execute(fresh_ddl)
    await conn.execute(
        "INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING",
        name,
    )
    return True
