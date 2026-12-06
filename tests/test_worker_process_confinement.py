"""Worker and Reviewer confinement refusals use the normal run lifecycle."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import failures, kept_run
from looper.agents.agent_settings import Access, AgentSettings, AgentType, Launch
from looper.agents.runtimes import CLAUDE_CODE
from looper.agents.tiers import worker
from tests.runtime_model_helpers import builtin_launch


def _run(monkeypatch, tmp_path, kept, command, spawn, *, launch=None):
    launch = launch or builtin_launch(role=AgentType.WORKER)
    root = tmp_path / "runtime"
    args = dict(launch=launch, cwd=tmp_path, label="test", session_dir=None, runtime_root=root)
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
def test_enforced_policy_failure_refuses_spawn(monkeypatch, tmp_path, kept):
    from looper.agents import process_confinement
    from looper.agents.process_confinement import ConfinementError, ConfinementReason

    refusal = ConfinementError(ConfinementReason.PREFLIGHT_FAILED, "Synthetic preflight rejected")
    monkeypatch.setattr(process_confinement, "wrap", AsyncMock(side_effect=refusal), raising=False)
    spawn = AsyncMock(side_effect=AssertionError("refused runtime must never spawn"))
    handle = _run(monkeypatch, tmp_path, kept, ["synthetic-runtime"], spawn)
    error = asyncio.run(_start_refused(handle, ConfinementError))
    assert error.reason is ConfinementReason.PREFLIGHT_FAILED
    spawn.assert_not_awaited()


@pytest.mark.parametrize("kept", [False, True], ids=["direct", "keeper"])
def test_default_off_preserves_runtime_argv_and_environment(monkeypatch, tmp_path, kept):
    from looper.agents.runtimes.channel import RunStartError

    launch = builtin_launch(role=AgentType.WORKER)
    command = ["synthetic-runtime", "--existing-argument"]
    environment = launch.environment()
    spawn = AsyncMock(side_effect=OSError("synthetic spawn stopped"))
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

    from looper.agents import process_confinement
    from looper.agents.runtimes.channel import RunStartError

    run_command = ["synthetic-runtime", "run"]
    wrapped_command = ["/test/confinement-launcher", "--", *run_command]
    worker_environment = {"WORKER_TEST_VALUE": "child"}
    requested_environment = {**worker_environment, "LD_PRELOAD": "synthetic.so",
                             "DYLD_INSERT_LIBRARIES": "synthetic.dylib", "GCONV_PATH": "/synthetic"}
    decision = {"mode": "enforced", "reason": "ok"}
    monkeypatch.setattr(process_confinement, "wrap", AsyncMock(return_value=SimpleNamespace(
        argv=wrapped_command, environment=requested_environment, record=decision)), raising=False)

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

    handle = _run(monkeypatch, tmp_path, kept, run_command, stop)
    asyncio.run(_start_refused(handle, RunStartError, "synthetic spawn stopped"))
    assert handle.command == run_command
    assert handle.launch_record["process_confinement"] == decision
    if kept:
        assert handle.manifest["process_confinement"] == decision


@pytest.mark.parametrize("kept", [False, True], ids=["direct", "keeper"])
@pytest.mark.parametrize("case, expected", [
    ("missing_prefix", "sandbox_unavailable"),
    ("relative_prefix", "sandbox_unavailable"),
    ("inner_seatbelt", "confinement_conflict"),
    ("codex_read_only", "confinement_conflict"),
])
def test_required_confinement_invariants_refuse_before_spawn(monkeypatch, tmp_path, kept, case, expected):
    from looper.agents import process_confinement
    from looper.agents.process_confinement import ConfinementError
    from looper.agents.profile_registry import LegacyProviderSpec, RuntimeSpec
    from looper.agents.runtimes import ApiProtocol, AuthKind
    from tests.runtime_model_helpers import resolved_profile

    command = ["synthetic-runtime"]
    prefix = [] if case == "missing_prefix" else ["/usr/bin/sandbox-exec", "-p", "(version 1)"]
    if case == "relative_prefix":
        prefix[0] = "sandbox-exec"
    decision = {"mode": "enforced", "reason": "ok", "mechanism": "macos-seatbelt"}
    monkeypatch.setattr(process_confinement, "wrap", AsyncMock(return_value=SimpleNamespace(
        argv=prefix + command, environment={}, record=decision)), raising=False)
    spawn = AsyncMock(side_effect=AssertionError("an invalid confinement plan must never spawn"))
    if case == "codex_read_only":
        runtime = RuntimeSpec("rt-codex", "Codex", "codex", "", frozenset())
        provider = LegacyProviderSpec("prov-codex", "Codex login", AuthKind.OAUTH,
                                      frozenset({ApiProtocol.OPENAI_RESPONSES}), "codex")
        profile = resolved_profile("codex-login", "Codex login", runtime, provider, "synthetic-model")
        launch = Launch(AgentSettings(profile=profile), role=AgentType.REVIEWER, access=Access.CONSULT)
    else:
        shell = SimpleNamespace() if case == "inner_seatbelt" else None
        launch = builtin_launch(role=AgentType.WORKER, shell_sandbox=shell)
    handle = _run(monkeypatch, tmp_path, kept, command, spawn, launch=launch)
    refusal = asyncio.run(_start_refused(handle, ConfinementError))
    assert refusal.reason == expected
    spawn.assert_not_awaited()


def test_confined_launch_exit_before_a_model_event_cannot_fall_back(monkeypatch, tmp_path):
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

    assert ctx.fallback_reason is None
    assert ctx.run_failure is None
    assert result["process_confinement"]["reason"] == "sandbox_unavailable"
    assert recorder.finish.await_args.kwargs["failure"].cls is failures.FailureClass.ENVIRONMENT
    handle.end.assert_awaited_once()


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
@pytest.mark.parametrize("kept", [False, True], ids=["direct", "keeper"])
def test_worker_and_kept_run_cannot_read_protected_fixture(monkeypatch, kept):
    """Run an inert CLI under the exact launcher argv the spawn path receives."""
    import json
    from pathlib import Path
    import shutil
    import subprocess
    import sys
    import tempfile

    from looper.agents import process_confinement

    if sys.platform == "darwin":
        executable = "/usr/bin/sandbox-exec"
        if not Path(executable).is_file():
            pytest.skip("Seatbelt launcher is unavailable")
        base = [executable, "-p", "(version 1)(allow default)"]
        mechanism = "macos-seatbelt"
    elif sys.platform == "linux" and (executable := shutil.which("bwrap")):
        base = [executable, "--dev-bind", "/", "/"]
        mechanism = "linux-bwrap"
    else:
        pytest.skip("requires Seatbelt or bubblewrap")

    check = subprocess.run([*base, "/usr/bin/true"], capture_output=True, text=True, timeout=5)
    if check.returncode and "Operation not permitted" in check.stderr:
        pytest.skip("the current sandbox prevents starting the required OS launcher")
    assert check.returncode == 0, check.stderr

    with tempfile.TemporaryDirectory(prefix="lc-run-", dir="/tmp") as directory:
        root = Path(directory).resolve()
        protected = root / "protected"
        protected.mkdir()
        target, control = protected / "config.toml", root / "control"
        target.write_text("synthetic private value")
        control.write_text("synthetic work input")
        if mechanism == "macos-seatbelt":
            base[2] += f"(deny file-read* (subpath {json.dumps(str(protected))}))"
        else:
            base += ["--tmpfs", str(protected)]
        code = """import json, sys
