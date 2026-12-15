"""Tests for ``looper.agents.task_git_pr`` and ``/api/v1/tasks/{git_status,git_commit_push,pr_status,pr_create}``."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from looper.agents import api_v1, mobile_auth, task_git_pr
from looper.db import tasks, task_worktrees


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def git_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Create a real local git repository with a bare ``origin`` remote on a feature branch."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    remote = tmp_path / "origin.git"
    remote.mkdir()
    _git(remote, "init", "--bare", "-b", "main")

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test Operator")
    _git(repo, "config", "user.email", "operator@example.test")
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("print('v1')\n", encoding="utf-8")
    _git(repo, "add", "README.md", "src/app.py")
    _git(repo, "commit", "-m", "chore: initial commit")
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-u", "origin", "main")
    _git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")

    base_commit = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-b", "feat/git-pr-panel")

    task = {
        "id": "task-1",
        "workspace_dir": str(repo),
        "work_dir": str(repo),
        "workspace_mode": "in_place",
    }
    row: dict[str, Any] | None = None

    async def fake_get_task(task_id: str) -> dict[str, Any] | None:
        return task if task_id == "task-1" else None

    async def fake_get_worktree(task_id: str) -> dict[str, Any] | None:
        return row if task_id == "task-1" else None

    monkeypatch.setattr(tasks, "get_task", fake_get_task)
    monkeypatch.setattr(task_worktrees, "get", fake_get_worktree)
    return repo, remote, task, base_commit


def test_read_git_status_reports_branch_ahead_files_and_commits(git_workspace):
    repo, _remote, _task, _base = git_workspace
    (repo / "src" / "app.py").write_text("print('v2')\n", encoding="utf-8")
    _git(repo, "add", "src/app.py")
    _git(repo, "commit", "-m", "feat: update app to v2")

    (repo / "src" / "app.py").write_text("print('v3')\n", encoding="utf-8")
    (repo / "README.md").write_text("# updated\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    (repo / "notes.txt").write_text("hello\n", encoding="utf-8")

    result = asyncio.run(task_git_pr.read_git_status("task-1"))
    assert result["kind"] == "ok"
    assert result["reason"] is None
    assert result["branch"] == "feat/git-pr-panel"
    assert result["base_branch"] == "main"
    assert result["ahead"] == 1
    assert result["behind"] == 0

    by_path = {f["path"]: f for f in result["files"]}
    assert by_path["README.md"] == {"path": "README.md", "status": "modified", "staged": True}
    assert by_path["src/app.py"] == {"path": "src/app.py", "status": "modified", "staged": False}
    assert by_path["notes.txt"] == {"path": "notes.txt", "status": "untracked", "staged": False}
    assert len(result["commits"]) == 2
    assert result["commits"][0]["subject"] == "feat: update app to v2"
    assert result["commits"][0]["author"] == "Test Operator"

    op = api_v1.find("POST", "/api/v1/tasks/git_status")
    assert op is not None
    assert api_v1.validate_arguments(op.result, result) == result


def test_commit_and_push_stages_only_explicit_paths_and_pushes_to_remote(git_workspace):
    repo, remote, _task, _base = git_workspace
    (repo / "src" / "app.py").write_text("print('v2')\n", encoding="utf-8")
    (repo / "scratch.txt").write_text("leave unstaged\n", encoding="utf-8")

    res = asyncio.run(task_git_pr.commit_and_push(
        "task-1",
        paths=["src/app.py"],
        message="feat: explicit path commit",
        push=False,
    ))
    assert res["ok"] is True
    assert res["pushed"] is False
    assert res["branch"] == "feat/git-pr-panel"
    assert res["commit_sha"] and len(res["commit_sha"]) == 40
    assert res["error"] is None

    # Only src/app.py was committed; scratch.txt remains untracked.
    committed = _git(repo, "show", "--name-only", "--pretty=format:", "HEAD").splitlines()
    assert committed == ["src/app.py"]
    status = asyncio.run(task_git_pr.read_git_status("task-1"))
    assert [f["path"] for f in status["files"]] == ["scratch.txt"]

    # Commit scratch.txt and push to the bare remote.
    push_res = asyncio.run(task_git_pr.commit_and_push(
        "task-1",
        paths=["scratch.txt"],
        message="feat: add scratch and push",
        push=True,
    ))
    assert push_res["ok"] is True
    assert push_res["pushed"] is True
    assert push_res["error"] is None
    remote_head = _git(remote, "rev-parse", "refs/heads/feat/git-pr-panel")
    assert remote_head == push_res["commit_sha"]


@pytest.mark.parametrize("bad_path,expected_fragment", [
    (".env", "secret"),
    (".env.local", "secret"),
    ("config/.env.production", "secret"),
    ("certs/server.pem", "key/certificate"),
    ("certs/private.key", "key/certificate"),
    ("uv.lock", "lock"),
    ("../escape.txt", "traversal"),
    ("/etc/passwd", "absolute"),
    (".", "wildcard"),
])
def test_commit_and_push_rejects_secrets_locks_and_traversal(git_workspace, bad_path, expected_fragment):
    repo, _remote, _task, _base = git_workspace
    before_head = _git(repo, "rev-parse", "HEAD")

    res = asyncio.run(task_git_pr.commit_and_push(
        "task-1",
        paths=[bad_path],
        message="should be rejected",
        push=False,
    ))
    assert res["ok"] is False
    assert expected_fragment in (res["error"] or "").lower()
    assert _git(repo, "rev-parse", "HEAD") == before_head


def test_commit_and_push_rejects_symlink_escaping_repo(git_workspace, tmp_path):
    repo, _remote, _task, _base = git_workspace
    outside = tmp_path / "outside.txt"
    outside.write_text("secret outside\n", encoding="utf-8")
    link = repo / "leak.txt"
    link.symlink_to(outside)

    res = asyncio.run(task_git_pr.commit_and_push(
        "task-1",
        paths=["leak.txt"],
        message="try symlink escape",
        push=False,
    ))
    assert res["ok"] is False
    assert "symlink" in (res["error"] or "").lower() or "boundary" in (res["error"] or "").lower()


def test_commit_and_push_rejects_empty_paths_detached_head_and_main_push(git_workspace):
    repo, _remote, _task, _base = git_workspace
    (repo / "src" / "app.py").write_text("changed\n", encoding="utf-8")

    # Empty paths rejected.
    empty_res = asyncio.run(task_git_pr.commit_and_push("task-1", paths=[], message="empty", push=False))
    assert empty_res["ok"] is False
    assert "explicit" in (empty_res["error"] or "").lower()

    # Protected branch push rejected before creating any commit.
    _git(repo, "checkout", "main")
    main_head = _git(repo, "rev-parse", "HEAD")
    main_res = asyncio.run(task_git_pr.commit_and_push(
        "task-1", paths=["src/app.py"], message="direct push to main", push=True,
    ))
    assert main_res["ok"] is False
    assert "main" in (main_res["error"] or "").lower()
    assert _git(repo, "rev-parse", "HEAD") == main_head

    # Detached HEAD rejected.
    _git(repo, "checkout", "--detach", "HEAD")
    detached_res = asyncio.run(task_git_pr.commit_and_push(
        "task-1", paths=["src/app.py"], message="detached commit", push=False,
    ))
    assert detached_res["ok"] is False
    assert "detached" in (detached_res["error"] or "").lower()


def test_read_pr_status_parses_checks_bounded_logs_and_review_comments(git_workspace, monkeypatch):
    _repo, _remote, _task, _base = git_workspace
    calls: list[tuple[str, ...]] = []

    pr_view_payload = {
        "number": 42,
        "url": "https://github.com/acme/demo/pull/42",
        "title": "feat: add git & pr panel",
        "state": "OPEN",
        "mergeStateStatus": "UNSTABLE",
        "headRefName": "feat/git-pr-panel",
        "baseRefName": "main",
        "reviews": [
            {
                "id": "rev-1",
                "author": {"login": "reviewer-a"},
                "body": "Please add a negative test for detached HEAD.",
                "state": "CHANGES_REQUESTED",
                "submittedAt": "2026-12-15T01:00:00Z",
            },
            {
                "id": "rev-empty",
                "author": {"login": "reviewer-b"},
                "body": "   ",
                "state": "APPROVED",
            },
        ],
        "comments": [
            {
                "id": "cmt-1",
                "author": {"login": "ci-bot"},
                "body": "Coverage dropped by 0.2%.",
                "createdAt": "2026-12-15T01:05:00Z",
                "url": "https://github.com/acme/demo/pull/42#issuecomment-1",
            },
        ],
    }

    checks_payload = [
        {
            "name": "pytest",
            "state": "FAILURE",
            "bucket": "fail",
            "link": "https://github.com/acme/demo/actions/runs/9001/job/11",
            "description": "2 tests failed",
        },
        {
            "name": "web-build",
            "state": "SUCCESS",
            "bucket": "pass",
            "link": "https://github.com/acme/demo/actions/runs/9002/job/12",
            "description": "Passed in 12s",
        },
        {
            "name": "lint",
            "state": "PENDING",
            "bucket": "pending",
            "link": "",
            "description": "Queued",
        },
    ]

    inline_payload = [
        {
            "id": 777,
            "user": {"login": "reviewer-a"},
            "body": "Avoid mutating global state here.",
            "path": "looper/agents/task_git_pr.py",
            "line": 120,
            "html_url": "https://github.com/acme/demo/pull/42#discussion_r777",
            "created_at": "2026-12-15T01:02:00Z",
        },
    ]

    long_log = ("X" * 5000 + "\nFAILED tests/test_demo.py::test_edge - AssertionError\n").encode("utf-8")

    async def fake_run_gh(cwd: str | Path, *args: str, timeout: float = 15.0) -> task_git_pr._CmdResult:
        calls.append(args)
        if args[:2] == ("pr", "view"):
            return task_git_pr._CmdResult(0, json.dumps(pr_view_payload).encode(), b"")
        if args[:2] == ("pr", "checks"):
            # Simulate real gh behavior returning exit code 1 when checks fail.
            return task_git_pr._CmdResult(1, json.dumps(checks_payload).encode(), b"")
        if args[:2] == ("run", "view") and args[2] == "9001":
            return task_git_pr._CmdResult(0, long_log, b"")
        if args[:1] == ("api",):
            return task_git_pr._CmdResult(0, json.dumps(inline_payload).encode(), b"")
        return task_git_pr._CmdResult(1, b"", b"unexpected")

    monkeypatch.setattr(task_git_pr, "_run_gh", fake_run_gh)

    res = asyncio.run(task_git_pr.read_pr_status("task-1"))
    assert res["kind"] == "ok"
    assert res["pr"]["number"] == 42
    assert res["pr"]["merge_state_status"] == "UNSTABLE"
    assert len(res["checks"]) == 3
    failed_check = res["checks"][0]
    assert failed_check["name"] == "pytest"
    assert failed_check["bucket"] == "fail"
    assert failed_check["log_snippet"] is not None
    assert len(failed_check["log_snippet"].encode("utf-8")) <= task_git_pr.MAX_LOG_SNIPPET_BYTES
    assert "FAILED tests/test_demo.py::test_edge" in failed_check["log_snippet"]
    assert res["checks"][1]["log_snippet"] is None

    assert len(res["review_comments"]) == 3
    inline = next(c for c in res["review_comments"] if c["path"] == "looper/agents/task_git_pr.py")
    assert inline["line"] == 120
    assert inline["author"] == "reviewer-a"

    op = api_v1.find("POST", "/api/v1/tasks/pr_status")
    assert op is not None
    assert api_v1.validate_arguments(op.result, res) == res


def test_read_pr_status_handles_no_pr_and_gh_unavailable(git_workspace, monkeypatch):
    async def missing_gh(cwd, *args, timeout=15.0):
        raise task_git_pr._GhUnavailableError("gh_not_installed")

    monkeypatch.setattr(task_git_pr, "_run_gh", missing_gh)
    res_missing = asyncio.run(task_git_pr.read_pr_status("task-1"))
    assert res_missing["kind"] == "gh_unavailable"
    assert res_missing["reason"] == "gh_not_installed"

    async def no_pr_gh(cwd, *args, timeout=15.0):
        return task_git_pr._CmdResult(1, b"", b"no pull requests found for branch \"feat/git-pr-panel\"")

    monkeypatch.setattr(task_git_pr, "_run_gh", no_pr_gh)
    res_no_pr = asyncio.run(task_git_pr.read_pr_status("task-1"))
    assert res_no_pr["kind"] == "no_pr"


def test_create_pr_refuses_protected_branch_and_succeeds_on_feature_branch(git_workspace, monkeypatch):
    repo, remote, _task, _base = git_workspace
    captured: list[tuple[str, ...]] = []

    async def fake_run_gh(cwd, *args, timeout=15.0):
        captured.append(args)
        return task_git_pr._CmdResult(0, b"https://github.com/acme/demo/pull/108\n", b"")

    monkeypatch.setattr(task_git_pr, "_run_gh", fake_run_gh)

    # Feature branch succeeds, pushes first, and parses URL + PR number.
    (repo / "src" / "app.py").write_text("print('pr')\n", encoding="utf-8")
    _git(repo, "add", "src/app.py")
    _git(repo, "commit", "-m", "feat: ready for pr")

    res = asyncio.run(task_git_pr.create_pr(
        "task-1",
        title="feat: workbench git & pr loop",
        body="## Goal\nClose the loop.",
        draft=True,
        push_first=True,
    ))
    assert res == {
        "ok": True,
        "url": "https://github.com/acme/demo/pull/108",
        "number": 108,
        "error": None,
    }
    assert captured == [(
        "pr", "create", "--title", "feat: workbench git & pr loop",
        "--body", "## Goal\nClose the loop.", "--draft",
    )]
    assert _git(remote, "rev-parse", "refs/heads/feat/git-pr-panel") == _git(repo, "rev-parse", "HEAD")

    # Protected branch refused without invoking gh.
    _git(repo, "checkout", "main")
    captured.clear()
    denied = asyncio.run(task_git_pr.create_pr("task-1", title="bad pr", body=""))
    assert denied["ok"] is False
    assert "main" in (denied["error"] or "").lower()
    assert captured == []


def test_mobile_read_only_device_cannot_call_mutating_git_pr_ops():
    git_status_op = api_v1.find("POST", "/api/v1/tasks/git_status")
    pr_status_op = api_v1.find("POST", "/api/v1/tasks/pr_status")
    commit_op = api_v1.find("POST", "/api/v1/tasks/git_commit_push")
    pr_create_op = api_v1.find("POST", "/api/v1/tasks/pr_create")
    assert git_status_op and pr_status_op and commit_op and pr_create_op
    assert mobile_auth.is_read_only_allowed(git_status_op) is True
    assert mobile_auth.is_read_only_allowed(pr_status_op) is True
    assert mobile_auth.is_read_only_allowed(commit_op) is False
    assert mobile_auth.is_read_only_allowed(pr_create_op) is False
