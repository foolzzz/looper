"""Tests for M4 Track C: migration 2920, --on <host>, SSH/container safety, Broker gate, and /api/v1/execution_hosts/*."""

from __future__ import annotations

import asyncio
import os
import tarfile
import io
from pathlib import Path
from typing import Any

import pytest

from looper import cli as looper_cli
from looper.agents import api_v1, credential_broker, env_provider, mobile_auth, remote_exec, workspace_hooks
from looper.agents.action_levels import ActionLevel
from looper.agents.v1_domains import execution_hosts as v1_hosts
from looper.db import credential_broker as db_broker
from looper.db import execution_hosts as db_execution_hosts
from looper.db import migrations as db_migrations
from looper.db.migrations import remote_execution_hosts as mig_2920


def test_migration_2920_registered_with_clean_ddl_and_rollback() -> None:
    by_name = {mod.name: mod for mod in db_migrations.discover()}
    assert "remote_execution_hosts" in by_name
    mod = by_name["remote_execution_hosts"]
    assert mod.order == 2920
    assert mod.pending_order == 2920
    assert "CREATE TABLE IF NOT EXISTS execution_hosts" in mod.fresh_ddl
    assert "CREATE TABLE IF NOT EXISTS workspace_env_instance_leases" in mod.fresh_ddl
    assert "CREATE TABLE IF NOT EXISTS workspace_env_reap_audit" in mod.fresh_ddl
    assert "DROP TABLE IF EXISTS workspace_env_reap_audit" in mod.rollback_ddl
    assert "DROP TABLE IF EXISTS workspace_env_instance_leases" in mod.rollback_ddl
    assert "DROP TABLE IF EXISTS execution_hosts" in mod.rollback_ddl


@pytest.mark.parametrize(
    "bad_host",
    [
        "",
        "   ",
        "-oProxyCommand=id",
        "user@-badhost",
        "host; rm -rf /",
        "host `whoami`",
        "host $(id)",
        "a@b@c",
        "@host",
        "host@",
    ],
)
def test_ssh_option_and_shell_injection_blocked(bad_host: str) -> None:
    with pytest.raises(env_provider.EnvProviderError):
        env_provider.validate_ssh_host(bad_host)
    with pytest.raises(env_provider.EnvProviderError):
        remote_exec.build_reverse_tunnel_ssh_argv(bad_host, local_broker_port=9000)


@pytest.mark.parametrize(
    "bad_image",
    [
        "",
        "-v/etc:/mnt",
        "ubuntu;id",
        "ubuntu`id`",
        "ubuntu $(whoami)",
    ],
)
def test_container_image_injection_blocked(bad_image: str) -> None:
    with pytest.raises(env_provider.EnvProviderError):
        env_provider.validate_container_image(bad_image)


def test_reverse_tunnel_argv_uses_direct_exec_and_loopback_only() -> None:
    argv = remote_exec.build_reverse_tunnel_ssh_argv(
        "dev@devbox.example.com",
        local_broker_port=18443,
        remote_bind_port=0,
    )
    assert argv[0] == "ssh"
    assert "BatchMode=yes" in argv
    assert "ExitOnForwardFailure=yes" in argv
    assert "-R" in argv
    r_idx = argv.index("-R")
    assert argv[r_idx + 1] == "127.0.0.1:0:127.0.0.1:18443"
    assert "-N" in argv
    assert argv[-1] == "dev@devbox.example.com"


