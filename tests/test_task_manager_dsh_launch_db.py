"""The task Manager's launch on the DSH runner path: what Looper asks the runner for, what it refuses, and what it
checks the runner set up. The runner itself is a stand-in here (its own enforcement is in
tests/test_dsh_runner_task_manager.py); the tier, the ops and the descriptor are the real ones."""
from __future__ import annotations

import os
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import operator_mcp, outbound_hook, task_conversations_settings
from looper.agents.agent_settings import AgentType
from looper.agents.claude_cli import ResidentTurn
from looper.agents.ops.task_manager import TaskManagerOps, TaskManagerTurnTools
from looper.agents.runtimes import ADAPTERS, dsh
from looper.agents.runtimes.api.loop import ToolCall
from looper.agents.runtimes.dsh_runner import READ_ONLY_TOOLS, RUN_TOOLS, DshRunnerRuntime
from looper.agents.runtimes.runner.session import Descriptor
from looper.agents.tiers import task_manager as tm
from looper.db import tasks
from tests.db_support import run_db
from tests.task_manager_support import NativeTaskManager, Sink, submit_and_wait
from tests.test_dsh_runner_opt_in import launch as dsh_launch

ALL_TOOLS = sorted(RUN_TOOLS)


class FakeBase:
    """The part of a runner session the tier uses; the runner's answers are what a test sets."""

    instances: list[FakeResident] = []
    report = staticmethod(lambda descriptor, cwd: {
        "tools": sorted(descriptor.builtin), "roots": [os.path.realpath(cwd)]})
    admitted = staticmethod(lambda descriptor, names: sorted({*descriptor.builtin, *names}))

    def __init__(self, owner, runtime) -> None:
        self.owner, self.supervisor, self.pid = owner, runtime.supervisor, None
        self._command: list[str] = []
        self._sig = self._tools = self._check = self._cwd = None
        self._started = False
        self.totals = tm.Usage()
        self.turn_mismatch = None
        self.resume_lost = False
        self.stops = self.turns = 0
        self.params: dict = {}
        FakeBase.instances.append(self)

    @property
    def started(self):
        return self._started

    @property
    def command(self):
        return self._command

    @property
    def startup_report(self):
        return self.report(Descriptor.parse(self._command), self._cwd)

    def stale(self, signature):
        return self._started and signature != self._sig

    async def start(self, command, *, cwd, signature, env=None, totals=None, price=None):
        self._command, self._sig, self._cwd, self._started = list(command), signature, cwd, True
        self.params = {"cwd": cwd, "env": dict(env or {}), "command": list(command)}

    def set_turn_tools(self, tools):
        self._tools = tools

    def set_turn_budget(self, **kwargs):
        self.budget = kwargs

    def set_turn_check(self, check):
        self._check = check

    async def run_turn(self, text, on_event, *, tag=None, stop=None, cancel=None):
        self.turns += 1
        names = [spec.name for spec in await self._tools.specs()]
        self.listed = names
        descriptor = Descriptor.parse(self._command)
        self.turn_mismatch = self._check(self.admitted(descriptor, names))
        if self.turn_mismatch:
            return ResidentTurn({"type": "result", "subtype": "error", "is_error": True}, prompt_sent=True)
        await on_event({"type": "system", "subtype": "init", "session_id": "runner-session"})
        await on_event({"type": "stream_event", "event": {"delta": {"type": "text_delta", "text": "hi"}}})
        return ResidentTurn({"type": "result", "subtype": "success", "result": "hi", "session_id": "runner-session"},
                            prompt_sent=True)

    async def stop(self, *, kill=False):
        self._started = False
        self.stops += 1

    async def try_stop_if_idle(self):
        await self.stop()
        return True

    async def stderr_tail(self):
        return ""


class FakeResident(tm._Owned, FakeBase):
    pass


@pytest.fixture
def dshtm(monkeypatch, tmp_path):
    native = NativeTaskManager(monkeypatch, tmp_path)
    binary = tmp_path / "bin" / "dsh"
    binary.parent.mkdir()
    binary.touch(mode=0o700)
    monkeypatch.setenv("PATH", f"{binary.parent}{os.pathsep}{os.environ['PATH']}")
    adapter = DshRunnerRuntime(SimpleNamespace(), dsh=binary.resolve())
    monkeypatch.setitem(ADAPTERS, "dsh", adapter)
    monkeypatch.setattr(tm, "_TaskRunnerResident", FakeResident)
    # The runner path needs the task tools' ops; the real ones, on the test database.
    native.settings = dsh_launch(AgentType.TASK_MANAGER).settings
    FakeBase.instances = []
    FakeBase.report = staticmethod(lambda descriptor, cwd: {
        "tools": sorted(descriptor.builtin), "roots": [os.path.realpath(cwd)]})
    FakeBase.admitted = staticmethod(lambda descriptor, names: sorted({*descriptor.builtin, *names}))
    native.ops = TaskManagerOps(SimpleNamespace(task_router=None, bus=None), url="http://127.0.0.1:9")
    return native


