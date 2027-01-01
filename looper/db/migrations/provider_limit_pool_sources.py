"""Widen provider_limit_windows_source_check to accept pooled quota polling sources."""

from . import OnlineStep, _widen_check

name = "provider_limit_pool_sources"
order = 2990
pending_order = 2990
online_order = 2990
_QUOTA_TABLE = "provider_limit_windows"
_QUOTA_CHECK = "provider_limit_windows_source_check"
_QUOTA_SOURCES = ("codex_wham_usage", "claude_oauth_usage", "grok_billing")
_QUOTA_DDL = _widen_check.ddl(_QUOTA_TABLE, "source", _QUOTA_CHECK, _QUOTA_SOURCES)
online = (OnlineStep(name, "provider_limit_pool_sources_online", validate=((_QUOTA_TABLE, _QUOTA_CHECK),)),)
fresh_ddl = _QUOTA_DDL + f"ALTER TABLE {_QUOTA_TABLE} VALIDATE CONSTRAINT {_QUOTA_CHECK};\n"


async def pending(conn):
    return await _widen_check.pending(conn, _QUOTA_TABLE, "source", _QUOTA_SOURCES)


async def apply(conn, *, sql, state) -> bool:
    from .. import connection as legacy

    quota_pending = await pending(conn)
    if quota_pending:
        await conn.execute(_QUOTA_DDL)
    if quota_pending or await legacy._unvalidated(conn, name):
        await conn.execute("DELETE FROM schema_migrations WHERE name = $1", online[0].marker)
    else:
        return False
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return True