def test_remote_broker_env_strips_plaintext_secrets_and_requires_lcb_token() -> None:
    lcb_token, _ = credential_broker.generate_token()
    dirty_env = {
        "PATH": "/usr/bin:/bin",
        "ANTHROPIC_API_KEY": "sk-ant-api03-plaintext-real-key-1234567890",
        "OPENAI_API_KEY": "sk-proj-plaintext-real-openai-key-1234567890",
        "DEEPSEEK_API_KEY": "sk-deepseek-plaintext-key-1234567890",
        "CLAUDE_CODE_OAUTH_TOKEN": "oauth-real-refresh-token",
    }
    sanitized = remote_exec.build_remote_broker_env(
        runtime_type="claude-code",
        lease_id="cbl_112233445566",
        token=lcb_token,
        remote_broker_port=41234,
        provider_id="prov-anthropic",
        base_env=dirty_env,
    )
    assert sanitized["ANTHROPIC_API_KEY"] == lcb_token
    assert sanitized["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:41234/r/cbl_112233445566"
    assert "OPENAI_API_KEY" not in sanitized
    assert "DEEPSEEK_API_KEY" not in sanitized
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in sanitized
    remote_exec.assert_no_plaintext_provider_secrets(sanitized)

    # Non-broker plaintext token must be refused Fail-Closed.
    with pytest.raises(remote_exec.RemoteExecutionError) as exc_info:
        remote_exec.build_remote_broker_env(
            runtime_type="claude-code",
            lease_id="cbl_112233445566",
            token="sk-ant-api03-plaintext-real-key-1234567890",
            remote_broker_port=41234,
            provider_id="prov-anthropic",
        )
    assert exc_info.value.code == "plaintext_secret_refused"


def test_remote_copy_files_blocks_traversal_symlinks_limits_and_plaintext_secrets(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "safe.conf").write_text("APP_ENV=dev\n", encoding="utf-8")
    (proj / "secret.env").write_text("ANTHROPIC_API_KEY=sk-ant-api03-secretvalue12345678901234567890\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    (proj / "link.txt").symlink_to(outside)

    # Safe file packs cleanly with normalized mode and zero uid/gid.
    tar_bytes, report, warnings = workspace_hooks.build_safe_copy_tar_bytes(proj, ["safe.conf"], strict_no_secrets=True)
    assert report.copied == ("safe.conf",)
    assert warnings == []
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r") as tf:
        members = tf.getmembers()
        assert len(members) == 1
        assert members[0].name == "safe.conf"
        assert members[0].uid == 0 and members[0].gid == 0
        assert members[0].mode in (0o600, 0o644, 0o755)

    # Path traversal blocked.
    with pytest.raises(workspace_hooks.WorkspaceHookError):
        workspace_hooks.build_safe_copy_tar_bytes(proj, ["../outside.txt"])

    # Symlink blocked.
    with pytest.raises(workspace_hooks.WorkspaceHookError):
        workspace_hooks.build_safe_copy_tar_bytes(proj, ["link.txt"])

    # Plaintext provider secret blocked when strict_no_secrets=True.
    with pytest.raises(workspace_hooks.WorkspaceHookError, match="plaintext secret"):
        workspace_hooks.build_safe_copy_tar_bytes(proj, ["secret.env"], strict_no_secrets=True)

    # > 32 files blocked.
    with pytest.raises(workspace_hooks.WorkspaceHookError):
        workspace_hooks.build_safe_copy_tar_bytes(proj, [f"f{i}.txt" for i in range(33)])


def test_resolve_execution_host_default_off_and_broker_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    remote_host = {
        "host_id": "eh_aabbccddeeff",
        "name": "devbox-gpu",
        "host_kind": "ssh_devbox",
        "ssh_host": "dev@gpu.example.com",
        "remote_workdir": "/workspace",
        "container_image": "",
        "recipe_config_json": {},
        "broker_tunnel_required": True,
        "max_concurrent_runs": 4,
        "enabled": True,
    }

    async def fake_get_host(ref: str, *, pool=None):
        return remote_host if ref in ("devbox-gpu", "eh_aabbccddeeff") else None

    monkeypatch.setattr(db_execution_hosts, "get_host", fake_get_host)

    # 1. Default local path needs neither remote_execution nor broker.
    target_local = asyncio.run(remote_exec.resolve_execution_host())
    assert target_local.name == "local"
    assert target_local.is_remote is False

    # 2. Remote host rejected when remote_execution.enabled = false (default-off).
    async def fake_remote_off(*, pool=None):
        return False

    monkeypatch.setattr(db_execution_hosts, "is_remote_execution_enabled", fake_remote_off)
    with pytest.raises(remote_exec.RemoteExecutionDisabledError) as exc_off:
        asyncio.run(remote_exec.resolve_execution_host(on_host="devbox-gpu"))
    assert exc_off.value.code == "remote_execution_disabled"

    # 3. Remote host rejected Fail-Closed when remote_execution=true but credential_broker=false.
    async def fake_remote_on(*, pool=None):
        return True

    async def fake_broker_off(*, pool=None):
        return {"enabled": False, "default_ttl_seconds": 900, "listen_mode": "both"}

    monkeypatch.setattr(db_execution_hosts, "is_remote_execution_enabled", fake_remote_on)
    monkeypatch.setattr(db_broker, "get_config", fake_broker_off)
    with pytest.raises(remote_exec.RemoteBrokerRequiredError) as exc_broker:
        asyncio.run(remote_exec.resolve_execution_host(on_host="devbox-gpu"))
    assert exc_broker.value.code == "remote_requires_credential_broker"

    # 4. Succeeds when both remote_execution=true and credential_broker=true.
    async def fake_broker_on(*, pool=None):
        return {"enabled": True, "default_ttl_seconds": 900, "listen_mode": "both"}

    monkeypatch.setattr(db_broker, "get_config", fake_broker_on)
    resolved = asyncio.run(remote_exec.resolve_execution_host(on_host="devbox-gpu"))
    assert resolved.is_remote is True
    assert resolved.host_id == "eh_aabbccddeeff"
    assert resolved.ssh_host == "dev@gpu.example.com"
    assert resolved.resolution_source == "explicit_on_host"


def test_set_remote_execution_enabled_round_trip_without_pg() -> None:
    """Exercise the real db_system_settings.put_settings/get_settings path via a minimal in-memory pool."""
    store: dict[str, str] = {}

    class _FakeTx:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

    class _FakeConn:
        def transaction(self) -> _FakeTx:
            return _FakeTx()

        async def execute(self, sql: str, *args: Any) -> str:
            if "DELETE FROM system_settings" in sql:
                store.pop(str(args[0]), None)
                return "DELETE 1"
            if "INSERT INTO system_settings" in sql:
                store[str(args[0])] = str(args[1])
                return "INSERT 0 1"
            raise AssertionError(f"unexpected SQL: {sql}")

    class _AcquireCtx:
        async def __aenter__(self) -> _FakeConn:
            return _FakeConn()

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

    class _FakePool:
        def acquire(self) -> _AcquireCtx:
            return _AcquireCtx()

        async def fetch(self, sql: str, keys: list[str]) -> list[dict[str, str]]:
            assert "FROM system_settings" in sql
            return [{"key": k, "value": store[k]} for k in keys if k in store]

    pool = _FakePool()

    async def _run() -> None:
        assert await db_execution_hosts.is_remote_execution_enabled(pool=pool) is False
        assert await db_execution_hosts.set_remote_execution_enabled(True, pool=pool) is True
        assert store[db_execution_hosts.REMOTE_EXECUTION_ENABLED_KEY] == "true"
        assert await db_execution_hosts.is_remote_execution_enabled(pool=pool) is True

        assert await db_execution_hosts.set_remote_execution_enabled(False, pool=pool) is False
        assert store[db_execution_hosts.REMOTE_EXECUTION_ENABLED_KEY] == "false"
        assert await db_execution_hosts.is_remote_execution_enabled(pool=pool) is False

    asyncio.run(_run())


def test_execution_hosts_v1_operations_registered_and_mobile_guarded() -> None:
    ops = {op.operation_id: op for op in v1_hosts.OPERATIONS}
    expected = {
        "execution_hosts.list": ActionLevel.INSIDE,
        "execution_hosts.upsert": ActionLevel.MACHINE,
        "execution_hosts.delete": ActionLevel.MACHINE,
        "execution_hosts.doctor": ActionLevel.INSIDE,
        "execution_hosts.reap_orphans": ActionLevel.MACHINE,
    }
    for op_id, level in expected.items():
        assert op_id in ops
        found = api_v1.find("POST", ops[op_id].path)
        assert found is not None and found.operation_id == op_id
        assert ops[op_id].operator_only is True
        assert ops[op_id].level is level
        if op_id in ("execution_hosts.list", "execution_hosts.doctor"):
            assert op_id not in mobile_auth._READ_ONLY_DENIED_OPS
        else:
            assert op_id in mobile_auth._READ_ONLY_DENIED_OPS


def test_cli_env_subcommands_parse_cleanly() -> None:
    parser = looper_cli.build_parser()
    args_add = parser.parse_args([
        "env", "host", "add", "devbox-1",
        "--kind", "ssh_devbox",
        "--ssh-host", "dev@box.example.com",
        "--remote-workdir", "/workspace",
    ])
    assert args_add.command == "env"
    assert args_add.env_command == "host"
    assert args_add.env_host_command == "add"
    assert args_add.name == "devbox-1"

    args_doc = parser.parse_args(["env", "doctor", "--host", "devbox-1", "--json"])
    assert args_doc.env_command == "doctor"
    assert args_doc.host == "devbox-1"
    assert args_doc.json is True

    args_reap = parser.parse_args(["env", "reap", "--host", "devbox-1", "--stale-minutes", "30", "--dry-run"])
    assert args_reap.env_command == "reap"
    assert args_reap.stale_minutes == 30
    assert args_reap.dry_run is True


@pytest.mark.skipif(
    not os.environ.get("LOOPER_TEST_DATABASE_URL"),
    reason="LOOPER_TEST_DATABASE_URL is required for PostgreSQL integration tests",
)
def test_remote_execution_migration_and_crud_pg_round_trip() -> None:
    from looper.db import connection, workspace_env as db_workspace_env

    dsn = os.environ["LOOPER_TEST_DATABASE_URL"]

    async def _run() -> None:
        await connection.init_pool(dsn)
        try:
            pool = connection.get_pool()
            async with pool.acquire() as conn:
                await connection.ensure_schema(conn)
                for table in ("execution_hosts", "workspace_env_instance_leases", "workspace_env_reap_audit"):
                    assert await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", table)

            # Default-off guard + set/readback round trip
            assert await db_execution_hosts.is_remote_execution_enabled() is False
            assert await db_execution_hosts.set_remote_execution_enabled(True) is True
            assert await db_execution_hosts.is_remote_execution_enabled() is True
            assert await db_execution_hosts.set_remote_execution_enabled(False) is False
            assert await db_execution_hosts.is_remote_execution_enabled() is False

            # Upsert host via v1 API
            ops = {op.operation_id: op for op in v1_hosts.OPERATIONS}
            up = await v1_hosts.run(
                None,
                ops["execution_hosts.upsert"],
                {
                    "name": "pg-test-devbox",
                    "host_kind": "ssh_devbox",
                    "ssh_host": "dev@pgtest.example.com",
                    "remote_workdir": "/workspace/pg",
                },
                None,
                {},
            )
            host_id = up["host"]["host_id"]
            assert host_id.startswith("eh_")

            listed = await v1_hosts.run(None, ops["execution_hosts.list"], {}, None, {})
            assert any(h["host_id"] == host_id for h in listed["hosts"])

            # Attach an active instance lease -> delete must be refused!
            inst = await db_workspace_env.create_instance(
                instance_id="env-pgtest000001",
                project_id="proj-pgtest",
                provider_kind="ssh_devbox",
                state="ready",
            )
            await db_execution_hosts.upsert_instance_lease(
                inst["instance_id"],
                host_id=host_id,
                owner_run_id="run-pgtest-1",
                ttl_seconds=600,
            )
            with pytest.raises(Exception, match="active unreaped"):
                await db_execution_hosts.delete_host("pg-test-devbox")

            # Mark instance destroyed -> delete now succeeds.
            await db_workspace_env.transition_instance(inst["instance_id"], "destroyed")
            assert await db_execution_hosts.delete_host("pg-test-devbox") is True
            await db_workspace_env.delete_instance(inst["instance_id"])
        finally:
            await connection.close_pool()

    asyncio.run(_run())
