"""Add browser verification evidence gate columns to contract gates tables (migration 2930)."""

from __future__ import annotations

import asyncpg

name = "browser_verification_evidence_gate"
order = pending_order = 2930

_COLUMNS = (
    ("repo_merge_policies", "require_browser_verification"),
    ("repo_merge_policies", "browser_verification_paths_json"),
    ("change_packages", "browser_verification_run_id"),
    ("change_packages", "browser_verification_evidence_json"),
)

fresh_ddl = """\
ALTER TABLE repo_merge_policies
    ADD COLUMN IF NOT EXISTS require_browser_verification BOOLEAN NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS browser_verification_paths_json JSONB NOT NULL DEFAULT '[]'::jsonb;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'chk_repo_merge_policies_browser_paths_array'
          AND conrelid = to_regclass('repo_merge_policies')
    ) THEN
        ALTER TABLE repo_merge_policies
            ADD CONSTRAINT chk_repo_merge_policies_browser_paths_array
            CHECK (jsonb_typeof(browser_verification_paths_json) = 'array');
    END IF;
END $$;

ALTER TABLE change_packages
    ADD COLUMN IF NOT EXISTS browser_verification_run_id TEXT NULL,
    ADD COLUMN IF NOT EXISTS browser_verification_evidence_json JSONB NULL;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'chk_change_packages_browser_evidence_obj'
          AND conrelid = to_regclass('change_packages')
    ) THEN
        ALTER TABLE change_packages
            ADD CONSTRAINT chk_change_packages_browser_evidence_obj
            CHECK (
                browser_verification_evidence_json IS NULL
                OR jsonb_typeof(browser_verification_evidence_json) = 'object'
            );
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_change_packages_browser_run_id
    ON change_packages (browser_verification_run_id)
    WHERE browser_verification_run_id IS NOT NULL;
"""

rollback_ddl = """\
DROP INDEX IF EXISTS idx_change_packages_browser_run_id;
ALTER TABLE change_packages
    DROP CONSTRAINT IF EXISTS chk_change_packages_browser_evidence_obj,
    DROP COLUMN IF EXISTS browser_verification_evidence_json,
    DROP COLUMN IF EXISTS browser_verification_run_id;
ALTER TABLE repo_merge_policies
    DROP CONSTRAINT IF EXISTS chk_repo_merge_policies_browser_paths_array,
    DROP COLUMN IF EXISTS browser_verification_paths_json,
    DROP COLUMN IF EXISTS require_browser_verification;
"""


async def pending(conn: asyncpg.Connection) -> bool:
    for table_name, column_name in _COLUMNS:
        exists = await conn.fetchval(
            """
            SELECT EXISTS (
                SELECT 1
                FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name = $1
                  AND column_name = $2
            )
            """,
            table_name,
            column_name,
        )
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
