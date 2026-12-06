"""The Worker's run on the DSH sdk entry: routing, the plugin check before the first prompt, the lease, and the
event projection. A fake ``dsh --profile sdk`` process (tests/dsh_sdk_fake_server.py) stands in for the real one; the
installed-process version of the end-to-end run is tests/test_dsh_sdk_worker_installed.py."""

from __future__ import annotations

from tests.launch_test_support import launch_use_id

import asyncio
import json
import os
import signal
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from looper import ops_config
from looper.agents import proc_tree
from looper.agents.agent_settings import Access, AgentType, Launch
from looper.agents.runtimes import RuntimeUnsupported, dsh, dsh_runner
from looper.agents.runtimes.channel import DeliveryResult, RunStartError
from looper.agents.runtimes.dsh_sdk import (
    LeaseLost,
    RoleRefused,
    SdkCapability,
    SessionManager,
    set_capability,
)
from looper.agents.runtimes.dsh_sdk import manager as sdk_manager
from looper.agents.runtimes.dsh_sdk import process as sdk_process
from looper.agents.runtimes.dsh_sdk import worker as sdk_worker
from looper.agents.runtimes.dsh_sdk.runtime import real_role_allowed
from tests.test_dsh_runtime import _run_launch

FAKE = Path(__file__).with_name("dsh_sdk_fake_server.py")
TASK = "Write the answer to answer.txt"
LOOPER_PROMPT = "LOOPER-WORKER-INSTRUCTIONS section"


@pytest.fixture(autouse=True)
def _clean_process_state(monkeypatch):
    """The lease fence is process-global: every test starts and ends unfenced, with the flag closed."""
    monkeypatch.setattr(proc_tree, "_spawns_fenced", False)
    monkeypatch.setattr(proc_tree, "_lease_uncertain", False)
    previous = set_capability(SdkCapability(composition_ready=True))
    yield
    set_capability(previous)


class Setup:
    """A fake dsh executable, a manager whose launch command is the fake server, and the sdk Worker adapter."""

    def __init__(self, tmp_path: Path, monkeypatch, mode: str = "worker", *extra: str) -> None:
        self.tmp = tmp_path
        self.work = tmp_path / "work"
        self.work.mkdir()
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        exe = bin_dir / "dsh"
        exe.write_text("#!/bin/sh\nexit 0\n")
        exe.chmod(0o755)
        self.exe = str(exe.resolve())
        self.prompt_log = tmp_path / "prompts.log"
        self.argv = [sys.executable, str(FAKE), "--mode", mode, "--prompt-log", str(self.prompt_log), *extra]
        self.profiles: list[str] = []
        monkeypatch.setattr(sdk_manager, "sdk_command",
                            lambda executable, patch_file, profile="sdk": (self.profiles.append(profile), list(self.argv))[1])
        self.manager = SessionManager(tmp_path / "runtime", ceiling=2)
        base = dsh_runner.DshRunnerRuntime(None, dsh=Path(self.exe))
        self.base = base
        self.runtime = sdk_worker.SdkWorkerRuntime(base, self.manager)
        prompt = tmp_path / ".local" / "prompts" / "system.md"
        prompt.parent.mkdir(parents=True)
        prompt.write_text(LOOPER_PROMPT)
        self.prompt_file = prompt

    def launch(self, role: str = "worker", **fields) -> Launch:
        base = _run_launch(self.tmp, role=role)
        return replace(base, **fields) if fields else base

    def run(self, launch: Launch | None = None, **kwargs):
        launch = launch or self.launch()
        return self.runtime.hosted_run(
            self.exe, cwd=self.work, prompt_file=self.prompt_file, launch=launch, max_turns=kwargs.pop("max_turns", 50),
            timeout_s=kwargs.pop("timeout_s", 30), session_dir=kwargs.pop("session_dir", None),
            tools=kwargs.pop("tools", None), limits=kwargs.pop("limits", None), fork=kwargs.pop("fork", None))

    def close(self) -> None:
        self.manager.close()


@pytest.fixture
def setup(tmp_path, monkeypatch):
    made: list[Setup] = []

    def build(mode="worker", *extra):
        made.append(Setup(tmp_path, monkeypatch, mode, *extra))
        return made[-1]

    yield build
    for item in made:
        item.close()


async def collect(handle, prompt: str = TASK, *, until=None) -> list[dict]:
    await handle.launch()
    await handle.channel.start(prompt)
    events: list[dict] = []
    async for event in handle.channel.events():
        events.append(event)
        if until is not None and until(event):
            break
    return events


