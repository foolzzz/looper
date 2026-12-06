"""Pair Agy OAuth accounts with the runtime and persist its quota observations."""

from . import OnlineStep, _widen_check

name = "agy_login"
order = 2500
pending_order = 2500
online_order = 2500
_QUOTA_TABLE = "provider_limit_windows"
_QUOTA_CHECK = "provider_limit_windows_source_check"
_QUOTA_SOURCE = ("agy_usage",)
_QUOTA_DDL = _widen_check.ddl(_QUOTA_TABLE, "source", _QUOTA_CHECK, _QUOTA_SOURCE)
online = (OnlineStep(name, "agy_login_online", validate=((_QUOTA_TABLE, _QUOTA_CHECK),)),)

_PROVIDER_DDL = """
ALTER TABLE llm_providers
    DROP CONSTRAINT llm_providers_vendor_type_check,
    DROP CONSTRAINT llm_providers_check1,
    ADD CONSTRAINT llm_providers_vendor_type_check CHECK (vendor_type IN ('glm-bigmodel', 'glm-zai', 'deepseek', 'kimi-moonshot-cn', 'kimi-moonshot',
                          'cpa', 'opencode', 'sub2api', 'claude-subscription', 'codex-login', 'grok-login', 'cursor-login', 'coco-login', 'acp-command', 'agy-login', 'custom')),
    ADD CONSTRAINT llm_providers_check1 CHECK (
        (vendor_type = 'claude-subscription' AND auth = 'oauth' AND oauth_runtime_type IS NOT NULL
            AND oauth_runtime_type = 'claude-code')
        OR (vendor_type = 'codex-login' AND auth = 'oauth' AND oauth_runtime_type IS NOT NULL
            AND oauth_runtime_type = 'codex')
        OR (vendor_type = 'grok-login' AND auth = 'oauth' AND oauth_runtime_type IS NOT NULL
            AND oauth_runtime_type = 'grok')
        OR (vendor_type = 'cursor-login' AND auth = 'oauth' AND oauth_runtime_type IS NOT NULL
            AND oauth_runtime_type = 'cursor-agent')
        OR (vendor_type = 'coco-login' AND auth = 'oauth' AND oauth_runtime_type IS NOT NULL
            AND oauth_runtime_type = 'coco')
        OR (vendor_type = 'acp-command' AND auth = 'oauth' AND oauth_runtime_type IS NOT NULL
            AND oauth_runtime_type = 'acp')
        OR (vendor_type = 'agy-login' AND auth = 'oauth' AND oauth_runtime_type IS NOT NULL
            AND oauth_runtime_type = 'agy')
        OR (vendor_type NOT IN ('claude-subscription', 'codex-login', 'grok-login', 'cursor-login', 'coco-login', 'acp-command', 'agy-login')
            AND auth = 'api_key' AND oauth_runtime_type IS NULL)
    );
"""

fresh_ddl = _PROVIDER_DDL + _QUOTA_DDL + f"ALTER TABLE {_QUOTA_TABLE} VALIDATE CONSTRAINT {_QUOTA_CHECK};\n"


async def _provider_pending(conn):
    if not await conn.fetchval("SELECT to_regclass('llm_providers')"):
        return False
    definition = await conn.fetchval(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conrelid = to_regclass('llm_providers') AND conname = 'llm_providers_vendor_type_check'")
    return not definition or 'agy-login' not in definition


async def _quota_pending(conn):
    return await _widen_check.pending(conn, _QUOTA_TABLE, "source", _QUOTA_SOURCE)


async def pending(conn):
    return await _provider_pending(conn) or await _quota_pending(conn)


async def apply(conn, *, sql, state) -> bool:
    from .. import connection as legacy

    provider_pending = await _provider_pending(conn)
    quota_pending = await _quota_pending(conn)
    if provider_pending:
        await conn.execute(_PROVIDER_DDL)
    if quota_pending:
        await conn.execute(_QUOTA_DDL)
    if quota_pending or await legacy._unvalidated(conn, name):
        await conn.execute("DELETE FROM schema_migrations WHERE name = $1", online[0].marker)
    elif not provider_pending:
        return False
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return True
