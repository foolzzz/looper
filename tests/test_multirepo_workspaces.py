"""Comprehensive tests for Track W14-B: Multi-Repo Workspace Groups."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any

import pytest

from looper.agents import api_v1, git_jail, mobile_auth, multirepo
from looper.agents.action_levels import ActionLevel
from looper.agents.v1_domains import workspace_groups as wg_domain
from looper.db import projects as db_projects, system_settings, tasks as db_tasks

_GIT_ENV = {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_AUTHOR_NAME": "Test Dev",
    "GIT_AUTHOR_EMAIL": "dev@example.com",
    "GIT_COMMITTER_NAME": "Test Dev",
    "GIT_COMMITTER_EMAIL": "dev@example.com",
}


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    import os

    env = {"PATH": os.environ.get("PATH", ""), **_GIT_ENV}
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        check=check,
        timeout=30,
    )


def _init_repo(path: Path, *, branch: str = "main", filename: str = "README.md") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", branch)
    (path / filename).write_text(f"# {path.name}\n", encoding="utf-8")
    _git(path, "add", filename)
    _git(path, "commit", "-q", "-m", "initial commit")
    return path


@pytest.fixture(autouse=True)
def _disable_git_jail_in_unit_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable macOS Seatbelt jail in temporary-directory unit tests."""
    monkeypatch.setattr(git_jail, "ENABLED", False)