def result_of(events):
    return next(e for e in events if e["type"] == "result")


def test_a_worker_run_goes_through_the_sdk_process_and_is_read_like_the_runner_path(setup):
    s = setup()

    async def main():
        handle = s.run()
        events = await collect(handle)
        assert await handle.wait() == 0
        return handle, events

    handle, events = asyncio.run(main())
    # The task text is the first prompt; Looper's instructions are in the process's system prompt, not the prompt.
    assert [json.loads(line) for line in s.prompt_log.read_text().splitlines()] == [[{"type": "text", "text": TASK}]]
    # The composition's patch carries the instructions at the end of the system prompt, and nothing else changed.
    assert handle.command[:3] == ["dsh", "--profile", "sdk"]
    kinds = [e["type"] for e in events]
    assert kinds[0] == "system" and events[0]["subtype"] == "init" and events[0]["runtime"] == "dsh"
    session = events[0]["session_id"]
    assert session.startswith("w")
    tool_use = next(e for e in events if e["type"] == "assistant"
                    and e["message"]["content"][0]["type"] == "tool_use")
    assert tool_use["message"]["content"][0]["name"] == "bash"
    assert tool_use["message"]["content"][0]["input"] == {"command": "echo hi"}
    tool_result = next(e for e in events if e["type"] == "user")
    assert tool_result["message"]["content"][0] == {
        "type": "tool_result", "tool_use_id": "c1", "content": "hi\n\nexit code 0", "is_error": False}
    usage = [e for e in events if e["type"] == "usage"]
    assert [u["usage"]["input_tokens"] for u in usage] == [100, 100]
    assert usage[0]["usage"]["cache_read_tokens"] == 5 and usage[0]["root_usage_complete"] is True
    final = result_of(events)
    assert final["subtype"] == "success" and final["is_error"] is False
    assert final["result"] == "WORKER-OUTPUT-OK"  # what the Planner reads as the step's output
    assert final["session_id"] == session
    assert final["stop_reason"] == {"kind": "completed"}
    assert final["root_usage_complete"] is True


def test_the_projection_equals_the_headless_stream_parser_on_the_same_records(setup):
    """The sdk path hands the Worker exactly what the runner path's stream parser would for the same turn."""
    s = setup()
    events = asyncio.run(collect(s.run()))
    session = events[0]["session_id"]
    usage = {"inputTokens": 100, "outputTokens": 20, "cacheReadTokens": 5, "cacheWriteTokens": 0, "totalTokens": 125}
    reference = dsh.DshStream(model=events[0]["model"], require_session=True)
    expected: list[dict] = []
    for record in (
        {"type": "session", "sessionId": session, "cwd": str(s.work)},
        {"type": "status", "phase": "turn_start", "turn": 1},
        {"type": "status", "phase": "step_start", "turn": 1, "step": 1},
        {"type": "tool_call", "callId": "c1", "tool": "bash", "input": {"command": "echo hi"}},
        {"type": "tool_result", "callId": "c1", "status": "completed", "result": "hi\n\nexit code 0"},
        {"type": "status", "phase": "step_end", "turn": 1, "step": 1, "usage": usage},
        {"type": "status", "phase": "step_start", "turn": 1, "step": 2},
        {"type": "text", "text": "WORKER-OUTPUT-OK"},
        {"type": "status", "phase": "step_end", "turn": 1, "step": 2, "usage": usage},
        {"type": "status", "phase": "turn_end", "turn": 1, "reason": {"kind": "completed"}},
        {"type": "final", "text": "WORKER-OUTPUT-OK"},
    ):
        expected.extend(reference.translate(record))
    expected.append(reference._result(0))
    assert events == expected


def test_an_entry_that_did_not_activate_stops_the_process_group_and_no_prompt_is_sent(setup):
    s = setup("worker", "--stderr-line", "dsh: plugin looper-dsh-guard did not activate")

    async def main():
        handle = s.run()
        with pytest.raises(RuntimeUnsupported, match="sdk_worker_refused: plugin_inactive"):
            await handle.launch()
        await handle.end()  # idempotent after a failed launch

    asyncio.run(main())
    assert not s.prompt_log.exists(), "a prompt reached the process"
    ((_, process),) = [(k, v) for k, v in s.manager._sessions.items() if hasattr(v, "pid")]
    assert process.proc.poll() is not None
    with pytest.raises(ProcessLookupError):
        os.killpg(process.pid, 0)  # the whole group is gone, not just the leader


