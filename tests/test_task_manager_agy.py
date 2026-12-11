"""TaskManagerAgent on AgyRuntime via ``_TaskRuntimeResident`` (orchestrated read-only and direct modes)."""

from __future__ import annotations

import asyncio
import json
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import chat_settings, task_conversations_settings, task_manager_runtime
from looper.agents.agent_settings import AgentSettings
from looper.agents.profile_registry import (
    Endpoint, ModelSpec, ProviderSpec, ResolvedAgentProfile, ResolvedModel, RuntimeSpec,
)
from looper.agents.runtimes import ADAPTERS, ApiProtocol, AuthKind, VendorType, agy_login
from looper.agents.runtimes.acp_resident import AcpResidentSession
from looper.agents.runtimes.agy import AgyRuntime
from looper.agents.tiers.task_manager import (
    Refused, RefuseReason, TaskManagerAgent, TaskManagerPool, _TaskRuntimeResident,
)
from tests.db_support import run_db

FAKE = Path(__file__).with_name("fake_agy_acp.py")
MODEL = "gemini-4-carbon-high"


@pytest.fixture(autouse=True)
def _isolate_agy_login_status(monkeypatch):
    monkeypatch.setattr(agy_login, "_status", None)


def _fake_agy_exec(tmp_path: Path, scenario: str = "multi_turn") -> tuple[str, Path]:
    trace = tmp_path / "trace.jsonl"
    script = tmp_path / "agy"
    script.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" --trace "{trace}" --scenario "{scenario}" "$@"\n')
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script), trace


def _agy_settings(executable: str) -> AgentSettings:
    agy = ADAPTERS["agy"]
    provider = ProviderSpec("prov-agy-login", "agy-login", VendorType.AGY_LOGIN, AuthKind.OAUTH, "agy")
    model = ModelSpec(
        "model-agy-tm",
        provider.id,
        MODEL,
        ApiProtocol.OPENAI_RESPONSES,
        input_usd_per_mtok=0.0,
        output_usd_per_mtok=0.0,
        cache_read_usd_per_mtok=0.0,
        cache_write_usd_per_mtok=0.0,
    )
    resolved = ResolvedModel(model, provider, Endpoint(provider.id, model.protocol, ""))
    profile = ResolvedAgentProfile(
        "agent-agy-carbon",
        "agy/gemini-4-carbon-high",
        RuntimeSpec("rt-agy", "agy", "agy", executable, agy.capabilities),
        model.id,
        None,
        resolved_model=resolved,
    )
    return AgentSettings(profile=profile)


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)


class _Sink:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []
        self.finals: list[tuple[str, str]] = []
        self.tools: list[object] = []

    async def delta(self, text: str) -> None:
        del text

    async def tool(self, record) -> None:
        self.tools.append(record)

    async def event(self, kind, payload) -> None:
        self.events.append((kind.value, dict(payload)))

    async def final(self, text: str, outcome: str) -> None:
        self.finals.append((text, outcome))


def test_task_manager_runtime_problem_respects_direct_sandbox_setting(monkeypatch):
    monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox", "not_required")
    assert task_manager_runtime.problem("agy") is None
    notice = task_manager_runtime.notice("agy")
    assert notice is not None and notice["reason"] == task_manager_runtime.NO_SANDBOX_NOTICE_REASON

    monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox", "required")
    assert task_manager_runtime.problem("agy") is task_manager_runtime.Problem.SANDBOX_REQUIRED
    assert task_manager_runtime.notice("agy") is None