from pathlib import Path
sys.stdin.readline()
target, control = map(Path, sys.argv[1:])
assert control.read_text() == 'synthetic work input'
try:
    target.read_text()
except (PermissionError, FileNotFoundError):
    result = 'denied'
else:
    result = 'unexpectedly readable'
print(json.dumps({'type': 'result', 'subtype': 'success', 'result': result}), flush=True)
"""
        argv = [sys.executable, "-I", "-c", code, str(target), str(control)]

        async def wrap(command, *, env, **kwargs):
            return SimpleNamespace(argv=[*base, *command], environment=env,
                                   record={"mode": "enforced", "mechanism": mechanism, "reason": "ok"})

        monkeypatch.setattr(process_confinement, "wrap", wrap, raising=False)
        launch = builtin_launch(role=AgentType.REVIEWER)
        args = dict(launch=launch, cwd=root, label="test", session_dir=None, runtime_root=root)
        if kept:
            handle = kept_run.KeptRun(CLAUDE_CODE, argv, **args, run_dir=root / "kept",
                                      epoch=1, on_stale=lambda _: None)
        else:
            handle = worker.ProcessRun(CLAUDE_CODE, argv, **args)

        async def exercise():
            try:
                async with asyncio.timeout(15):
                    await handle.launch()
                    await handle.channel.start("synthetic input")
                    events = [event async for event in handle.channel.events()]
                    assert await handle.wait() == 0
                    assert any(event.get("result") == "denied" for event in events)
            finally:
                await handle.end()

        asyncio.run(exercise())