def test_a_deny_all_guard_notice_is_the_same_refusal(setup):
    s = setup("worker", "--stderr-line", "LOOPER_GUARD_DENY_ALL: bad config")
    with pytest.raises(RuntimeUnsupported, match="plugin_inactive"):
        asyncio.run(s.run().launch())
    assert not s.prompt_log.exists()


def test_a_tool_set_that_is_not_the_roles_stops_the_run_and_fails_the_step(setup):
    """The backstop for what the stderr check cannot see: the first request's tool names."""
    s = setup("worker", "--tools", "bash,edit,glob,grep,read,write,read_image")
    events = asyncio.run(collect(s.run()))
    final = result_of(events)
    assert final["is_error"] is True
    assert any("sdk_worker_refused: plugin_inactive" in e for e in final["errors"])
    assert final["result"] == ""


def _no_process_left(manager) -> None:
    assert not [p for p in manager._sessions.values() if hasattr(p, "pid") and p.proc.poll() is None]


def test_the_model_shell_and_the_process_carry_the_run_identity_and_an_in_run_refusal_applies(setup, monkeypatch):
    from types import SimpleNamespace

    from looper.agents import ledger_commands

    s = setup("worker")
    report = s.tmp / "report.json"
    s.argv.extend(["--report", str(report)])
    handle = s.run()
    composition = handle._composition
    asyncio.run(_finish(handle))
    assert composition.env["LOOPER_AGENT_RUN"] == "worker"
    assert json.loads(report.read_text())["agent_run"] == "worker"
    shell = next(item for row in composition.patch for item in row.get("insert", [])
                 if item["id"] == "looper-dsh-bash")["config"]["envNames"]
    assert "LOOPER_AGENT_RUN" in shell
    # The same refusal as on the runner path, from the environment the model's shell is given.
    for name in [n for n in os.environ if n.startswith(("LOOPER_", "LOOPX_"))]:
        monkeypatch.delenv(name)
    for name in shell:
        monkeypatch.setenv(name, composition.env[name])
    args = SimpleNamespace(ledger_command="add", session="s", project=None, text="x")
    assert ledger_commands.run(args, lambda a: pytest.fail("a write from an agent run must not reach the database")
                               ) == ledger_commands.REFUSED
    # The variable is the one the runner path sets for the same launch.
    assert s.launch().environment()["LOOPER_AGENT_RUN"] == composition.env["LOOPER_AGENT_RUN"]


def test_a_lease_lost_between_the_fence_check_and_the_process_record_refuses_the_session(setup, monkeypatch):
    s = setup()
    original = SessionManager._reserve

    def reserve(self, session_id, resource_class):
        original(self, session_id, resource_class)
        # What serve's fence does when the lease is lost: fence first, then end every process recorded so far.
        proc_tree.fence_spawns()
        asyncio.run(proc_tree.end_owned(deadline=5))

    monkeypatch.setattr(SessionManager, "_reserve", reserve)

    async def main():
        handle = s.run()
        with pytest.raises(RunStartError, match="lease_lost"):
            await handle.launch()
        with pytest.raises(RuntimeError):
            await handle.channel.start(TASK)

    asyncio.run(main())
    assert not s.prompt_log.exists() or not s.prompt_log.read_text()
    _no_process_left(s.manager)
    assert not [v for v in s.manager._sessions.values() if hasattr(v, "pid")]


def test_a_run_or_task_budget_cap_is_refused_before_any_process_starts(setup):
    s = setup()
    for caps in ({"run_cap": 1.0, "task_cap": None}, {"run_cap": None, "task_cap": 5.0}, {"run_cap": 1.0, "task_cap": 5.0}):
        async def limits(caps=caps):
            return {**caps, "task_spent": 0.0}

        async def main():
            handle = s.run(limits=limits)
            with pytest.raises(RuntimeUnsupported, match="budget_cap_unsupported"):
                await handle.launch()
        asyncio.run(main())
        assert not list(s.manager.session_dir.glob("w*/stderr.log"))
    assert not s.prompt_log.exists()
    # No cap: the run starts as before.
    async def uncapped():
        return {"run_cap": None, "task_cap": None, "task_spent": 0.0}
    assert result_of(asyncio.run(collect(s.run(limits=uncapped))))["subtype"] == "success"


