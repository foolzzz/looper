"""Tests for opt-in declarative worktree lifecycle hooks (``looper/agents/workspace_hooks.py``)."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from looper.agents import task_workspaces as tw
from looper.agents import workspace_hooks as wh


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            *args,
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def test_hooks_disabled_never_reads_repo_yaml_or_runs_commands(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    worktree_dir = tmp_path / "worktree"
    project_dir.mkdir()
    worktree_dir.mkdir()

    # Even a repo YAML that tries to self-enable hooks or has broken syntax is never touched.
    (project_dir / ".looper").mkdir()
    (project_dir / ".looper" / "workspace.yaml").write_text(
        "hooks_enabled: true\nsetup_command: touch pwned.txt\ncopy_files: [secret.txt]\n",
        encoding="utf-8",
    )
    (project_dir / "secret.txt").write_text("top-secret", encoding="utf-8")

    cfg = wh.resolve_hook_config({"hooks_enabled": False}, project_dir)
    assert cfg.hooks_enabled is False
    assert cfg.copy_files == ()
    assert cfg.setup_command == ""

    outcome = asyncio.run(
        wh.run_setup(
            project_dir,
            worktree_dir,
            db_config={
                "hooks_enabled": False,
                "copy_files": ["secret.txt"],
                "setup_command": "touch pwned.txt",
            },
        )
    )
    assert outcome.ran is False
    assert not (worktree_dir / "secret.txt").exists()
    assert not (worktree_dir / "pwned.txt").exists()

    teardown = asyncio.run(
        wh.run_teardown(
            project_dir,
            worktree_dir,
            db_config={"hooks_enabled": False, "teardown_command": "touch torn.txt"},
        )
    )
    assert teardown is None
    assert not (worktree_dir / "torn.txt").exists()


def test_repo_yaml_fallback_merge_and_limits(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / ".looper").mkdir()
    (project_dir / ".looper" / "workspace.yaml").write_text(
        "hooks_enabled: true\n"
        "copy_files:\n"
        "  - .env.local\n"
        "  - config/dev.json\n"
        "setup_command: echo from-yaml\n"
        "teardown_command: echo bye-yaml\n"
        "hook_timeout_seconds: 45\n",
        encoding="utf-8",
    )

    loaded = wh.load_repo_workspace_yaml(project_dir)
    assert "hooks_enabled" not in loaded
    assert loaded["source"] == ".looper/workspace.yaml"
    assert loaded["copy_files"] == [".env.local", "config/dev.json"]
    assert loaded["setup_command"] == "echo from-yaml"
    assert loaded["hook_timeout_seconds"] == 45

    # Explicit DB fields override repo YAML; empty DB fields fall back to YAML.
    merged = wh.resolve_hook_config(
        {
            "hooks_enabled": True,
            "copy_files": [],
            "setup_command": "echo from-db",
            "teardown_command": "",
            "hook_timeout_seconds": None,
        },
        project_dir,
    )
    assert merged.hooks_enabled is True
    assert merged.copy_files == (".env.local", "config/dev.json")
    assert merged.setup_command == "echo from-db"
    assert merged.teardown_command == "echo bye-yaml"
    assert merged.hook_timeout_seconds == 45

    # Exceeding 32 KiB limit is rejected.
    (project_dir / ".looper" / "workspace.yaml").write_text("a" * (wh.MAX_YAML_BYTES + 10), encoding="utf-8")
    with pytest.raises(wh.WorkspaceHookError, match="32768"):
        wh.load_repo_workspace_yaml(project_dir)

    # Symlinked workspace.yaml is refused.
    outside = tmp_path / "outside.yaml"
    outside.write_text("setup_command: echo escaped\n", encoding="utf-8")
    (project_dir / ".looper" / "workspace.yaml").unlink()
    (project_dir / ".looper" / "workspace.yaml").symlink_to(outside)
    with pytest.raises(wh.WorkspaceHookError, match="symlink"):
        wh.load_repo_workspace_yaml(project_dir)


def test_copy_workspace_files_enforces_path_confinement_symlinks_and_caps(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    worktree_dir = tmp_path / "worktree"
    outside_dir = tmp_path / "outside"
    project_dir.mkdir()
    worktree_dir.mkdir()
    outside_dir.mkdir()

    (project_dir / ".env.local").write_text("API_MODE=dev\n", encoding="utf-8")
    (project_dir / "config").mkdir()
    (project_dir / "config" / "local.json").write_text('{"ok": true}\n', encoding="utf-8")

    report = wh.copy_workspace_files(
        project_dir,
        worktree_dir,
        [".env.local", "config/local.json", "optional-missing.txt"],
    )
    assert report.copied == (".env.local", "config/local.json")
    assert report.skipped == ("optional-missing.txt",)
    assert report.total_bytes > 0
    assert (worktree_dir / ".env.local").read_text(encoding="utf-8") == "API_MODE=dev\n"
    assert (worktree_dir / "config" / "local.json").read_text(encoding="utf-8") == '{"ok": true}\n'

    # Path traversal and absolute paths rejected.
    for bad in ("../outside.txt", "config/../../escape.txt", "/etc/passwd", "a\\b.txt", "C:foo", ""):
        with pytest.raises(wh.WorkspaceHookError):
            wh.copy_workspace_files(project_dir, worktree_dir, [bad])

    # Symlink source file refused.
    secret = outside_dir / "secret.txt"
    secret.write_text("nope", encoding="utf-8")
    (project_dir / "link.env").symlink_to(secret)
    with pytest.raises(wh.WorkspaceHookError, match="symlink"):
        wh.copy_workspace_files(project_dir, worktree_dir, ["link.env"])

    # Symlink intermediate directory refused.
    (project_dir / "linked_dir").symlink_to(outside_dir)
    with pytest.raises(wh.WorkspaceHookError, match="symlink"):
        wh.copy_workspace_files(project_dir, worktree_dir, ["linked_dir/secret.txt"])

    # Symlink destination file refused.
    dst_target = outside_dir / "overwrite.txt"
    dst_target.write_text("keep", encoding="utf-8")
    (worktree_dir / ".env.local").unlink()
    (worktree_dir / ".env.local").symlink_to(dst_target)
    with pytest.raises(wh.WorkspaceHookError, match="symlink"):
        wh.copy_workspace_files(project_dir, worktree_dir, [".env.local"])
    assert dst_target.read_text(encoding="utf-8") == "keep"

    # File count cap (32 files).
    too_many = [f"f{i}.txt" for i in range(wh.MAX_COPY_FILES + 1)]
    with pytest.raises(wh.WorkspaceHookError, match="32"):
        wh.copy_workspace_files(project_dir, worktree_dir, too_many)

    # Total size cap (10 MiB).
    big_file = project_dir / "huge.bin"
    big_file.write_bytes(b"x" * (wh.MAX_COPY_TOTAL_BYTES + 1))
    with pytest.raises(wh.WorkspaceHookError, match="limit"):
        wh.copy_workspace_files(project_dir, worktree_dir, ["huge.bin"])


def test_run_hook_command_kills_entire_process_group_on_timeout(tmp_path: Path) -> None:
    # Basic success and env propagation.
    ok_res = asyncio.run(
        wh.run_hook_command(
            "echo $LOOPER_TEST_VAL && pwd",
            tmp_path,
            timeout_seconds=10,
            extra_env={"LOOPER_TEST_VAL": "hello-hook"},
        )
    )
    assert ok_res.ok is True
    assert ok_res.exit_code == 0
    assert ok_res.timed_out is False
    assert "hello-hook" in ok_res.stdout

    # Timeout kills both shell and spawned child process in its process group.
    pid_file = tmp_path / "child.pid"
    cmd = f"sleep 60 & echo $! > {pid_file}; wait"
    res = asyncio.run(wh.run_hook_command(cmd, tmp_path, timeout_seconds=1))
    assert res.ok is False
    assert res.timed_out is True
    assert res.exit_code is None
    assert pid_file.exists()
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())

    # Process group termination should have killed the background sleep child
    # (allow a brief window for kernel/init reaping on Linux containers).
    deadline = time.monotonic() + 2.0
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            alive = False
            break
        stat_file = Path(f"/proc/{child_pid}/stat")
        if stat_file.exists():
            try:
                if ") Z " in stat_file.read_text(encoding="utf-8", errors="ignore"):
                    alive = False
                    break
            except OSError:
                alive = False
                break
        time.sleep(0.05)
    assert not alive, f"child process {child_pid} survived process-group timeout kill"


def test_task_workspaces_prepare_and_finish_opt_in_hooks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.db import task_worktrees as db_task_worktrees, tasks as db_tasks

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".env.local\nsetup.marker\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    (repo / ".env.local").write_text("SECRET_LOCAL=1\n", encoding="utf-8")

    teardown_log = tmp_path / "teardown.log"
    stored: dict[str, dict[str, Any]] = {}
    notes: list[tuple[str, str]] = []

    async def fake_get(task_id: str, *, pool: Any = None) -> dict[str, Any] | None:
        return stored.get(task_id)

    async def fake_save(row: dict[str, Any], *, pool: Any = None) -> None:
        stored[str(row["task_id"])] = dict(row)

    async def fake_set_work_dir(task_id: str, work_dir: str) -> None:
        return None

    async def note(kind: str, text: str) -> None:
        notes.append((kind, text))

    monkeypatch.setattr(db_task_worktrees, "get", fake_get)
    monkeypatch.setattr(db_task_worktrees, "save", fake_save)
    monkeypatch.setattr(db_tasks, "set_work_dir", fake_set_work_dir)

    runtime_root = tmp_path / "runtime"
    env_cfg = {
        "project_id": "proj-1",
        "hooks_enabled": True,
        "copy_files": [".env.local"],
        "setup_command": "echo setup-ok > setup.marker",
        "teardown_command": f"echo teardown-ok > {teardown_log}",
        "hook_timeout_seconds": 30,
    }

    work_dir = asyncio.run(
        tw.prepare(
            {
                "id": "task-hook-1",
                "project_id": "proj-1",
                "work_dir": str(repo),
                "workspace_dir": str(repo),
                "workspace_mode": "worktree",
                "workspace_base": "main",
            },
            runtime_root=runtime_root,
            links=(),
            note=note,
            workspace_env=env_cfg,
        )
    )
    wt_path = Path(work_dir)
    assert (wt_path / ".env.local").read_text(encoding="utf-8") == "SECRET_LOCAL=1\n"
    assert (wt_path / "setup.marker").read_text(encoding="utf-8").strip() == "setup-ok"

    finished = asyncio.run(tw.finish("task-hook-1", completed=True, workspace_env=env_cfg))
    assert finished is not None and finished.state is tw.WorktreeState.REMOVED
    assert teardown_log.read_text(encoding="utf-8").strip() == "teardown-ok"