def _pool(dshtm, tmp_path):
    return tm.TaskManagerPool(tmp_path / "runtime", "claude", ops=dshtm.ops, max_resident=lambda: 2)


def _descriptor(resident) -> Descriptor:
    return Descriptor.parse(resident.params["command"])


def test_a_direct_session_gets_the_run_tools_the_task_roots_and_its_own_token_tools(monkeypatch, tmp_path, dshtm):
    async def check(db):
        task_id, _, directory = await dshtm.create(db)
        pool = _pool(dshtm, tmp_path)
        try:
            sink = await submit_and_wait(pool, task_id)
            assert sink.finals[0] == ("hi", "success")
            (resident,) = FakeBase.instances
            description = _descriptor(resident)
            assert description.role == "task_manager" and description.builtin == RUN_TOOLS
            assert description.add_dirs == () and description.read_only is False
            assert resident.params["cwd"] == str(directory) and Path(directory).is_dir()
            assert "--mcp-config" not in resident.params["command"]
            assert resident.listed == ["task_status", "task_requirement_set"]
            assert pool.agent(task_id).mcp_files == set() and pool.agent(task_id).mcp_fingerprints == {}
        finally:
            await pool.shutdown()
    run_db(check, monkeypatch, timeout=30)


def test_a_direct_session_drops_the_variables_a_cli_direct_session_drops(monkeypatch, tmp_path, dshtm):
    # The runner's unrestricted shell must not inherit the SSH agent socket or a proxy Looper does not control.
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:1")

    async def check(db):
        task_id, _, _ = await dshtm.create(db)
        pool = _pool(dshtm, tmp_path)
        try:
            await submit_and_wait(pool, task_id)
            (resident,) = FakeBase.instances
            env = resident.params["env"]
            assert env and "SSH_AUTH_SOCK" not in env and "HTTPS_PROXY" not in env, sorted(env)
            assert env.get("LOOPER_TASK_MANAGER") == task_id
        finally:
            await pool.shutdown()
    run_db(check, monkeypatch, timeout=30)


def test_a_background_session_is_read_only_with_the_status_tool_only(monkeypatch, tmp_path, dshtm):
    async def check(db):
        task_id, _, _ = await dshtm.create(db, status="running")
        pool = _pool(dshtm, tmp_path)
        try:
            await submit_and_wait(pool, task_id)
            (resident,) = FakeBase.instances
            description = _descriptor(resident)
            assert description.builtin == READ_ONLY_TOOLS and description.read_only is True
            assert resident.listed == ["task_status"]
        finally:
            await pool.shutdown()
    run_db(check, monkeypatch, timeout=30)


@pytest.mark.parametrize("case", ["extra_tool", "missing_tool", "extra_root", "missing_report"])
def test_a_runner_that_reports_other_tools_or_roots_is_refused_before_any_turn(monkeypatch, tmp_path, dshtm, case):
    reports = {
        "extra_tool": lambda d, cwd: {"tools": sorted([*d.builtin, "web_fetch"]), "roots": [os.path.realpath(cwd)]},
        "missing_tool": lambda d, cwd: {"tools": sorted(d.builtin)[1:], "roots": [os.path.realpath(cwd)]},
        "extra_root": lambda d, cwd: {"tools": sorted(d.builtin), "roots": [os.path.realpath(cwd), str(Path.home())]},
        "missing_report": lambda d, cwd: None,
    }
    FakeBase.report = staticmethod(reports[case])

    async def check(db):
        task_id, _, _ = await dshtm.create(db)
        FakeBase.report = staticmethod(reports[case])
        pool = _pool(dshtm, tmp_path)
        try:
            sink = Sink()
            result = await pool.submit(task_id, "reply", message_id="m1", sink=sink)
            assert result.state == "refused" and result.reason.value == "runner_setup_mismatch"
            await sink.done()
            (resident,) = FakeBase.instances
            assert resident.turns == 0 and resident.stops >= 1 and not resident.started
        finally:
            await pool.shutdown()
    run_db(check, monkeypatch, timeout=30)