def test_task_manager_selects_runtime_resident_and_runs_orchestrated_and_direct_on_agy(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    runtime_root = tmp_path / "rt"
    runtime_root.mkdir()
    exec_dir = tmp_path / "bin"
    exec_dir.mkdir()
    executable, trace = _fake_agy_exec(exec_dir, "multi_turn")

    monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox", "not_required")
    monkeypatch.setattr(task_conversations_settings, "enabled", lambda: True)
    monkeypatch.setattr(task_conversations_settings, "manager_answers", lambda: True)
    monkeypatch.setattr(task_conversations_settings, "manager_mcp", lambda: ())
    monkeypatch.setattr("looper.agents.outbound_hook.known_enabled", lambda: False)
    monkeypatch.setattr("looper.agents.tiers.task_manager.task_manager_settings.load_task_manager_settings",
                        AsyncMock(return_value=_agy_settings(executable)))

    async def check(pool):
        await pool.execute("INSERT INTO projects (id, name) VALUES ('proj-agy-tm', 'Agy TM')")
        # 1. Orchestrated (running task -> read-only resident with --read-only).
        await pool.execute(
            "INSERT INTO tasks (id, project_id, requirement, work_dir, status, workspace_mode) "
            "VALUES ('task-agy-orch', 'proj-agy-tm', 'Orch test', $1, 'running', 'in_place')",
            str(repo),
        )
        # 2. Direct (ready task -> Access.FULL resident when direct sandbox is not_required).
        await pool.execute(
            "INSERT INTO tasks (id, project_id, requirement, work_dir, status, workspace_mode) "
            "VALUES ('task-agy-direct', 'proj-agy-tm', 'Direct test', $1, 'ready', 'in_place')",
            str(repo),
        )

        tm_pool = TaskManagerPool(runtime_root, "claude", max_resident=lambda: 4)
        try:
            # Orchestrated mode: read-only ACP resident.
            orch_sink = _Sink()
            submitted = await tm_pool.submit("task-agy-orch", "check status", message_id="m1", sink=orch_sink)
            assert submitted.state == "started"
            orch_agent = tm_pool.agent("task-agy-orch")
            assert orch_agent.running is not None
            await orch_agent.running
            assert isinstance(orch_agent.resident, _TaskRuntimeResident)
            assert isinstance(orch_agent.resident._inner, AcpResidentSession)
            assert orch_agent.runtime_resident is True and orch_agent.hosted is False
            assert orch_agent.mode == "orchestrated"
            assert "--read-only" in orch_agent.resident.command
            assert orch_sink.finals and orch_sink.finals[0][1] == "success"
            assert "check status" in orch_sink.finals[0][0]

            # Direct mode: Access.FULL, skips Claude Code --settings/gate/readback, preserves dir & ref checks.
            direct_sink = _Sink()
            submitted_d = await tm_pool.submit("task-agy-direct", "inspect repo", message_id="m2", sink=direct_sink)
            assert submitted_d.state == "started"
            direct_agent = tm_pool.agent("task-agy-direct")
            assert direct_agent.running is not None
            await direct_agent.running
            assert isinstance(direct_agent.resident, _TaskRuntimeResident)
            assert direct_agent.mode == "direct"
            assert "--read-only" not in direct_agent.resident.command
            assert "--settings" not in direct_agent.resident.command
            assert direct_sink.finals and direct_sink.finals[0][1] == "success"
            assert "inspect repo" in direct_sink.finals[0][0]
            assert direct_agent.dir_lock is not None

            # Refusal when task_manager_direct_sandbox becomes required.
            monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox", "required")
            req_sink = _Sink()
            refused = await tm_pool.submit("task-agy-direct", "blocked turn", message_id="m3", sink=req_sink)
            assert refused.state == "refused"
            assert refused.reason is RefuseReason.SANDBOX_REQUIRED_RUNTIME_UNSUPPORTED
            assert direct_agent.running is None or direct_agent.running.done()
        finally:
            await tm_pool.shutdown()

    run_db(check, monkeypatch)


def test_task_manager_agy_still_refuses_workspace_hooks(monkeypatch, tmp_path):
    repo = tmp_path / "hooked-repo"
    _init_git_repo(repo)
    hooks = repo / ".agents" / "hooks.json"
    hooks.parent.mkdir(parents=True)
    hooks.write_text("{}", encoding="utf-8")
    runtime_root = tmp_path / "rt"
    runtime_root.mkdir()
    exec_dir = tmp_path / "bin"
    exec_dir.mkdir()
    executable, _ = _fake_agy_exec(exec_dir, "multi_turn")

    monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox", "not_required")
    monkeypatch.setattr(task_conversations_settings, "enabled", lambda: True)
    monkeypatch.setattr(task_conversations_settings, "manager_answers", lambda: True)
    monkeypatch.setattr("looper.agents.outbound_hook.known_enabled", lambda: False)
    monkeypatch.setattr("looper.agents.tiers.task_manager.task_manager_settings.load_task_manager_settings",
                        AsyncMock(return_value=_agy_settings(executable)))

    async def check(pool):
        await pool.execute("INSERT INTO projects (id, name) VALUES ('proj-agy-hook', 'Hooked')")
        await pool.execute(
            "INSERT INTO tasks (id, project_id, requirement, work_dir, status, workspace_mode) "
            "VALUES ('task-agy-hook', 'proj-agy-hook', 'Hook test', $1, 'running', 'in_place')",
            str(repo),
        )
        tm_pool = TaskManagerPool(runtime_root, "claude", max_resident=lambda: 4)
        try:
            sink = _Sink()
            res = await tm_pool.submit("task-agy-hook", "hi", message_id="m1", sink=sink)
            assert res.state == "refused"
            assert res.reason is RefuseReason.RUNTIME_UNSUPPORTED
            assert ".agents/hooks.json" in sink.finals[0][0]
        finally:
            await tm_pool.shutdown()

    run_db(check, monkeypatch)


def test_task_manager_agy_refuses_outbound_review_in_both_orchestrated_and_direct_modes(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    runtime_root = tmp_path / "rt"
    runtime_root.mkdir()
    exec_dir = tmp_path / "bin"
    exec_dir.mkdir()
    executable, _ = _fake_agy_exec(exec_dir, "multi_turn")

    monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox", "not_required")
    monkeypatch.setattr(task_conversations_settings, "enabled", lambda: True)
    monkeypatch.setattr(task_conversations_settings, "manager_answers", lambda: True)
    monkeypatch.setattr(task_conversations_settings, "manager_mcp", lambda: ())
    monkeypatch.setattr("looper.agents.outbound_hook.known_enabled", lambda: True)
    monkeypatch.setattr("looper.agents.tiers.task_manager.task_manager_settings.load_task_manager_settings",
                        AsyncMock(return_value=_agy_settings(executable)))

    async def check(pool):
        await pool.execute("INSERT INTO projects (id, name) VALUES ('proj-agy-out', 'Outbound')")
        await pool.execute(
            "INSERT INTO tasks (id, project_id, requirement, work_dir, status, workspace_mode) "
            "VALUES ('task-agy-out-orch', 'proj-agy-out', 'Orch', $1, 'running', 'in_place'), "
            "       ('task-agy-out-direct', 'proj-agy-out', 'Direct', $1, 'ready', 'in_place')",
            str(repo),
        )
        tm_pool = TaskManagerPool(runtime_root, "claude", max_resident=lambda: 4)
        try:
            for tid, msg in (("task-agy-out-orch", "m1"), ("task-agy-out-direct", "m2")):
                sink = _Sink()
                res = await tm_pool.submit(tid, "hello", message_id=msg, sink=sink)
                assert res.state == "refused", f"expected refusal for {tid}, got {res}"
                assert res.reason is RefuseReason.OUTBOUND_REVIEW_UNAVAILABLE
                assert "Agy" in sink.finals[0][0]
        finally:
            await tm_pool.shutdown()

    run_db(check, monkeypatch)


def test_task_manager_agy_lru_eviction_and_idle_reclaim_cleanup_and_resume(monkeypatch, tmp_path):
    repo1 = tmp_path / "repo1"
    repo2 = tmp_path / "repo2"
    _init_git_repo(repo1)
    _init_git_repo(repo2)
    runtime_root = tmp_path / "rt"
    runtime_root.mkdir()
    exec_dir = tmp_path / "bin"
    exec_dir.mkdir()
    executable, trace = _fake_agy_exec(exec_dir, "multi_turn")

    class _FakeOps:
        def __init__(self) -> None:
            self.issued: list[str] = []
            self.revoked: list[str] = []

        def issue(self, task_id: str) -> str:
            tok = f"tok-{task_id}-{len(self.issued) + 1}"
            self.issued.append(tok)
            return tok

        def revoke(self, token: str) -> None:
            self.revoked.append(token)

        def begin_turn(self, token: str) -> None:
            del token

        def end_turn(self, token: str) -> None:
            del token

        async def library_with_server(self, library, root, token):
            del root, token
            return library

    fake_ops = _FakeOps()
    now = [1000.0]

    monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox", "not_required")
    monkeypatch.setattr(task_conversations_settings, "enabled", lambda: True)
    monkeypatch.setattr(task_conversations_settings, "manager_answers", lambda: True)
    monkeypatch.setattr(task_conversations_settings, "manager_mcp", lambda: ())
    monkeypatch.setattr("looper.agents.outbound_hook.known_enabled", lambda: False)
    monkeypatch.setattr("looper.agents.tiers.task_manager.task_manager_settings.load_task_manager_settings",
                        AsyncMock(return_value=_agy_settings(executable)))

    def _traced_methods() -> list[str]:
        if not trace.exists():
            return []
        methods = []
        for line in trace.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            item = json.loads(line)
            if isinstance(item, dict) and isinstance(item.get("method"), str):
                methods.append(item["method"])
        return methods

    async def check(pool):
        await pool.execute("INSERT INTO projects (id, name) VALUES ('proj-agy-lru', 'LRU')")
        await pool.execute(
            "INSERT INTO tasks (id, project_id, requirement, work_dir, status, workspace_mode) "
            "VALUES ('task-agy-lru-1', 'proj-agy-lru', 'One', $1, 'ready', 'in_place'), "
            "       ('task-agy-lru-2', 'proj-agy-lru', 'Two', $2, 'ready', 'in_place')",
            str(repo1),
            str(repo2),
        )
        tm_pool = TaskManagerPool(
            runtime_root, "claude", ops=fake_ops, max_resident=lambda: 1, clock=lambda: now[0],
        )
        try:
            # 1. Start task 1 (direct mode -> acquires token + dir_lock + saves session_id).
            s1 = _Sink()
            res1 = await tm_pool.submit("task-agy-lru-1", "first turn on one", message_id="m1", sink=s1)
            assert res1.state == "started"
            a1 = tm_pool.agent("task-agy-lru-1")
            await a1.running
            assert s1.finals and s1.finals[0][1] == "success"
            assert a1.resident.started is True
            assert a1.dir_lock is not None
            first_token = a1.token
            assert first_token is not None
            saved_sid = a1.session_id
            assert saved_sid

            # 2. Submit task 2 with max_resident=1 -> must LRU-evict idle task 1 and clean up its resources.
            now[0] += 10.0
            s2 = _Sink()
            res2 = await tm_pool.submit("task-agy-lru-2", "first turn on two", message_id="m2", sink=s2)
            assert res2.state == "started"
            a2 = tm_pool.agent("task-agy-lru-2")
            await a2.running
            assert s2.finals and s2.finals[0][1] == "success"
            assert a1.resident.started is False
            assert a1.token is None and first_token in fake_ops.revoked
            assert a1.dir_lock is None and not a1.mcp_files
            assert a2.resident.started is True

            # 3. Return to task 1 -> evicts task 2 and resumes task 1 via session/load with saved_sid.
            now[0] += 10.0
            s1b = _Sink()
            res1b = await tm_pool.submit("task-agy-lru-1", "second turn on one", message_id="m3", sink=s1b)
            assert res1b.state == "started"
            await a1.running
            assert s1b.finals and s1b.finals[0][1] == "success"
            assert a2.resident.started is False
            assert "--resume" in a1.resident.command and saved_sid in a1.resident.command
            assert "session/load" in _traced_methods()

            # 4. Idle reclaim stops task 1 and releases owner resources, then a later turn resumes via session/load.
            second_token = a1.token
            assert second_token is not None
            now[0] += 1900.0
            await tm_pool.reclaim()
            assert a1.resident.started is False
            assert a1.token is None and second_token in fake_ops.revoked
            assert a1.dir_lock is None and not a1.mcp_files

            loads_before = _traced_methods().count("session/load")
            s1c = _Sink()
            res1c = await tm_pool.submit("task-agy-lru-1", "third turn after reclaim", message_id="m4", sink=s1c)
            assert res1c.state == "started"
            await a1.running
            assert s1c.finals and s1c.finals[0][1] == "success"
            assert _traced_methods().count("session/load") > loads_before
        finally:
            await tm_pool.shutdown()

    run_db(check, monkeypatch)
