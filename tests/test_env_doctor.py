"""Unit tests for `looper env doctor` 6-point diagnostic engine."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from looper.agents import credential_broker, env_doctor
from looper.db import credential_broker as db_broker
from looper.db import execution_hosts as db_execution_hosts


def _ssh_host_record() -> dict[str, Any]:
    return {
        "host_id": "eh_doctor000001",
        "name": "devbox-doc",
        "host_kind": "ssh_devbox",
        "ssh_host": "dev@devbox.example.com",
        "remote_workdir": "/workspace/demo",
        "container_image": "",
        "recipe_config_json": {},
        "broker_tunnel_required": True,
        "enabled": True,
    }


class _FakeBroker:
    running = True
    loopback_url = "http://127.0.0.1:19443"

    def __init__(self) -> None:
        self.revoked: list[str] = []
        self.lease_store = self

    async def issue_lease(self, **kwargs):
        class _Lease:
            lease_id = "cbl_doctor123456"

        class _Issued:
            lease = _Lease()
            token = credential_broker.generate_token()[0]

        return _Issued()

    async def revoke_lease(self, lease_id: str, *, reason: str = ""):
        self.revoked.append(lease_id)


def test_env_doctor_all_six_checks_pass(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    (proj_dir / "local.conf").write_text("DEBUG=1\n", encoding="utf-8")

    fake_broker = _FakeBroker()
    monkeypatch.setattr(credential_broker, "get_global_broker", lambda: fake_broker)

    async def fake_broker_cfg(*, pool=None):
        return {"enabled": True, "default_ttl_seconds": 900, "listen_mode": "both"}

    async def fake_no_orphans(**kwargs):
        return []

    monkeypatch.setattr(db_broker, "get_config", fake_broker_cfg)
    monkeypatch.setattr(db_execution_hosts, "list_orphan_candidates", fake_no_orphans)

    async def fake_runner(argv: list[str], timeout: float):
        cmd = argv[-1]
        if cmd == "true":
            return 0, "", "", False
        if "git --version" in cmd:
            return 0, "git=git version 2.44.0\npython3=Python 3.12.2\nnode=v22.0.0\n", "", False
        if "__BROKER_ENV_CLEAN__" in cmd:
            return 0, "__BROKER_ENV_CLEAN__\n", "", False
        if "df -Pk" in cmd:
            out = (
                "Filesystem 1024-blocks Used Available Capacity Mounted on\n"
                "/dev/sda1 100000000 20000000 80000000 20% /\n"
                "__INODES__\n"
                "Filesystem Inodes IUsed IFree IUse% Mounted on\n"
                "/dev/sda1 1000000 100000 900000 10% /\n"
            )
            return 0, out, "", False
        return 0, "", "", False

    report = asyncio.run(
        env_doctor.run_env_doctor(
            host_config=_ssh_host_record(),
            project_env={"hooks_enabled": True, "copy_files": ["local.conf"], "hook_timeout_seconds": 60},
            project_work_dir=str(proj_dir),
            persist=False,
            probe_runner=fake_runner,
        )
    )
    assert report["status"] == "pass"
    by_id = {c["check_id"]: c for c in report["checks"]}
    assert set(by_id) == {
        "ssh_connectivity",
        "remote_toolchain",
        "broker_tunnel_e2e",
        "remote_disk_and_quota",
        "hooks_and_sandbox_preflight",
        "orphan_instance_audit",
    }
    assert all(c["status"] == "pass" for c in report["checks"])
    # Diagnostic lease must be revoked immediately after probe.
    assert fake_broker.revoked == ["cbl_doctor123456"]


def test_env_doctor_reports_ssh_failure_and_broker_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_broker_off(*, pool=None):
        return {"enabled": False, "default_ttl_seconds": 900, "listen_mode": "both"}

    async def fake_orphans(**kwargs):
        return [{"instance_id": "env-orphan000001"}]

    monkeypatch.setattr(db_broker, "get_config", fake_broker_off)
    monkeypatch.setattr(db_execution_hosts, "list_orphan_candidates", fake_orphans)

    async def failing_ssh(argv: list[str], timeout: float):
        return 255, "", "Permission denied (publickey).", False

    report = asyncio.run(
        env_doctor.run_env_doctor(
            host_config=_ssh_host_record(),
            persist=False,
            probe_runner=failing_ssh,
        )
    )
    assert report["status"] == "fail"
    by_id = {c["check_id"]: c for c in report["checks"]}
    assert by_id["ssh_connectivity"]["status"] == "fail"
    assert by_id["remote_toolchain"]["status"] == "fail"
    assert by_id["broker_tunnel_e2e"]["status"] == "fail"
    assert by_id["broker_tunnel_e2e"]["details"]["error_code"] == "broker_disabled"
    assert by_id["remote_disk_and_quota"]["status"] == "fail"
    assert by_id["orphan_instance_audit"]["status"] == "warn"
    assert "looper env reap --host devbox-doc" in by_id["orphan_instance_audit"]["fix_hint"]


def test_env_doctor_flags_low_disk_and_secret_in_copy_files(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    (proj_dir / ".env.bad").write_text("OPENAI_API_KEY=sk-proj-secret12345678901234567890123456\n", encoding="utf-8")

    async def fake_broker_on(*, pool=None):
        return {"enabled": True, "default_ttl_seconds": 900, "listen_mode": "both"}

    async def fake_no_orphans(**kwargs):
        return []

    monkeypatch.setattr(credential_broker, "get_global_broker", lambda: None)
    monkeypatch.setattr(db_broker, "get_config", fake_broker_on)
    monkeypatch.setattr(db_execution_hosts, "list_orphan_candidates", fake_no_orphans)

    async def fake_runner(argv: list[str], timeout: float):
        cmd = argv[-1]
        if cmd == "true":
            return 0, "", "", False
        if "git --version" in cmd:
            return 0, "git=git version 2.44.0\npython3=\nnode=\n", "", False
        if "df -Pk" in cmd:
            # 2 GiB free (< 5 GiB warn threshold), 98% inode usage (> 95% fail threshold)
            out = (
                "Filesystem 1024-blocks Used Available Capacity Mounted on\n"
                "/dev/sda1 10000000 8000000 2000000 80% /\n"
                "__INODES__\n"
                "Filesystem Inodes IUsed IFree IUse% Mounted on\n"
                "/dev/sda1 1000000 980000 20000 98% /\n"
            )
            return 0, out, "", False
        return 0, "", "", False

    report = asyncio.run(
        env_doctor.run_env_doctor(
            host_config=_ssh_host_record(),
            project_env={"hooks_enabled": True, "copy_files": [".env.bad"], "hook_timeout_seconds": 60},
            project_work_dir=str(proj_dir),
            persist=False,
            probe_runner=fake_runner,
        )
    )
    assert report["status"] == "fail"
    by_id = {c["check_id"]: c for c in report["checks"]}
    assert by_id["remote_toolchain"]["status"] == "warn"
    assert by_id["remote_disk_and_quota"]["status"] == "fail"
    assert by_id["hooks_and_sandbox_preflight"]["status"] == "fail"
    assert "plaintext secret" in by_id["hooks_and_sandbox_preflight"]["summary"]
