"""Regression tests for remote SSH port forwarding, subprocess cancellation cleanup,
worktree diff bounded streaming/parsing, and session prompt inspect contracts.
"""

from __future__ import annotations

import asyncio
import socket
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import env_doctor, env_provider, git_safe, remote_exec, remote_worktree, worktree_diff, workspace_hooks
from looper.agents.ops import ErrorCode, PublicOpError
from looper.agents.v1_domains import remote_worktree as v1_remote_worktree
from looper.agents.v1_domains import sessions as v1_sessions
from looper.agents.v1_domains import worktree_diff as v1_worktree_diff
from looper.db import execution_hosts as db_execution_hosts
from looper.db import system_settings as db_settings
from looper.db import worktree_diff_comments as db_comments


def _sample_target(host_id: str = "host-1", name: str = "devbox-1") -> remote_exec.ResolvedExecutionTarget:
    return remote_exec.ResolvedExecutionTarget(
        name=name,
        host_kind="ssh_devbox",
        host_id=host_id,
        ssh_host="devbox.example.invalid",
        remote_workdir="/srv/work",
        is_remote=True,
    )


class _DummyStream:
    def __init__(self, chunks: list[bytes], *, gate: asyncio.Event | None = None) -> None:
        self._chunks = list(chunks)
        self._gate = gate
        self.reads = 0

    async def read(self, n: int = -1) -> bytes:
        del n
        if self._gate is not None:
            await self._gate.wait()
        self.reads += 1
        if not self._chunks:
            return b""
        return self._chunks.pop(0)


class _FakeForwardProc:
    def __init__(self, *, stderr_data: bytes = b"", exit_code: int | None = None) -> None:
        self.returncode: int | None = exit_code
        self.terminated = 0
        self.killed = 0
        self.waited = 0
        self.stderr = _DummyStream([stderr_data] if stderr_data else [])

    def terminate(self) -> None:
        self.terminated += 1
        if self.returncode is None:
            self.returncode = -15

    def kill(self) -> None:
        self.killed += 1
        if self.returncode is None:
            self.returncode = -9

    async def wait(self) -> int:
        self.waited += 1
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


def test_port_forward_waits_for_loopback_readiness_and_fails_when_never_ready(monkeypatch):
    target = _sample_target()
    monkeypatch.setattr(remote_worktree, "resolve_verified_remote_host", AsyncMock(return_value=target))
    monkeypatch.setattr(remote_worktree, "SSH_FORWARD_STARTUP_WAIT_SECONDS", 0.25)

    # Case 1: SSH binds local port after a short delay -> succeeds only after listening.
    async def run_slow_ready() -> None:
        server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server_sock.bind(("127.0.0.1", 0))
        bound_port = int(server_sock.getsockname()[1])
        server_sock.close()

        delayed_server: asyncio.Server | None = None
        proc = _FakeForwardProc()

        async def bind_later() -> None:
            nonlocal delayed_server
            await asyncio.sleep(0.06)
            delayed_server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", bound_port)

        async def fake_spawn(*args, **kwargs):
            del args, kwargs
            asyncio.create_task(bind_later())
            return proc

        monkeypatch.setattr(remote_worktree, "_allocate_loopback_port", lambda: bound_port)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)

        mgr = remote_worktree.PortForwardManager(ready_timeout_seconds=2.0, probe_interval_seconds=0.02)
        try:
            view = await mgr.start(host_id="host-1", remote_port=3000, task_id="task-ready")
            assert view["local_port"] == bound_port
            assert view["healthy"] is True
            assert delayed_server is not None
        finally:
            await mgr.stop_all()
            if delayed_server is not None:
                delayed_server.close()
                await delayed_server.wait_closed()

    asyncio.run(run_slow_ready())

    # Case 2: SSH process stays alive but never binds the local port -> times out, kills proc, frees slot.
    async def run_never_ready() -> None:
        proc = _FakeForwardProc()

        async def fake_spawn(*args, **kwargs):
            del args, kwargs
            return proc

        monkeypatch.setattr(remote_worktree, "_allocate_loopback_port", lambda: 1)
        monkeypatch.setattr(remote_worktree, "_probe_loopback_port", AsyncMock(return_value=False))
        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)

        mgr = remote_worktree.PortForwardManager(ready_timeout_seconds=0.08, probe_interval_seconds=0.02)
        with pytest.raises(PublicOpError) as exc:
            await mgr.start(host_id="host-1", remote_port=3000, task_id="task-timeout")
        assert exc.value.code is ErrorCode.UNAVAILABLE
        assert exc.value.details.get("reason") == "port_forward_not_ready"
        assert proc.terminated == 1
        assert proc.waited >= 1
        assert mgr.active_for_host("host-1") == []
        assert not mgr.has_active_or_pending()

    asyncio.run(run_never_ready())


