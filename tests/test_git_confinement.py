"""When a ``git_safe`` command runs under the macOS jail (``looper.agents.git_confinement``), and what that adds.

Nothing recorded and the switch off: git runs as without the jail. The switch on, an unread record, or a directory a
direct session ran in (or one that cannot be told apart from it): confined. All data is synthetic.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest

from looper.agents import (git_confinement, git_jail, git_safe, task_conversations_settings, task_manager_dirs,
                           task_manager_sandbox)
from looper import child_env
from tests.test_git_jail import _IDENTITY, darwin, make_repo, plain, safe, world  # noqa: F401 (``world``: fixture)


@pytest.fixture(autouse=True)
def switch_off(monkeypatch):
    monkeypatch.setattr(task_conversations_settings, "_manager_answers", False)


def root_of(path: Path) -> tuple[str, int, int]:
    info = os.stat(path)
    return str(path), info.st_dev, info.st_ino


def record(*paths: Path) -> None:
    git_confinement.set_roots([root_of(path) for path in paths])


@pytest.fixture
def started(monkeypatch) -> list[list[str]]:
    """The argv of every process started."""
    commands: list[list[str]] = []
    real = subprocess.Popen.__init__

    def spy(self, args, *rest, **kwargs):
        commands.append([str(part) for part in args])
        real(self, args, *rest, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", spy)
    return commands


def sandboxed(commands: list[list[str]]) -> list[list[str]]:
    return [command for command in commands if git_jail.SANDBOX_EXEC in command]


# --- The condition ---


@darwin
def test_with_nothing_recorded_and_the_switch_off_nothing_is_added(world, started, monkeypatch):
    repo = make_repo(world / "project")
    git_confinement.set_roots([])
    monkeypatch.setattr(git_jail, "profile", lambda *a, **k: pytest.fail("a profile was made"))
    git_safe._memo.clear()
    started.clear()
    safe(repo, "status", "--porcelain")

    async def spawned():
        process = await git_safe.spawn(repo, "rev-parse", "HEAD", stdout=asyncio.subprocess.PIPE)
        await process.communicate()
        await git_safe.recheck_async(process)
        return process

    process = asyncio.run(spawned())
    assert not hasattr(process, "looper_killed")
    assert sandboxed(started) == []
    assert {command[0] for command in started} == {"git"}
    assert git_safe.argv("status", "--porcelain", directory=repo) in started


@darwin
@pytest.mark.parametrize("why", ["switch_on", "not_read", "recorded"])
def test_when_required_the_command_and_its_probes_are_confined(why, world, started, monkeypatch):
    repo = make_repo(world / "project")
    if why == "switch_on":
        git_confinement.set_roots([])
        monkeypatch.setattr(task_conversations_settings, "_manager_answers", True)
    elif why == "recorded":
        record(repo)
    started.clear()
    safe(repo, "status", "--porcelain")
    git = [command for command in started if any(Path(part).name == "git" for part in command[:4])]
    assert git and sandboxed(git) == git


def test_the_record_stays_after_the_switch_goes_off(world, monkeypatch):
    repo, other = make_repo(world / "project"), make_repo(world / "unrelated")
    record(repo)
    monkeypatch.setattr(task_conversations_settings, "_manager_answers", True)
    assert git_confinement.required(repo) and git_confinement.required(other)
    monkeypatch.setattr(task_conversations_settings, "_manager_answers", False)
    assert git_confinement.required(repo)
    assert not git_confinement.required(other)


def test_what_belongs_to_a_recorded_repository_is_confined(world):
    repo = make_repo(world / "project")
    (repo / "sub").mkdir()
    linked = world / "linked"
    plain(repo, "worktree", "add", "-q", "--detach", str(linked), "HEAD")
    nested = make_repo(repo / "nested")
    outer = make_repo(world / "outer")
    inner = make_repo(outer / "inner")
    record(repo, inner)
    for directory in (repo, repo / "sub", repo / ".git", linked, nested, inner, outer):
        assert git_confinement.required(directory), directory
    assert not git_confinement.required(make_repo(world / "unrelated"))


def test_a_renamed_or_differently_reached_directory_is_still_recorded(world):
    repo = make_repo(world / "project")
    linked = world / "linked"
    plain(repo, "worktree", "add", "-q", "--detach", str(linked), "HEAD")
    record(repo)
    moved = world / "moved"
    repo.rename(moved)
    assert git_confinement.required(moved)
    assert git_confinement.required(linked)  # its link still names the old path
    alias = world / "alias"
    alias.symlink_to(moved)
    assert git_confinement.required(alias)


def test_pointers_that_name_another_place_cannot_take_a_checkout_out(world):
    repo, other = make_repo(world / "project"), make_repo(world / "unrelated")
    linked = world / "linked"
    plain(repo, "worktree", "add", "-q", "--detach", str(linked), "HEAD")
    (repo / ".git" / "worktrees" / "linked" / "commondir").write_text(f"{other / '.git'}\n")
    record(repo)
    assert git_confinement.required(linked)


@pytest.mark.parametrize("case", ["no_repository", "unreadable_link", "dangling_link", "clone", "workspace"])
def test_an_identity_that_cannot_be_told_is_confined(case, world):
    repo, directory = make_repo(world / "project"), world / "other"
    directory.mkdir()
    if case == "unreadable_link":
        (directory / ".git").write_text("not a link\n")
    elif case == "dangling_link":
        (directory / ".git").write_text(f"gitdir: {world / 'gone'}\n")
    elif case == "clone":
        directory = None
    elif case == "workspace":
        directory = make_repo(world / "runtime" / ".local" / "verification" / "clone")
    record(repo)
    assert git_confinement.required(directory)
    git_confinement.set_roots([])
    assert not git_confinement.required(directory)


@pytest.mark.parametrize("serving", [False, True])
def test_a_later_pointer_that_cannot_be_read_keeps_the_places_already_named(serving, world, monkeypatch):
    """A sibling checkout outside the record: its link names an entry inside the recorded repository, and the
    entry's next pointer cannot be read. What was already named still places it."""
    repo, unrelated = make_repo(world / "project"), make_repo(world / "unrelated")
    sibling = world / "sibling"
    plain(repo, "worktree", "add", "-q", "--detach", str(sibling), "HEAD")
    pointer = repo / ".git" / "worktrees" / "sibling" / "commondir"
    pointer.unlink()
    pointer.mkdir()
    monkeypatch.setattr(git_confinement, "_serving", serving)
    record(repo / ".git")
    assert git_confinement.required(sibling)
    record(unrelated)  # nothing it names is recorded: unknown, which only the server confines
    assert git_confinement.required(sibling) is serving