def test_the_record_states_what_the_request_limit_does_on_this_path(setup):
    s = setup()
    limits = s.runtime.launch_record(s.launch())["runtime_limits"]
    assert "never sent" in limits["max_requests"] and "inside the process" in limits["max_requests"]
    assert "budget_cap_unsupported" in json.dumps(limits) and "max_requests" in limits


def test_the_request_count_is_bounded_by_the_runs_limit(setup):
    s = setup()
    final = result_of(asyncio.run(collect(s.run(max_turns=1))))
    assert final["is_error"] is True
    assert any("limit of 1 model requests" in e for e in final["errors"])


def test_a_lost_lease_refuses_new_sessions_and_ends_the_running_one(setup):
    s = setup("worker_hold")

    async def main():
        handle = s.run()
        await handle.launch()
        await handle.channel.start(TASK)
        seen = []
        async for event in handle.channel.events():
            seen.append(event)
            if event["type"] == "user":  # the first step is done; the turn is open and the process is serving
                break
        ((_, process),) = [(k, v) for k, v in s.manager._sessions.items() if hasattr(v, "pid")]
        assert process.proc.poll() is None
        proc_tree.fence_spawns()  # what serve's fence does first when the lease is lost
        await proc_tree.end_owned(deadline=10)
        rest = [event async for event in handle.channel.events()]
        # A session that starts now is refused, through the run path and through the manager.
        with pytest.raises(RunStartError, match="lease_lost"):
            await s.run().launch()
        with pytest.raises(LeaseLost):
            s.manager.start("late", cwd=s.work, provider="p", model="m", command=s.argv)
        return process, rest

    process, rest = asyncio.run(main())
    assert process.proc.poll() is not None
    final = result_of(rest)
    assert final["is_error"] is True and final["result"] == ""


def test_an_uncertain_lease_refuses_new_sessions_but_leaves_the_running_one_alone(setup):
    s = setup()

    async def main():
        first = s.run()
        await first.launch()
        proc_tree.set_lease_uncertain(True)
        with pytest.raises(RunStartError, match="lease_lost"):
            await s.run().launch()
        await first.channel.start(TASK)
        return [event async for event in first.channel.events()]

    assert result_of(asyncio.run(main()))["subtype"] == "success"


@pytest.mark.parametrize("role,access,no_tools", [
    ("reviewer", None, False), ("manager", None, False), ("planner", None, False),
    ("worker", Access.CONSULT, False), ("advisor", Access.ADVISOR, True),
])
def test_other_roles_and_consults_never_take_the_sdk_path(setup, monkeypatch, role, access, no_tools):
    s = setup()
    calls = []
    monkeypatch.setattr(dsh_runner.DshRunnerRuntime, "hosted_run", lambda self, *a, **k: calls.append(1) or "runner")
    monkeypatch.setattr(s.manager, "start", lambda *a, **k: pytest.fail("the sdk transport started a process"))
    base = s.launch(role)
    launch = Launch(base.settings, base.library, role=AgentType(role), access=access, use_id=launch_use_id(AgentType(role)))
    assert launch.no_tools is no_tools
    assert s.run(launch) == "runner" and calls == [1]
    assert not (s.manager.session_dir).exists() or not list(s.manager.session_dir.iterdir())


def test_only_the_worker_role_is_opened_on_the_transport(tmp_path):
    """The flag alone never opens a role the composition has no tool set for."""
    manager = SessionManager(tmp_path / "runtime", ceiling=2)
    try:
        assert real_role_allowed("worker") and real_role_allowed()
        for role in ("manager", "planner", "reviewer", "explorer", "consult", "task_manager", "advisor"):
            assert not real_role_allowed(role), role
            with pytest.raises(RoleRefused):
                manager.start("s-" + role, cwd=tmp_path, provider="p", model="m", role=role,
                              command=[sys.executable, str(FAKE), "--mode", "ready"])
    finally:
        manager.close()
    set_capability(SdkCapability(composition_ready=False))
    assert not real_role_allowed("worker")


def test_other_roles_keep_the_runners_exact_arguments(setup):
    """The Worker adapter changes the Worker's hosted run and nothing else the runner adapter answers."""
    s = setup()
    for role in ("reviewer", "manager", "planner"):
        launch = s.launch(role)
        for name in ("prompt_blocks", "environment"):
            if name == "prompt_blocks":
                a = s.runtime.prompt_blocks(launch, "text", cwd=s.work)
                b = s.base.prompt_blocks(launch, "text", cwd=s.work)
            else:
                a, b = s.runtime.environment(launch), s.base.environment(launch)
            assert a == b, (role, name)
        assert s.runtime.launch_record(launch) == s.base.launch_record(launch)
    reviewer = s.launch("reviewer")
    same = [r.hosted_run(s.exe, cwd=s.work, prompt_file=s.prompt_file, launch=reviewer, max_turns=7, timeout_s=9,
                         session_dir=None, tools=None, limits=None).command for r in (s.runtime, s.base)]
    assert same[0] == same[1]