def test_port_forward_retries_on_local_port_conflict(monkeypatch):
    target = _sample_target()
    monkeypatch.setattr(remote_worktree, "resolve_verified_remote_host", AsyncMock(return_value=target))
    monkeypatch.setattr(remote_worktree, "SSH_FORWARD_STARTUP_WAIT_SECONDS", 0.25)

    ports = iter([18101, 18102])
    monkeypatch.setattr(remote_worktree, "_allocate_loopback_port", lambda: next(ports))

    conflict_proc = _FakeForwardProc(stderr_data=b"bind [127.0.0.1]:18101: Address already in use\n", exit_code=255)
    ok_proc = _FakeForwardProc()
    spawned: list[_FakeForwardProc] = []

    async def fake_spawn(*args, **kwargs):
        del args, kwargs
        proc = conflict_proc if not spawned else ok_proc
        spawned.append(proc)
        return proc

    async def fake_probe(local_port: int, *, timeout: float = 0.25) -> bool:
        del timeout
        return local_port == 18102

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)
    monkeypatch.setattr(remote_worktree, "_probe_loopback_port", fake_probe)

    async def run() -> None:
        mgr = remote_worktree.PortForwardManager(ready_timeout_seconds=1.0, probe_interval_seconds=0.01)
        view = await mgr.start(host_id="host-1", remote_port=3000)
        assert view["local_port"] == 18102
        assert len(spawned) == 2
        await mgr.stop_all()

    asyncio.run(run())


def test_port_forward_concurrent_starts_enforce_atomic_per_host_limit(monkeypatch):
    target = _sample_target()
    monkeypatch.setattr(remote_worktree, "resolve_verified_remote_host", AsyncMock(return_value=target))
    monkeypatch.setattr(remote_worktree, "SSH_FORWARD_STARTUP_WAIT_SECONDS", 0.0)

    spawned: list[_FakeForwardProc] = []

    async def fake_spawn(*args, **kwargs):
        del args, kwargs
        await asyncio.sleep(0)
        proc = _FakeForwardProc()
        spawned.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)

    async def run() -> None:
        mgr = remote_worktree.PortForwardManager()
        results = await asyncio.gather(
            *(mgr.start(host_id="host-1", remote_port=3000 + i) for i in range(6)),
            return_exceptions=True,
        )
        ok = [r for r in results if isinstance(r, dict)]
        errors = [r for r in results if isinstance(r, PublicOpError)]
        assert len(ok) == remote_worktree.MAX_FORWARDS_PER_HOST
        assert len(errors) == 2
        assert all(err.code is ErrorCode.FORBIDDEN for err in errors)
        assert len(spawned) == remote_worktree.MAX_FORWARDS_PER_HOST
        assert len(mgr.active_for_host("host-1")) == remote_worktree.MAX_FORWARDS_PER_HOST

        # Stopping one frees a slot for a new forward.
        await mgr.stop(ok[0]["forward_id"])
        extra = await mgr.start(host_id="host-1", remote_port=4000)
        assert extra["healthy"] is True
        await mgr.stop_all()
        assert mgr.active_for_host("host-1") == []

    asyncio.run(run())


