"""Repositories inside Looper's own locations (the runtime root, ``~/.looper``, the projects root) with Looper's git
confined: their task worktrees finish, and nothing else those locations hold becomes readable.

All data is synthetic, under a synthetic HOME and runtime root.
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

import pytest

from looper.agents import git_confinement, git_jail, git_safe, task_conversations_settings
from looper.agents import task_workspaces as tw
from looper.agents.project_execution import TaskWorkspaces
from looper.agents.task_workspaces import TaskWorkspaceError, WorktreeState
from tests.test_git_confinement import record
from tests.test_git_jail import MARKER, darwin, make_repo, plain, safe, world  # noqa: F401 (``world``: fixture)
from tests.test_task_workspaces import Store, store, task  # noqa: F401 (``store``: fixture)


@pytest.fixture(autouse=True)
def switch_off(monkeypatch):
    monkeypatch.setattr(task_conversations_settings, "_manager_answers", False)


def run(coro):
    return asyncio.run(coro)


PLACES = ("runtime_root", "projects_root_under_it", "default_runtime_root", "outside")


def repository_at(place: str, world: Path, monkeypatch, name: str = "repo") -> Path:
    parent = {"runtime_root": world / "runtime", "projects_root_under_it": world / "runtime" / "projects",
              "default_runtime_root": world / "home" / ".looper", "outside": world}[place]
    if place == "projects_root_under_it":
        monkeypatch.setattr(git_jail, "_projects_root", str(parent))
    return make_repo(parent / name)


def confine(why: str, world: Path) -> None:
    if why == "switch":
        task_conversations_settings.set_manager_answers(True)
    else:
        record(make_repo(world / "recorded-elsewhere"))


def prepared(store: Store, repo: Path, world: Path, task_id: str = "t1") -> Path:
    run(tw.prepare(task(task_id, repo), runtime_root=world / "runtime", links=(), note=store.note))
    return Path(store.worktrees[task_id]["path"])


# --- A task worktree finishes ---


@darwin
@pytest.mark.parametrize("why", ["record", "switch"])
@pytest.mark.parametrize("place", PLACES)
def test_a_task_worktree_of_the_repository_finishes_confined(place, why, world, store, monkeypatch):
    repo = repository_at(place, world, monkeypatch)
    confine(why, world)
    path = prepared(store, repo, world)
    (path / "result.txt").write_text("done\n")
    assert git_confinement.required(path)
    finished = run(tw.finish("t1", completed=True))
    assert finished.state is WorktreeState.REMOVED and not path.exists()
    assert plain(repo, "show", f"{finished.branch}:result.txt").stdout == "done\n"
    assert str(path) not in plain(repo, "worktree", "list", "--porcelain").stdout


@darwin
def test_the_startup_sweep_finishes_an_orphan_of_a_repository_in_the_runtime_root(world, store, monkeypatch):
    repo = repository_at("runtime_root", world, monkeypatch)
    confine("record", world)
    path = prepared(store, repo, world)
    (path / "result.txt").write_text("done\n")
    store.worktrees.clear()
    assert run(tw.sweep(world / "runtime")) == 1
    assert not path.exists() and plain(repo, "show", "looper/t1/task:result.txt").stdout == "done\n"


@darwin
def test_a_submodule_of_a_repository_in_the_runtime_root_stays_readable(world, monkeypatch):
    library = make_repo(world / "library")
    repo = repository_at("runtime_root", world, monkeypatch)
    plain(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(library), "lib")
    plain(repo, "commit", "-qm", "submodule")
    confine("switch", world)
    assert safe(repo, "status", "--porcelain").stdout == ""
    assert safe(repo / "lib", "status", "--porcelain").stdout == ""


# --- Nothing else becomes readable ---


@darwin
def test_another_repositorys_git_directory_stays_unreadable(world, store, monkeypatch):
    repo = repository_at("runtime_root", world, monkeypatch)
    other = repository_at("runtime_root", world, monkeypatch, name="other")
    plain(other, "config", "leaked.value", MARKER)
    confine("record", world)
    path = prepared(store, repo, world)
    plain(repo, "config", "include.path", str(other / ".git" / "config"))
    assert MARKER in plain(path, "config", "--get", "leaked.value").stdout, "positive control"
    git_safe._memo.clear()
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        safe(path, "config", "--get", "leaked.value")
    assert refused.value.reason == "sandbox_denied" and MARKER not in str(refused.value)


@darwin
@pytest.mark.parametrize("target", ["runtime_file", "other_worktree_entry"])
def test_a_checkout_cannot_name_its_way_into_the_runtime_root(target, world, store, monkeypatch):
    repo = repository_at("runtime_root", world, monkeypatch)
    other = repository_at("runtime_root", world, monkeypatch, name="other")
    confine("record", world)
    path = prepared(store, repo, world)
    if target == "runtime_file":
        (world / "runtime" / "secret").write_text(f"[leaked]\n\tvalue = {MARKER}\n")
        plain(repo, "config", "include.path", str(world / "runtime" / "secret"))
    else:
        plain(other, "worktree", "add", "-q", "-b", "side", str(world / "side"), "HEAD")
        (path / ".git").write_text(f"gitdir: {other / '.git' / 'worktrees' / 'side'}\n")
    git_safe._memo.clear()
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        safe(path, "log", "--oneline")
    assert refused.value.reason == "sandbox_denied"


@darwin
@pytest.mark.parametrize("where", ["runtime_root_itself", "default_root_itself", "denied_inside_runtime_root"])
def test_a_location_itself_and_a_denied_path_inside_it_stay_refused(where, world, monkeypatch):
    runtime = world / "runtime"
    if where == "denied_inside_runtime_root":
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(runtime / "claude"))
        directory = make_repo(runtime / "claude" / "repo")
    else:
        directory = runtime if where == "runtime_root_itself" else world / "home" / ".looper"
        directory.mkdir(exist_ok=True)
        plain(directory, "init", "-q", "-b", "main")
        plain(directory, "commit", "-qm", "first", "--allow-empty")
    confine("switch", world)
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        safe(directory, "status")
    assert refused.value.reason == "sandbox_denied"


@darwin
def test_deleting_a_branch_does_not_open_what_is_denied(world):
    repo = make_repo(world / "project")
    common = str(repo / ".git")
    with pytest.raises(git_jail.JailRefused):
        git_jail.profile((str(repo), common), common=common, targets=[git_jail.BranchSections(common)],
                         reads=[str(world / "home" / ".ssh")])


# --- Which pointers count ---


def linked(world: Path) -> tuple[Path, Path, Path]:
    repo = make_repo(world / "runtime" / "repo")
    checkout = world / "checkout"
    plain(repo, "worktree", "add", "-q", "-b", "linked", str(checkout), "HEAD")
    return repo, checkout, repo / ".git" / "worktrees" / "checkout"


def test_a_checkout_and_a_linked_worktree_name_their_places(world):
    repo, checkout, _ = linked(world)
    assert git_safe._repository_places(repo) == (str(repo),)
    assert git_safe._repository_places(checkout) == (str(checkout), str(repo / ".git"))


@pytest.mark.parametrize("broken", ["git_is_a_link", "back_pointer_elsewhere", "back_pointer_is_a_link",
                                    "commondir_elsewhere", "git_is_a_pipe", "back_pointer_is_a_pipe",
                                    "commondir_is_a_pipe"])
def test_pointers_that_do_not_agree_name_nothing(broken, world):
    repo, checkout, entry = linked(world)
    dot_git, back, commondir = checkout / ".git", entry / "gitdir", entry / "commondir"
    if broken == "git_is_a_link":
        moved = world / "link-file"
        dot_git.rename(moved)
        dot_git.symlink_to(moved)
    elif broken == "back_pointer_elsewhere":
        back.write_text(f"{repo / '.git'}\n")
    elif broken == "back_pointer_is_a_link":
        moved = world / "back-file"
        back.rename(moved)
        back.symlink_to(moved)
    elif broken == "commondir_elsewhere":
        commondir.write_text(f"{world / 'home'}\n")
    else:
        pipe = {"git_is_a_pipe": dot_git, "back_pointer_is_a_pipe": back, "commondir_is_a_pipe": commondir}[broken]
        pipe.unlink()
        os.mkfifo(pipe)
    assert git_safe._repository_places(checkout) == ()


@pytest.mark.parametrize("place", ["inside_its_git_directory", "in_its_work_tree_only"])
def test_a_submodules_git_directory_counts_only_inside_the_enclosing_git_directory(place, world):
    repo = make_repo(world / "enclosing")
    checkout = repo / "nested"
    checkout.mkdir()
    entry = (repo / ".git" if place == "inside_its_git_directory" else repo / "held") / "modules" / "nested"
    entry.mkdir(parents=True)
    (checkout / ".git").write_text(f"gitdir: {entry}\n")
    expected = (str(checkout), str(entry)) if place == "inside_its_git_directory" else ()
    assert git_safe._repository_places(checkout) == expected


# --- The startup sweep ---


@darwin
def test_the_sweep_goes_on_past_a_worktree_it_is_refused(world, store, monkeypatch, caplog):
    hidden = make_repo(world / "home" / ".ssh" / "hidden")
    fine = make_repo(world / "fine")
    git_confinement.set_roots(())  # nothing recorded yet: the worktrees are made unconfined
    refused_path = prepared(store, hidden, world, "a-refused")
    fine_path = prepared(store, fine, world, "b-fine")
    (fine_path / "result.txt").write_text("done\n")
    confine("switch", world)
    with caplog.at_level(logging.WARNING, logger=tw.__name__):
        assert run(tw.sweep(world / "runtime")) == 1
    assert refused_path.exists() and not fine_path.exists()
    assert store.worktrees["a-refused"]["state"] == WorktreeState.ACTIVE.value
    assert "cannot finish the worktree of task a-refused" in caplog.text


# --- A directory outside git ---


@darwin
@pytest.mark.parametrize("place", ["runtime_root", "default_runtime_root"])
def test_a_directory_outside_git_in_loopers_places_runs_in_place(place, world, store):
    directory = (world / "runtime" if place == "runtime_root" else world / "home" / ".looper") / "plain"
    directory.mkdir(parents=True)
    confine("record", world)
    checked = run(tw.check(str(directory), mode=TaskWorkspaces.IN_PLACE))
    assert checked["mode"] == TaskWorkspaces.IN_PLACE.value and checked["git"] is None


@darwin
@pytest.mark.parametrize("where", ["denied_elsewhere", "runtime_root_itself", "broken_repository"])
def test_other_refused_directories_are_still_refused(where, world, store):
    directory = {"denied_elsewhere": world / "home" / ".ssh" / "plain", "runtime_root_itself": world / "runtime",
                 "broken_repository": world / "runtime" / "broken"}[where]
    directory.mkdir(parents=True, exist_ok=True)
    if where == "broken_repository":
        (directory / ".git").symlink_to(world / "nowhere")
    confine("switch", world)
    with pytest.raises(TaskWorkspaceError):
        run(tw.check(str(directory), mode=TaskWorkspaces.IN_PLACE))