def test_the_workers_record_names_the_sdk_isolation_and_nothing_else_changes(setup):
    s = setup()
    launch = s.launch("worker")
    record = s.runtime.launch_record(launch)
    assert record["isolation"] == sdk_worker.ISOLATION_ID and record["experimental"] == "dsh_sdk_worker"
    # The limits entry is the one other difference: this path checks the request count as responses arrive.
    assert {k: v for k, v in record.items() if k not in ("isolation", "experimental", "runtime_limits")} == {
        k: v for k, v in s.base.launch_record(launch).items() if k not in ("isolation", "runtime_limits")}


def test_a_launch_the_sdk_path_cannot_serve_is_refused_before_any_process(setup):
    s = setup()
    launch = s.launch("worker")
    for fields in ({"tools": object()}, {"session_dir": s.tmp / "seat"}, {"fork": object()}):
        with pytest.raises(RuntimeUnsupported, match="sdk_worker_refused: agent_room"):
            s.run(launch, **fields)
    assert not s.manager.session_dir.exists() or not list(s.manager.session_dir.iterdir())


def _read_only(launch):
    return Launch(launch.settings, launch.library, role=AgentType.WORKER, access=Access.READ_ONLY, use_id="worker")


def test_a_read_only_worker_is_composed_with_the_read_tools_only(setup):
    s = setup("worker", "--tools", "glob,grep,read")
    handle = s.run(_read_only(s.launch("worker")))
    assert handle._composition.tools == ("glob", "grep", "read")
    guard = next(e for row in handle._composition.patch for e in row.get("insert", [])
                 if e["id"] == "looper-dsh-guard")
    assert guard["config"]["readOnly"] is True and guard["config"]["allow"] == ["glob", "grep", "read"]
    final = result_of(asyncio.run(_finish(handle)))
    assert final["subtype"] == "success"


def test_a_read_only_worker_whose_process_shows_the_shell_is_stopped(setup):
    """The process, not the plan, decides what the model sees: a read-only run that is shown bash is ended."""
    s = setup()  # the fake process advertises the writer tool set
    final = result_of(asyncio.run(_finish(s.run(_read_only(s.launch("worker"))))))
    assert final["is_error"] is True and any("plugin_inactive" in e for e in final["errors"])


def test_a_clean_run_leaves_no_session_directory(setup):
    s = setup()
    asyncio.run(_finish(s.run()))
    assert not list(s.manager.session_dir.iterdir())


def test_a_failed_run_keeps_its_directory_and_log(setup):
    failing = setup("worker", "--tools", "bash,read_image")
    asyncio.run(_finish(failing.run()))
    (kept,) = list(failing.manager.session_dir.iterdir())
    assert (kept / "stderr.log").is_file()


async def _finish(handle):
    events = await collect(handle)
    await handle.wait()
    await handle.end()
    return events


def test_composition_is_ready_for_the_worker_only_when_the_adapter_is_installed(tmp_path, monkeypatch):
    """``enable(worker=True)`` installs the Worker adapter over the runner's and opens only the Worker; stop undoes both."""
    from looper.agents.runtimes import ADAPTERS
    from looper.agents.runtimes import dsh_sdk

    base = dsh_runner.DshRunnerRuntime(None, dsh=tmp_path / "dsh", unavailable="no node here")
    monkeypatch.setitem(ADAPTERS, "dsh", base)
    set_capability(SdkCapability(composition_ready=False))
    owned = dsh_sdk.enable(tmp_path / "runtime", ceiling=1, worker=True)
    try:
        assert isinstance(ADAPTERS["dsh"], sdk_worker.SdkWorkerRuntime) and ADAPTERS["dsh"].manager is owned
        assert dsh_sdk.capability().composition_ready is True
        assert real_role_allowed("worker") and not real_role_allowed("reviewer")
    finally:
        owned.close()
    assert ADAPTERS["dsh"] is base and dsh_sdk.capability().composition_ready is False
    # Without the switch the transport still refuses every role, as before.
    plain = dsh_sdk.enable(tmp_path / "runtime2", ceiling=1)
    try:
        assert not isinstance(ADAPTERS["dsh"], sdk_worker.SdkWorkerRuntime)
        assert dsh_sdk.capability().composition_ready is False
        with pytest.raises(RuntimeUnsupported):
            ADAPTERS["dsh"].hosted_run("dsh", cwd=tmp_path, prompt_file=tmp_path, launch=None, max_turns=1,
                                       timeout_s=1, session_dir=None, tools=None, limits=None)
    finally:
        plain.close()
    assert ADAPTERS["dsh"] is base