def test_port_forward_and_reverse_tunnel_reap_processes_on_startup_cancellation(monkeypatch):
    target = _sample_target()
    monkeypatch.setattr(remote_worktree, "resolve_verified_remote_host", AsyncMock(return_value=target))
    monkeypatch.setattr(remote_worktree, "SSH_FORWARD_STARTUP_WAIT_SECONDS", 0.25)

    # 1. Forward tunnel startup cancellation
    async def run_forward_cancel() -> None:
        started_event = asyncio.Event()
        proc = _FakeForwardProc()

        async def fake_spawn(*args, **kwargs):
            del args, kwargs
            started_event.set()
            return proc

        async def slow_probe(local_port: int, *, timeout: float = 0.25) -> bool:
            del local_port, timeout
            await asyncio.sleep(5.0)
            return False

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)
        monkeypatch.setattr(remote_worktree, "_probe_loopback_port", slow_probe)

        mgr = remote_worktree.PortForwardManager(ready_timeout_seconds=5.0)
        task = asyncio.create_task(mgr.start(host_id="host-1", remote_port=3000))
        await started_event.wait()
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert proc.terminated == 1
        assert proc.waited >= 1
        assert mgr.active_for_host("host-1") == []
        assert not mgr.has_active_or_pending()

    asyncio.run(run_forward_cancel())

    # 2. Reverse tunnel startup cancellation inside __aenter__
    async def run_reverse_cancel() -> None:
        reading_event = asyncio.Event()
        term_calls = 0

        class _BlockingStderr:
            async def readline(self) -> bytes:
                reading_event.set()
                await asyncio.sleep(5.0)
                return b""

        class _FakeReverseProc:
            def __init__(self) -> None:
                self.pid = 424242
                self.returncode: int | None = None
                self.stderr = _BlockingStderr()

        fake_proc = _FakeReverseProc()

        async def fake_spawn(*args, **kwargs):
            del args, kwargs
            return fake_proc

        async def fake_terminate_group(proc):
            nonlocal term_calls
            term_calls += 1
            proc.returncode = -15
            return b"", b""

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)
        monkeypatch.setattr(workspace_hooks, "_terminate_subprocess_group", fake_terminate_group)

        tunnel = remote_exec.SshReverseTunnel("devbox.example.invalid", local_broker_port=19000)

        async def enter_tunnel() -> None:
            async with tunnel:
                pass

        task = asyncio.create_task(enter_tunnel())
        await reading_event.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert term_calls == 1
        assert tunnel._proc is None
        assert not tunnel.is_alive

    asyncio.run(run_reverse_cancel())


def test_port_forward_lifecycle_cleanup_on_shutdown_worktree_and_feature_disable(monkeypatch):
    target = _sample_target()
    monkeypatch.setattr(remote_worktree, "resolve_verified_remote_host", AsyncMock(return_value=target))
    monkeypatch.setattr(remote_worktree, "SSH_FORWARD_STARTUP_WAIT_SECONDS", 0.0)

    procs: list[_FakeForwardProc] = []

    async def fake_spawn(*args, **kwargs):
        del args, kwargs
        p = _FakeForwardProc()
        procs.append(p)
        return p

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)

    async def run() -> None:
        mgr = remote_worktree.PortForwardManager()
        f1 = await mgr.start(host_id="host-1", remote_port=3000, task_id="task-a", worktree_key="remote:devbox-1:/srv/work/wt1")
        f2 = await mgr.start(host_id="host-1", remote_port=3001, task_id="task-b", worktree_key="remote:devbox-1:/srv/work/wt2")

        # Worktree path cleanup reaps matching remote:<host>:<path> forward.
        reaped_wt = await mgr.stop_for_worktree_path("/srv/work/wt1")
        assert reaped_wt == 1
        assert procs[0].terminated == 1
        assert not mgr.has_forward(f1["forward_id"])

        # Shutdown stops remaining forwards and rejects new ones.
        reaped_all = await mgr.shutdown()
        assert reaped_all == 1
        assert procs[1].terminated == 1
        assert not mgr.has_forward(f2["forward_id"])
        with pytest.raises(PublicOpError) as exc:
            await mgr.start(host_id="host-1", remote_port=3002)
        assert exc.value.code is ErrorCode.UNAVAILABLE
        assert exc.value.details.get("reason") == "shutting_down"

        # Reopen allows new forwards; disabling preview toggle via API still allows stopping existing forward.
        mgr.reopen()
        f3 = await mgr.start(host_id="host-1", remote_port=3003)
        monkeypatch.setattr(remote_worktree, "get_port_forward_manager", lambda: mgr)
        monkeypatch.setattr(db_execution_hosts, "is_remote_execution_enabled", AsyncMock(return_value=True))
        monkeypatch.setattr(db_settings, "get_settings", AsyncMock(return_value={remote_worktree.REMOTE_WORKTREE_PREVIEW_ENABLED_KEY: "false"}))
        op = next(o for o in v1_remote_worktree.OPERATIONS if o.operation_id == "remote_worktree.port_forward_stop")
        stopped = await v1_remote_worktree.run(None, op, {"forward_id": f3["forward_id"]}, None, {})
        assert stopped == {"forward_id": f3["forward_id"], "stopped": True}

    asyncio.run(run())


