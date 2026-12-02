"""The default-off DSH stdio transport: framing, one process per session, and no change when it is off."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

from looper import ops_config as ops
from looper.agents import proc_tree, serve
from looper.agents.runtimes import ADAPTERS, RuntimeUnsupported
from looper.agents.runtimes import dsh, dsh_runner
from looper.agents.runtimes.dsh_sdk import (
    NotSupportedYet, ProcessFailed, ProcessState, ProtocolViolation, ResourceClass, RoleRefused,
    SessionManager, ShutdownBudget, current, default_ceiling, enable, patch_for_launch,
)
from looper.agents.runtimes.dsh_sdk import manager as sdk_manager
from looper.agents.runtimes.runner.protocol import ErrorCode, ProtocolError

FAKE = Path(__file__).with_name("dsh_sdk_fake_server.py")
_RESIDENT = 250 * 1024 * 1024


def command(mode: str, report: Path | None = None, log: Path | None = None) -> list[str]:
    argv = [sys.executable, str(FAKE), "--mode", mode]
    if report is not None:
        argv.extend(["--report", str(report)])
    if log is not None:
        argv.extend(["--log", str(log)])
    return argv


def manager(tmp_path: Path, *, ceiling: int = 4) -> SessionManager:
    return SessionManager(tmp_path, ceiling=ceiling)


def start(owned: SessionManager, session_id: str, cwd: Path, mode: str, **extra):
    report = extra.pop("report", None)
    log = extra.pop("log", None)
    return owned.start(
        session_id, cwd=cwd, provider="deepseek-official", model="deepseek-flash",
        command=command(mode, report, log), patch=[{"id": "kept"}], **extra,
    )


def test_default_ceiling_follows_free_memory():
    assert default_ceiling(0) == 0
    assert default_ceiling(_RESIDENT - 1) == 0
    assert default_ceiling(_RESIDENT) == 1
    assert default_ceiling(8 * _RESIDENT) == 8
    assert default_ceiling(9 * _RESIDENT) == 8


def test_default_ceiling_falls_open_when_memory_cannot_be_read(monkeypatch):
    def _unread() -> int:
        raise OSError("unread")

    monkeypatch.setattr(sdk_manager, "free_memory_bytes", _unread)
    assert default_ceiling() == 8


def test_default_off_render_and_adapter_stay(tmp_path):
    config = ops.OpsConfig(runtime_root=tmp_path, path=tmp_path / ops.FILE)
    text = ops.render(config)
    block = text.split("[runtimes]\n", 1)[1].split("\n[backup]", 1)[0]
    assert block == '# pi = "runner"\n# dsh = "runner"\n'
    assert 'dsh = "sdk"' not in text
    assert type(ADAPTERS["dsh"]) is dsh.DshRuntime
    assert current() is None


def test_sdk_setting_round_trip_and_pi_rejects_it(tmp_path):
    config = ops.OpsConfig(runtime_root=tmp_path, path=tmp_path / ops.FILE, dsh_runtime="sdk")
    text = ops.render(config)
    assert 'dsh = "sdk"' in text
    assert '# dsh = "runner"' not in text
    assert '# pi = "runner"' in text
    ops.write_private(config.path, text)
    loaded = ops.load(ops.Flags(runtime_root=tmp_path), environ={}, dotenv=tmp_path / "absent")
    assert loaded.dsh_runtime == "sdk"
    ops.write_private(tmp_path / "pi.toml", '[runtimes]\npi = "sdk"\n')
    with pytest.raises(ops.OpsConfigError, match=r"runtimes\.pi"):
        ops.load(ops.Flags(runtime_root=tmp_path, config=tmp_path / "pi.toml"),
                 environ={}, dotenv=tmp_path / "absent")


def test_patch_generator_is_the_cli_one(monkeypatch):
    sentinel = [{"id": "from-cli"}]
    monkeypatch.setattr(dsh, "_launch_patch", lambda launch, cwd: sentinel)
    assert patch_for_launch(object(), "/work") is sentinel


def test_handshake_prompt_and_private_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "synthetic-secret")
    report = tmp_path / "report.json"
    work = tmp_path / "work"
    work.mkdir()
    owned = manager(tmp_path)
    try:
        process = start(owned, "s1", work, "prompt", report=report)
        assert process.state is ProcessState.READY
        assert process.server_info is not None
        assert (process.server_info.name, process.server_info.version) == (
            "deepseek-harness-sdk-runtime", "0.0.1")
        answer = owned.prompt("s1", "hi")
        assert (answer.message_id, answer.text) == ("m1", "pong")
        assert process.state is ProcessState.READY
        body = json.loads(report.read_text(encoding="utf-8"))
        home = tmp_path / "dsh-sdk" / "sessions" / "s1" / "home"
        assert body["home"] == str(home)
        assert Path(body["cwd"]) == work.resolve()
        assert body["has_api_key"] is False
        assert json.loads((tmp_path / "dsh-sdk" / "sessions" / "s1" / "patch.json").read_text()) == [
            {"id": "kept"}]
        assert "stderr-marker" in (tmp_path / "dsh-sdk" / "sessions" / "s1" / "stderr.log").read_text()
        with pytest.raises(NotSupportedYet):
            owned.cancel("s1")
        owned.shutdown("s1", ShutdownBudget(response_s=2, eof_s=1))
        assert process.state is ProcessState.ENDED
    finally:
        owned.close()


def test_stdout_junk_is_protocol_violation(tmp_path):
    owned = manager(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    try:
        with pytest.raises(ProtocolViolation) as caught:
            start(owned, "junk", work, "junk")
        assert caught.value.code == "protocol_violation"
        process = owned.get("junk")
        assert process.state is ProcessState.FAILED
        assert process.proc.poll() is not None
        assert not (tmp_path / proc_tree.RECORDS_DIR / f"{process.pid}.json").exists()
        assert not (tmp_path / "dsh-sdk" / "markers").exists()
    finally:
        owned.close()


def test_crash_mid_turn_fails_and_frees_the_slot(tmp_path):
    owned = manager(tmp_path, ceiling=1)
    work = tmp_path / "work"
    work.mkdir()
    try:
        start(owned, "boom", work, "crash")
        with pytest.raises(ProcessFailed):
            owned.prompt("boom", "hi")
        failed = owned.get("boom")
        assert failed.state is ProcessState.FAILED
        assert failed.proc.poll() is not None
        assert not (tmp_path / proc_tree.RECORDS_DIR / f"{failed.pid}.json").exists()
        again = start(owned, "next", work, "prompt")
        assert again.state is ProcessState.READY
    finally:
        owned.close()


def test_shutdown_order_is_request_then_eof_then_term(tmp_path):
    owned = manager(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    log = tmp_path / "order.log"
    try:
        start(owned, "bye", work, "shutdown", log=log)
        owned.shutdown("bye", ShutdownBudget(response_s=2, eof_s=1))
        assert log.read_text(encoding="utf-8").split() == ["shutdown", "eof"]
        hang_log = tmp_path / "hang.log"
        process = start(owned, "hang", work, "hang", log=hang_log)
        owned.shutdown("hang", ShutdownBudget(response_s=2, eof_s=0.3))
        words = hang_log.read_text(encoding="utf-8").split()
        assert words[:3] == ["shutdown", "eof", "term"]
        assert process.proc.returncode == -9
    finally:
        owned.close()


def test_server_request_has_no_host_handler(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    owned = manager(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    log = tmp_path / "reverse.log"
    try:
        start(owned, "rev", work, "reverse", log=log)
        reply = json.loads(log.read_text(encoding="utf-8").strip())
        assert reply["error"] == {"code": -32601, "message": "Method not found"}
        assert reply["id"] == "host-1"
        assert any(
            "no host handler" in record.message and "approval/request" in record.message
            for record in caplog.records
        )
    finally:
        owned.close()


def test_startup_sweep_reaps_only_the_same_process(tmp_path):
    records = tmp_path / proc_tree.RECORDS_DIR
    records.mkdir(parents=True)
    sleeper = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
    decoy = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
    gone = subprocess.Popen(["/bin/sleep", "0"])
    gone.wait(timeout=2)
    try:
        stamp = proc_tree._start_time(sleeper.pid)
        assert stamp
        _write_record(records, sleeper.pid, stamp, gone.pid)
        _write_record(records, decoy.pid, "not-the-start-stamp", gone.pid)
        owned = manager(tmp_path)
        owned.reap_orphans()
        sleeper.wait(timeout=8)
        assert decoy.poll() is None
        assert list(records.glob("*.json")) == []
    finally:
        for proc in (sleeper, decoy):
            if proc.poll() is None:
                try:
                    os.kill(proc.pid, 15)
                except ProcessLookupError:
                    pass
                proc.wait(timeout=2)


def test_ceiling_is_capacity(tmp_path):
    owned = manager(tmp_path, ceiling=1)
    work = tmp_path / "work"
    work.mkdir()
    try:
        first = start(owned, "one", work, "prompt")
        with pytest.raises(ProtocolError) as caught:
            start(owned, "two", work, "prompt")
        assert caught.value.code == ErrorCode.CAPACITY
        assert str(caught.value).startswith("CAPACITY:")
        assert first.state is ProcessState.READY
        assert first.proc.poll() is None
    finally:
        owned.close()


def test_classes_do_not_share_a_ceiling(tmp_path):
    owned = manager(tmp_path, ceiling=1)
    work = tmp_path / "work"
    work.mkdir()
    try:
        worker = start(owned, "w", work, "prompt")
        resident = start(owned, "r", work, "prompt", resource_class=ResourceClass.RESIDENT)
        assert worker.state is ProcessState.READY
        assert resident.state is ProcessState.READY
        with pytest.raises(ProtocolError) as caught:
            start(owned, "w2", work, "prompt")
        assert caught.value.code == ErrorCode.CAPACITY
        assert worker.proc.poll() is None
        assert resident.proc.poll() is None
    finally:
        owned.close()


def test_idle_resident_is_reclaimed_before_capacity(tmp_path):
    owned = manager(tmp_path, ceiling=1)
    work = tmp_path / "work"
    work.mkdir()
    try:
        first = start(owned, "old", work, "prompt", resource_class=ResourceClass.RESIDENT)
        second = start(owned, "new", work, "prompt", resource_class=ResourceClass.RESIDENT)
        assert first.state is ProcessState.ENDED
        assert first.proc.poll() is not None
        assert second.state is ProcessState.READY
    finally:
        owned.close()


def test_waiting_resident_is_not_reclaimed(tmp_path):
    owned = manager(tmp_path, ceiling=1)
    work = tmp_path / "work"
    work.mkdir()
    try:
        first = start(owned, "busy", work, "prompt", resource_class=ResourceClass.RESIDENT)
        owned.set_waiting("busy", True)
        with pytest.raises(ProtocolError) as caught:
            start(owned, "next", work, "prompt", resource_class=ResourceClass.RESIDENT)
        assert caught.value.code == ErrorCode.CAPACITY
        assert first.state is ProcessState.READY
        assert first.proc.poll() is None
    finally:
        owned.close()


@pytest.mark.parametrize("role", ["manager", "planner", "worker", "reviewer", "explorer", "consult"])
def test_a_real_role_is_refused(tmp_path, role):
    owned = manager(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    try:
        with pytest.raises(RoleRefused, match="sdk transport") as caught:
            start(owned, "s", work, "prompt", role=role)
        assert caught.value.code == "role_refused"
        assert isinstance(caught.value, RuntimeUnsupported)
        assert not (tmp_path / "dsh-sdk" / "sessions" / "s").exists()
    finally:
        owned.close()


def test_enable_refuses_real_roles_until_stop(tmp_path):
    previous = type(ADAPTERS["dsh"])
    owned = enable(tmp_path, ceiling=1)
    try:
        assert current() is owned
        assert type(ADAPTERS["dsh"]).__name__ == "SdkBoundRuntime"
        with pytest.raises(RoleRefused, match="sdk transport") as caught:
            ADAPTERS["dsh"].resident_command("dsh", cwd=tmp_path, prompt_file=tmp_path / "missing",
                                             launch=object())
        assert caught.value.code == "role_refused"
        with pytest.raises(RoleRefused):
            ADAPTERS["dsh"].hosted_run("dsh")
        with pytest.raises(RoleRefused):
            ADAPTERS["dsh"].consult_command("dsh")
    finally:
        owned.close()
    assert current() is None
    assert type(ADAPTERS["dsh"]) is previous


def _write_record(records: Path, pid: int, started: str, server_pid: int) -> None:
    (records / f"{pid}.json").write_text(json.dumps({
        "pid": pid, "started": started, "server_pid": server_pid, "server_started": "not-this-server",
    }) + "\n", encoding="utf-8")


def test_serve_sdk_does_not_start_the_runner(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(dsh_runner, "enable", lambda root: calls.append(("runner", root)) or None)

    async def owned(**kwargs):
        calls.append(("owned", type(ADAPTERS["dsh"]).__name__, current() is not None))
        raise serve.StartupCheckFailed("fixture stop")

    monkeypatch.setattr(serve, "_run_agent_system_owned", owned)
    config = ops.OpsConfig(runtime_root=tmp_path, path=tmp_path / ops.FILE, pi_runtime="cli", dsh_runtime="sdk")
    with pytest.raises(serve.StartupCheckFailed, match="fixture stop"):
        import asyncio
        asyncio.run(serve._run_agent_system(ops=config, runtime_root=tmp_path, work_dir=tmp_path))
    assert calls == [("owned", "SdkBoundRuntime", True)]
    assert current() is None
    assert type(ADAPTERS["dsh"]) is dsh.DshRuntime


@pytest.mark.skipif(os.environ.get("LOOPER_DSH_SDK_SMOKE") != "1", reason="opt-in real dsh smoke")
def test_real_dsh_smoke(tmp_path):
    url = os.environ.get("LOOPER_DSH_SDK_FAKE_URL")
    if not url or subprocess.call(["dsh", "--version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) != 0:
        pytest.skip("real dsh smoke needs dsh and a fake endpoint URL")
    owned = manager(tmp_path, ceiling=1)
    work = tmp_path / "work"
    work.mkdir()
    try:
        owned.start(
            "smoke", cwd=work, provider="deepseek-official", model="deepseek-flash", effort="high",
            patch=[{"id": "llm-deepseek", "config": {"baseURL": url, "apiKeyEnv": "DEEPSEEK_API_KEY",
                                                     "models": [{"id": "deepseek-flash"}]}}],
            env={"DEEPSEEK_API_KEY": "synthetic-key"}, initialize_timeout=20,
        )
        answer = owned.prompt("smoke", "hi", timeout=30)
        assert answer.text
    finally:
        owned.close()