def test_the_adapter_needs_the_runner_underneath(tmp_path, monkeypatch):
    from looper.agents.runtimes import ADAPTERS

    monkeypatch.setitem(ADAPTERS, "dsh", dsh.DshRuntime())
    owned = SessionManager(tmp_path / "runtime", ceiling=1)
    try:
        with pytest.raises(RuntimeUnsupported, match="needs the runner adapter"):
            owned.bind_worker_adapter()
    finally:
        owned.close()


# --- the switch --------------------------------------------------------------------------------------------------


def test_the_experimental_switch_is_off_unless_the_file_turns_it_on(tmp_path):
    root = tmp_path / "root"
    assert ops_config.OpsConfig(runtime_root=root, path=root / "server.toml").dsh_sdk_worker == "off"
    for value in ("on", "off"):
        path = tmp_path / f"ops-{value}.toml"
        path.write_text(f'[database]\nurl = "postgresql://u:p@127.0.0.1:1/d"\n[runtimes]\ndsh = "sdk"\n'
                        f'dsh_sdk_worker = "{value}"\n')
        path.chmod(0o600)
        loaded = ops_config.load(ops_config.Flags(runtime_root=root, config=path), environ={},
                                 dotenv=tmp_path / "no.env")
        assert (loaded.dsh_runtime, loaded.dsh_sdk_worker) == ("sdk", value)


def test_the_switch_rejects_other_values_and_round_trips(tmp_path):
    config = ops_config.OpsConfig(runtime_root=tmp_path, path=tmp_path / "server.toml",
                                  database_url="postgresql://u:p@127.0.0.1:1/d", dsh_runtime="sdk",
                                  dsh_sdk_worker="on")
    text = ops_config.render(config)
    assert 'dsh_sdk_worker = "on"' in text
    assert "dsh_sdk_worker" not in ops_config.render(replace(config, dsh_sdk_worker="off"))
    with pytest.raises(ops_config.OpsConfigError, match="off or on"):
        ops_config._off_or_on("yes", "runtimes.dsh_sdk_worker")


@pytest.mark.parametrize("limit", [1, 2, 50])
def test_the_runs_request_limit_is_handed_to_the_in_process_guard(setup, limit):
    handle = setup().run(max_turns=limit)
    guard = next(item for row in handle._composition.patch for item in row.get("insert", [])
                 if item["id"] == "looper-dsh-guard")
    assert guard["config"]["maxRequests"] == limit


# --- steering -------------------------------------------------------------------------------------------------------


@pytest.fixture
def steering():
    from looper.agents.runtimes.dsh_sdk import steer

    service = steer.enable()
    service.listen("http://127.0.0.1:8765")
    yield service
    steer.disable()


def _user_message(session_id: str, message_id: str, kind: str = "looper-steer") -> dict:
    return {"jsonrpc": "2.0", "method": "session.event", "params": {"sessionId": session_id, "event": {
        "type": "user/message", "seq": 40, "time": 0, "data": {"id": message_id, "role": "user",
                                                                "content": [{"type": "text", "text": "x"}],
                                                                "source": {"kind": kind}}}}}


async def _open_turn(handle):
    """Start the held turn and read up to its first tool result: the turn is open and the process is serving."""
    await handle.launch()
    await handle.channel.start(TASK)
    seen = []
    async for event in handle.channel.events():
        seen.append(event)
        if event["type"] == "user":
            return seen
    raise AssertionError("the turn did not open")


def test_without_a_steer_service_a_message_during_the_turn_is_refused_as_before(setup):
    s = setup("worker_hold")

    async def main():
        handle = s.run()
        await _open_turn(handle)
        try:
            return await handle.channel.send("hello")
        finally:
            await handle.end()

    assert asyncio.run(main()) is DeliveryResult.REJECTED