def test_readonly_git_and_ssh_commands_reap_subprocess_on_external_cancel(monkeypatch, tmp_path):
    # 1. worktree_diff._run_git_readonly external cancel
    async def run_git_cancel() -> None:
        entered = asyncio.Event()

        class _SlowGitProc:
            def __init__(self) -> None:
                self.returncode: int | None = None
                self.stdout = None
                self.stderr = None
                self.killed = 0
                self.waited = 0

            async def communicate(self):
                entered.set()
                await asyncio.sleep(5.0)
                return b"", b""

            def kill(self) -> None:
                self.killed += 1
                self.returncode = -9

            async def wait(self) -> int:
                self.waited += 1
                return self.returncode or -9

        proc = _SlowGitProc()
        monkeypatch.setattr(git_safe, "spawn", AsyncMock(return_value=proc))

        task = asyncio.create_task(worktree_diff._run_git_readonly(tmp_path, "status"))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert proc.killed == 1
        assert proc.waited >= 1

    asyncio.run(run_git_cancel())

    # 2. remote_worktree._run_ssh_command external cancel
    async def run_ssh_cancel() -> None:
        entered = asyncio.Event()

        class _SlowSshProc:
            def __init__(self) -> None:
                self.returncode: int | None = None
                self.stdout = None
                self.stderr = None
                self.killed = 0
                self.waited = 0

            async def communicate(self):
                entered.set()
                await asyncio.sleep(5.0)
                return b"", b""

            def kill(self) -> None:
                self.killed += 1
                self.returncode = -9

            async def wait(self) -> int:
                self.waited += 1
                return self.returncode or -9

        proc = _SlowSshProc()
        monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))

        task = asyncio.create_task(remote_worktree._run_ssh_command(_sample_target(), "git status"))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert proc.killed == 1
        assert proc.waited >= 1

    asyncio.run(run_ssh_cancel())

    # 3. env_provider.SshDevboxDriver._run_ssh, env_doctor._default_probe_runner, and verify_remote_health
    async def run_group_cancels() -> None:
        for runner_kind in ("env_provider", "env_doctor", "verify_health"):
            entered = asyncio.Event()
            group_kills = 0

            class _SlowGroupProc:
                def __init__(self) -> None:
                    self.pid = 99999
                    self.returncode: int | None = None

                async def communicate(self):
                    entered.set()
                    await asyncio.sleep(5.0)
                    return b"", b""

            proc = _SlowGroupProc()
            monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))

            async def fake_term_group(p):
                nonlocal group_kills
                group_kills += 1
                p.returncode = -15
                return b"", b""

            monkeypatch.setattr(workspace_hooks, "_terminate_subprocess_group", fake_term_group)

            if runner_kind == "env_provider":
                driver = env_provider.SshDevboxDriver()
                task = asyncio.create_task(driver._run_ssh("devbox.example.invalid", "true", timeout_seconds=10))
            elif runner_kind == "env_doctor":
                task = asyncio.create_task(env_doctor._default_probe_runner(["ssh", "devbox.example.invalid", "true"], 10.0))
            else:
                tunnel = remote_exec.SshReverseTunnel("devbox.example.invalid", local_broker_port=19000)
                tunnel._proc = SimpleNamespace(returncode=None)  # type: ignore[assignment]
                tunnel.allocated_remote_port = 29000
                task = asyncio.create_task(tunnel.verify_remote_health(timeout_seconds=10.0))

            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert group_kills == 1, f"{runner_kind} did not terminate subprocess group on cancel"

    asyncio.run(run_group_cancels())


