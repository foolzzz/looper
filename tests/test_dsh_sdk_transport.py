"""The default-off DSH stdio transport: framing, one process per session, and no change when it is off."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from looper import ops_config as ops
from looper.agents import proc_tree, serve
from looper.agents.runtimes import ADAPTERS, RuntimeUnsupported
from looper.agents.runtimes import dsh, dsh_runner
from looper.agents.runtimes.dsh_sdk import (
    NodeLaunchRefused,
    NotSupportedYet,
    ProcessFailed,
    ProcessState,
    ProtocolViolation,
    ResourceClass,
    RoleRefused,
    SdkCapability,
    SessionManager,
    ShutdownBudget,
    capability,
    current,
    default_ceiling,
    enable,
    patch_for_launch,
    set_capability,
)
from looper.agents.runtimes.dsh_sdk import manager as sdk_manager
from looper.agents.runtimes.dsh_sdk import protocol as sdk_protocol
from looper.agents.runtimes.runner.protocol import ErrorCode, ProtocolError

FAKE = Path(__file__).with_name("dsh_sdk_fake_server.py")
_HEAP = sdk_manager.HEAP_CAP_BYTES


def command(
    mode: str,
    report: Path | None = None,
    log: Path | None = None,
    marker: Path | None = None,
    reverse_method: str | None = None,
) -> list[str]:
    argv = [sys.executable, str(FAKE), "--mode", mode]
    if reverse_method is not None:
        argv.extend(["--reverse-method", reverse_method])
    if report is not None:
        argv.extend(["--report", str(report)])
    if log is not None:
        argv.extend(["--log", str(log)])
    if marker is not None:
        argv.extend(["--marker", str(marker)])
    return argv


def manager(tmp_path: Path, *, ceiling: int = 4) -> SessionManager:
    return SessionManager(tmp_path, ceiling=ceiling)


def start(owned: SessionManager, session_id: str, cwd: Path, mode: str, **extra):
    report = extra.pop("report", None)
    log = extra.pop("log", None)
    marker = extra.pop("marker", None)
    reverse_method = extra.pop("reverse_method", None)
    return owned.start(
        session_id,
        cwd=cwd,
        provider="deepseek-official",
        model="deepseek-flash",
        command=command(mode, report, log, marker, reverse_method),
        patch=[{"id": "kept"}],
        **extra,
    )


def test_default_ceiling_follows_free_memory():
    assert default_ceiling(0) == 0
    assert default_ceiling(_HEAP - 1) == 0
    assert default_ceiling(_HEAP) == 1
    assert default_ceiling(8 * _HEAP) == 8
    assert default_ceiling(9 * _HEAP) == 8


def test_default_ceiling_uses_measured_rss_not_a_fixed_resident_size():
    measured = 400 * 1024 * 1024
    assert default_ceiling(measured - 1, cost_bytes=measured) == 0
    assert default_ceiling(measured, cost_bytes=measured) == 1
    assert default_ceiling(2 * measured, cost_bytes=measured) == 2
    # 250 MB of free memory does not buy a process whose tree measured 400 MB.
    assert default_ceiling(250 * 1024 * 1024, cost_bytes=measured) == 0


def test_macos_available_memory_is_free_plus_inactive_plus_speculative():
    text = "\n".join(
        [
            "Mach Virtual Memory Statistics: (page size of 16384 bytes)",
            "Pages free:                                10.",
            "Pages active:                               99.",
            "Pages inactive:                             30.",
            "Pages speculative:                          40.",
            "Pages wired down:                           50.",
        ]
    )
    assert sdk_manager._macos_available_bytes(text, 4096) == 80 * 4096


def test_linux_available_memory_is_memavailable():
    assert (
        sdk_manager._linux_available_bytes("MemTotal: 1000 kB\nMemAvailable: 2048 kB\n")
        == 2048 * 1024
    )


def test_free_memory_subtracts_the_reserve(monkeypatch):
    monkeypatch.setattr(
        sdk_manager,
        "_gross_available_bytes",
        lambda: sdk_manager.MEMORY_RESERVE_BYTES + 10,
    )
    assert sdk_manager.free_memory_bytes() == 10
    monkeypatch.setattr(sdk_manager, "_gross_available_bytes", lambda: 100)
    assert sdk_manager.free_memory_bytes() == 0


def test_tree_rss_bytes_reads_a_live_process():
    child = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)
    try:
        assert proc_tree.tree_rss_bytes(child.pid) > 0
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=2)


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
    config = ops.OpsConfig(
        runtime_root=tmp_path, path=tmp_path / ops.FILE, dsh_runtime="sdk"
    )
    text = ops.render(config)
    assert 'dsh = "sdk"' in text
    assert '# dsh = "runner"' not in text
    assert '# pi = "runner"' in text
    ops.write_private(config.path, text)
    loaded = ops.load(
        ops.Flags(runtime_root=tmp_path), environ={}, dotenv=tmp_path / "absent"
    )
    assert loaded.dsh_runtime == "sdk"
    ops.write_private(tmp_path / "pi.toml", '[runtimes]\npi = "sdk"\n')
    with pytest.raises(ops.OpsConfigError, match=r"runtimes\.pi"):
        ops.load(
            ops.Flags(runtime_root=tmp_path, config=tmp_path / "pi.toml"),
            environ={},
            dotenv=tmp_path / "absent",
        )


def test_patch_generator_is_the_cli_one(monkeypatch):
    sentinel = [{"id": "from-cli"}]
    monkeypatch.setattr(dsh, "_launch_patch", lambda launch, cwd: sentinel)
    assert patch_for_launch(object(), "/work") is sentinel


def test_handshake_prompt_and_private_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "synthetic-secret")
    monkeypatch.setenv("NODE_OPTIONS", "--require=/tmp/not-this.js")
    report = tmp_path / "report.json"
    work = tmp_path / "work"
    work.mkdir()
    owned = manager(tmp_path)
    try:
        process = start(
            owned,
            "s1",
            work,
            "prompt",
            report=report,
            env={"NODE_OPTIONS": "--require=/tmp/not-this.js"},
        )
        assert process.state is ProcessState.READY
        assert process.server_info is not None
        assert (process.server_info.name, process.server_info.version) == (
            "deepseek-harness-sdk-runtime",
            "0.0.1",
        )
        answer = owned.prompt("s1", "hi")
        assert (answer.message_id, answer.text) == ("m1", "pong")
        assert process.state is ProcessState.READY
        body = json.loads(report.read_text(encoding="utf-8"))
        home = tmp_path / "dsh-sdk" / "sessions" / "s1" / "home"
        assert body["home"] == str(home)
        assert Path(body["cwd"]) == work.resolve()
        assert body["has_api_key"] is False
        assert body["node_options"] is None
        assert json.loads(
            (tmp_path / "dsh-sdk" / "sessions" / "s1" / "patch.json").read_text()
        ) == [{"id": "kept"}]
        assert (
            "stderr-marker"
            in (tmp_path / "dsh-sdk" / "sessions" / "s1" / "stderr.log").read_text()
        )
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
        assert reply["error"]["code"] == -32601
        assert reply["id"] == "host-1"
        assert any("request refused" in record.message and "approval/request" in record.message
                   for record in caplog.records)
    finally:
        owned.close()


def test_a_server_request_method_is_escaped_and_bounded_in_the_log(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    owned = manager(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    log = tmp_path / "reverse.log"
    hostile = "x\x1b[31m\nforged log line " + "y" * 500
    try:
        start(owned, "rev", work, "reverse", log=log, reverse_method=hostile)
        assert json.loads(log.read_text(encoding="utf-8").strip())["error"]["code"] == -32601
        logged = [record.message for record in caplog.records if "request refused" in record.message]
        assert logged and all("\n" not in line and "\x1b" not in line and len(line) < 200 for line in logged)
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
        resident = start(
            owned, "r", work, "prompt", resource_class=ResourceClass.RESIDENT
        )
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
        first = start(
            owned, "old", work, "prompt", resource_class=ResourceClass.RESIDENT
        )
        second = start(
            owned, "new", work, "prompt", resource_class=ResourceClass.RESIDENT
        )
        assert first.state is ProcessState.ENDED
        assert first.proc.poll() is not None
        assert second.state is ProcessState.READY
    finally:
        owned.close()


def test_memory_shortfall_refuses_a_worker_without_stopping_a_resident(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(sdk_manager, "free_memory_bytes", lambda: _HEAP)
    monkeypatch.setattr(proc_tree, "tree_rss_bytes", lambda pid: _HEAP + 1)
    owned = manager(tmp_path, ceiling=4)
    work = tmp_path / "work"
    work.mkdir()
    try:
        resident = start(
            owned, "r", work, "prompt", resource_class=ResourceClass.RESIDENT
        )
        with pytest.raises(ProtocolError) as caught:
            start(owned, "w", work, "prompt")
        assert caught.value.code == ErrorCode.CAPACITY
        assert str(caught.value).startswith("CAPACITY:")
        assert "available memory" in str(caught.value)
        assert resident.state is ProcessState.READY
        assert resident.proc.poll() is None
    finally:
        owned.close()


def test_memory_shortfall_reclaims_an_idle_resident(tmp_path, monkeypatch):
    monkeypatch.setattr(sdk_manager, "free_memory_bytes", lambda: _HEAP)
    monkeypatch.setattr(proc_tree, "tree_rss_bytes", lambda pid: _HEAP + 1)
    owned = manager(tmp_path, ceiling=4)
    work = tmp_path / "work"
    work.mkdir()
    try:
        first = start(
            owned, "old", work, "prompt", resource_class=ResourceClass.RESIDENT
        )
        # The running tree's RSS is larger than available memory, so the next resident
        # does not fit until that tree is gone. After it stops, nothing is measured and
        # the cost is the heap cap, which equals available memory, so the new resident fits.
        second = start(
            owned, "new", work, "prompt", resource_class=ResourceClass.RESIDENT
        )
        assert first.state is ProcessState.ENDED
        assert first.proc.poll() is not None
        assert second.state is ProcessState.READY
    finally:
        owned.close()


def test_memory_fits_budgets_one_new_process_from_a_fixed_rss_sample(
    tmp_path, monkeypatch
):
    """Available memory already excludes running trees. One more process costs the largest sample once."""
    owned = manager(tmp_path)
    samples = {"value": [400, 300]}
    free = {"value": 1000}
    monkeypatch.setattr(owned, "_rss_samples", lambda: list(samples["value"]))
    monkeypatch.setattr(sdk_manager, "free_memory_bytes", lambda: free["value"])
    assert owned._memory_fits() is True
    samples["value"] = [400]
    free["value"] = 400
    assert owned._memory_fits() is True
    free["value"] = 399
    assert owned._memory_fits() is False
    samples["value"] = []
    free["value"] = _HEAP
    assert owned._memory_fits() is True
    free["value"] = _HEAP - 1
    assert owned._memory_fits() is False


def test_resident_in_a_turn_is_not_reclaimed(tmp_path):
    owned = manager(tmp_path, ceiling=1)
    work = tmp_path / "work"
    work.mkdir()
    thread: threading.Thread | None = None
    try:
        first = start(
            owned, "busy", work, "busy", resource_class=ResourceClass.RESIDENT
        )
        box: dict[str, BaseException] = {}

        def run() -> None:
            try:
                owned.prompt("busy", "hi", timeout=30)
            except Exception as exc:
                box["error"] = exc

        thread = threading.Thread(target=run)
        thread.start()
        deadline = time.monotonic() + 5
        while first.state is not ProcessState.RUNNING and time.monotonic() < deadline:
            time.sleep(0.01)
        assert first.state is ProcessState.RUNNING
        with pytest.raises(ProtocolError) as caught:
            start(owned, "next", work, "prompt", resource_class=ResourceClass.RESIDENT)
        assert caught.value.code == ErrorCode.CAPACITY
        assert first.state is ProcessState.RUNNING
        assert first.proc.poll() is None
    finally:
        owned.close()
        if thread is not None:
            thread.join(timeout=5)


def test_turn_is_claimed_under_the_pool_lock(tmp_path, monkeypatch):
    owned = manager(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    try:
        process = start(owned, "s", work, "prompt")
        seen: dict[str, bool] = {}
        original = process.claim_turn

        def wrapped() -> None:
            seen["locked"] = owned._lock.locked()
            original()

        monkeypatch.setattr(process, "claim_turn", wrapped)
        owned.prompt("s", "hi")
        assert seen["locked"] is True
        assert process.state is ProcessState.READY
    finally:
        owned.close()


def test_heap_cap_is_on_the_node_command_not_in_the_environment(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    real = tmp_path / "lib" / "dsh.js"
    real.parent.mkdir()
    real.write_text("#!/usr/bin/env node\n", encoding="utf-8")
    real.chmod(0o755)
    (bin_dir / "dsh").symlink_to(real)
    node = bin_dir / "node"
    node.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    node.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("NODE_OPTIONS", "--require=/tmp/not-this.js")
    patch = tmp_path / "patch.json"
    argv = sdk_manager.sdk_command("dsh", patch)
    assert argv == [
        str(node),
        sdk_manager.node_heap_option(),
        str(real.resolve()),
        "--profile",
        "sdk",
        "--patch",
        str(patch),
    ]
    env = sdk_manager.session_environment(
        tmp_path / "home", {"NODE_OPTIONS": "--max-old-space-size=999"}
    )
    assert "NODE_OPTIONS" not in env
    assert sdk_manager.node_heap_option() not in env.values()


def test_a_dsh_bin_that_is_not_a_node_script_is_refused(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "dsh"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    script.chmod(0o755)
    node = bin_dir / "node"
    node.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    node.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    owned = manager(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    try:
        with pytest.raises(NodeLaunchRefused) as caught:
            owned.start(
                "s", cwd=work, provider="deepseek-official", model="deepseek-flash"
            )
        assert caught.value.code == "node_launch_refused"
        with pytest.raises(ProcessFailed):
            owned.get("s")
    finally:
        owned.close()


def test_missing_node_on_the_service_path_is_refused(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "dsh"
    script.write_text("#!/usr/bin/env node\n", encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    with pytest.raises(NodeLaunchRefused, match="node is not on the service PATH"):
        sdk_manager.sdk_command("dsh", tmp_path / "patch.json")


def test_waiting_resident_is_not_reclaimed(tmp_path):
    owned = manager(tmp_path, ceiling=1)
    work = tmp_path / "work"
    work.mkdir()
    try:
        first = start(
            owned, "busy", work, "prompt", resource_class=ResourceClass.RESIDENT
        )
        owned.set_waiting("busy", True)
        with pytest.raises(ProtocolError) as caught:
            start(owned, "next", work, "prompt", resource_class=ResourceClass.RESIDENT)
        assert caught.value.code == ErrorCode.CAPACITY
        assert first.state is ProcessState.READY
        assert first.proc.poll() is None
    finally:
        owned.close()


@pytest.mark.parametrize(
    "role", ["manager", "planner", "worker", "reviewer", "explorer", "consult"]
)
def test_a_real_role_is_refused(tmp_path, role):
    previous = set_capability(SdkCapability(composition_ready=False))
    owned = manager(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    try:
        assert capability().composition_ready is False
        with pytest.raises(RoleRefused, match="sdk transport") as caught:
            start(owned, "s", work, "prompt", role=role)
        assert caught.value.code == "role_refused"
        assert isinstance(caught.value, RuntimeUnsupported)
        assert not (tmp_path / "dsh-sdk" / "sessions" / "s").exists()
    finally:
        owned.close()
        set_capability(previous)


def test_composition_flag_allows_a_real_role(tmp_path):
    previous = set_capability(SdkCapability(composition_ready=True))
    owned = manager(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    try:
        assert capability().composition_ready is True
        process = start(owned, "s", work, "prompt", role="worker")
        assert process.state is ProcessState.READY
    finally:
        owned.close()
        set_capability(previous)


def test_enable_refuses_real_roles_until_stop(tmp_path):
    previous = type(ADAPTERS["dsh"])
    owned = enable(tmp_path, ceiling=1)
    try:
        assert current() is owned
        assert type(ADAPTERS["dsh"]).__name__ == "SdkBoundRuntime"
        with pytest.raises(RoleRefused, match="sdk transport") as caught:
            ADAPTERS["dsh"].resident_command(
                "dsh", cwd=tmp_path, prompt_file=tmp_path / "missing", launch=object()
            )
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
    (records / f"{pid}.json").write_text(
        json.dumps(
            {
                "pid": pid,
                "started": started,
                "server_pid": server_pid,
                "server_started": "not-this-server",
            }
        )
        + "\n",
        encoding="utf-8",
    )


def test_serve_sdk_does_not_start_the_runner(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(
        dsh_runner, "enable", lambda root: calls.append(("runner", root)) or None
    )

    async def owned(**kwargs):
        calls.append(("owned", type(ADAPTERS["dsh"]).__name__, current() is not None))
        raise serve.StartupCheckFailed("fixture stop")

    monkeypatch.setattr(serve, "_run_agent_system_owned", owned)
    config = ops.OpsConfig(
        runtime_root=tmp_path,
        path=tmp_path / ops.FILE,
        pi_runtime="cli",
        dsh_runtime="sdk",
    )
    with pytest.raises(serve.StartupCheckFailed, match="fixture stop"):
        import asyncio

        asyncio.run(
            serve._run_agent_system(
                ops=config, runtime_root=tmp_path, work_dir=tmp_path
            )
        )
    assert calls == [("owned", "SdkBoundRuntime", True)]
    assert current() is None
    assert type(ADAPTERS["dsh"]) is dsh.DshRuntime


@pytest.mark.skipif(
    os.environ.get("LOOPER_DSH_SDK_SMOKE") != "1", reason="opt-in real dsh smoke"
)
def test_real_dsh_smoke(tmp_path):
    url = os.environ.get("LOOPER_DSH_SDK_FAKE_URL")
    if (
        not url
        or subprocess.call(
            ["dsh", "--version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        != 0
    ):
        pytest.skip("real dsh smoke needs dsh and a fake endpoint URL")
    owned = manager(tmp_path, ceiling=1)
    work = tmp_path / "work"
    work.mkdir()
    try:
        process = owned.start(
            "smoke",
            cwd=work,
            provider="deepseek-official",
            model="deepseek-flash",
            effort="high",
            patch=[
                {
                    "id": "llm-deepseek",
                    "config": {
                        "baseURL": url,
                        "apiKeyEnv": "DEEPSEEK_API_KEY",
                        "models": [{"id": "deepseek-flash"}],
                    },
                }
            ],
            env={"DEEPSEEK_API_KEY": "synthetic-key"},
            initialize_timeout=20,
        )
        assert process.argv[1] == sdk_manager.node_heap_option()
        command_line = subprocess.check_output(
            ["ps", "-p", str(process.pid), "-o", "command="],
            text=True,
        )
        assert sdk_manager.node_heap_option() in command_line
        answer = owned.prompt("smoke", "hi", timeout=30)
        assert answer.text
    finally:
        owned.close()


def _same_start(pid: int, started: str | None) -> bool:
    if not started:
        return False
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return proc_tree._start_time(pid) == started


def test_recorded_dsh_frame_yields_the_answer_text():
    frames = json.loads(
        (
            Path(__file__).parent / "fixtures" / "dsh_sdk_0_2_2_rc_5_frames.json"
        ).read_text(encoding="utf-8")
    )
    texts = []
    assistant = None
    for frame in frames:
        params = frame.get("params")
        event = params.get("event") if isinstance(params, dict) else None
        texts.append(sdk_protocol.assistant_text(event))
        if isinstance(event, dict) and event.get("type") == "assistant/message":
            assistant = event
    assert assistant is not None
    assert "message" not in assistant
    assert "".join(texts) == "pong"


def test_stop_ends_a_setsid_grandchild_after_the_process_exits(tmp_path):
    marker = tmp_path / "grandchild.txt"
    owned = manager(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    pids: list[int] = []
    started: dict[int, str] = {}
    try:
        start(owned, "orphan", work, "orphan", marker=marker)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not marker.exists():
            time.sleep(0.02)
        assert marker.exists()
        pids = [
            int(line) for line in marker.read_text(encoding="utf-8").split() if line
        ]
        assert pids
        for pid in pids:
            stamp = proc_tree._start_time(pid)
            assert stamp
            started[pid] = stamp
            assert _same_start(pid, stamp)
        owned.shutdown("orphan", ShutdownBudget(response_s=2, eof_s=1))
        assert not _same_start(pids[0], started[pids[0]])
    finally:
        owned.close()
        for pid in pids:
            if _same_start(pid, started.get(pid)):
                os.kill(pid, 9)


@pytest.mark.skipif(
    os.environ.get("LOOPER_DSH_SDK_SMOKE") != "1", reason="opt-in real dsh smoke"
)
def test_real_dsh_stop_ends_a_setsid_grandchild(tmp_path):
    if (
        subprocess.call(
            ["dsh", "--version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        != 0
    ):
        pytest.skip("real dsh smoke needs dsh")
    from dsh_installed_stand_in import MessagesServer, tool
    from looper.agents.runtimes import dsh_sdk_composition as composition

    work = tmp_path / "work"
    work.mkdir()
    marker = work / "grandchild.txt"
    command_text = (
        'perl -e \'use POSIX; setsid(); exec "/bin/sleep", "311"\' & '
        f"echo $! > {marker}; /bin/sleep 300"
    )
    grandchild = None
    started = None
    box: dict = {}
    with MessagesServer(
        [
            [tool("bash", {"command": command_text, "description": "probe"})],
            ["done"],
            ["done"],
        ]
    ) as server:
        assert ":8767" not in server.url
        session_env = sdk_manager.session_environment(
            tmp_path / "home", {"DEEPSEEK_API_KEY": "synthetic-key"}
        )
        rows = composition.sdk_patch(
            role="worker",
            route="deepseek-official",
            model="deepseek-flash",
            base_url=server.url,
            workspace=work,
            shell_env=composition.shell_environment_names(session_env),
        )
        owned = manager(tmp_path, ceiling=1)

        def run() -> None:
            try:
                box["answer"] = owned.prompt("live", "go", timeout=90)
            except Exception as exc:
                box["error"] = exc

        thread = threading.Thread(target=run)
        started_thread = False
        try:
            owned.start(
                "live",
                cwd=work,
                provider="deepseek-official",
                model="deepseek-flash",
                effort="high",
                patch=rows,
                env={"DEEPSEEK_API_KEY": "synthetic-key"},
                initialize_timeout=40,
            )
            thread.start()
            started_thread = True
            deadline = time.monotonic() + 40
            while time.monotonic() < deadline and not marker.exists():
                time.sleep(0.05)
            assert marker.exists(), box
            grandchild = int(marker.read_text(encoding="utf-8").split()[0])
            started = proc_tree._start_time(grandchild)
            assert started and _same_start(grandchild, started)
            owned.shutdown("live", ShutdownBudget(response_s=5, eof_s=2))
            assert not _same_start(grandchild, started)
        finally:
            if started_thread:
                thread.join(timeout=5)
            owned.close()
            if grandchild is not None and _same_start(grandchild, started):
                os.kill(grandchild, 9)