def test_the_patch_gets_a_steer_plugin_only_when_the_service_is_listening(setup, steering):
    s = setup()
    handle = s.run()
    entry = next(e for row in handle._composition.patch for e in row.get("insert", []) if e["id"] == "looper-dsh-steer")
    assert entry["config"]["url"] == "http://127.0.0.1:8765" and entry["config"]["token"].startswith("lst_")
    asyncio.run(handle.end())
    steering.url = None
    assert "looper-dsh-steer" not in [e["id"] for row in s.run()._composition.patch for e in row.get("insert", [])]


def test_a_message_during_the_turn_is_queued_and_counts_as_delivered_only_when_the_process_shows_it(setup, steering):
    s = setup("worker_hold")

    async def main():
        handle = s.run()
        await _open_turn(handle)
        box = handle._mailbox
        assert await handle.channel.send("change course", uuid="msg-1") is DeliveryResult.ACCEPTED
        assert box.pull() == [{"id": "msg-1", "text": "change course"}]  # what the plugin would fetch
        assert handle.dropped_input() == []
        # A user/message with another source, or another id, is not the confirmation.
        for frame in (_user_message(handle._session_id, "msg-1", kind="user"),
                      _user_message(handle._session_id, "someone-else")):
            handle._on_note(frame)
        assert box.state("msg-1").value == "pulled"
        handle._on_note(_user_message(handle._session_id, "msg-1"))
        handle._on_note(_user_message(handle._session_id, "msg-1"))  # a repeat confirms nothing more
        await handle.end()
        return [event async for event in handle.channel.events()]

    events = asyncio.run(main())
    receipts = [e for e in events if e["type"] == "system" and e["subtype"] in ("steer_applied", "steer_dropped")]
    assert [(e["subtype"], e["runner"]["message_id"]) for e in receipts] == [("steer_applied", "msg-1")]


def test_a_message_the_turn_never_took_in_is_dropped_and_returned_to_the_planner(setup, steering):
    s = setup("worker_hold")

    async def main():
        handle = s.run()
        await _open_turn(handle)
        assert await handle.channel.send("never seen", uuid="msg-2") is DeliveryResult.ACCEPTED
        assert await handle.channel.send("reminder", uuid="looper-reminder-1") is DeliveryResult.ACCEPTED
        await handle.end()
        return handle, [event async for event in handle.channel.events()]

    handle, events = asyncio.run(main())
    drops = {e["runner"]["message_id"]: e["runner"]["reason"] for e in events
             if e["type"] == "system" and e["subtype"] == "steer_dropped"}
    assert drops == {"msg-2": "turn_ended", "looper-reminder-1": "turn_ended"}
    assert handle.dropped_input() == ["never seen"]  # a reminder is not Planner input


def test_a_message_the_plugin_hands_back_is_dropped_at_once(setup, steering):
    s = setup("worker_hold")

    async def main():
        handle = s.run()
        await _open_turn(handle)
        await handle.channel.send("late", uuid="msg-3")
        status, answer = steering.handle("POST", "/api/agent/v1/steer/return", f"Bearer {handle._mailbox.token}",
                                         b'{"ids": ["msg-3"]}')
        await asyncio.sleep(0.1)
        await handle.end()
        return handle, status, answer, [event async for event in handle.channel.events()]

    handle, status, answer, events = asyncio.run(main())
    assert (status, answer) == (200, {"returned": ["msg-3"]})
    drops = [e for e in events if e["type"] == "system" and e["subtype"] == "steer_dropped"]
    assert [(e["runner"]["message_id"], e["runner"]["reason"]) for e in drops] == [("msg-3", "no_turn_running")]
    assert handle.dropped_input() == ["late"]


def test_a_message_before_the_turn_or_after_the_run_ended_is_refused(setup, steering):
    s = setup()

    async def main():
        handle = s.run()
        await handle.launch()
        early = await handle.channel.send("before the turn")
        await handle.channel.start(TASK)
        async for _ in handle.channel.events():
            pass
        late = await handle.channel.send("after the turn")
        await handle.wait()
        return early, late

    assert asyncio.run(main()) == (DeliveryResult.REJECTED, DeliveryResult.REJECTED)


def test_the_token_stops_working_when_the_run_ends(setup, steering):
    s = setup("worker_hold")

    async def main():
        handle = s.run()
        await _open_turn(handle)
        token = handle._mailbox.token
        assert steering.handle("GET", "/api/agent/v1/steer", f"Bearer {token}", b"")[0] == 200
        await handle.end()
        return steering.handle("GET", "/api/agent/v1/steer", f"Bearer {token}", b"")[0]

    assert asyncio.run(main()) == 401


