"""Parallel Node runner startup, concurrent settings loads, and off-loop startup sweeps."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper import db, ops_config
from looper.agents import (
    acceptance_runner,
    admission,
    chat_settings,
    git_confinement,
    host_admission,
    kept_dirs,
    lanes_settings,
    persona,
    proc_tree,
    profile_registry,
    scheduler_settings,
    serve,
    session_tools_settings,
    step_workspaces,
    task_conversations_settings,
    task_workspaces,
    waits,
)
from looper.agents.channels import down_alert_settings
from looper.agents.runtimes import ADAPTERS, dsh_runner, pi_runner
from looper.agents.runtimes.dsh import DshRuntime
from looper.agents.runtimes.pi import PiRuntime
from looper.agents.runtimes.runner import node_probe


def test_parallel_runner_enable_deduplicates_node_probe_and_records_startup_step(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setitem(ADAPTERS, "pi", PiRuntime())
    monkeypatch.setitem(ADAPTERS, "dsh", DshRuntime())
    loop_thread = threading.get_ident()
    probe_calls: list[tuple[list[str], int]] = []
    enable_threads: list[int] = []
    barrier = threading.Barrier(2, timeout=2.0)

    def fake_which(name: str) -> str | None:
        return {"node": "/fake/node", "pi": "/fake/pi", "dsh": "/fake/dsh"}.get(name)

    def fake_run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
        probe_calls.append((list(cmd), threading.get_ident()))
        return subprocess.CompletedProcess(cmd, 0, stdout="v22.19.0\n")

    def fake_supervisor(root: Path, commands: dict[str, list[str]], **kwargs):
        enable_threads.append(threading.get_ident())
        # Proves Pi and DSH enable_async actually execute concurrently in worker threads.
        barrier.wait()
        return SimpleNamespace(kind=next(iter(commands)), stop=AsyncMock())

    monkeypatch.setattr(node_probe.shutil, "which", fake_which)
    monkeypatch.setattr(node_probe.subprocess, "run", fake_run)
    monkeypatch.setattr(pi_runner, "configured_executable", AsyncMock(return_value="pi"))
    monkeypatch.setattr(pi_runner, "RunnerSupervisor", fake_supervisor)
    monkeypatch.setattr(dsh_runner, "RunnerSupervisor", fake_supervisor)

    observed: dict[str, object] = {}

    async def fake_owned(**kwargs) -> None:
        observed["runner_supervisors"] = kwargs.get("runner_supervisors")
        observed["runner_setup_seconds"] = kwargs.get("runner_setup_seconds")

    monkeypatch.setattr(serve, "_run_agent_system_owned", fake_owned)
    monkeypatch.setattr(db, "close_pool", AsyncMock())

    config = ops_config.OpsConfig(
        runtime_root=tmp_path,
        path=tmp_path / ops_config.FILE,
        pi_runtime="runner",
        dsh_runtime="runner",
    )
    asyncio.run(serve._run_agent_system(ops=config, runtime_root=tmp_path, work_dir=tmp_path))

    # node --version ran exactly ONCE off the event loop, not twice sequentially.
    assert len(probe_calls) == 1
    assert probe_calls[0][0] == ["/fake/node", "--version"]
    assert probe_calls[0][1] != loop_thread
    assert len(enable_threads) == 2
    assert all(tid != loop_thread for tid in enable_threads)
    supervisors = observed["runner_supervisors"]
    assert isinstance(supervisors, tuple) and [s.kind for s in supervisors] == ["pi", "dsh"]
    assert isinstance(observed["runner_setup_seconds"], float) and observed["runner_setup_seconds"] >= 0.0


def test_watched_startup_records_runner_supervisors_in_startup_steps(tmp_path: Path, monkeypatch) -> None:
    captured: list[serve._StartupSteps] = []
    real_steps = serve._StartupSteps

    def capture_steps(started_at: float) -> serve._StartupSteps:
        steps = real_steps(started_at)
        captured.append(steps)
        return steps

    monkeypatch.setattr(serve, "_StartupSteps", capture_steps)
    monkeypatch.setattr(
        serve.self_check,
        "check_database",
        AsyncMock(return_value=serve.self_check.Check("database", "Database", "fail", "bad config")),
    )
    ops = ops_config.OpsConfig(runtime_root=tmp_path, path=tmp_path / ops_config.FILE, port=0)

    with pytest.raises(serve.StartupCheckFailed):
        asyncio.run(
            serve._run_agent_system_owned(
                ops=ops, runtime_root=tmp_path, work_dir=tmp_path, runner_setup_seconds=0.25,
            )
        )

    assert len(captured) == 1
    steps = captured[0].steps
    assert list(steps)[:2] == ["imports", "runner_supervisors"]
    assert steps["runner_supervisors"] == pytest.approx(0.25)
    assert steps["imports"] >= 0.0


def test_enable_async_reuses_supplied_node_probe_without_spawning_node(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setitem(ADAPTERS, "pi", PiRuntime())
    monkeypatch.setitem(ADAPTERS, "dsh", DshRuntime())
    monkeypatch.setattr(pi_runner.shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(dsh_runner.shutil, "which", lambda name: f"/fake/{name}")

    def forbidden(*args, **kwargs):
        raise AssertionError("subprocess.run must not be called when node_probe is supplied")

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(pi_runner, "RunnerSupervisor", lambda *a, **kw: SimpleNamespace(name="pi"))
    monkeypatch.setattr(dsh_runner, "RunnerSupervisor", lambda *a, **kw: SimpleNamespace(name="dsh"))

    probe = node_probe.NodeProbe(status=node_probe.NodeProbeStatus.OK, path="/fake/node", raw_version="v22.19.0")

    async def run():
        return await asyncio.gather(
            pi_runner.enable_async(tmp_path, "pi", node_probe=probe),
            dsh_runner.enable_async(tmp_path, node_probe=probe),
        )

    pi_sup, dsh_sup = asyncio.run(run())
    assert pi_sup is not None and dsh_sup is not None


@pytest.mark.parametrize(
    "which_result,run_outcome,expected_status",
    [
        (None, None, node_probe.NodeProbeStatus.MISSING),
        ("/node", "v22.18.9", node_probe.NodeProbeStatus.TOO_OLD),
        ("/node", "v23.5.0", node_probe.NodeProbeStatus.UNSUPPORTED_23),
        ("/node", "timeout", node_probe.NodeProbeStatus.TIMED_OUT),
        ("/node", "oserror", node_probe.NodeProbeStatus.ERROR),
        ("/node", "v22.19.0", node_probe.NodeProbeStatus.OK),
    ],
)
def test_node_probe_returns_typed_status(which_result, run_outcome, expected_status) -> None:
    def fake_run(cmd, **kwargs):
        if run_outcome == "timeout":
            raise subprocess.TimeoutExpired(cmd, 2)
        if run_outcome == "oserror":
            raise OSError("cannot execute node")
        return subprocess.CompletedProcess(cmd, 0, stdout=run_outcome)

    result = node_probe.probe_node(which=lambda _: which_result, run=fake_run)
    assert result.status is expected_status


@pytest.mark.parametrize("failure_mode", ["pi_fails_dsh_sdk_succeeds", "dsh_sdk_fails_after_supervisors"])
def test_runner_startup_partial_failure_settles_siblings_and_stops_created_owners(
    tmp_path: Path, monkeypatch, failure_mode: str,
) -> None:
    from looper.agents.runtimes import dsh_sdk

    events: list[str] = []

    async def stop_item(name: str) -> None:
        events.append(f"stop:{name}")

    pi_sup = SimpleNamespace(stop=lambda: stop_item("pi"))
    dsh_sup = SimpleNamespace(stop=lambda: stop_item("dsh"))
    sdk_mgr = SimpleNamespace(stop=lambda: stop_item("sdk"))

    async def fake_pi_enable(root: Path, executable: str = "pi", *, node_probe=None):
        if failure_mode == "pi_fails_dsh_sdk_succeeds":
            raise RuntimeError("pi enable exploded")
        await asyncio.sleep(0.02)
        events.append("pi:ready")
        return pi_sup

    async def fake_dsh_enable(root: Path, *, node_probe=None):
        await asyncio.sleep(0.02)
        events.append("dsh:ready")
        return dsh_sup

    def fake_dsh_sdk_enable(root: Path, *, worker: bool = False):
        if failure_mode == "dsh_sdk_fails_after_supervisors":
            raise RuntimeError("dsh_sdk enable exploded")
        events.append("sdk:ready")
        return sdk_mgr

    monkeypatch.setattr(pi_runner, "configured_executable", AsyncMock(return_value="pi"))
    monkeypatch.setattr(pi_runner, "enable_async", fake_pi_enable)
    monkeypatch.setattr(dsh_runner, "enable_async", fake_dsh_enable)
    monkeypatch.setattr(dsh_sdk, "enable", fake_dsh_sdk_enable)
    monkeypatch.setattr(
        node_probe,
        "probe_node_async",
        AsyncMock(return_value=node_probe.NodeProbe(status=node_probe.NodeProbeStatus.OK, path="/node")),
    )
    owned = AsyncMock()
    monkeypatch.setattr(serve, "_run_agent_system_owned", owned)

    config = ops_config.OpsConfig(
        runtime_root=tmp_path,
        path=tmp_path / ops_config.FILE,
        pi_runtime="runner",
        dsh_runtime="sdk",
        dsh_sdk_worker="on",
    )
    expected_msg = (
        "pi enable exploded" if failure_mode == "pi_fails_dsh_sdk_succeeds" else "dsh_sdk enable exploded"
    )
    with pytest.raises(RuntimeError, match=expected_msg):
        asyncio.run(serve._run_agent_system(ops=config, runtime_root=tmp_path, work_dir=tmp_path))

    owned.assert_not_awaited()
    if failure_mode == "pi_fails_dsh_sdk_succeeds":
        assert "dsh:ready" in events and "sdk:ready" in events
        assert "stop:dsh" in events and "stop:sdk" in events
    else:
        assert "pi:ready" in events and "dsh:ready" in events
        assert "stop:pi" in events and "stop:dsh" in events
        assert "stop:sdk" not in events


def test_pi_runtime_conflict_settles_node_probe_before_raising(tmp_path: Path, monkeypatch) -> None:
    probe_settled = False

    async def slow_probe():
        nonlocal probe_settled
        await asyncio.sleep(0.03)
        probe_settled = True
        return node_probe.NodeProbe(status=node_probe.NodeProbeStatus.OK, path="/node")

    async def conflict(url: str) -> str:
        raise pi_runner.PiRuntimeConflict("conflicting pi executables (/a/pi, /b/pi)")

    monkeypatch.setattr(pi_runner, "configured_executable", conflict)
    monkeypatch.setattr(node_probe, "probe_node_async", slow_probe)
    config = ops_config.OpsConfig(
        runtime_root=tmp_path,
        path=tmp_path / ops_config.FILE,
        pi_runtime="runner",
        dsh_runtime="cli",
    )
    with pytest.raises(serve.StartupCheckFailed, match="/a/pi, /b/pi"):
        asyncio.run(serve._run_agent_system(ops=config, runtime_root=tmp_path, work_dir=tmp_path))

    assert probe_settled is True


def _patch_startup_until_settings(monkeypatch, tmp_path: Path) -> None:
    pool = SimpleNamespace(fetch=AsyncMock(return_value=[]))
    monkeypatch.setattr(db, "init_pool", AsyncMock(return_value=pool))
    monkeypatch.setattr(db, "ensure_schema", AsyncMock())
    monkeypatch.setattr(db, "close_pool", AsyncMock())
    monkeypatch.setattr(serve, "_back_up_before_schema_change", AsyncMock())
    monkeypatch.setattr(
        serve.self_check,
        "check_database",
        AsyncMock(return_value=serve.self_check.Check("database", "Database", "ok", "ready")),
    )
    for module, name in (
        (scheduler_settings, "load"),
        (waits, "load"),
        (chat_settings, "load"),
        (lanes_settings, "load"),
        (session_tools_settings, "load"),
        (task_conversations_settings, "load"),
        (git_confinement, "load"),
        (git_confinement, "load_profile_denies"),
        (git_confinement, "report_unconfined"),
        (admission, "initialize"),
        (host_admission, "initialize"),
        (persona, "load"),
        (down_alert_settings, "load"),
        (proc_tree, "sweep"),
        (acceptance_runner, "recover"),
    ):
        monkeypatch.setattr(module, name, AsyncMock())
    monkeypatch.setattr(profile_registry, "register_found_runtimes", AsyncMock(return_value=[]))


def test_parallel_settings_load_runs_independents_concurrently_before_git_followups(
    tmp_path: Path, monkeypatch,
) -> None:
    _patch_startup_until_settings(monkeypatch, tmp_path)
    order: list[str] = []
    first_entered = asyncio.Event()
    second_entered = asyncio.Event()

    async def slow_scheduler() -> None:
        order.append("scheduler:start")
        first_entered.set()
        await asyncio.wait_for(second_entered.wait(), timeout=2.0)
        order.append("scheduler:done")

    async def slow_persona() -> None:
        order.append("persona:start")
        second_entered.set()
        await asyncio.wait_for(first_entered.wait(), timeout=2.0)
        order.append("persona:done")

    async def git_load() -> None:
        order.append("git_load")

    async def git_denies(root: Path, path: Path | None) -> None:
        order.append("git_denies")

    async def git_report() -> None:
        order.append("git_report")

    class DoneSettings(Exception):
        pass

    async def stop_after_settings(_pool) -> None:
        raise DoneSettings

    monkeypatch.setattr(scheduler_settings, "load", slow_scheduler)
    monkeypatch.setattr(persona, "load", slow_persona)
    monkeypatch.setattr(git_confinement, "load", git_load)
    monkeypatch.setattr(git_confinement, "load_profile_denies", git_denies)
    monkeypatch.setattr(git_confinement, "report_unconfined", git_report)
    monkeypatch.setattr(serve, "seed_role_configs", stop_after_settings)

    ops = ops_config.OpsConfig(
        runtime_root=tmp_path, path=tmp_path / ops_config.FILE, port=0, keeper_mode=ops_config.KeeperMode.OFF,
    )
    with pytest.raises(DoneSettings):
        asyncio.run(serve._run_agent_system_owned(ops=ops, runtime_root=tmp_path, work_dir=tmp_path, skip_backup=True))

    assert "scheduler:done" in order and "persona:done" in order
    assert order.index("git_load") < order.index("git_denies") < order.index("git_report")


def test_parallel_settings_load_converts_value_error_to_startup_check_failed(
    tmp_path: Path, monkeypatch,
) -> None:
    _patch_startup_until_settings(monkeypatch, tmp_path)
    sibling_settled = False

    async def slow_sibling() -> None:
        nonlocal sibling_settled
        await asyncio.sleep(0.03)
        sibling_settled = True

    monkeypatch.setattr(persona, "load", slow_sibling)
    monkeypatch.setattr(
        task_conversations_settings,
        "load",
        AsyncMock(side_effect=ValueError("invalid task_conversations setting")),
    )
    ops = ops_config.OpsConfig(
        runtime_root=tmp_path, path=tmp_path / ops_config.FILE, port=0, keeper_mode=ops_config.KeeperMode.OFF,
    )
    with pytest.raises(serve.StartupCheckFailed, match="invalid task_conversations setting"):
        asyncio.run(serve._run_agent_system_owned(ops=ops, runtime_root=tmp_path, work_dir=tmp_path, skip_backup=True))

    assert sibling_settled is True


def test_startup_sweeps_run_filesystem_scans_off_the_event_loop(tmp_path: Path, monkeypatch) -> None:
    loop_thread = threading.get_ident()
    observed_threads: dict[str, int] = {}

    orig_prepare = proc_tree._prepare_sweep_dir
    orig_scan = kept_dirs._scan_run_records
    orig_step_orphans = step_workspaces._find_orphan_worktrees
    orig_task_orphans = task_workspaces._find_orphan_task_worktrees

    def wrap_prepare(directory: Path):
        observed_threads["proc_tree"] = threading.get_ident()
        return orig_prepare(directory)

    def wrap_scan(runs: Path, reserved):
        observed_threads["kept_dirs"] = threading.get_ident()
        return orig_scan(runs, reserved)

    def wrap_step(root: Path, known: set[Path]):
        observed_threads["step_workspaces"] = threading.get_ident()
        return orig_step_orphans(root, known)

    def wrap_task(root: Path, known: set[Path]):
        observed_threads["task_workspaces"] = threading.get_ident()
        return orig_task_orphans(root, known)

    monkeypatch.setattr(proc_tree, "_prepare_sweep_dir", wrap_prepare)
    monkeypatch.setattr(kept_dirs, "_scan_run_records", wrap_scan)
    monkeypatch.setattr(step_workspaces, "_find_orphan_worktrees", wrap_step)
    monkeypatch.setattr(task_workspaces, "_find_orphan_task_worktrees", wrap_task)
    monkeypatch.setattr("looper.db.step_workspaces.list_kept", AsyncMock(return_value=[]))
    monkeypatch.setattr("looper.db.task_worktrees.list_active", AsyncMock(return_value=[]))

    # Create one unreadable proc_tree record to exercise off-loop unlink as well.
    records_dir = tmp_path / proc_tree.RECORDS_DIR
    records_dir.mkdir(parents=True)
    corrupt = records_dir / "999999.json"
    corrupt.write_text("{not-json", encoding="utf-8")
    monkeypatch.setattr(proc_tree, "_REREAD_DELAY_SEC", 0.0)

    # Create one empty orphan step worktree directory to verify removal.
    orphan_step = tmp_path / step_workspaces.WORKTREES_DIR / "task-1" / "orphan-step"
    orphan_step.mkdir(parents=True)

    # Create one invalid orphan task worktree directory (missing .git) to verify it is left intact.
    orphan_task = tmp_path / task_workspaces.TASK_WORKTREES_DIR / "task-orphan"
    orphan_task.mkdir(parents=True)
    (orphan_task / "note.txt").write_text(json.dumps({"keep": True}), encoding="utf-8")

    async def run():
        await proc_tree.sweep(tmp_path)
        scan = await kept_dirs.scan_at_start(tmp_path)
        step_removed = await step_workspaces.sweep(tmp_path)
        task_removed = await task_workspaces.sweep(tmp_path)
        return scan, step_removed, task_removed

    scan, step_removed, task_removed = asyncio.run(run())

    assert set(observed_threads) == {"proc_tree", "kept_dirs", "step_workspaces", "task_workspaces"}
    assert all(tid != loop_thread for tid in observed_threads.values())
    assert not corrupt.exists()
    assert scan.candidates == []
    assert step_removed == 1 and not orphan_step.exists()
    assert task_removed == 0 and orphan_task.is_dir()
