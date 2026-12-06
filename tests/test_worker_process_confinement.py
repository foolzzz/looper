"""Worker and Reviewer confinement refusals use the normal run lifecycle."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import failures, kept_run, process_confinement, worker_confinement
from looper.agents.agent_settings import Access, AgentSettings, AgentType, Launch
from looper.agents.runtimes import CLAUDE_CODE
from looper.agents.tiers import worker
from tests.runtime_model_helpers import builtin_launch


def _host(root):
    return worker_confinement.Host(root / "ops" / "server.toml", "postgresql://localhost:5432/synthetic", 8000)


def _set_enforced(monkeypatch):
    monkeypatch.setattr(worker_confinement.system_settings, "get_settings",
                        AsyncMock(return_value={process_confinement.MODE_KEY: "enforced"}))
    monkeypatch.setattr(worker_confinement.vault, "sandbox_denials",
                        AsyncMock(return_value=worker_confinement.vault.SandboxDenials()))


def _fake_seatbelt(monkeypatch):
    monkeypatch.setattr(process_confinement, "current_mechanism", lambda: "macos-seatbelt")
    monkeypatch.setattr(process_confinement, "mechanism_available", lambda mechanism: True)
    monkeypatch.setattr(process_confinement, "_verified_launcher", lambda mechanism: process_confinement.SANDBOX_EXEC)
    monkeypatch.setattr(process_confinement, "prepare_launch", lambda request: process_confinement.plan_for(request))
    monkeypatch.setattr(process_confinement, "preflight", lambda **kwargs: True)


def _run(monkeypatch, tmp_path, kept, command, spawn, *, launch=None, enforced=False, cwd=None, **settings):
    launch = launch or builtin_launch(role=AgentType.WORKER)
    root = tmp_path / "runtime"
    work = tmp_path / "work"
    work.mkdir()
    args = dict(launch=launch, cwd=cwd or work, label="test", session_dir=None, runtime_root=root, **settings)
    if enforced:
        _set_enforced(monkeypatch)
        args["confinement_host"] = _host(root)
    if kept:
        monkeypatch.setattr(kept_run.thread_spawn, "start", spawn)
        return kept_run.KeptRun(launch.runtime, command, **args, run_dir=root / "kept",
                                epoch=1, on_stale=lambda _: None)
    monkeypatch.setattr(worker.proc_tree, "spawn", spawn)
    return worker.ProcessRun(launch.runtime, command, **args)


async def _start_refused(handle, error, match=None):
    try:
        with pytest.raises(error, match=match) as refusal:
            await handle.launch()
        return refusal.value
    finally:
        await handle.end()


@pytest.mark.parametrize("role", [AgentType.WORKER, AgentType.REVIEWER])
def test_confinement_refusal_does_not_trigger_profile_fallback(monkeypatch, tmp_path, role):
    from looper.agents.process_confinement import ConfinementError, ConfinementReason

    refusal = ConfinementError(ConfinementReason.PREFLIGHT_FAILED, "Synthetic preflight rejected")
    recorder = SimpleNamespace(record_id=1, annotate=AsyncMock(), finish=AsyncMock())
    monkeypatch.setattr(worker, "ClaudeRunRecorder", lambda **kwargs: recorder)
    pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=tmp_path)
    monkeypatch.setattr(pool, "_record_run", lambda *args: nullcontext())
    monkeypatch.setattr(pool, "_activity", AsyncMock())
    launch = builtin_launch(role=role)
    handle = SimpleNamespace(launch=AsyncMock(side_effect=refusal), end=AsyncMock(), launch_record={})
    ctx = worker.RunContext("run", "task", None, str(tmp_path), "", role is AgentType.REVIEWER,
                            launch, CLAUDE_CODE, None, 0, datetime.now(timezone.utc), False,
                            ["synthetic-runtime"], handle)
    asyncio.run(pool._execute_once(ctx, []))

    assert ctx.fallback_reason is None
    assert recorder.finish.await_args.kwargs["failure"].cls is failures.FailureClass.ENVIRONMENT
    assert any(call.args[0]["process_confinement"]["reason"] == "preflight_failed"
               for call in recorder.annotate.await_args_list)
    assert any(call.args[2] == "error" for call in pool._activity.await_args_list)
    handle.end.assert_awaited_once()


@pytest.mark.parametrize("kept", [False, True], ids=["direct", "keeper"])
@pytest.mark.parametrize("failed_probe", ["host", "generated"])
def test_enforced_policy_failure_refuses_spawn(monkeypatch, tmp_path, kept, failed_probe):
    from looper.agents.process_confinement import ConfinementError, ConfinementReason

    _fake_seatbelt(monkeypatch)
    if failed_probe == "host":
        monkeypatch.setattr(process_confinement, "preflight", lambda **kwargs: False)
    else:
        from unittest.mock import Mock

        monkeypatch.setattr(process_confinement, "prepare_launch", Mock(side_effect=ConfinementError(
            ConfinementReason.PREFLIGHT_FAILED, "the generated process policy was refused")))
    spawn = AsyncMock(side_effect=AssertionError("refused runtime must never spawn"))
    handle = _run(monkeypatch, tmp_path, kept, ["synthetic-runtime"], spawn, enforced=True)
    error = asyncio.run(_start_refused(handle, ConfinementError))
    assert error.reason is ConfinementReason.PREFLIGHT_FAILED
    spawn.assert_not_awaited()


@pytest.mark.parametrize("kept", [False, True], ids=["direct", "keeper"])
def test_unreadable_project_policy_refuses_spawn(monkeypatch, tmp_path, kept):
    spawn = AsyncMock(side_effect=AssertionError("an unknown project policy must not spawn"))
    handle = _run(monkeypatch, tmp_path, kept, ["synthetic-runtime"], spawn, enforced=True, project_id="project")
    monkeypatch.setattr(worker_confinement.projects, "get_project", AsyncMock(return_value=None))
    refusal = asyncio.run(_start_refused(handle, process_confinement.ConfinementError))
    assert refusal.reason is process_confinement.ConfinementReason.POLICY_UNREADABLE
    assert "project's confinement policy is missing" in refusal.detail
    spawn.assert_not_awaited()


@pytest.mark.parametrize("kept", [False, True], ids=["direct", "keeper"])
def test_exempt_project_uses_the_original_launch(monkeypatch, tmp_path, kept):
    command = ["synthetic-runtime"]
    spawn = AsyncMock(side_effect=OSError("synthetic spawn stopped"))
    handle = _run(monkeypatch, tmp_path, kept, command, spawn, enforced=True, project_id="project")
    monkeypatch.setattr(worker_confinement.projects, "get_project", AsyncMock(return_value={
        "sandbox_exemption": "exempt", "sandbox_exemption_reason": "External build service"}))
    asyncio.run(_start_refused(handle, worker.RunStartError, "synthetic spawn stopped"))
    argv = spawn.await_args.args
    assert (argv[argv.index("--") + 1:] if kept else argv) == tuple(command)
    assert handle.launch_record["process_confinement"] == {
        "mode": "exempt", "reason": "exempt", "detail": "External build service"}


@pytest.mark.parametrize("kept", [False, True], ids=["direct", "keeper"])
@pytest.mark.parametrize("input_kind", ["work_directory", "prompt_file", "mcp_file"])
def test_confined_launch_refuses_a_private_runtime_path_as_input(monkeypatch, tmp_path, kept, input_kind):
    from looper.agents.library import AgentLibrary

    _fake_seatbelt(monkeypatch)
    private = tmp_path / "runtime" / "unrelated-state"
    private.mkdir(parents=True)
    file = private / "input.json"
    file.write_text("synthetic fixture")
    if input_kind == "work_directory":
        settings = {"cwd": private}
    elif input_kind == "prompt_file":
        settings = {"prompt_file": file}
    else:
        settings = {"launch": builtin_launch(library=AgentLibrary(mcp_config=str(file)))}
    spawn = AsyncMock(side_effect=AssertionError("a protected path must not become a mount"))
    handle = _run(monkeypatch, tmp_path, kept, ["synthetic-runtime"], spawn, enforced=True, **settings)
    refusal = asyncio.run(_start_refused(handle, process_confinement.ConfinementError))
    assert refusal.reason is process_confinement.ConfinementReason.PATH_OVERLAP_REFUSED
    spawn.assert_not_awaited()


@pytest.mark.parametrize("kept", [False, True], ids=["direct", "keeper"])
@pytest.mark.parametrize("role", [AgentType.WORKER, AgentType.REVIEWER])
def test_default_off_preserves_runtime_argv_and_environment(monkeypatch, tmp_path, kept, role):
    from looper.agents.runtimes.channel import RunStartError

    launch = builtin_launch(role=role)
    command = ["synthetic-runtime", "--existing-argument"]
    environment = launch.environment()
    spawn = AsyncMock(side_effect=OSError("synthetic spawn stopped"))
    if kept:
        boot = kept_run.keeper.boot_argv

        def legacy_boot(executable, package_root, run_dir, runtime_root, cwd, argv):
            return boot(executable, package_root, run_dir, runtime_root, cwd, argv)

        monkeypatch.setattr(kept_run.keeper, "boot_argv", legacy_boot)
    handle = _run(monkeypatch, tmp_path, kept, command, spawn, launch=launch)
    asyncio.run(_start_refused(handle, RunStartError, "synthetic spawn stopped"))
    args, kwargs = spawn.await_args
    assert kwargs["env"] == environment
    if kept:
        assert args[args.index("--") + 1:] == tuple(command)
        assert "pass_fds" not in kwargs
        assert "process_confinement" not in handle.manifest
    else:
        assert args == tuple(command)


@pytest.mark.parametrize("kept", [False, True], ids=["direct", "keeper"])
def test_worker_and_keeper_spawn_with_the_prepared_argv(monkeypatch, tmp_path, kept):
    import json
    import os

    from looper.agents.runtimes.channel import RunStartError

    run_command = ["synthetic-runtime", "run"]
    _fake_seatbelt(monkeypatch)
    policy = process_confinement.ConfinementPlan(
        process_confinement.ConfinementReason.OK, True, "macos-seatbelt", "(version 1)\n(allow default)")
    monkeypatch.setattr(process_confinement, "plan_for", lambda request: policy)
    wrapped_command = process_confinement.wrap(run_command, policy)
    worker_environment = {"WORKER_TEST_VALUE": "child"}
    requested_environment = {**worker_environment, "LD_PRELOAD": "synthetic.so",
                             "DYLD_INSERT_LIBRARIES": "synthetic.dylib", "GCONV_PATH": "/synthetic"}
    decision = {"mode": "enforced", "reason": "ok", "mechanism": "macos-seatbelt"}
    monkeypatch.setattr(Launch, "environment", lambda self: requested_environment)

    async def stop(*argv, env, **kwargs):
        if kept:
            assert argv[argv.index("--") + 1:] == tuple(wrapped_command)
            descriptor, = kwargs["pass_fds"]
            with os.fdopen(os.dup(descriptor), "rb") as source:
                assert json.load(source) == worker_environment
            assert "WORKER_TEST_VALUE" not in env
        else:
            assert argv == tuple(wrapped_command)
            assert env == worker_environment
        raise OSError("synthetic spawn stopped")

    handle = _run(monkeypatch, tmp_path, kept, run_command, stop, enforced=True)
    error = asyncio.run(_start_refused(handle, RunStartError, "synthetic spawn stopped"))
    if kept:
        assert type(error) is RunStartError
    else:
        assert isinstance(error, process_confinement.ConfinementError)
        assert error.reason is process_confinement.ConfinementReason.SANDBOX_UNAVAILABLE
    assert handle.command == run_command
    assert handle.launch_record["process_confinement"] == decision
    if kept:
        assert handle.manifest["process_confinement"] == decision


@pytest.mark.parametrize("confinement_failed", [False, True], ids=["ordinary", "confinement"])
def test_keeper_start_error_only_suppresses_fallback_for_confinement_failure(
        monkeypatch, tmp_path, confinement_failed):
    _fake_seatbelt(monkeypatch)
    launch = builtin_launch(role=AgentType.WORKER)
    command = ["synthetic-runtime"]
    spawn = AsyncMock(side_effect=OSError("keeper could not start"))
    handle = _run(monkeypatch, tmp_path, True, command, spawn, launch=launch, enforced=True)
    if confinement_failed:
        monkeypatch.setattr(process_confinement, "preflight", lambda **kwargs: False)
    recorder = SimpleNamespace(record_id=1, annotate=AsyncMock(), finish=AsyncMock())
    monkeypatch.setattr(worker, "ClaudeRunRecorder", lambda **kwargs: recorder)
    pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=tmp_path)
    monkeypatch.setattr(pool, "_record_run", lambda *args: nullcontext())
    monkeypatch.setattr(pool, "_activity", AsyncMock())
    ctx = worker.RunContext("run", "task", None, str(tmp_path), "", False, launch, launch.runtime,
                            None, 0, datetime.now(timezone.utc), False, command, handle)

    result = asyncio.run(pool._execute_once(ctx, []))

    assert result["status"] == "failed"
    if confinement_failed:
        assert ctx.fallback_reason is None
        assert result["process_confinement"]["reason"] == "preflight_failed"
        spawn.assert_not_awaited()
    else:
        assert ctx.fallback_reason == "start_error"
        assert "process_confinement" not in result
        spawn.assert_awaited_once()


@pytest.mark.parametrize("stop", ["cancel", "fence"])
def test_keeper_stops_while_preparing_the_confined_environment(monkeypatch, tmp_path, stop):
    _fake_seatbelt(monkeypatch)
    spawn = AsyncMock(side_effect=AssertionError("keeper started after a stop"))
    handle = _run(monkeypatch, tmp_path, True, ["synthetic-runtime"], spawn, enforced=True)
    prepare_started, complete_prepare = asyncio.Event(), asyncio.Event()
    file_io = kept_run.file_io.run
    sources = []
    fenced = False
    monkeypatch.setattr(kept_run.proc_tree, "spawns_fenced", lambda: fenced)

    async def prepare(*args):
        source = await file_io(*args)
        sources.append(source)
        prepare_started.set()
        await complete_prepare.wait()
        return source

    monkeypatch.setattr(kept_run.file_io, "run", prepare)

    async def exercise():
        nonlocal fenced
        task = asyncio.create_task(handle.launch())
        try:
            async with asyncio.timeout(5):
                await prepare_started.wait()
                if stop == "cancel":
                    task.cancel()
                    await asyncio.sleep(0)
                    assert not task.done()
                    expected = asyncio.CancelledError
                else:
                    fenced = True
                    expected = worker.RunStartError
                complete_prepare.set()
                with pytest.raises(expected):
                    await task
        finally:
            complete_prepare.set()
            await asyncio.gather(task, return_exceptions=True)
            await handle.end()

    asyncio.run(exercise())
    spawn.assert_not_awaited()
    source, = sources
    assert source.closed
    if stop == "cancel":
        assert not handle.run_dir.exists()


def test_keeper_refuses_spawn_when_child_environment_cannot_be_written(monkeypatch, tmp_path):
    from unittest.mock import Mock

    _fake_seatbelt(monkeypatch)
    spawn = AsyncMock(side_effect=AssertionError("keeper started without its child environment"))
    handle = _run(monkeypatch, tmp_path, True, ["synthetic-runtime"], spawn, enforced=True)
    source = Mock()
    source.write.side_effect = OSError("synthetic environment write failed")
    monkeypatch.setattr(kept_run.tempfile, "TemporaryFile", Mock(return_value=source))

    refusal = asyncio.run(_start_refused(handle, process_confinement.ConfinementError))

    assert refusal.reason is process_confinement.ConfinementReason.SANDBOX_UNAVAILABLE
    spawn.assert_not_awaited()
    source.close.assert_called_once_with()
    assert not handle.run_dir.exists()


@pytest.mark.parametrize("kept", [False, True], ids=["direct", "keeper"])
@pytest.mark.parametrize("case, expected", [
    ("missing_prefix", "sandbox_unavailable"),
    ("relative_prefix", "sandbox_unavailable"),
    ("inner_seatbelt", "confinement_conflict"),
    ("codex_read_only", "confinement_conflict"),
])
def test_required_confinement_invariants_refuse_before_spawn(monkeypatch, tmp_path, kept, case, expected):
    from looper.agents.process_confinement import ConfinementError
    from looper.agents.profile_registry import LegacyProviderSpec, RuntimeSpec
    from looper.agents.runtimes import ApiProtocol, AuthKind
    from tests.runtime_model_helpers import resolved_profile

    command = ["synthetic-runtime"]
    _fake_seatbelt(monkeypatch)
    if case == "missing_prefix":
        monkeypatch.setattr(process_confinement, "wrap", lambda command, plan: command)
    elif case == "relative_prefix":
        monkeypatch.setattr(process_confinement, "wrap", lambda command, plan: ["sandbox-exec", *command])
    spawn = AsyncMock(side_effect=AssertionError("an invalid confinement plan must never spawn"))
    if case == "codex_read_only":
        runtime = RuntimeSpec("rt-codex", "Codex", "codex", "", frozenset())
        provider = LegacyProviderSpec("prov-codex", "Codex login", AuthKind.OAUTH,
                                      frozenset({ApiProtocol.OPENAI_RESPONSES}), "codex")
        profile = resolved_profile("codex-login", "Codex login", runtime, provider, "synthetic-model")
        launch = Launch(AgentSettings(profile=profile), role=AgentType.REVIEWER, use_id="reviewer", access=Access.CONSULT)
    else:
        shell = SimpleNamespace() if case == "inner_seatbelt" else None
        launch = builtin_launch(role=AgentType.WORKER, shell_sandbox=shell)
    handle = _run(monkeypatch, tmp_path, kept, command, spawn, launch=launch, enforced=True)
    refusal = asyncio.run(_start_refused(handle, ConfinementError))
    assert refusal.reason.value.lower() == expected
    spawn.assert_not_awaited()


def test_confined_runtime_early_exit_can_fall_back(monkeypatch, tmp_path):
    from unittest.mock import Mock

    async def no_events():
        for event in ():
            yield event

    launch = builtin_launch(role=AgentType.REVIEWER)
    channel = SimpleNamespace(start=AsyncMock(), end_input=Mock(), events=no_events)
    handle = SimpleNamespace(channel=channel, pid=100, wait=AsyncMock(return_value=71),
                             error_output=AsyncMock(return_value="synthetic launcher failure"), end=AsyncMock(),
                             launch_record={"process_confinement": {
                                 "mode": "enforced", "mechanism": "macos-seatbelt", "reason": "ok"}})
    recorder = SimpleNamespace(annotate=AsyncMock(), finish=AsyncMock())
    pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=tmp_path)
    monkeypatch.setattr(pool, "_activity", AsyncMock())
    ctx = worker.RunContext("run", "task", None, str(tmp_path), "", True,
                            launch, CLAUDE_CODE, None, 0, datetime.now(timezone.utc), False,
                            ["synthetic-runtime"], handle)
    result = asyncio.run(pool._consume_once(ctx, handle, recorder, start=worker.ConsumeStart.NEW))

    assert ctx.fallback_reason.startswith("exited before any model event:")
    assert ctx.run_failure is worker.attempts.RunFailure.CRASH
    assert "process_confinement" not in result


def test_process_confinement_exemption_is_recorded(monkeypatch, tmp_path):
    recorder = SimpleNamespace(record_id=1, annotate=AsyncMock())
    monkeypatch.setattr(worker, "ClaudeRunRecorder", lambda **kwargs: recorder)
    pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=tmp_path)
    monkeypatch.setattr(pool, "_record_run", lambda *args: nullcontext())
    monkeypatch.setattr(pool, "_activity", AsyncMock())
    monkeypatch.setattr(pool, "_consume", AsyncMock(return_value={"status": "completed"}))
    launch = builtin_launch(role=AgentType.WORKER)
    record = {"mode": "exempt", "reason": "exempt", "detail": "Project requires an external build service"}
    handle = SimpleNamespace(launch=AsyncMock(), pid=1, launch_record={"process_confinement": record})
    ctx = worker.RunContext("run", "task", None, str(tmp_path), "", False,
                            launch, CLAUDE_CODE, None, 0, datetime.now(timezone.utc), False,
                            ["synthetic-runtime"], handle)

    assert asyncio.run(pool._execute_once(ctx, [])) == {"status": "completed"}
    recorder.annotate.assert_awaited_once_with({"process_confinement": record})
    event = pool._activity.await_args
    assert event.args[2] == "phase"
    assert record["detail"] in event.args[3]
    assert event.kwargs["metadata"]["process_confinement"] == record


@pytest.mark.installed
@pytest.mark.darwin_kernel
@pytest.mark.parametrize("kept", [False, True], ids=["direct", "keeper"])
def test_worker_and_kept_run_cannot_read_protected_fixture(monkeypatch, kept):
    """Run an inert CLI under the exact launcher argv the spawn path receives."""
    from pathlib import Path
    import os
    import shutil
    import subprocess
    import sys
    import tempfile
    from looper.agents.library import AgentLibrary

    if sys.platform == "darwin":
        executable = "/usr/bin/sandbox-exec"
        if not Path(executable).is_file():
            pytest.skip("Seatbelt launcher is unavailable")
        base = [executable, "-p", "(version 1)(allow default)"]
    elif sys.platform == "linux" and (executable := shutil.which("bwrap")):
        base = [executable, "--dev-bind", "/", "/"]
    else:
        pytest.skip("requires Seatbelt or bubblewrap")

    check = subprocess.run([*base, "/usr/bin/true"], capture_output=True, text=True, timeout=5)
    if check.returncode and "Operation not permitted" in check.stderr:
        pytest.skip("the current sandbox prevents starting the required OS launcher")
    assert check.returncode == 0, check.stderr

    with tempfile.TemporaryDirectory(prefix="lc-run-", dir="/tmp") as directory:
        root = Path(directory).resolve()
        runtime_root = root / "runtime"
        protected = runtime_root / "ops"
        protected.mkdir(parents=True)
        work = runtime_root / "worktrees" / "work"
        work.mkdir(parents=True)
        control = work / "control"
        control.write_text("synthetic work input")
        mcp = runtime_root / ".local" / "mcp" / "mine.json"
        prompt = runtime_root / ".local" / "prompts" / "mine.md"
        private = (protected / "server.toml", runtime_root / "operator-token",
                   runtime_root / "backups" / "dump.pg", mcp.with_name("other.json"))
        for path in (mcp, prompt, *private):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("synthetic fixture")
        code = """import json, sys