@pytest.mark.parametrize("admitted", [
    lambda d, names: sorted({*d.builtin, *names, "run_code"}),  # an extra built-in tool
    lambda d, names: sorted({*d.builtin, *names} - {"bash"}),  # a missing one
    lambda d, names: None,  # an acceptance that names no tools at all
], ids=["extra_tool", "missing_tool", "ack_without_tools"])
def test_a_prompt_the_runner_admits_other_tools_for_is_stopped_and_refused(monkeypatch, tmp_path, dshtm, admitted):
    # The stand-in applies the tier's check; the session's own handling of the acceptance is pinned in
    # tests/test_runner_session.py on the real RunnerSession.
    async def check(db):
        task_id, _, _ = await dshtm.create(db)
        FakeBase.admitted = staticmethod(admitted)
        pool = _pool(dshtm, tmp_path)
        try:
            sink = Sink()
            result = await pool.submit(task_id, "reply", message_id="m1", sink=sink)
            await sink.done()
            assert sink.finals[0][1] == "refused" and ("refused", {"reason": tm.RefuseReason.RUNNER_SETUP_MISMATCH}) in sink.events
            assert not FakeBase.instances[0].started and result.state in {"started", "refused"}
        finally:
            await pool.shutdown()
    run_db(check, monkeypatch, timeout=30)


def test_manager_mcp_servers_refuse_a_direct_session_and_no_mcp_config_is_built(monkeypatch, tmp_path, dshtm):
    async def check(db):
        task_id, _, _ = await dshtm.create(db)
        monkeypatch.setattr(task_conversations_settings, "_manager_mcp", ("some-server",))
        built = AsyncMock()
        monkeypatch.setattr(operator_mcp, "library_with_allowed", built)
        pool = _pool(dshtm, tmp_path)
        try:
            sink = Sink()
            result = await pool.submit(task_id, "reply", message_id="m1", sink=sink)
            assert result.state == "refused" and result.reason.value == "mcp_unsupported_on_runtime"
            built.assert_not_called()
            assert not any(resident.started for resident in FakeBase.instances)
        finally:
            await pool.shutdown()
    run_db(check, monkeypatch, timeout=30)


@pytest.mark.parametrize("status", ["draft", "running"])
def test_an_outbound_review_that_is_on_refuses_both_modes(monkeypatch, tmp_path, dshtm, status):
    async def check(db):
        task_id, _, _ = await dshtm.create(db, status=status)
        monkeypatch.setattr(outbound_hook, "known_enabled", lambda: True)
        pool = _pool(dshtm, tmp_path)
        try:
            sink = Sink()
            result = await pool.submit(task_id, "reply", message_id="m1", sink=sink)
            assert result.state == "refused" and result.reason.value == "outbound_review_unavailable"
            assert not any(resident.started for resident in FakeBase.instances)
        finally:
            await pool.shutdown()
    run_db(check, monkeypatch, timeout=30)


def test_the_cli_path_refuses_the_task_manager_with_a_typed_reason(monkeypatch, tmp_path, dshtm):
    cli = dsh.DshRuntime()
    monkeypatch.setitem(ADAPTERS, "dsh", cli)

    async def check(db):
        task_id, _, _ = await dshtm.create(db)
        pool = _pool(dshtm, tmp_path)
        try:
            sink = Sink()
            result = await pool.submit(task_id, "reply", message_id="m1", sink=sink)
            assert result.state == "refused" and result.reason.value == "runtime_unsupported"
            assert FakeBase.instances == []
            with pytest.raises(tm.Refused) as refused:
                await pool.agent(task_id).prepare()
            assert '[runtimes] dsh = "runner"' in str(refused.value) and "only on Claude Code" not in str(refused.value)
        finally:
            await pool.shutdown()
    run_db(check, monkeypatch, timeout=30)


def test_a_task_token_reaches_its_own_task_only(monkeypatch, tmp_path, dshtm):
    async def check(db):
        first, _, _ = await dshtm.create(db, "task-one")
        second, _, _ = await dshtm.create(db, "task-two")
        ops = dshtm.ops
        one, two = TaskManagerTurnTools(ops, ops.issue(first)), TaskManagerTurnTools(ops, ops.issue(second))
        status = (await one.call(ToolCall("c1", "task_status", "{}"))).text
        assert '"task-one"' in status and '"task-two"' not in status
        assert '"task-two"' in (await two.call(ToolCall("c2", "task_status", "{}"))).text
        other = await one.call(ToolCall("c3", "task_status", '{"task_id": "task-two"}'))
        assert other.is_error and "task-two" not in other.text
        unknown = await one.call(ToolCall("c4", "task_delete", "{}"))
        assert unknown.is_error
        forged = TaskManagerTurnTools(ops, "taskmgr.not-issued")
        assert (await forged.call(ToolCall("c5", "task_status", "{}"))).is_error and await forged.specs() == []
        assert [spec.name for spec in await one.specs()] == ["task_status", "task_requirement_set"]
        await tasks.update_task_status(first, "running", pool=db)
        assert [spec.name for spec in await one.specs()] == ["task_status"]
    run_db(check, monkeypatch, timeout=30)