def test_streaming_patch_cap_stops_early_without_buffering_full_output(monkeypatch):
    # Test both local git_safe.communicate_bounded and remote get_remote_file_patch
    chunk = b"+" + (b"x" * 65535)  # 64 KiB single-line chunk

    class _HugeStreamProc:
        def __init__(self, total_chunks: int = 32) -> None:
            self.returncode: int | None = None
            self.killed = 0
            self.waited = 0
            self.stdout = _DummyStream([chunk] * total_chunks)
            self.stderr = _DummyStream([])

        def kill(self) -> None:
            self.killed += 1
            self.returncode = -9

        async def wait(self) -> int:
            self.waited += 1
            if self.returncode is None:
                self.returncode = 0
            return self.returncode

    async def run() -> None:
        proc = _HugeStreamProc(total_chunks=32)  # 2 MiB total if fully read
        rc, out, err, total_seen, truncated = await git_safe.communicate_bounded(
            proc,
            timeout=5.0,
            max_stdout_bytes=worktree_diff.MAX_FILE_PATCH_BYTES,
            stop_on_limit=True,
        )
        assert truncated is True
        assert len(out) == worktree_diff.MAX_FILE_PATCH_BYTES
        assert err == b""
        assert proc.killed == 1
        assert proc.waited == 1
        # Stopped right after crossing 512 KiB (9 chunks of 64 KiB = 576 KiB), NOT all 32 chunks.
        assert proc.stdout.reads <= 10
        assert total_seen > worktree_diff.MAX_FILE_PATCH_BYTES
        assert rc == -9

        # Remote get_remote_file_patch inherits streaming cap and marks byte_limit_exceeded.
        remote_proc = _HugeStreamProc(total_chunks=32)
        monkeypatch.setattr(remote_worktree, "resolve_verified_remote_host", AsyncMock(return_value=_sample_target()))
        monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=remote_proc))
        res = await remote_worktree.get_remote_file_patch(
            host_id="host-1",
            worktree_path="/srv/work/repo",
            file_path="huge.txt",
            base_ref="HEAD",
        )
        assert res["truncated"] is True
        assert res["truncation_reason"] == "byte_limit_exceeded"
        assert len(res["patch"].encode("utf-8")) <= worktree_diff.MAX_FILE_PATCH_BYTES
        assert remote_proc.killed == 1
        assert remote_proc.stdout.reads <= 10

    asyncio.run(run())