from pathlib import Path
sys.stdin.readline()
control, mcp, prompt, *protected = map(Path, sys.argv[1:])
assert control.read_text() == 'synthetic work input'
assert mcp.read_text() == prompt.read_text() == 'synthetic fixture'
for target in protected:
    try:
        target.read_text()
    except (PermissionError, FileNotFoundError):
        continue
    raise AssertionError('unexpectedly readable synthetic fixture')
import os
print(json.dumps({'type': 'result', 'subtype': 'success', 'result': 'denied', 'probe_pid': os.getpid()}), flush=True)
"""
        argv = [sys.executable, "-I", "-c", code, *(str(path) for path in (control, mcp, prompt, *private))]

        _set_enforced(monkeypatch)
        operator_home = root / "home"
        operator_home.mkdir()
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: operator_home))
        launch = builtin_launch(role=AgentType.REVIEWER, library=AgentLibrary(mcp_config=str(mcp)))
        args = dict(launch=launch, cwd=work, label="test", session_dir=None, runtime_root=runtime_root,
                    confinement_host=_host(runtime_root), prompt_file=prompt)
        if kept:
            handle = kept_run.KeptRun(CLAUDE_CODE, argv, **args, run_dir=runtime_root / "kept",
                                      epoch=1, on_stale=lambda _: None)
        else:
            handle = worker.ProcessRun(CLAUDE_CODE, argv, **args)

        async def exercise():
            try:
                async with asyncio.timeout(15):
                    await handle.launch()
                    assert handle.launch_record["process_confinement"]["mode"] == "enforced"
                    if kept and sys.platform == "darwin":
                        # The probe is blocked on stdin while the keeper publishes host identities.
                        state = kept_run.keeper.read_json(handle.run_dir / kept_run.keeper.STATE)
                        assert state["child_pid"] == handle.pid
                        for pid, start in ((state["keeper_pid"], state["keeper_started"]),
                                           (state["child_pid"], state["child_started"])):
                            identity = subprocess.check_output(
                                ["/bin/ps", "-o", "lstart=", "-p", str(pid)], text=True,
                                env={**os.environ, "LC_ALL": "C", "TZ": "UTC"}, timeout=5)
                            identity = " ".join(identity.split())
                            assert identity and start == identity
                    await handle.channel.start("synthetic input")
                    events = [event async for event in handle.channel.events()]
                    assert await handle.wait() == 0
                    result = next(event for event in events if event.get("result") == "denied")
                    if sys.platform == "darwin":
                        assert result["probe_pid"] == handle.pid
            finally:
                await handle.end()

        asyncio.run(exercise())