# --- The record against the places Looper runs its own git in ---


@pytest.mark.parametrize("relation", ["same", "inside", "around"])
def test_a_place_that_overlaps_the_record_is_named(relation, world):
    outer = make_repo(world / "outer")
    inner = make_repo(outer / "inner")
    recorded, place = {"same": (outer, outer), "inside": (outer, inner), "around": (inner, outer)}[relation]
    record(recorded)
    assert git_confinement.record_overlap(place) == str(recorded)
    assert git_confinement.record_overlap(world / "elsewhere") is None
    git_confinement.set_roots([])
    assert git_confinement.record_overlap(place) is None


def test_the_server_reports_a_recorded_vault_or_checkout(world, caplog):
    vault_dir, checkout, apart = (make_repo(world / name) for name in ("vault", "checkout", "apart"))
    record(vault_dir, checkout)
    places = ((task_manager_dirs.Kind.VAULT, vault_dir), (task_manager_dirs.Kind.LOOPER_CHECKOUT, checkout),
              (task_manager_dirs.Kind.VAULT, apart))
    with caplog.at_level("WARNING", logger="looper.agents.git_confinement"):
        git_confinement.report_overlaps(places)
    messages = [entry.getMessage() for entry in caplog.records]
    assert len(messages) == 2 and "vault" in messages[0] and "checkout" in messages[1]