def test_clean_reverted_tracked_file_is_unchanged_not_untracked(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True, capture_output=True)

    tracked = repo / "app.py"
    tracked.write_text("line1\nline2\nline3\n", encoding="utf-8")
    empty_tracked = repo / "empty.txt"
    empty_tracked.write_text("", encoding="utf-8")
    subprocess.run(["git", "add", "app.py", "empty.txt"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo, check=True, capture_output=True)

    untracked = repo / "new_file.py"
    untracked.write_text("hello\nworld\n", encoding="utf-8")

    async def run() -> None:
        # Clean tracked file must report unchanged with 0 additions (NOT untracked).
        res_clean = await worktree_diff.get_file_patch(
            worktree_key="wt-1",
            file_path="app.py",
            allowed_roots={"wt-1": repo},
        )
        assert res_clean["status"] == "unchanged"
        assert res_clean["additions"] == 0
        assert res_clean["hunks"] == []

        # Clean empty tracked file must also report unchanged.
        res_empty = await worktree_diff.get_file_patch(
            worktree_key="wt-1",
            file_path="empty.txt",
            allowed_roots={"wt-1": repo},
        )
        assert res_empty["status"] == "unchanged"
        assert res_empty["additions"] == 0

        # Genuinely untracked file still synthesizes added lines.
        res_new = await worktree_diff.get_file_patch(
            worktree_key="wt-1",
            file_path="new_file.py",
            allowed_roots={"wt-1": repo},
        )
        assert res_new["status"] == "untracked"
        assert res_new["additions"] == 2
        assert len(res_new["hunks"]) == 1

    asyncio.run(run())


def test_remote_base_ref_diff_includes_committed_changes_and_errors_on_numstat_failure(monkeypatch):
    target = _sample_target()
    monkeypatch.setattr(remote_worktree, "resolve_verified_remote_host", AsyncMock(return_value=target))

    # 1. Clean working tree with committed changes relative to base_ref -> all committed files appear.
    async def run_committed_changes() -> None:
        async def fake_ssh(t, cmd, *, timeout=15.0):
            del t, timeout
            if "symbolic-ref" in cmd:
                return 0, b"feature\nabc1234\n", b""
            if "status --porcelain" in cmd:
                return 0, b"", b""  # clean working tree!
            if "diff --numstat" in cmd:
                return 0, b"10\t2\tsrc/a.py\x005\t0\tsrc/b.py\x00", b""
            raise AssertionError(f"unexpected cmd: {cmd}")

        monkeypatch.setattr(remote_worktree, "_run_ssh_command", fake_ssh)
        res = await remote_worktree.list_remote_diff_files(
            host_id="host-1",
            worktree_path="/srv/work/repo",
            base_ref="origin/main",
        )
        assert [f["path"] for f in res["files"]] == ["src/a.py", "src/b.py"]
        assert res["total_additions"] == 15
        assert res["total_deletions"] == 2

    asyncio.run(run_committed_changes())

    # 2. Unborn repo (no HEAD yet) with staged file uses --cached instead of failing against HEAD.
    async def run_unborn_repo() -> None:
        seen_cmds: list[str] = []

        async def fake_ssh(t, cmd, *, timeout=15.0):
            del t, timeout
            seen_cmds.append(cmd)
            if "symbolic-ref" in cmd:
                return 0, b"main\n\n", b""  # empty head_sha
            if "status --porcelain" in cmd:
                return 0, b"A  staged.py\x00", b""
            if "diff --cached --numstat" in cmd:
                return 0, b"7\t0\tstaged.py\x00", b""
            raise AssertionError(f"unexpected cmd: {cmd}")

        monkeypatch.setattr(remote_worktree, "_run_ssh_command", fake_ssh)
        res = await remote_worktree.list_remote_diff_files(host_id="host-1", worktree_path="/srv/work/repo")
        assert len(res["files"]) == 1
        assert res["files"][0]["path"] == "staged.py"
        assert res["files"][0]["additions"] == 7
        assert any("--cached" in c for c in seen_cmds)

    asyncio.run(run_unborn_repo())

    # 3. Unknown base_ref / numstat failure raises explicit error instead of returning 0 files.
    async def run_numstat_failure() -> None:
        async def fake_ssh(t, cmd, *, timeout=15.0):
            del t, timeout
            if "symbolic-ref" in cmd:
                return 0, b"HEAD\nabc1234\n", b""
            if "status --porcelain" in cmd:
                return 0, b"", b""
            if "diff --numstat" in cmd:
                return 128, b"", b"fatal: bad revision 'nonexistent-ref'\n"
            raise AssertionError(f"unexpected cmd: {cmd}")

        monkeypatch.setattr(remote_worktree, "_run_ssh_command", fake_ssh)
        with pytest.raises(PublicOpError) as exc:
            await remote_worktree.list_remote_diff_files(
                host_id="host-1",
                worktree_path="/srv/work/repo",
                base_ref="nonexistent-ref",
            )
        assert exc.value.code is ErrorCode.INVALID
        assert exc.value.details.get("reason") == "invalid_base_ref"

    asyncio.run(run_numstat_failure())


def test_unified_hunk_parser_handles_leading_increment_and_decrement_lines():
    patch = "\n".join([
        "diff --git a/counter.c b/counter.c",
        "--- a/counter.c",
        "+++ b/counter.c",
        "@@ -1,2 +1,2 @@",
        "---i;",
        "+++i;",
        " return i;",
        "diff --git a/other.c b/other.c",
        "--- a/other.c",
        "+++ b/other.c",
    ])

    for parser in (worktree_diff.parse_unified_hunks, remote_worktree._parse_unified_hunks):
        hunks, adds, dels = parser(patch)
        assert adds == 1
        assert dels == 1
        assert len(hunks) == 1
        lines = hunks[0]["lines"]
        assert lines == [
            {"kind": "del", "old_line": 1, "new_line": None, "text": "--i;"},
            {"kind": "add", "old_line": None, "new_line": 1, "text": "++i;"},
            {"kind": "context", "old_line": 2, "new_line": 2, "text": "return i;"},
        ]


def test_worktree_diff_comment_writes_return_consistent_monotonic_version_and_timestamp(monkeypatch):
    monkeypatch.setattr(worktree_diff, "require_enabled", AsyncMock(return_value=None))
    published: list[dict] = []

    class _Broadcaster:
        def publish_topic(self, topic, payload, *, task_id="*"):
            published.append({"topic": topic, "payload": payload, "task_id": task_id})

    server = SimpleNamespace(_broadcaster=_Broadcaster())
    wt_key = "wt-version-test"

    fake_comment = {
        "comment_id": "cmt-1",
        "worktree_key": wt_key,
        "file_path": "a.py",
        "line_start": 1,
        "line_end": 1,
        "side": "new",
        "body": "fix this",
        "code_excerpt": "x = 1",
        "status": "open",
        "session_key": None,
        "injected_run_id": None,
        "injected_at": None,
        "created_by": "operator",
        "created_at": "2027-01-02T00:00:00+00:00",
        "updated_at": "2027-01-02T00:00:00+00:00",
    }
    monkeypatch.setattr(worktree_diff, "create_comment", AsyncMock(return_value=fake_comment))
    monkeypatch.setattr(db_comments, "count_open_comments", AsyncMock(return_value=1))

    list_started = asyncio.Event()
    allow_list_finish = asyncio.Event()

    async def slow_list_comments(**kwargs):
        del kwargs
        list_started.set()
        await allow_list_finish.wait()
        return {"comments": [], "open_count": 0}

    monkeypatch.setattr(worktree_diff, "list_comments", slow_list_comments)

    async def run() -> None:
        list_op = next(o for o in v1_worktree_diff.OPERATIONS if o.operation_id == "worktree_diff.comment_list")
        create_op = next(o for o in v1_worktree_diff.OPERATIONS if o.operation_id == "worktree_diff.comment_create")

        # Start a list read before a concurrent create write finishes.
        list_task = asyncio.create_task(v1_worktree_diff.run(server, list_op, {"worktree_key": wt_key}, None, {}))
        await list_started.wait()

        created = await v1_worktree_diff.run(
            server,
            create_op,
            {"worktree_key": wt_key, "file_path": "a.py", "line_start": 1, "body": "fix this"},
            None,
            {},
        )
        allow_list_finish.set()
        listed = await list_task

        assert created["comments_version"] > listed["comments_version"]
        assert len(published) == 1
        assert published[0]["payload"]["version"] == created["comments_version"]
        assert published[0]["payload"]["ts"] == created["updated_at"]

    asyncio.run(run())


def test_session_prompt_inspect_exposes_missing_body_and_direct_session_llmrec_link():
    async def run() -> None:
        # 1. Missing snapshot blob body must never report captured=True and must mark diff unavailable.
        raw_missing = {
            "source": "snapshot",
            "session": {
                "snapshot_id": "snap-1",
                "session_key": "worker:disp-99",
                "session_kind": "worker",
                "task_id": None,
                "bot_id": None,
                "agent_id": "live-worker-seat-a",
            },
            "system_prompt": {
                "text": "",
                "blob_hash": "sha256-sys",
                "char_count": 120,
                "est_tokens": 30,
                "sections": [],
            },
            "first_user_prompt": {
                "text": "",
                "blob_hash": "sha256-fup",
                "char_count": 40,
                "est_tokens": 10,
                "captured": True,
            },
            "available_sessions": [],
            "revisions": [],
            "diff": {"from_revision": 1, "to_revision": 2, "unified_diff": "-old\n"},
            "llmrec": {"request_count": 0, "task_id": None, "latest_request_id": None},
        }

        async def fake_llmrec_summary(*, task_id=None, agent_id=None, pool=None):
            del pool
            if task_id is None and agent_id == "live-disp-99":
                return {"request_count": 3, "task_id": None, "latest_request_id": 42}
            return {"request_count": 0, "task_id": task_id, "latest_request_id": None}

        normalized = await v1_sessions._finalize_prompt_inspect_result(
            raw_missing,
            arguments={"worker_id": "disp-99"},
            llmrec_summary_fn=fake_llmrec_summary,
        )
        assert normalized["system_prompt"]["availability"] == "missing"
        assert normalized["system_prompt"]["blob_missing"] is True
        assert "sha256-sys" in normalized["system_prompt"]["missing_blob_hashes"]
        assert normalized["first_user_prompt"]["availability"] == "missing"
        assert normalized["first_user_prompt"]["blob_missing"] is True
        assert normalized["first_user_prompt"]["captured"] is False
        assert normalized["diff"]["unavailable"] is True
        assert normalized["diff"]["unified_diff"] == ""
        assert normalized["llmrec"]["request_count"] == 3
        assert normalized["llmrec"]["latest_request_id"] == 42
        assert normalized["llmrec"]["agent_id"] == "live-disp-99"

    asyncio.run(run())
