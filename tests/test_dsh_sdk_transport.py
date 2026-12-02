"""The default-off DSH stdio transport: framing, one process per session, and no change when it is off."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from looper import ops_config as ops
from looper.agents import serve
from looper.agents.runtimes import ADAPTERS, RuntimeUnsupported
from looper.agents.runtimes import dsh, dsh_runner
from looper.agents.runtimes.dsh_sdk import (
    CeilingExceeded, NotSupportedYet, ProcessFailed, ProcessState, ProtocolViolation, SessionManager,
    ShutdownBudget, current, default_ceiling, enable, patch_for_launch,
)
from looper.agents.runtimes.dsh_sdk import manager as sdk_manager
from looper.agents.runtimes.dsh_sdk.process import process_started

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
        owned.shutdown("s1", ShutdownBudget(response_s=2, eof_s=1, term_s=0.5))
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
        assert not (tmp_path / "dsh-sdk" / "markers" / "junk.json").exists()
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
        assert not (tmp_path / "dsh-sdk" / "markers" / "boom.json").exists()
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
        owned.shutdown("bye", ShutdownBudget(response_s=2, eof_s=1, term_s=0.5))
        assert log.read_text(encoding="utf-8").split() == ["shutdown", "eof"]
        hang_log = tmp_path / "hang.log"
        process = start(owned, "hang", work, "hang", log=hang_log)
        owned.shutdown("hang", ShutdownBudget(response_s=2, eof_s=0.3, term_s=0.3))
        words = hang_log.read_text(encoding="utf-8").split()
        assert words[:3] == ["shutdown", "eof", "term"]
        assert process.proc.returncode == -9
    finally:
        owned.close()


def test_server_request_is_not_supported_yet(tmp_path):
    owned = manager(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    log = tmp_path / "reverse.log"
    try:
        start(owned, "rev", work, "reverse", log=log)
        reply = json.loads(log.read_text(encoding="utf-8").strip())
        assert reply["error"]["data"]["type"] == "not_supported_yet"
        assert reply["error"]["message"] == "not supported yet"
        assert reply["id"] == "host-1"
    finally:
        owned.close()


def test_orphan_marker_reaps_only_the_same_process(tmp_path):
    owned = manager(tmp_path)
    markers = tmp_path / "dsh-sdk" / "markers"
    markers.mkdir(parents=True)
    sleeper = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
    decoy = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
    try:
        stamp = process_started(sleeper.pid)
        assert stamp
        (markers / "stale.json").write_text(json.dumps({
            "pid": decoy.pid, "pgid": decoy.pid, "started": "not-the-start-stamp", "session_id": "stale",
        }), encoding="utf-8")
        (markers / "live.json").write_text(json.dumps({
            "pid": sleeper.pid, "pgid": sleeper.pid, "started": stamp, "session_id": "live",
        }), encoding="utf-8")
        reaped = owned.reap_orphans()
        sleeper.wait(timeout=2)
        assert decoy.poll() is None
        assert reaped == ("live.json",)
        assert list(markers.glob("*.json")) == []
    finally:
        for proc in (sleeper, decoy):
            if proc.poll() is None:
                try:
                    os.kill(proc.pid, 15)
                except ProcessLookupError:
                    pass
                proc.wait(timeout=2)


def test_ceiling_is_enforced(tmp_path):
    owned = manager(tmp_path, ceiling=1)
    work = tmp_path / "work"
    work.mkdir()
    try:
        first = start(owned, "one", work, "prompt")
        with pytest.raises(CeilingExceeded) as caught:
            start(owned, "two", work, "prompt")
        assert caught.value.code == "ceiling_exceeded"
        assert first.state is ProcessState.READY
        assert first.proc.poll() is None
    finally:
        owned.close()


def test_enable_refuses_cli_launches_until_stop(tmp_path):
    previous = type(ADAPTERS["dsh"])
    owned = enable(tmp_path, ceiling=1)
    try:
        assert current() is owned
        assert type(ADAPTERS["dsh"]).__name__ == "SdkBoundRuntime"
        with pytest.raises(RuntimeUnsupported, match="sdk transport"):
            ADAPTERS["dsh"].resident_command("dsh", cwd=tmp_path, prompt_file=tmp_path / "missing",
                                             launch=object())
    finally:
        owned.close()
    assert current() is None
    assert type(ADAPTERS["dsh"]) is previous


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