@pytest.mark.parametrize("roots", [None, []])
def test_with_nothing_recorded_the_report_reads_nothing(roots, monkeypatch):
    async def read():
        pytest.fail("the vault setting was read")

    monkeypatch.setattr(task_manager_dirs, "unconfined_places", read)
    git_confinement.set_roots(roots)
    asyncio.run(git_confinement.report_unconfined())


def test_a_report_that_cannot_read_does_not_stop_the_server(world, monkeypatch, caplog):
    async def read():
        raise RuntimeError("no pool")

    monkeypatch.setattr(task_manager_dirs, "unconfined_places", read)
    record(make_repo(world / "project"))
    with caplog.at_level("WARNING", logger="looper.agents.git_confinement"):
        asyncio.run(git_confinement.report_unconfined())
    assert "cannot compare" in caplog.records[-1].getMessage()


# --- Optional filters ---


def _filter(world: Path, monkeypatch, required: str) -> Path:
    repo = make_repo(world / "project")
    config = world / "gitconfig"
    config.write_text(f'[filter "lfsish"]\n\tclean = tr a-z A-Z\n{required}')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    (repo / ".gitattributes").write_text("*.txt filter=lfsish\n")
    (repo / "c.txt").write_text("hello\n")
    return repo


@darwin
@pytest.mark.parametrize("required", ["", "\trequired = false\n", "\trequired =\n"])
def test_a_filter_that_is_not_required_refuses_a_confined_command(required, world, monkeypatch):
    repo = _filter(world, monkeypatch, required)
    before = (repo / ".git" / "index").read_bytes()
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        safe(repo, "add", "-A")
    assert refused.value.reason == "optional_filter"
    assert (repo / ".git" / "index").read_bytes() == before


@darwin
@pytest.mark.parametrize("required", ["\trequired = true\n", "\trequired\n"])
def test_a_required_filter_converts_confined(required, world, monkeypatch):
    repo = _filter(world, monkeypatch, required)
    safe(repo, "add", "-A")
    assert safe(repo, "cat-file", "-p", ":c.txt").stdout == "HELLO\n"


def test_an_unconfined_command_keeps_an_optional_filter(world, monkeypatch):
    repo = _filter(world, monkeypatch, "")
    git_confinement.set_roots([])
    safe(repo, "add", "-A")
    assert safe(repo, "cat-file", "-p", ":c.txt").stdout == "HELLO\n"


# --- Deleting a branch ---


@darwin
@pytest.mark.parametrize("packed", [False, True])
def test_deleting_a_branch_passes_confined(packed, world):
    repo = make_repo(world / "project")
    plain(repo, "branch", "--track", "gone", "main")
    if packed:
        plain(repo, "pack-refs", "--all")
    safe(repo, "branch", "-D", "gone")
    assert "gone" not in plain(repo, "for-each-ref").stdout
    assert 'branch "gone"' not in (repo / ".git" / "config").read_text()


@darwin
def test_deleting_a_branch_writes_nothing_else_in_the_git_directory(world):
    repo = make_repo(world / "project")
    common = repo / ".git"
    text = git_jail.profile((str(repo), str(common)), common=str(common),
                            targets=[git_jail.BranchSections(str(common))])

    def touch(path: Path) -> int:
        return subprocess.run([git_jail.SANDBOX_EXEC, "-p", text, "/usr/bin/touch", str(path)],
                              capture_output=True, timeout=30).returncode

    for allowed in (common / "config", common / "config.lock"):
        assert touch(allowed) == 0, allowed
    for denied in (common / "HEAD", common / "other", common / "config.worktree", common / "info" / "attributes",
                   common / "hooks" / "pre-commit", common / "objects" / "x", repo / "a.txt"):
        assert touch(denied) == git_jail.KILLED, denied
    assert not (common / "other").exists()


