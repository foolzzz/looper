"""Vault tool dispatch checks without a database or a running server."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


def test_planner_vault_dispatch_checks_turn_and_live_access(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from looper.agents import vault
    from looper.agents.ops import vault as tools
    from looper.agents.ops import planner

    async def run() -> None:
        config = vault.VaultConfig(tmp_path, ("codex-mem",), None, generated=("codex-mem",))
        access = AsyncMock(return_value=(config, ""))
        monkeypatch.setattr(vault, "for_task", access)
        monkeypatch.setattr(planner, "_roles_on", AsyncMock(return_value=False))
        monkeypatch.setattr(planner.db_tasks, "get_task", AsyncMock(return_value={"status": "running"}))
        perform = AsyncMock(return_value={"bytes": 1})
        refusal = AsyncMock()
        monkeypatch.setattr(tools, "run_tool", perform)
        monkeypatch.setattr(tools, "note_refusal", refusal)
        ops = planner.PlannerOps(SimpleNamespace(), url="http://127.0.0.1:9")
        token = ops.issue("task-1")
        header = f"Bearer {token}"
        assert tools.TOOL_NAMES <= {t["name"] for t in await ops.listing(header)}
        args = {"path": "codex-mem/build.md", "content": "x", "reason": "keep it"}
        assert (await ops.call(header, tools.WRITE, args))["error"]["code"] == "needs_user_turn"
        perform.assert_not_awaited()
        refusal.assert_awaited_once()
        ops.begin_turn(token)
        assert (await ops.call(header, tools.WRITE, args))["status"] == "ok"
        assert perform.await_args.kwargs["who"] == "planner"
        assert perform.await_args.kwargs["task_id"] == "task-1"
        usage = perform.await_args.kwargs["usage"]
        assert (await ops.call(header, tools.READ, {"path": "codex-mem/build.md"}))["status"] == "ok"
        assert perform.await_args.kwargs["usage"] is usage
        access.return_value = (None, "this task's project has the knowledge vault off")
        assert (await ops.call(header, tools.READ, {"path": "codex-mem/build.md"}))["error"]["code"] == "forbidden"
        assert not tools.TOOL_NAMES & {t["name"] for t in await ops.listing(header)}

    asyncio.run(run())


def test_run_vault_dispatch_uses_issued_tools_and_live_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from looper.agents import vault
    from looper.agents.ops import room, vault as tools
    from looper.agents.room import MemberKind, Seat

    async def run() -> None:
        config = vault.VaultConfig(tmp_path, ("codex-mem",), None, generated=("codex-mem",))
        access = AsyncMock(return_value=(config, ""))
        monkeypatch.setattr(vault, "for_task", access)
        perform, refusal = AsyncMock(return_value={"bytes": 1}), AsyncMock()
        monkeypatch.setattr(tools, "run_tool", perform)
        monkeypatch.setattr(tools, "note_refusal", refusal)
        seat = Seat("worker@s1", "worker", MemberKind.WORK, run="worker-1")
        ops = room.RoomOps(SimpleNamespace(), url="http://127.0.0.1:9")
        token = ops.issue("task-1", seat, room=False, vault=config)
        header = f"Bearer {token}"
        assert {t["name"] for t in ops.listing(header)} == tools.TOOL_NAMES
        args = {"path": "codex-mem/build.md", "content": "x", "reason": "keep it"}
        assert (await ops.call(header, tools.WRITE, args))["status"] == "ok"
        assert perform.await_args.kwargs["who"] == "worker@s1"
        assert perform.await_args.kwargs["worker"] == "worker-1"
        assert (await ops.call(header, room.POST, {"kind": "info", "body": "x"}))["error"]["code"] == "forbidden"
        access.return_value = (vault.VaultConfig(tmp_path, (), None), "")
        assert (await ops.call(header, tools.WRITE, args))["error"]["code"] == "forbidden"
        refusal.assert_awaited_once()
        readonly = ops.issue("task-1", seat, room=False, vault=vault.VaultConfig(tmp_path, (), None))
        access.return_value = (config, "")
        assert (await ops.call(f"Bearer {readonly}", tools.WRITE, args))["error"]["code"] == "forbidden"
        ops.revoke_run(seat.run)
        assert not ops.authorized(header)

    asyncio.run(run())


def test_concurrent_writes_of_one_token_cannot_exceed_its_byte_cap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from looper.agents import vault
    from looper.agents.ops import ErrorCode, OpError, vault as tools

    async def run() -> None:
        entered, release = asyncio.Event(), asyncio.Event()

        async def write(config, path, content, expected_sha256, reason, **kwargs):
            entered.set()
            await release.wait()
            return {"path": path, "bytes": len(content.encode("utf-8")), "commit": "a" * 40}

        monkeypatch.setattr(vault, "write", write)
        monkeypatch.setattr(tools, "_activity", AsyncMock())
        config = vault.VaultConfig(tmp_path, ("codex-mem",), None, generated=("codex-mem",))
        usage = tools.VaultUsage(written_bytes=192 * 1024)

        async def call(path: str):
            return await tools.run_tool(config, tools.WRITE, {
                "path": path, "content": "x" * (64 * 1024), "reason": "keep note"},
                task_id="task-1", who="worker@s1", worker="worker-1", usage=usage)

        first = asyncio.create_task(call("codex-mem/first.md"))
        await asyncio.wait_for(entered.wait(), timeout=2)
        second = asyncio.create_task(call("codex-mem/second.md"))
        await asyncio.sleep(0)  # both calls reached the quota boundary before the first write returns
        release.set()
        results = await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), timeout=2)
        assert sum(isinstance(result, dict) for result in results) == 1
        assert sum(isinstance(result, OpError) and result.code is ErrorCode.RATE_LIMITED for result in results) == 1
        assert usage.written_bytes == vault.RUN_WRITE_MAX_BYTES
        tools._activity.assert_awaited_once()

    asyncio.run(run())


def test_expected_sha256_schema_explicitly_accepts_null_for_a_new_note() -> None:
    from looper.agents.ops import check_arguments, vault as tools

    write = next(tool for tool in tools.TOOLS if tool.name == tools.WRITE)
    assert set(write.schema["properties"]["expected_sha256"]["type"]) == {"string", "null"}
    arguments = {"path": "codex-mem/new.md", "content": "new note", "reason": "keep note",
                 "expected_sha256": None}
    assert check_arguments(write.schema, arguments) == arguments


@pytest.mark.parametrize("value", [42, True, []], ids=["integer", "boolean", "array"])
def test_nullable_expected_sha256_still_refuses_non_strings(value: object) -> None:
    from looper.agents.ops import ErrorCode, OpError, check_arguments, vault as tools

    write = next(tool for tool in tools.TOOLS if tool.name == tools.WRITE)
    with pytest.raises(OpError) as caught:
        check_arguments(write.schema, {"path": "codex-mem/new.md", "content": "note", "reason": "keep note",
                                       "expected_sha256": value})
    assert caught.value.code is ErrorCode.INVALID


def test_unchanged_note_neither_uses_the_tokens_budget_nor_records_a_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from looper.agents import vault
    from looper.agents.ops import vault as tools

    async def run() -> None:
        result = {"path": "codex-mem/build.md", "bytes": 4, "commit": None, "unchanged": True}
        monkeypatch.setattr(vault, "write", AsyncMock(return_value=result))
        activity = AsyncMock()
        monkeypatch.setattr(tools, "_activity", activity)
        usage = tools.VaultUsage(written_bytes=1024)
        returned = await tools.run_tool(vault.VaultConfig(tmp_path, ("codex-mem",), None, generated=("codex-mem",)), tools.WRITE,
                                        {"path": result["path"], "content": "note", "reason": "keep note"},
                                        task_id="task-1", who="planner", worker="planner-task-1", usage=usage)
        assert returned == result
        assert usage.written_bytes == 1024
        activity.assert_not_awaited()

    asyncio.run(run())


def test_activity_failure_does_not_undo_a_real_write_or_its_budget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from looper.agents import vault
    from looper.agents.ops import vault as tools
    from looper.db import activity

    async def run() -> None:
        (tmp_path / "codex-mem").mkdir()
        monkeypatch.setattr(vault, "_git_root_sync", lambda root: None)
        record = AsyncMock(side_effect=RuntimeError("activity is unavailable"))
        monkeypatch.setattr(activity, "insert_activity", record)
        usage = tools.VaultUsage()
        content = "Build with make gen."
        result = await tools.run_tool(vault.VaultConfig(tmp_path, ("codex-mem",), None, generated=("codex-mem",)), tools.WRITE,
                                      {"path": "codex-mem/build.md", "content": content, "reason": "keep note"},
                                      task_id="task-1", who="planner", worker="planner-task-1", usage=usage)
        assert (tmp_path / "codex-mem/build.md").read_text() == content
        assert result["bytes"] == len(content.encode("utf-8"))
        assert usage.written_bytes == result["bytes"]
        record.assert_awaited_once()
        assert record.await_args.kwargs["summary"].startswith("Vault: planner wrote codex-mem/build.md")

    asyncio.run(run())


def test_cancelling_a_write_waits_for_its_budget_and_activity_before_returning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from looper.agents import vault
    from looper.agents.ops import vault as tools

    async def run() -> None:
        entered, release = asyncio.Event(), asyncio.Event()
        finished = False

        async def write(config, path, content, expected_sha256, reason, **kwargs):
            nonlocal finished
            entered.set()
            await release.wait()
            finished = True
            return {"path": path, "bytes": len(content.encode("utf-8")), "commit": "a" * 40}

        monkeypatch.setattr(vault, "write", write)
        activity = AsyncMock()
        monkeypatch.setattr(tools, "_activity", activity)
        usage = tools.VaultUsage()
        pending = asyncio.create_task(tools.run_tool(
            vault.VaultConfig(tmp_path, ("codex-mem",), None, generated=("codex-mem",)), tools.WRITE,
            {"path": "codex-mem/build.md", "content": "note", "reason": "keep note"},
            task_id="task-1", who="planner", worker="planner-task-1", usage=usage))
        await asyncio.wait_for(entered.wait(), timeout=2)
        pending.cancel()
        await asyncio.sleep(0)
        assert not pending.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(pending, timeout=2)
        assert finished
        assert usage.written_bytes == 4
        activity.assert_awaited_once_with(
            "task-1", "planner-task-1", "Vault: planner wrote codex-mem/build.md (commit aaaaaaaaaaaa): keep note")

    asyncio.run(run())


def test_git_hook_output_stays_out_of_task_activity(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from looper.agents import vault
    from looper.agents.ops import vault as tools
    from looper.db import activity
    from tests.test_vault import git

    import os
    monkeypatch.setenv("PATH", os.defpath + os.pathsep + os.environ.get("PATH", ""))
    root = tmp_path / "vault"
    (root / "codex-mem").mkdir(parents=True)
    git(root, "init")
    git(root, "config", "user.name", "Vault Tester")
    git(root, "config", "user.email", "vault@example.test")
    git(root, "config", "core.hooksPath", str(root / ".git/hooks"))
    (root / "seed.md").write_text("Synthetic seed\n")
    git(root, "add", "--", "seed.md")
    git(root, "-c", "commit.gpgsign=false", "commit", "-qm", "Synthetic seed")
    hook = root / ".git/hooks/pre-commit"
    first_line = "SECRET-123" + "x" * 300
    hook.write_text(f"#!/bin/sh\necho {first_line} >&2\necho second-line >&2\nexit 1\n")
    hook.chmod(0o755)
    record = AsyncMock()
    monkeypatch.setattr(activity, "insert_activity", record)
    usage = tools.VaultUsage()
    result = asyncio.run(tools.run_tool(
        vault.check_config({"path": str(root), "writable": ["codex-mem"], "generated_folders": ["codex-mem"]}), tools.WRITE,
        {"path": "codex-mem/build.md", "content": "synthetic note", "reason": "keep note"},
        task_id="task-1", who="planner", worker="planner-task-1", usage=usage))
    assert result["commit"] is None and result["reason"] == "hook_rejected"
    assert result["state"] == "blocked" and result["bytes"] == 0
    assert "SECRET-123" not in result["note"] and "second-line" not in result["note"]
    assert not (root / "codex-mem/build.md").exists()
    record.assert_awaited_once()
    summary = record.await_args.kwargs["summary"]
    assert "SECRET-123" not in summary
    assert "blocked: hook_rejected" in summary
    assert usage.written_bytes == 0


@pytest.mark.parametrize(("state", "detail"), [
    ("timed_out", "git timed out"), ("not_repository", "not a git repository"),
])
def test_uncommitted_activity_uses_fixed_state_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, state: str, detail: str,
) -> None:
    from looper.agents import vault
    from looper.agents.ops import vault as tools
    from looper.db import activity

    monkeypatch.setattr(vault, "write", AsyncMock(return_value={
        "path": "codex-mem/build.md", "bytes": 4, "commit": None,
        "git_status": state, "note": "SECRET-123",
    }))
    record = AsyncMock()
    monkeypatch.setattr(activity, "insert_activity", record)
    asyncio.run(tools.run_tool(
        vault.VaultConfig(tmp_path, ("codex-mem",), None, generated=("codex-mem",)), tools.WRITE,
        {"path": "codex-mem/build.md", "content": "note", "reason": "keep note"},
        task_id="task-1", who="planner", worker="planner-task-1", usage=tools.VaultUsage()))
    assert record.await_args.kwargs["summary"] == (
        f"Vault: planner wrote codex-mem/build.md (not committed: {detail}): keep note")


@pytest.mark.parametrize("phase", ["root", "add"])
def test_git_timeout_leaves_main_unchanged_and_records_only_blocked_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, phase: str,
) -> None:
    import subprocess

    from looper.agents import vault
    from looper.agents.ops import vault as tools
    from looper.db import activity

    from tests.test_vault import git

    (tmp_path / "notes").mkdir()
    git(tmp_path, "init")
    git(tmp_path, "config", "user.name", "Vault Tester")
    git(tmp_path, "config", "user.email", "vault@example.test")
    git(tmp_path, "config", "core.hooksPath", str(tmp_path / ".git/hooks"))
    (tmp_path / "seed.md").write_text("Synthetic seed\n")
    git(tmp_path, "add", "--", "seed.md")
    git(tmp_path, "-c", "commit.gpgsign=false", "commit", "-qm", "Synthetic seed")
    original_run = vault._run_git

    def timeout(args, **kwargs):
        if phase == "root" or args[args.index("-C") + 2] == "add":
            raise subprocess.TimeoutExpired(args, vault.GIT_TIMEOUT_SECONDS, stderr="SECRET-123")
        return original_run(args, **kwargs)

    monkeypatch.setattr(vault, "_run_git", timeout)
    record = AsyncMock()
    monkeypatch.setattr(activity, "insert_activity", record)
    result = asyncio.run(tools.run_tool(
        vault.VaultConfig(tmp_path, ("notes",), None, generated=("notes",)), tools.WRITE,
        {"path": "notes/build.md", "content": "note", "reason": "keep note"},
        task_id="task-1", who="planner", worker="planner-task-1", usage=tools.VaultUsage()))
    assert not (tmp_path / "notes/build.md").exists()
    assert result["commit"] is None and result["reason"] == "git_timeout"
    assert result["state"] == "blocked" and result["bytes"] == 0
    assert "SECRET-123" not in result["note"]
    assert record.await_args.kwargs["summary"] == (
        "Vault: planner's commit of notes/build.md blocked: git_timeout")