@pytest.fixture
def fake_settings_store(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    store: dict[str, str] = {}

    async def fake_get_settings(keys: Any, *, pool: Any = None) -> dict[str, str]:
        return {k: store[k] for k in keys if k in store}

    async def fake_update_setting(key: str, updater: Any, *, pool: Any = None) -> str | None:
        nxt = updater(store.get(key))
        if nxt is None:
            store.pop(key, None)
        else:
            store[key] = nxt
        return nxt

    monkeypatch.setattr(system_settings, "get_settings", fake_get_settings)
    monkeypatch.setattr(system_settings, "update_setting", fake_update_setting)
    return store


def test_v1_operations_registered_and_mobile_guarded() -> None:
    ops = {op.operation_id: op for op in api_v1.operations()}
    expected_levels = {
        "workspace_groups.get": (ActionLevel.INSIDE, "read"),
        "workspace_groups.set": (ActionLevel.MACHINE, "write"),
        "workspace_groups.provision_task_worktrees": (ActionLevel.MACHINE, "write"),
        "workspace_groups.aggregate_status": (ActionLevel.INSIDE, "read"),
        "workspace_groups.cleanup_task_worktrees": (ActionLevel.MACHINE, "write"),
    }
    for op_id, (level, risk) in expected_levels.items():
        assert op_id in ops, f"missing registered operation: {op_id}"
        op = ops[op_id]
        assert op.level is level, f"wrong level for {op_id}"
        assert op.risk == risk, f"wrong risk for {op_id}"
        assert op.operator_only is True, f"{op_id} must be operator_only"
        if risk == "write":
            assert op_id in mobile_auth._READ_ONLY_DENIED_OPS, f"{op_id} missing from mobile read-only guard"


def test_get_set_roundtrip_and_auto_detect_default_branch(
    tmp_path: Path,
    fake_settings_store: dict[str, str],
) -> None:
    primary = _init_repo(tmp_path / "primary", branch="main")
    api_repo = _init_repo(tmp_path / "api", branch="main")
    sdk_repo = _init_repo(tmp_path / "sdk", branch="develop")
    wt_base = tmp_path / "worktrees"

    async def run_case() -> None:
        empty = await multirepo.get_workspace_group("p-1", project_work_dir=str(primary))
        assert empty["companion_repos"] == []
        assert empty["worktree_base"] is None

        saved = await multirepo.set_workspace_group(
            "p-1",
            [
                {"alias": "api", "path": str(api_repo), "default_branch": "main", "role": "backend"},
                {"alias": "sdk", "path": str(sdk_repo), "role": "sdk"},
            ],
            worktree_base=str(wt_base),
            project_work_dir=str(primary),
        )
        assert len(saved["companion_repos"]) == 2
        assert saved["companion_repos"][0] == {
            "alias": "api",
            "path": str(api_repo.resolve()),
            "default_branch": "main",
            "role": "backend",
        }
        # Auto-detected develop branch when default_branch is omitted.
        assert saved["companion_repos"][1]["alias"] == "sdk"
        assert saved["companion_repos"][1]["default_branch"] == "develop"
        assert saved["companion_repos"][1]["role"] == "sdk"
        assert saved["worktree_base"] == str(wt_base.resolve())

        loaded = await multirepo.get_workspace_group("p-1", project_work_dir=str(primary))
        assert loaded["companion_repos"] == saved["companion_repos"]
        assert loaded["worktree_base"] == saved["worktree_base"]
        assert multirepo.SETTINGS_KEY in fake_settings_store

    asyncio.run(run_case())


def test_validation_rejects_symlinks_non_git_bad_alias_and_duplicates(
    tmp_path: Path,
    fake_settings_store: dict[str, str],
) -> None:
    primary = _init_repo(tmp_path / "primary")
    real_repo = _init_repo(tmp_path / "real_repo")
    nested_subdir = real_repo / "sub"
    nested_subdir.mkdir()
    plain_dir = tmp_path / "not_git"
    plain_dir.mkdir()

    # Symlink directly to the git repository
    direct_link = tmp_path / "symlink_repo"
    direct_link.symlink_to(real_repo)

    # Intermediate symlink directory
    holder = tmp_path / "holder"
    holder.mkdir()
    inner_repo = _init_repo(holder / "inner")
    link_parent = tmp_path / "link_parent"
    link_parent.symlink_to(holder)

    async def run_case() -> None:
        with pytest.raises(multirepo.MultiRepoError, match="symlink"):
            await multirepo.set_workspace_group(
                "p-1", [{"alias": "sym", "path": str(direct_link)}], project_work_dir=str(primary)
            )

        with pytest.raises(multirepo.MultiRepoError, match="symlink"):
            await multirepo.set_workspace_group(
                "p-1", [{"alias": "nested-sym", "path": str(link_parent / "inner")}], project_work_dir=str(primary)
            )

        with pytest.raises(multirepo.MultiRepoError, match="valid git repository"):
            await multirepo.set_workspace_group(
                "p-1", [{"alias": "plain", "path": str(plain_dir)}], project_work_dir=str(primary)
            )

        with pytest.raises(multirepo.MultiRepoError, match="git repository root"):
            await multirepo.set_workspace_group(
                "p-1", [{"alias": "sub", "path": str(nested_subdir)}], project_work_dir=str(primary)
            )

        for bad_alias in ("", "UPPER", "-dash", "bad space", "primary"):
            with pytest.raises(multirepo.MultiRepoError):
                await multirepo.set_workspace_group(
                    "p-1", [{"alias": bad_alias, "path": str(real_repo)}], project_work_dir=str(primary)
                )

        # Duplicate alias
        with pytest.raises(multirepo.MultiRepoError, match="duplicate repository alias"):
            await multirepo.set_workspace_group(
                "p-1",
                [
                    {"alias": "api", "path": str(real_repo)},
                    {"alias": "api", "path": str(inner_repo)},
                ],
                project_work_dir=str(primary),
            )

        # Duplicate path
        with pytest.raises(multirepo.MultiRepoError, match="duplicate repository path"):
            await multirepo.set_workspace_group(
                "p-1",
                [
                    {"alias": "api1", "path": str(real_repo)},
                    {"alias": "api2", "path": str(real_repo)},
                ],
                project_work_dir=str(primary),
            )

        # Duplicates primary project directory
        with pytest.raises(multirepo.MultiRepoError, match="primary directory"):
            await multirepo.set_workspace_group(
                "p-1",
                [{"alias": "dup-primary", "path": str(primary)}],
                project_work_dir=str(primary),
            )

        # More than MAX_COMPANION_REPOS
        too_many = [
            {"alias": f"r{i}", "path": str(_init_repo(tmp_path / f"extra-{i}"))}
            for i in range(multirepo.MAX_COMPANION_REPOS + 1)
        ]
        with pytest.raises(multirepo.MultiRepoError, match=f"at most {multirepo.MAX_COMPANION_REPOS}"):
            await multirepo.set_workspace_group("p-1", too_many, project_work_dir=str(primary))

    asyncio.run(run_case())


def test_provision_aligned_worktrees_and_aggregate_status(
    tmp_path: Path,
    fake_settings_store: dict[str, str],
) -> None:
    primary = _init_repo(tmp_path / "primary", branch="main")
    api_repo = _init_repo(tmp_path / "api", branch="main")
    sdk_repo = _init_repo(tmp_path / "sdk", branch="main")
    wt_base = tmp_path / "wt-base"

    async def run_case() -> None:
        await multirepo.set_workspace_group(
            "p-sync",
            [
                {"alias": "api", "path": str(api_repo), "default_branch": "main", "role": "backend"},
                {"alias": "sdk", "path": str(sdk_repo), "default_branch": "main", "role": "sdk"},
            ],
            worktree_base=str(wt_base),
            project_work_dir=str(primary),
        )

        prov = await multirepo.provision_task_worktrees(
            "p-sync",
            task_slug="feat-sync",
            project_work_dir=str(primary),
        )
        assert prov["ok"] is True
        assert prov["branch"] == "codex/feat-sync"
        assert [w["alias"] for w in prov["worktrees"]] == ["primary", "api", "sdk"]
        for wt in prov["worktrees"]:
            assert Path(wt["worktree_path"]).is_dir()
            assert wt["created_branch"] is True

        # Make changes inside the provisioned worktrees:
        # 1. Commit in primary -> ahead=1, clean
        primary_wt = wt_base / "feat-sync" / "primary"
        (primary_wt / "README.md").write_text("# updated\n", encoding="utf-8")
        _git(primary_wt, "add", "README.md")
        _git(primary_wt, "commit", "-q", "-m", "feat: update primary")

        # 2. Staged + unstaged change in api
        api_wt = wt_base / "feat-sync" / "api"
        (api_wt / "README.md").write_text("# staged change\n", encoding="utf-8")
        _git(api_wt, "add", "README.md")
        (api_wt / "README.md").write_text("# staged + unstaged\n", encoding="utf-8")

        # 3. Untracked file in sdk
        sdk_wt = wt_base / "feat-sync" / "sdk"
        (sdk_wt / "new_file.txt").write_text("hello\n", encoding="utf-8")

        agg = await multirepo.aggregate_status(
            "p-sync",
            task_slug="feat-sync",
            project_work_dir=str(primary),
        )
        assert agg["total_repos"] == 3
        assert agg["provisioned_count"] == 3
        assert agg["branch_aligned"] is True
        assert agg["dirty_repos"] == 2

        by_alias = {r["alias"]: r for r in agg["repos"]}
        assert by_alias["primary"]["branch"] == "codex/feat-sync"
        assert by_alias["primary"]["ahead"] == 1
        assert by_alias["primary"]["clean"] is True
        assert by_alias["primary"]["worktree_active"] is True

        assert by_alias["api"]["staged_count"] == 1
        assert by_alias["api"]["unstaged_count"] == 1
        assert by_alias["api"]["dirty_count"] == 1
        assert by_alias["api"]["clean"] is False
        assert "1 file changed" in by_alias["api"]["diff_summary"]
        assert by_alias["api"]["files"][0]["path"] == "README.md"

        assert by_alias["sdk"]["untracked_count"] == 1
        assert by_alias["sdk"]["dirty_count"] == 1
        assert by_alias["sdk"]["files"][0] == {"path": "new_file.txt", "status": "untracked", "staged": False}

    asyncio.run(run_case())


def test_atomic_provision_rolls_back_on_partial_failure(
    tmp_path: Path,
    fake_settings_store: dict[str, str],
) -> None:
    primary = _init_repo(tmp_path / "primary", branch="main")
    good_repo = _init_repo(tmp_path / "good", branch="main")
    bad_repo = _init_repo(tmp_path / "bad", branch="main")
    wt_base = tmp_path / "wt-rollback"

    async def run_case() -> None:
        # Configure `bad` with a default_branch that does not exist in `bad_repo`
        # so provisioning succeeds for `primary` and `good`, then fails on `bad`.
        await multirepo.set_workspace_group(
            "p-atomic",
            [
                {"alias": "good", "path": str(good_repo), "default_branch": "main", "role": "backend"},
                {"alias": "bad", "path": str(bad_repo), "default_branch": "nonexistent-branch", "role": "frontend"},
            ],
            worktree_base=str(wt_base),
            project_work_dir=str(primary),
        )

        result = await multirepo.provision_task_worktrees(
            "p-atomic",
            task_slug="feat-atomic-fail",
            project_work_dir=str(primary),
        )
        assert result["ok"] is False
        assert result["failed_alias"] == "bad"
        assert "nonexistent-branch" in (result["error"] or "")
        assert result["worktrees"] == []
        assert result["rolled_back"] == ["good", "primary"]
        assert result["rollback_errors"] == []

        # Confirm neither worktree directory nor slug dir remains on disk.
        assert not (wt_base / "feat-atomic-fail" / "primary").exists()
        assert not (wt_base / "feat-atomic-fail" / "good").exists()
        assert not (wt_base / "feat-atomic-fail").exists()

        # Confirm the newly created branches were also cleaned up cleanly.
        assert _git(primary, "show-ref", "--verify", "refs/heads/codex/feat-atomic-fail", check=False).returncode != 0
        assert _git(good_repo, "show-ref", "--verify", "refs/heads/codex/feat-atomic-fail", check=False).returncode != 0

    asyncio.run(run_case())


def test_cleanup_refuses_dirty_without_force_and_succeeds_with_force(
    tmp_path: Path,
    fake_settings_store: dict[str, str],
) -> None:
    primary = _init_repo(tmp_path / "primary", branch="main")
    api_repo = _init_repo(tmp_path / "api", branch="main")
    wt_base = tmp_path / "wt-clean"

    async def run_case() -> None:
        await multirepo.set_workspace_group(
            "p-clean",
            [{"alias": "api", "path": str(api_repo), "default_branch": "main", "role": "backend"}],
            worktree_base=str(wt_base),
            project_work_dir=str(primary),
        )

        prov = await multirepo.provision_task_worktrees(
            "p-clean",
            task_slug="feat-cleanup",
            project_work_dir=str(primary),
        )
        assert prov["ok"] is True

        # Dirty the `api` worktree while leaving `primary` clean.
        api_wt = wt_base / "feat-cleanup" / "api"
        (api_wt / "dirty.txt").write_text("unsaved work\n", encoding="utf-8")

        first = await multirepo.cleanup_task_worktrees(
            "p-clean",
            task_slug="feat-cleanup",
            force=False,
            project_work_dir=str(primary),
        )
        assert first["ok"] is False
        by_alias = {r["alias"]: r for r in first["results"]}
        assert by_alias["primary"]["status"] == "removed"
        assert by_alias["api"]["status"] == "refused_dirty"
        assert by_alias["api"]["dirty_count"] == 1
        assert api_wt.is_dir()
        assert not (wt_base / "feat-cleanup" / "primary").exists()

        # Now force cleanup with delete_branch=True.
        second = await multirepo.cleanup_task_worktrees(
            "p-clean",
            task_slug="feat-cleanup",
            force=True,
            delete_branch=True,
            project_work_dir=str(primary),
        )
        assert second["ok"] is True
        by_alias2 = {r["alias"]: r for r in second["results"]}
        assert by_alias2["primary"]["status"] == "not_found"
        assert by_alias2["api"]["status"] == "removed"
        assert by_alias2["api"]["branch_deleted"] is True
        assert not api_wt.exists()
        assert not (wt_base / "feat-cleanup").exists()
        assert _git(api_repo, "show-ref", "--verify", "refs/heads/codex/feat-cleanup", check=False).returncode != 0

    asyncio.run(run_case())


def test_v1_domain_end_to_end_via_task_id_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_settings_store: dict[str, str],
) -> None:
    primary = _init_repo(tmp_path / "primary", branch="main")
    web_repo = _init_repo(tmp_path / "web", branch="main")
    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()

    fake_project = {"id": "proj-1", "name": "Demo", "work_dir": str(primary)}
    fake_task = {"id": "task-42", "project_id": "proj-1", "work_dir": str(primary)}

    async def fake_get_project(pid: str) -> dict[str, Any] | None:
        return fake_project if pid == "proj-1" else None

    async def fake_get_task(tid: str) -> dict[str, Any] | None:
        return fake_task if tid == "task-42" else None

    monkeypatch.setattr(db_projects, "get_project", fake_get_project)
    monkeypatch.setattr(db_tasks, "get_task", fake_get_task)

    class _FakeServer:
        _runtime_root = runtime_root

    async def run_case() -> None:
        set_op = api_v1.find("POST", "/api/v1/workspace_groups/set")
        get_op = api_v1.find("POST", "/api/v1/workspace_groups/get")
        prov_op = api_v1.find("POST", "/api/v1/workspace_groups/provision_task_worktrees")
        agg_op = api_v1.find("POST", "/api/v1/workspace_groups/aggregate_status")
        clean_op = api_v1.find("POST", "/api/v1/workspace_groups/cleanup_task_worktrees")
        assert all([set_op, get_op, prov_op, agg_op, clean_op])

        server = _FakeServer()
        saved = await wg_domain.run(
            server,
            set_op,
            {
                "project_id": "proj-1",
                "companion_repos": [{"alias": "web", "path": str(web_repo), "role": "frontend"}],
            },
            api_v1.OPERATOR,
            {},
        )
        assert len(saved["companion_repos"]) == 1

        # Resolve via task_id without specifying project_id or task_slug
        fetched = await wg_domain.run(server, get_op, {"task_id": "task-42"}, api_v1.OPERATOR, {})
        assert fetched["project_id"] == "proj-1"
        assert len(fetched["companion_repos"]) == 1

        prov = await wg_domain.run(server, prov_op, {"task_id": "task-42"}, api_v1.OPERATOR, {})
        assert prov["ok"] is True
        assert prov["task_slug"] == "task-42"
        assert prov["branch"] == "codex/task-42"

        agg = await wg_domain.run(server, agg_op, {"task_id": "task-42"}, api_v1.OPERATOR, {})
        assert agg["provisioned_count"] == 2
        assert agg["branch_aligned"] is True

        cleaned = await wg_domain.run(
            server, clean_op, {"task_id": "task-42", "delete_branch": True}, api_v1.OPERATOR, {}
        )
        assert cleaned["ok"] is True
        assert all(item["status"] == "removed" for item in cleaned["results"])

    asyncio.run(run_case())