# --- The back pointer cannot be forged ---


@darwin
def test_a_session_cannot_forge_a_back_pointer_into_another_repository(world):
    task, other = make_repo(world / "task"), make_repo(world / "unrelated")
    plain(other, "worktree", "add", "-q", "--detach", str(world / "theirs"), "HEAD")
    entry = other / ".git" / "worktrees" / "theirs"
    before = (entry / "gitdir").read_text()
    # What a session may write: its task directory. The same kernel rules as its sandbox's write list.
    text = git_jail._compile((), (), (("subpath", str(task)),), None, False)
    for place in (entry / "gitdir", other / ".git" / "worktrees" / "forged" / "gitdir"):
        done = subprocess.run([git_jail.SANDBOX_EXEC, "-p", text, "/bin/sh", "-c",
                               'mkdir -p "$(dirname "$1")" && echo "$2" > "$1"', "sh", str(place), str(task / ".git")],
                              capture_output=True, timeout=30)
        assert done.returncode != 0
    assert (entry / "gitdir").read_text() == before and not (other / ".git" / "worktrees" / "forged").exists()
    # Without the back pointer, pointing the task directory at the entry earns nothing.
    fake = task / "sub"
    fake.mkdir()
    (fake / ".git").write_text(f"gitdir: {entry}\n")
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        safe(fake, "status")
    assert refused.value.reason == "git_dir_mismatch"


# --- The session cannot write the record ---


def test_a_direct_session_has_neither_the_database_address_nor_the_ops_file(world, monkeypatch):
    for name in ("LOOPER_DATABASE_URL", "DATABASE_URL", "PGPASSWORD"):
        monkeypatch.setenv(name, "synthetic")
        assert name not in child_env.inherited()
    ops = world / "elsewhere" / "ops.toml"
    denied = task_manager_sandbox.read_deny_paths(child_env.inherited(), world / "runtime", ops)
    assert str(ops) in denied and str(world / "runtime") in denied
    content = task_manager_sandbox.settings_content(world / "task", read_deny=denied, write_deny=())["sandbox"]
    assert content["filesystem"]["allowWrite"] == [] and content["network"]["allowedDomains"] == []


# --- Direct mode refuses the places whose git is not confined ---


@pytest.mark.parametrize("kind", [task_manager_dirs.Kind.VAULT, task_manager_dirs.Kind.LOOPER_CHECKOUT])
@pytest.mark.parametrize("relation", ["same", "inside", "around"])
def test_direct_mode_refuses_the_vault_and_loopers_checkout(kind, relation, world):
    outer = make_repo(world / "outer")
    inner = make_repo(outer / "inner")
    task_dir, place = {"same": (inner, inner), "inside": (inner, outer), "around": (outer, inner)}[relation]
    arguments = dict(environment=os.environ, runtime_root=world / "runtime", live=())
    task = {"workspace_mode": "in_place"}
    assert task_manager_dirs.check(task, str(task_dir), **arguments) is None
    problem = task_manager_dirs.check(task, str(task_dir), unconfined=((kind, place),), **arguments)
    assert problem.reason is task_manager_dirs.Reason.WORKSPACE_CONTAINS_TRUSTED_CONFIG and problem.kind is kind
    assert "outside the sandbox" in problem.text and str(place) in problem.text


def test_loopers_checkout_includes_the_repository_a_linked_worktree_belongs_to(world):
    repo = make_repo(world / "looper")
    linked = world / "running"
    plain(repo, "worktree", "add", "-q", "--detach", str(linked), "HEAD")
    assert [path for _, path in task_manager_dirs.looper_checkouts(repo)] == [repo]
    assert [path for _, path in task_manager_dirs.looper_checkouts(linked)] == [linked, repo]
    assert task_manager_dirs.looper_checkouts(world / "installed") == ()
    assert task_manager_dirs.looper_checkouts() != ()  # this test runs from a checkout
