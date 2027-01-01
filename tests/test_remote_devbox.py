"""Unit tests for Remote Devbox Worktree Diff, SSH Port-Forwarding, and `loopercli worktree-diff` fix."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper import loopercli
from looper.agents import remote_exec, remote_worktree
from looper.agents.ops import ErrorCode, PublicOpError
from looper.db import execution_hosts as db_execution_hosts


def test_remote_path_and_port_validation_fail_closed():
    # Relative path traversal & forbidden segments
    for bad in ("", "../secret", "a/../../b", "/etc/passwd", ".git/config", "a/.git/HEAD", "a\x00b", "a\\b"):
        with pytest.raises(PublicOpError) as exc:
            remote_worktree.validate_remote_relative_path(bad)
        assert exc.value.code is ErrorCode.INVALID
        assert exc.value.details.get("reason") == "path_traversal_rejected"

    assert remote_worktree.validate_remote_relative_path("src/app/main.py") == "src/app/main.py"

    # Remote worktree_path must stay inside host's allowed remote_workdir
    assert remote_worktree.validate_remote_worktree_path("/srv/work/repo-1", "/srv/work") == "/srv/work/repo-1"
    with pytest.raises(PublicOpError) as exc_esc:
        remote_worktree.validate_remote_worktree_path("/etc/shadow", "/srv/work")
    assert exc_esc.value.code is ErrorCode.FORBIDDEN
    with pytest.raises(PublicOpError):
        remote_worktree.validate_remote_worktree_path("/srv/work/../etc", "/srv/work")

    # Remote port bounds 1024..65535
    for bad_port in (0, 22, 80, 1023, 65536, -1, True):
        with pytest.raises(PublicOpError) as exc_port:
            remote_worktree.validate_remote_port(bad_port)  # type: ignore[arg-type]
        assert exc_port.value.code is ErrorCode.INVALID
    assert remote_worktree.validate_remote_port(3000) == 3000


def test_remote_preview_dual_gate_fail_closed(monkeypatch):
    # Both off -> 403
    monkeypatch.setattr(db_execution_hosts, "is_remote_execution_enabled", AsyncMock(return_value=False))
    remote_worktree.set_remote_worktree_preview_enabled(False)
    with pytest.raises(PublicOpError) as exc1:
        asyncio.run(remote_worktree.require_remote_preview_enabled())
    assert exc1.value.code is ErrorCode.FORBIDDEN

    # remote_execution on, worktree_preview off -> 403
    monkeypatch.setattr(db_execution_hosts, "is_remote_execution_enabled", AsyncMock(return_value=True))
    remote_worktree.set_remote_worktree_preview_enabled(False)
    with pytest.raises(PublicOpError) as exc2:
        asyncio.run(remote_worktree.require_remote_preview_enabled())
    assert exc2.value.code is ErrorCode.FORBIDDEN

    # Both on -> passes
    remote_worktree.set_remote_worktree_preview_enabled(True)
    asyncio.run(remote_worktree.require_remote_preview_enabled())
    remote_worktree.set_remote_worktree_preview_enabled(False)


def test_ssh_port_forward_argv_strictly_loopback():
    target = remote_exec.ResolvedExecutionTarget(
        name="devbox-1",
        host_kind="ssh_devbox",
        host_id="host-1",
        ssh_host="devbox.example.invalid",
        remote_workdir="/srv/work",
        is_remote=True,
    )
    argv = remote_worktree.build_local_port_forward_ssh_argv(target, local_port=18080, remote_port=3000)
    assert "-N" in argv
    assert "ExitOnForwardFailure=yes" in argv
    assert "127.0.0.1:18080:127.0.0.1:3000" in argv
    assert all("0.0.0.0" not in arg for arg in argv)


def test_port_forward_manager_lifecycle_and_limit(monkeypatch):
    target = remote_exec.ResolvedExecutionTarget(
        name="devbox-1",
        host_kind="ssh_devbox",
        host_id="host-1",
        ssh_host="devbox.example.invalid",
        remote_workdir="/srv/work",
        is_remote=True,
    )
    monkeypatch.setattr(remote_worktree, "resolve_verified_remote_host", AsyncMock(return_value=target))
    monkeypatch.setattr(remote_worktree, "SSH_FORWARD_STARTUP_WAIT_SECONDS", 0.0)

    class FakeProc:
        def __init__(self):
            self.returncode = None
            self.terminated = False

        def terminate(self):
            self.terminated = True
            self.returncode = 0

        def kill(self):
            self.returncode = -9

        async def wait(self):
            return self.returncode

    async def fake_spawn(*args, **kwargs):
        return FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)

    async def run_lifecycle():
        mgr = remote_worktree.PortForwardManager()
        created = []
        for i in range(remote_worktree.MAX_FORWARDS_PER_HOST):
            view = await mgr.start(host_id="host-1", remote_port=3000 + i, task_id="task-pf-1")
            assert view["local_url"].startswith("http://127.0.0.1:")
            assert view["healthy"] is True
            created.append(view["forward_id"])

        # 5th forward on same host must be rejected
        with pytest.raises(PublicOpError) as exc_lim:
            await mgr.start(host_id="host-1", remote_port=4000, task_id="task-pf-1")
        assert exc_lim.value.code is ErrorCode.FORBIDDEN

        assert len(mgr.list_forwards(task_id="task-pf-1")) == remote_worktree.MAX_FORWARDS_PER_HOST
        stopped_one = await mgr.stop(created[0])
        assert stopped_one["stopped"] is True
        stopped_rest = await mgr.stop_for_task("task-pf-1")
        assert stopped_rest == remote_worktree.MAX_FORWARDS_PER_HOST - 1
        assert mgr.list_forwards() == []

    asyncio.run(run_lifecycle())


@pytest.mark.parametrize(
    "cli_args,expected_path",
    [
        (["worktree-diff", "files", "wt-1"], "/api/v1/worktree_diff/files"),
        (["worktree-diff", "patch", "wt-1", "src/main.py"], "/api/v1/worktree_diff/file_patch"),
        (["worktree-diff", "comments", "wt-1", "--status", "open"], "/api/v1/worktree_diff/comment_list"),
        (["worktree-diff", "inject", "wt-1", "--delivery", "steer"], "/api/v1/worktree_diff/comments_inject"),
    ],
)
def test_loopercli_worktree_diff_dispatches_cleanly(monkeypatch, cli_args, expected_path):
    calls = []

    class FakeApi:
        def call(self, method, path, body):
            calls.append((method, path, body))
            return 200, {"ok": True}

    ctx = SimpleNamespace(api=lambda: FakeApi(), as_json=True, session=None)
    parser = loopercli.build_parser(loopercli.HAND_COMMANDS)
    parsed = parser.parse_args(cli_args)
    monkeypatch.setattr(loopercli, "finish", lambda status, answer, as_json, session: 0)
    cmd = loopercli.HAND_COMMANDS["worktree-diff"]
    rc = cmd.run(parsed, ctx)
    assert rc == 0
    assert len(calls) == 1
    assert calls[0][0] == "POST"
    assert calls[0][1] == expected_path