def test_a_failed_composition_does_not_leave_a_live_token(setup, steering, monkeypatch):
    s = setup()
    monkeypatch.setattr(sdk_worker, "compose", lambda **kw: (_ for _ in ()).throw(
        sdk_worker.CompositionRefused("synthetic")))
    with pytest.raises(RuntimeUnsupported):
        s.run()
    assert steering._mailboxes == {}


def test_any_failure_before_the_run_exists_leaves_no_live_token(setup, steering, monkeypatch):
    s = setup()
    monkeypatch.setattr(sdk_worker, "compose", lambda **kw: (_ for _ in ()).throw(OSError("synthetic")))
    with pytest.raises(OSError):
        s.run()
    assert steering._mailboxes == {}


def test_a_message_gets_one_dropped_receipt_however_often_it_is_reported(setup, steering):
    s = setup()
    handle = s.run()
    events: list[dict] = []
    handle._sent["m1"] = "late"
    handle._steer_drop("m1", "no_turn_running", emit=events.append)
    handle._steer_drop("m1", "turn_ended", emit=events.append)
    assert [e["runner"]["reason"] for e in events] == ["no_turn_running"] and handle.dropped_input() == ["late"]
    asyncio.run(handle.end())


# -- the Worker's wiring to the admission gateway ---------------------------------------------------------------------


def _launched(s, monkeypatch=None):
    """A run launched on the fake process, with the fake's report of what it was given."""
    report = s.tmp / "gateway-report.json"
    s.argv.extend(["--report", str(report)])
    handle = s.run()
    asyncio.run(handle.launch())
    return handle, json.loads(report.read_text())


def test_the_workers_process_gets_the_gateway_and_a_token_over_the_channel_and_never_the_key(setup):
    from looper.agents.runtimes.dsh_sdk_composition import GATEWAY_FD_ENV, KEY_ENV

    s = setup("worker")
    handle, report = _launched(s)
    grant = handle._grant
    try:
        assert grant is not None
        provider_key = "test-dsh-key"  # the key tests/test_dsh_runtime.py gives the launch's provider
        # Nothing in the process's environment names or holds the key; the token is on the channel only.
        assert KEY_ENV not in report["env"]
        assert provider_key not in json.dumps(report["env"])
        assert report["has_api_key"] is False
        assert GATEWAY_FD_ENV in report["env"]
        assert report["gateway_token"] == grant.token
        assert grant.token not in json.dumps(report["env"])
        # The composition points the provider at this run's gateway session, with no key of its own.
        assert handle._composition.gateway is True
        assert provider_key not in json.dumps(handle._composition.patch)
        assert grant.base_url.startswith("http://127.0.0.1:") and grant.base_url.endswith("/" + handle._session_id)
        assert grant.api_key == provider_key
    finally:
        asyncio.run(handle.end())


def test_the_end_of_a_run_revokes_its_grant_and_the_gateway_then_refuses_its_token(setup):
    import httpx

    s = setup("worker")
    handle = s.run()
    grant = handle._grant
    asyncio.run(_finish(handle))
    assert grant.revoked is True
    response = httpx.post(grant.base_url + "/v1/messages", content=b"{}", headers={"x-api-key": grant.token},
                          timeout=10, trust_env=False)
    assert response.status_code in (401, 403, 409), response.status_code  # refused, and never forwarded
    assert response.status_code != 200


def test_the_gateway_admits_a_request_only_while_looper_has_a_turn_open_on_the_session(setup):
    s = setup("worker")
    assert s.manager.turn_open("w-unknown") is False
    handle = s.run()
    grant = handle._grant
    assert grant.turn_open() is False  # registered, nothing launched yet
    asyncio.run(handle.launch())
    try:
        assert handle._process.state is sdk_process.ProcessState.READY
        assert grant.turn_open() is False  # up and idle: no turn Looper opened
    finally:
        asyncio.run(handle.end())
    assert grant.turn_open() is False  # the session is gone


def test_a_turn_in_progress_is_what_the_grant_reports_as_open(setup, monkeypatch):
    s = setup("worker")
    handle = s.run()
    asyncio.run(handle.launch())
    try:
        monkeypatch.setattr(handle._process, "_state", sdk_process.ProcessState.RUNNING)
        assert handle._grant.turn_open() is True
        assert s.manager.turn_open(handle._session_id) is True
    finally:
        monkeypatch.undo()
        asyncio.run(handle.end())
