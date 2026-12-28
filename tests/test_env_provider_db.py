"""Tests for EnvironmentProviderDriver, write-ahead ledger, /api/v1/workspace_env/*, and migration 2690."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from looper.agents import api_v1, env_provider, mobile_auth
from looper.agents.action_levels import ActionLevel
from looper.agents.v1_domains import workspace_env as ws_env_domain
from looper.db import workspace_env as db_workspace_env


def test_ssh_host_validation_rejects_option_injection_and_metacharacters() -> None:
    assert env_provider.validate_ssh_host("dev@box-01.example.com") == "dev@box-01.example.com"
    assert env_provider.validate_ssh_host("my_devbox.internal") == "my_devbox.internal"

    for bad in (
        "",
        "   ",
        "-oProxyCommand=id",
        "-Jjump",
        "user@-badhost",
        "host;rm -rf /",
        "host$(id)",
        "host`id`",
        "host name",
        "a@b@c",
        "@host",
        "host@",
        "a" * 129,
    ):
        with pytest.raises(env_provider.EnvProviderError):
            env_provider.validate_ssh_host(bad)


def test_ssh_devbox_driver_uses_exec_argv_without_local_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    class FakeProc:
        pid = 12345
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"/srv/remote/repo\n", b""

    async def fake_exec(*args: Any, **kwargs: Any) -> FakeProc:
        captured.append((args, kwargs))
        return FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    driver = env_provider.SshDevboxDriver()
    res = asyncio.run(
        driver.provision(
            {
                "provider_kind": "ssh_devbox",
                "ssh_host": "dev@box.example.com",
                "remote_workdir": "/srv/remote/repo",
                "hook_timeout_seconds": 30,
            },
            instance_id="env-test1",
            project_id="proj-1",
        )
    )
    assert res.ok is True
    assert len(captured) == 1
    argv, kwargs = captured[0]
    assert list(argv[:5]) == ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
    assert "ServerAliveInterval=5" in argv
    assert "ServerAliveCountMax=3" in argv
    assert argv[-2] == "dev@box.example.com"
    assert "/srv/remote/repo" in argv[-1]
    assert kwargs["start_new_session"] is True
    assert res.endpoint_meta["ssh_host"] == "dev@box.example.com"
    assert res.endpoint_meta["remote_workdir"] == "/srv/remote/repo"


def test_shell_recipe_driver_passes_env_vars_and_parses_json_meta(tmp_path: Path) -> None:
    driver = env_provider.ShellRecipeDriver()
    cfg = {
        "provider_kind": "recipe",
        "create_command": (
            'printf \'{"endpoint":"box://%s","project":"%s","task":"%s"}\\n\' '
            '"$LOOPER_ENV_INSTANCE_ID" "$LOOPER_PROJECT_ID" "$LOOPER_TASK_ID"'
        ),
        "destroy_command": "echo destroyed-$LOOPER_ENV_INSTANCE_ID",
        "hook_timeout_seconds": 20,
    }
    res = asyncio.run(
        driver.provision(
            cfg,
            instance_id="env-abc123",
            project_id="proj-42",
            task_id="task-7",
            project_work_dir=str(tmp_path),
        )
    )
    assert res.ok is True
    assert res.endpoint_meta["endpoint"] == "box://env-abc123"
    assert res.endpoint_meta["project"] == "proj-42"
    assert res.endpoint_meta["task"] == "task-7"

    reaped = asyncio.run(
        driver.destroy(
            cfg,
            instance_id="env-abc123",
            project_id="proj-42",
            task_id="task-7",
            project_work_dir=str(tmp_path),
        )
    )
    assert reaped.ok is True
    assert "destroyed-env-abc123" in reaped.stdout

    missing = asyncio.run(
        driver.provision(
            {"provider_kind": "recipe", "create_command": ""},
            instance_id="env-empty",
            project_id="proj-42",
        )
    )
    assert missing.ok is False
    assert "create_command" in missing.error


def test_write_ahead_ledger_persists_before_external_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    ledger: dict[str, dict[str, Any]] = {}

    async def fake_create_instance(**kwargs: Any) -> dict[str, Any]:
        row = {
            "instance_id": kwargs["instance_id"],
            "project_id": kwargs["project_id"],
            "task_id": kwargs.get("task_id"),
            "provider_kind": kwargs["provider_kind"],
            "state": kwargs["state"],
            "endpoint_meta": dict(kwargs.get("endpoint_meta") or {}),
            "last_error": kwargs.get("last_error", ""),
            "created_at": "2026-12-15T00:00:00+00:00",
            "updated_at": "2026-12-15T00:00:00+00:00",
        }
        ledger[row["instance_id"]] = row
        events.append(f"db:create:{row['state']}")
        return dict(row)

    async def fake_get_instance(instance_id: str, *, pool: Any = None) -> dict[str, Any] | None:
        row = ledger.get(instance_id)
        return dict(row) if row is not None else None

    async def fake_transition_instance(
        instance_id: str,
        state: str,
        *,
        endpoint_meta: Any = None,
        last_error: str | None = None,
        allowed_from: Any = None,
        pool: Any = None,
    ) -> dict[str, Any] | None:
        row = ledger[instance_id]
        row["state"] = state
        if endpoint_meta is not None:
            row["endpoint_meta"] = dict(endpoint_meta)
        if last_error is not None:
            row["last_error"] = last_error
        events.append(f"db:transition:{state}")
        return dict(row)

    monkeypatch.setattr(db_workspace_env, "create_instance", fake_create_instance)
    monkeypatch.setattr(db_workspace_env, "get_instance", fake_get_instance)
    monkeypatch.setattr(db_workspace_env, "transition_instance", fake_transition_instance)

    class ObservingDriver:
        kind = "recipe"

        async def provision(self, config: Any, *, instance_id: str, **kwargs: Any) -> env_provider.ProvisionResult:
            # Row MUST already exist in state='provisioning' before driver runs!
            assert ledger[instance_id]["state"] == "provisioning"
            events.append("driver:provision")
            return env_provider.ProvisionResult(ok=True, endpoint_meta={"host": "devbox-1"})

        async def resume(self, *args: Any, **kwargs: Any) -> env_provider.ProvisionResult:
            return env_provider.ProvisionResult(ok=True)

        async def suspend(self, *args: Any, **kwargs: Any) -> env_provider.ProvisionResult:
            return env_provider.ProvisionResult(ok=True)

        async def destroy(self, config: Any, *, instance_id: str, **kwargs: Any) -> env_provider.ProvisionResult:
            # Row MUST already be in state='destroying' before driver.destroy runs!
            assert ledger[instance_id]["state"] == "destroying"
            events.append("driver:destroy")
            return env_provider.ProvisionResult(ok=True)

    cfg = {"provider_kind": "recipe", "create_command": "true", "destroy_command": "true"}
    provisioned = asyncio.run(
        env_provider.provision_instance("proj-wa", config=cfg, driver_override=ObservingDriver())
    )
    assert provisioned["ok"] is True
    assert provisioned["instance"]["state"] == "ready"
    inst_id = provisioned["instance"]["instance_id"]

    reaped = asyncio.run(
        env_provider.reap_instance(inst_id, config=cfg, driver_override=ObservingDriver())
    )
    assert reaped["ok"] is True
    assert reaped["instance"]["state"] == "destroyed"
    assert events == [
        "db:create:provisioning",
        "driver:provision",
        "db:transition:ready",
        "db:transition:destroying",
        "driver:destroy",
        "db:transition:destroyed",
    ]


def test_workspace_env_v1_operations_registered_and_mobile_guarded() -> None:
    ops = {op.operation_id: op for op in ws_env_domain.OPERATIONS}
    assert set(ops) == {
        "workspace_env.get_project",
        "workspace_env.update_project",
        "workspace_env.list_instances",
        "workspace_env.provision_test",
        "workspace_env.reap_instance",
    }
    assert ops["workspace_env.get_project"].level is ActionLevel.INSIDE
    assert ops["workspace_env.update_project"].level is ActionLevel.INSIDE
    assert ops["workspace_env.list_instances"].level is ActionLevel.INSIDE
    assert ops["workspace_env.provision_test"].level is ActionLevel.MACHINE
    assert ops["workspace_env.reap_instance"].level is ActionLevel.MACHINE

    for op_id, op in ops.items():
        assert op.operator_only is True
        assert op.description.startswith(op.summary.rstrip("…"))
        found = api_v1.find(op.method, op.path)
        assert found is not None and found.operation_id == op_id
        if op_id in ("workspace_env.get_project", "workspace_env.list_instances"):
            assert mobile_auth.is_read_only_allowed(op) is True
        else:
            assert mobile_auth.is_read_only_allowed(op) is False


def test_workspace_env_migration_and_api_round_trip(tmp_path: Path) -> None:
    from looper.db import connection, projects as db_projects
    from tests.db_support import DSN, fresh_connection

    if not DSN:
        pytest.skip("requires disposable LOOPER_TEST_DATABASE_URL")

    async def scenario() -> None:
        async with fresh_connection() as conn:
            await connection.ensure_schema(conn)
            assert not await connection.schema_change_pending(conn)
            for table in ("project_workspace_envs", "workspace_env_instances"):
                assert await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", table)

        await connection.init_pool(DSN)
        try:
            async with connection.get_pool().acquire() as conn:
                await connection.ensure_schema(conn)
            proj = await db_projects.create_project(name="env-demo", work_dir=str(tmp_path))
            pid = proj["id"]
            server = SimpleNamespace(_runtime_root=tmp_path)

            get_op = api_v1.find("POST", "/api/v1/workspace_env/get_project")
            upd_op = api_v1.find("POST", "/api/v1/workspace_env/update_project")
            list_op = api_v1.find("POST", "/api/v1/workspace_env/list_instances")
            prov_op = api_v1.find("POST", "/api/v1/workspace_env/provision_test")
            reap_op = api_v1.find("POST", "/api/v1/workspace_env/reap_instance")
            assert all((get_op, upd_op, list_op, prov_op, reap_op))

            initial = await ws_env_domain.run(server, get_op, {"project_id": pid}, None, {})
            assert initial["config"]["hooks_enabled"] is False
            assert initial["config"]["provider_kind"] == "local"

            updated = await ws_env_domain.run(
                server,
                upd_op,
                {
                    "project_id": pid,
                    "hooks_enabled": True,
                    "copy_files": [".env.local"],
                    "setup_command": "echo hi",
                    "provider_kind": "recipe",
                    "create_command": 'echo \'{"endpoint":"box://ok"}\'',
                    "destroy_command": "echo gone",
                },
                None,
                {},
            )
            assert updated["config"]["hooks_enabled"] is True
            assert updated["config"]["provider_kind"] == "recipe"

            prov = await ws_env_domain.run(server, prov_op, {"project_id": pid}, None, {})
            assert prov["ok"] is True
            assert prov["instance"]["state"] == "ready"
            assert prov["instance"]["endpoint_meta"]["endpoint"] == "box://ok"

            listed = await ws_env_domain.run(server, list_op, {"project_id": pid}, None, {})
            assert len(listed["instances"]) == 1

            reaped = await ws_env_domain.run(
                server, reap_op, {"instance_id": prov["instance"]["instance_id"]}, None, {}
            )
            assert reaped["ok"] is True
            assert reaped["instance"]["state"] == "destroyed"
        finally:
            await connection.close_pool()

    asyncio.run(scenario())
