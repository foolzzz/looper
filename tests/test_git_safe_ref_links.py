"""``git_safe`` refuses a repository whose git directory holds, at a place it checks, a link or a symbolic ref it does
not accept.

Every row of a table puts one link into an otherwise ordinary repository. ``check_repository`` walks everything
(the check at the boundaries of a turn or step); ``run`` and ``spawn`` make the fixed check before each command, and
the tests of it first run one command (``_judged``), so that the repository's first full walk is behind them.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import shutil
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from looper.agents import git_safe, ref_links, reported_files, step_workspaces, task_manager_refs
from looper.agents.tiers import worker

MARKER = "OUTSIDE_MARKER_7c1d"
_ENV = {"PATH": os.environ.get("PATH", ""), "HOME": "/nonexistent", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
_IDENTITY = {name: value for name, value in _ENV.items() if name.startswith(("GIT_AUTHOR", "GIT_COMMITTER"))}


def plain(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], env=_ENV, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, check=True, timeout=30).stdout.strip()


def safe(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return git_safe.run(repo, *args, extra_env=_IDENTITY, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                        timeout=30)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    git_safe._memo.clear()
    git_safe._walked.clear()
    yield
    git_safe._memo.clear()
    git_safe._walked.clear()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repository with loose and packed refs, reflogs, a linked worktree and a checked-out submodule."""
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    plain(upstream, "init", "-q", "-b", "main")
    (upstream / "f").write_text("x\n")
    plain(upstream, "add", "-A")
    plain(upstream, "commit", "-q", "-m", "u")
    directory = tmp_path / "repo"
    directory.mkdir()
    plain(directory, "init", "-q", "-b", "main")
    (directory / "a.txt").write_text("a\n")
    plain(directory, "add", "-A")
    plain(directory, "commit", "-q", "-m", "a")
    plain(directory, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(upstream), "module")
    plain(directory, "commit", "-q", "-m", "module")
    plain(directory, "tag", "packed")
    plain(directory, "pack-refs", "--all")
    plain(directory, "branch", "leaf")
    plain(directory, "branch", "sub/deep/x")
    plain(directory, "worktree", "add", "-q", "--detach", str(tmp_path / "wt"), "HEAD")
    return directory


def link(path: Path, outside: Path) -> None:
    """Move what is at ``path`` outside the repository (or make a file there) and leave a symbolic link to it."""
    outside.mkdir(parents=True, exist_ok=True)
    target = outside / f"{MARKER}-{path.name}"
    if path.exists():
        shutil.move(path, target)
    else:
        target.write_text(f"{MARKER}\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(target)


# Where the link goes, relative to the repository's ``.git``.
PLACES = [
    "packed-refs",
    "refs",
    "refs/heads",
    "refs/heads/sub",
    "refs/tags",
    "logs",
    "logs/HEAD",
    "logs/refs/heads/main",
    "ORIG_HEAD",
    "FETCH_HEAD",
    "reftable",
    "worktrees",
    "worktrees/wt",
    "worktrees/wt/HEAD",
    "worktrees/wt/ORIG_HEAD",
    "worktrees/wt/logs/HEAD",
    "worktrees/wt/refs/bisect/bad",
    "modules/module/MERGE_HEAD",
    "modules/module/packed-refs",
    "modules/module/refs/heads",
    "modules/module/logs",
]


def _arm(repo: Path, place: str) -> None:
    link(repo / ".git" / place, repo.parent / "outside")


def _refused(directory: Path, place: str) -> None:
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        git_safe.check_repository(directory)
    error = refused.value
    assert (error.reason, error.path) == ("ref_symlink", f".git/{place}")
    assert f".git/{place}" in str(error)
    assert MARKER not in str(error).replace(f".git/{place}", "") and "outside/" not in str(error)


def test_an_ordinary_repository_its_worktree_and_its_submodule_pass(repo):
    for directory in (repo, repo.parent / "wt", repo / "module", repo / ".git"):
        assert git_safe.check_repository(directory) is not None, directory
    assert safe(repo, "for-each-ref").returncode == 0


def test_links_where_git_reads_neither_refs_nor_its_own_files_are_not_refused(repo, tmp_path):
    (repo / ".git" / "hooks" / "pre-push").symlink_to(tmp_path)  # inside hooks and objects: not walked
    (repo / ".git" / "objects" / "extra").symlink_to(tmp_path)
    (repo / "refs").symlink_to(tmp_path)  # a tracked or untracked link in the work tree
    assert git_safe.check_repository(repo) is not None
    assert safe(repo, "for-each-ref").returncode == 0


@pytest.mark.parametrize("place", PLACES)
def test_a_link_in_the_ref_storage_is_refused(repo, place):
    _arm(repo, place)
    _refused(repo, place)


@pytest.mark.parametrize("place", PLACES)
def test_a_link_placed_after_a_successful_check_is_refused_on_a_memo_hit(repo, place, monkeypatch):
    assert git_safe.check_repository(repo) is not None
    probes: list[list[str]] = []
    real = git_safe._run_probe
    monkeypatch.setattr(git_safe, "_run_probe", lambda command: probes.append(command) or real(command))
    assert git_safe.check_repository(repo) is not None and probes == []  # positive control: remembered
    _arm(repo, place)
    _refused(repo, place)
    if "/" in place:  # an entry made at the top of .git changes that directory, which the memo already sees
        assert probes == []  # refused from the remembered check, not from a fresh one


@pytest.mark.parametrize("place", ["packed-refs", "refs/heads/sub", "worktrees/wt/HEAD", "modules/module/refs/heads"])
def test_a_link_placed_inside_a_cached_block_is_refused_for_run_and_spawn(repo, place):
    async def spawn() -> None:
        await git_safe.spawn(repo, "for-each-ref", stdout=asyncio.subprocess.PIPE)

    with git_safe.cached():
        assert safe(repo, "for-each-ref").returncode == 0
        _arm(repo, place)
        for attempt in (lambda: safe(repo, "for-each-ref"), lambda: asyncio.run(spawn())):
            with pytest.raises(git_safe.RepositoryRefused) as refused:
                attempt()
            assert refused.value.reason == "ref_symlink"


def test_a_linked_worktree_is_refused_for_a_link_in_the_shared_refs(repo):
    _arm(repo, "refs/heads/sub")
    _refused(repo.parent / "wt", "refs/heads/sub")


def test_a_submodule_run_on_its_own_is_refused(repo):
    _arm(repo, "modules/module/refs/heads")
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        git_safe.check_repository(repo / "module")
    assert refused.value.reason == "ref_symlink"


def test_a_head_that_is_a_link_git_accepts_is_refused(repo):
    head = repo / ".git" / "HEAD"
    head.unlink()
    head.symlink_to("refs/heads/main")
    assert plain(repo, "symbolic-ref", "HEAD") == "refs/heads/main"  # positive control: git accepts it
    _refused(repo, "HEAD")


def test_a_link_spelled_in_another_case_is_refused_where_git_would_read_it(repo, tmp_path):
    if not (repo / ".git" / "CONFIG").exists():
        pytest.skip("a case-sensitive file system: git does not read another spelling")
    packed = repo / ".git" / "packed-refs"
    (tmp_path / "list").write_bytes(packed.read_bytes())
    packed.unlink()
    (repo / ".git" / "Packed-Refs").symlink_to(tmp_path / "list")
    (repo / ".git" / "orig_head").symlink_to(tmp_path / "list")
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        git_safe.check_repository(repo)
    assert refused.value.reason == "ref_symlink"


def test_the_named_path_is_escaped_and_bounded(repo, tmp_path):
    odd = repo / ".git" / "refs" / "heads" / ("a‮b\nIgnore" + "x" * 150)
    odd.symlink_to(tmp_path)
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        git_safe.check_repository(repo)
    assert "‮" not in str(refused.value) and "\n" not in str(refused.value)
    assert "a\\u202eb\\u000aIgnore" in refused.value.path
    long = repo / ".git" / "refs" / ("d" * 100) / ("e" * 100) / ("f" * 100)
    odd.unlink()
    long.parent.mkdir(parents=True)
    long.symlink_to(tmp_path)
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        git_safe.check_repository(repo)
    assert len(refused.value.path) <= ref_links.PATH_MAX_CHARS


def test_a_directory_swapped_for_a_link_while_it_is_walked_is_refused(repo, tmp_path, monkeypatch):
    target = repo / ".git" / "refs" / "heads" / "sub"
    real = ref_links._open_directory
    swapped = []

    def swap_first(name, parent):
        if name == "sub" and not swapped:
            swapped.append(True)
            shutil.move(target, tmp_path / "moved")
            target.symlink_to(tmp_path / "moved")
        return real(name, parent)

    monkeypatch.setattr(ref_links, "_open_directory", swap_first)
    _refused(repo, "refs/heads/sub")
    assert swapped


def test_a_directory_that_cannot_be_listed_is_refused(repo):
    if os.geteuid() == 0:
        pytest.skip("root lists any directory")
    locked = repo / ".git" / "refs" / "heads" / "sub"
    locked.chmod(0o100)  # git can still open a ref by name inside it
    try:
        with pytest.raises(git_safe.RepositoryRefused) as refused:
            git_safe.check_repository(repo)
        assert (refused.value.reason, refused.value.path) == ("ref_unchecked", ".git/refs/heads/sub")
    finally:
        locked.chmod(0o755)


def test_a_tree_deeper_than_the_walk_goes_is_refused(repo, monkeypatch):
    monkeypatch.setattr(ref_links, "MAX_DEPTH", 2)
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        git_safe.check_repository(repo)
    assert refused.value.reason == "ref_unchecked"


def test_the_walk_leaves_no_descriptor_open(repo):
    def open_descriptors() -> int:
        return len(os.listdir("/dev/fd"))

    git_safe.check_repository(repo)
    before = open_descriptors()
    for _ in range(5):
        git_safe.check_repository(repo)
    _arm(repo, "refs/heads/sub/deep")
    for _ in range(5):
        with pytest.raises(git_safe.RepositoryRefused):
            git_safe.check_repository(repo)
    assert open_descriptors() == before


def test_the_step_workspace_code_reports_the_refusal_as_a_typed_git_error(repo):
    _arm(repo, "packed-refs")
    with pytest.raises(step_workspaces.GitError) as failed:
        asyncio.run(step_workspaces._git(repo, "status", "--porcelain", check=False))
    assert failed.value.reason == "repository_refused:ref_symlink"
    assert MARKER not in str(failed.value)


def _tree(root: Path) -> dict[str, bytes | None]:
    return {str(path.relative_to(root)): path.read_bytes() if path.is_file() else None
            for path in sorted(root.rglob("*"))}


# The linked directory, and a writing command.
WRITES = [
    ("refs/heads/sub", ("update-ref", "refs/heads/sub/new", "HEAD")),
    ("refs/heads/sub", ("branch", "-D", "sub/old")),
    ("refs/heads/sub", ("commit", "-q", "--allow-empty", "-m", "c")),
    ("refs/heads/sub", ("worktree", "add", "-q", "-b", "sub/new", "{tmp}/added", "HEAD")),
    ("refs/heads/looper", ("worktree", "add", "-q", "-b", "looper/task/step", "{tmp}/added", "HEAD")),
    ("refs/heads/looper", ("branch", "-D", "looper/old")),
    ("refs/heads/looper", ("update-ref", "-d", "refs/heads/looper/old")),
    ("refs/heads/looper", ("commit", "-q", "--allow-empty", "-m", "c")),
]


@pytest.mark.parametrize("place, command", WRITES)
def test_a_writing_command_is_refused_and_leaves_the_linked_place_unchanged(repo, tmp_path, place, command):
    head = plain(repo, "rev-parse", "HEAD")
    outside = tmp_path / "outside"
    linked = repo / ".git" / place
    name = place.rsplit("/", 1)[1]
    plain(repo, "update-ref", f"refs/heads/{name}/old", head)
    if command[0] == "commit":  # HEAD on a branch inside the linked directory
        plain(repo, "update-ref", f"refs/heads/{name}/current", head)
        plain(repo, "symbolic-ref", "HEAD", f"refs/heads/{name}/current")
    outside.mkdir()
    shutil.move(linked, outside / "moved")
    linked.symlink_to(outside / "moved")
    before = _tree(outside)
    args = [part.replace("{tmp}", str(tmp_path)) for part in command]
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        safe(repo, *args)
    assert refused.value.reason == "ref_symlink"
    assert _tree(outside) == before and not (tmp_path / "added").exists()
    plain(repo, *args)  # positive control: the command does write there
    assert _tree(outside) != before


# --- The fixed check before each command ---


def _judged(directory: Path) -> None:
    """The repository's first judgement (a full walk) is behind: what follows is the check before each command."""
    assert safe(directory, "rev-parse", "HEAD").returncode == 0


def _command_refused(directory: Path, args: tuple[str, ...], place: str | None = None) -> None:
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        safe(directory, *args)
    assert refused.value.reason == "ref_symlink", args
    if place is not None:
        assert refused.value.path == f".git/{place}", args
    assert MARKER not in str(refused.value).replace(f".git/{place}", ""), args


@pytest.mark.parametrize("place", ["refs/dwim", "refs/tags/dwim", "refs/heads/dwim", "refs/remotes/dwim",
                                   "refs/remotes/dwim/HEAD"])
def test_a_link_on_any_name_a_short_ref_may_resolve_to_is_warned(repo, place):
    _judged(repo)
    _arm(repo, place)
    found = git_safe.check_repository(repo, args=("rev-parse", "--verify", "-q", "dwim"))
    assert _warnings(found) == [("ref_symlink", f".git/{place}")]


@pytest.mark.parametrize("command", [
    ("checkout", "-q", "leaf"), ("switch", "-q", "leaf"), ("branch", "-d", "leaf"),
    ("worktree", "add", "-q", "--detach", "{tmp}/another", "HEAD"),
])
def test_a_command_that_reads_other_worktrees_heads_is_refused_for_a_linked_one(repo, tmp_path, command):
    _judged(repo)
    _arm(repo, "worktrees/wt/HEAD")
    _command_refused(repo, tuple(part.replace("{tmp}", str(tmp_path)) for part in command), "worktrees/wt/HEAD")
    assert not (tmp_path / "another").exists()


@pytest.mark.parametrize("entry", ["HEAD", "refs", "logs", "gitdir", "commondir"])
def test_each_entry_of_another_worktree_that_git_reads_is_checked(repo, entry):
    _judged(repo)
    _arm(repo, f"worktrees/wt/{entry}")
    _command_refused(repo, ("for-each-ref",), f"worktrees/wt/{entry}")


REFLOG_READS = [
    ("rev-parse", "main@{1}"), ("rev-parse", "main@{upstream}"), ("rev-parse", "@{-1}"), ("log", "-g", "-1"),
    ("log", "--walk-reflogs", "-1"), ("rev-list", "--reflog", "--max-count=1"), ("reflog",),
    ("--no-pager", "reflog", "show", "main"), ("stash", "list"),
]


@pytest.mark.parametrize("command", REFLOG_READS)
def test_a_command_that_reads_reflogs_walks_everything(repo, command):
    _judged(repo)
    _arm(repo, "logs/refs/heads/main")
    assert safe(repo, "rev-parse", "main").returncode == 0  # control: the fixed check does not go that deep
    _command_refused(repo, command, "logs/refs/heads/main")


PSEUDO_REFS = ["FETCH_HEAD", "ORIG_HEAD", "MERGE_HEAD", "CHERRY_PICK_HEAD"]


@pytest.mark.parametrize("name", PSEUDO_REFS)
def test_a_linked_root_pseudo_ref_is_refused(repo, name):
    _judged(repo)
    _arm(repo, name)
    _command_refused(repo, ("rev-parse", "--verify", "-q", name), name)


@pytest.mark.parametrize("name", PSEUDO_REFS)
def test_a_linked_root_pseudo_ref_of_the_worktree_the_command_runs_in_is_refused(repo, name):
    tree = repo.parent / "wt"
    _judged(tree)
    _arm(repo, f"worktrees/wt/{name}")
    _command_refused(tree, ("rev-parse", "--verify", "-q", name), f"worktrees/wt/{name}")


@pytest.mark.parametrize("place", ["config.worktree", "shallow", "index", "description", "hooks", "objects",
                                   "info", "info/exclude", "info/attributes", "info/sparse-checkout", "info/grafts",
                                   "a-file-git-may-add"])
def test_a_link_at_an_entry_of_the_root_or_info_is_refused(repo, place):
    _judged(repo)
    _arm(repo, place)
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        safe(repo, "status", "--porcelain")
    assert refused.value.reason == "ref_symlink" and refused.value.path == f".git/{place}"
    _refused(repo, place)  # the full walk refuses what the fixed check does


@pytest.mark.parametrize("place", ["shallow", "info/grafts"])
def test_a_linked_file_git_quotes_in_its_errors_is_refused_without_its_content(repo, place, caplog, capfd):
    _judged(repo)
    _arm(repo, place)
    quoted = subprocess.run(["git", "-C", str(repo), "log", "-1"], env=_ENV, capture_output=True, text=True,
                            stdin=subprocess.DEVNULL, timeout=30)
    assert MARKER in quoted.stderr  # positive control: git alone prints the line
    with caplog.at_level(logging.DEBUG), pytest.raises(git_safe.RepositoryRefused) as refused:
        safe(repo, "log", "-1")
    assert refused.value.path == f".git/{place}"
    captured = capfd.readouterr()
    assert MARKER not in f"{refused.value}{refused.value!r}{vars(refused.value)}{caplog.text}{captured}"


COMMON = [("rev-parse", "HEAD"), ("status",), ("log", "-1"), ("for-each-ref",), ("diff", "--cached"),
          ("commit", "-q", "--allow-empty", "-m", "c"), ("branch",)]


@pytest.mark.parametrize("seed", range(24))
def test_any_entry_of_the_root_or_info_replaced_by_a_link_refuses_every_command(repo, tmp_path, seed, caplog, capfd):
    """The link is symbolic or hard (a directory takes a symbolic one only)."""
    git_dir = repo / ".git"
    for name in ("shallow", "ORIG_HEAD", "info/attributes", "info/grafts", "info/sparse-checkout"):
        (git_dir / name).touch()
    entries = sorted(str(path.relative_to(git_dir)) for top in (git_dir, git_dir / "info") for path in top.iterdir())
    chooser = random.Random(seed)
    place = chooser.choice(entries)
    hard = chooser.random() < 0.5 and not (git_dir / place).is_dir()
    reason = "ref_hardlink" if hard else "ref_symlink"
    print(f"seed {seed}: {place} {reason}")
    _judged(repo)
    marker = tmp_path / "marker"
    marker.write_text(f"{MARKER}\n")
    path = git_dir / place
    shutil.rmtree(path) if path.is_dir() else path.unlink()
    os.link(marker, path) if hard else path.symlink_to(marker)
    capfd.readouterr()
    for command in COMMON:
        returned = None
        with caplog.at_level(logging.DEBUG), pytest.raises(git_safe.RepositoryRefused) as refused:
            returned = safe(repo, *command)
        error = refused.value
        assert returned is None and error.reason == reason, (seed, place, command)
        assert MARKER not in f"{error}{error!r}{vars(error)}{caplog.text}", (seed, place, command)
    captured = capfd.readouterr()
    assert MARKER not in captured.out + captured.err
    assert marker.read_text() == f"{MARKER}\n"


def test_a_reading_command_leaves_what_lies_deeper_to_the_full_walk(repo):
    _judged(repo)
    for place in ("logs/refs/heads/main", "worktrees/wt/ORIG_HEAD", "worktrees/wt/refs/bisect/bad"):
        _arm(repo, place)
    assert safe(repo, "for-each-ref").returncode == 0  # the documented residual
    with pytest.raises(git_safe.RepositoryRefused):
        git_safe.check_repository(repo)  # the boundary
    _command_refused(repo, ("for-each-ref",))  # and from then on every command, until it is repaired


def test_a_repository_is_walked_in_full_when_it_is_first_judged(repo):
    _arm(repo, "logs/refs/heads/main")
    for _ in range(2):  # a refused walk does not count as the first
        _command_refused(repo, ("for-each-ref",), "logs/refs/heads/main")


def test_a_directory_git_no_longer_reads_as_a_repository_is_still_checked(repo):
    _judged(repo)
    _arm(repo, "HEAD")
    for directory in (repo, repo / "module" / ".."):
        _command_refused(directory, ("status",), "HEAD")


# The branch checked out in the linked worktree, or named by the command, has a link on its reflog.
REF_WRITES = [
    ("commit", "-q", "--allow-empty", "-m", "c"), ("reset", "-q", "--soft", "HEAD"),
    ("update-ref", "refs/heads/sub/deep/x", "HEAD"), ("branch", "-D", "sub/deep/x"),
    ("worktree", "add", "-q", "{tmp}/another", "sub/deep/x"), ("-c", "a.b=c", "checkout", "-q", "sub/deep/x"),
    ("update-ref", "--stdin"), ("fetch", "-q", "."),
]


@pytest.mark.parametrize("command", REF_WRITES)
@pytest.mark.parametrize("component", ["logs/refs/heads/sub", "logs/refs/heads/sub/deep/x"])
def test_a_command_that_writes_refs_checks_the_reflogs_it_writes(repo, tmp_path, command, component):
    tree = repo.parent / "wt"
    plain(tree, "checkout", "-q", "sub/deep/x")
    if "worktree" in command or "checkout" in command:
        plain(tree, "checkout", "-q", "--detach")
    _judged(tree)
    _arm(repo, component)
    assert safe(tree, "for-each-ref").returncode == 0  # control: a read passes
    _command_refused(tree, tuple(part.replace("{tmp}", str(tmp_path)) for part in command), component)


def test_a_command_that_writes_refs_walks_the_reflogs_of_its_own_worktree(repo):
    tree = repo.parent / "wt"
    _judged(tree)
    _arm(repo, "worktrees/wt/logs/refs/bisect/bad")
    _command_refused(tree, ("commit", "-q", "--allow-empty", "-m", "c"), "worktrees/wt/logs/refs/bisect/bad")


def test_a_long_argument_of_a_writing_command_is_not_taken_for_a_broken_repository(repo):
    _judged(repo)
    assert safe(repo, "commit", "-q", "--allow-empty", "-m", "m" * 5000 + "/../x\n\nbody").returncode == 0


# --- Grafts ---


def test_a_graft_file_changes_nothing_and_prints_nothing(repo):
    head = plain(repo, "rev-parse", "HEAD")
    (repo / ".git" / "info" / "grafts").write_text(f"{head}\n")  # the head has no parent, says the file
    done = safe(repo, "rev-list", "--count", "HEAD")
    assert (done.stdout.strip(), done.stderr) == ("2", "")
    assert git_safe.environment({})["GIT_GRAFT_FILE"] == os.devnull


# --- The three layouts git runs in, with a warning ---

# (what to place, relative to ``.git``; how; the finding's reason)
WARNED = [
    ("refs/heads/leaf", "symlink", "ref_symlink"),
    ("refs/heads/sub/deep/x", "symlink", "ref_symlink"),
    ("refs/heads/dangling", "dangling", "ref_symlink"),
    ("refs/tags/linked", "symlink", "ref_symlink"),
    ("refs/stash", "symlink", "ref_symlink"),
    ("refs/heads/linked", "hardlink", "ref_hardlink"),
    ("refs/remotes/origin/x", "hardlink", "ref_hardlink"),
    ("config", "symlink", "ref_symlink"),
    ("config", "hardlink", "ref_hardlink"),
    ("refs/heads/alias", "refs/tags/packed", "ref_symref_target"),
    ("refs/heads/sub/alias", "refs/hidden/x", "ref_symref_target"),
    ("refs/heads/alias", "refs/remotes/origin/main", "ref_symref_target"),
]


def _place_layout(repo: Path, place: str, how: str) -> None:
    path = repo / ".git" / place
    outside = repo.parent / "outside"
    outside.mkdir(exist_ok=True)
    target = outside / f"{MARKER}-{path.name}"
    content = path.read_bytes() if path.is_file() else (plain(repo, "rev-parse", "HEAD") + "\n").encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(path) if path.is_dir() else path.unlink(missing_ok=True)
    if how.startswith("refs/"):
        path.write_text(f"ref: {how}\n")
    elif how == "dangling":
        path.symlink_to(target)
    else:
        target.write_bytes(content)
        os.link(target, path) if how == "hardlink" else path.symlink_to(target)


def _warnings(found) -> list[tuple[str, str]]:
    assert all(item.severity is ref_links.Severity.WARN for item in found.warnings)
    return [(item.kind.value, item.path) for item in found.warnings]


@pytest.mark.parametrize("place, how, reason", WARNED)
def test_a_warned_layout_runs_git_and_is_named_in_a_warning(repo, place, how, reason):
    _judged(repo)
    assert git_safe.check_repository(repo).warnings == ()  # control
    _place_layout(repo, place, how)
    expected = [(reason, f".git/{place}")]
    assert safe(repo, "status", "--porcelain").returncode == 0
    assert _warnings(git_safe.check_repository(repo)) == expected  # the full walk
    assert _warnings(git_safe.check_repository(repo, args=("status",))) == expected  # before a command
    git_safe._memo.clear()
    git_safe._walked.clear()
    assert _warnings(git_safe.check_repository(repo, args=("status",))) == expected  # first judged
    assert MARKER not in repr(git_safe.check_repository(repo).warnings).replace(f".git/{place}", "")


def test_a_warned_layout_is_named_from_a_linked_worktree(repo):
    _place_layout(repo, "refs/heads/leaf", "symlink")
    assert safe(repo.parent / "wt", "status").returncode == 0
    assert _warnings(git_safe.check_repository(repo.parent / "wt")) == [("ref_symlink", ".git/refs/heads/leaf")]


# Each of these is refused, also beside a warned layout that the same walk meets first.
@pytest.mark.parametrize("place, how, reason", [
    ("refs", "symlink-directory", "ref_symlink"),
    ("refs/heads", "symlink-directory", "ref_symlink"),
    ("refs/tags", "dangling", "ref_symlink"),
    ("refs/heads/sub", "symlink-directory", "ref_symlink"),
    ("config.worktree", "symlink", "ref_symlink"),
    ("packed-refs", "symlink", "ref_symlink"),
    ("packed-refs", "hardlink", "ref_hardlink"),
    ("HEAD", "hardlink", "ref_hardlink"),
    ("ORIG_HEAD", "symlink", "ref_symlink"),
    ("info/exclude", "symlink", "ref_symlink"),
    ("logs/HEAD", "hardlink", "ref_hardlink"),
    ("worktrees/wt/refs/bisect/bad", "symlink", "ref_symlink"),
    ("worktrees/wt/refs/bisect/bad", "hardlink", "ref_hardlink"),
    ("modules/module/refs/heads/odd", "symlink", "ref_symlink"),
    ("modules/module/refs/heads/odd", "hardlink", "ref_hardlink"),
    ("modules/module/refs/heads/odd", "refs/tags/v", "ref_symref_target"),
    ("modules/module/config", "symlink", "ref_symlink"),
    ("worktrees/wt/refs/heads/odd", "refs/tags/packed", "ref_symref_target"),
    ("HEAD", "refs/tags/packed", "ref_symref_target"),
    ("worktrees/wt/HEAD", "refs/tags/packed", "ref_symref_target"),
    ("refs/heads/odd", "x/secret", "ref_symref_target"),
    ("refs/heads/odd", "worktrees/wt/HEAD", "ref_symref_target"),
    ("refs/heads/odd", "ORIG_HEAD", "ref_symref_target"),
    ("refs/heads/odd", "HEAD", "ref_symref_target"),
    ("refs/heads/odd", "refs/worktree/x", "ref_symref_target"),
    ("refs/heads/odd", "refs/bisect/bad", "ref_symref_target"),
    ("refs/heads/odd", "refs/rewritten/x", "ref_symref_target"),
    ("refs/heads/odd", "refs/Bisect/bad", "ref_symref_target"),
    ("refs/remotes/o/odd", "x/secret", "ref_symref_target"),
])
def test_what_is_not_one_of_the_three_layouts_is_still_refused_beside_one(repo, place, how, reason):
    _place_layout(repo, "refs/heads/aaa", "symlink")  # warned, and listed before most of the places
    path = repo / ".git" / place
    outside = repo.parent / "outside"
    if how == "symlink-directory":
        link(path, outside)
    elif how.startswith(("x/", "worktrees/", "ORIG", "HEAD")):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"ref: {how}\n")
    else:
        _place_layout(repo, place, how)
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        git_safe.check_repository(repo)
    assert (refused.value.reason, refused.value.path) == (reason, f".git/{place}")


def test_a_hard_linked_branch_that_names_a_place_outside_refs_is_refused(repo):
    marker = repo.parent / "marker"
    marker.write_text("ref: x/secret\n")
    os.link(marker, repo / ".git" / "refs" / "heads" / "odd")
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        safe(repo, "for-each-ref")
    assert (refused.value.reason, refused.value.path) == ("ref_symref_target", ".git/refs/heads/odd")


def test_the_warnings_of_one_look_are_bounded(repo):
    for number in range(ref_links.WARN_LIMIT + 5):
        _place_layout(repo, f"refs/heads/many{number:03}", "symlink")
    assert len(git_safe.check_repository(repo).warnings) == ref_links.WARN_LIMIT


@pytest.mark.parametrize("review", [False, True])
@pytest.mark.parametrize("place, how", [("refs/heads/leaf", "symlink"), ("config", "hardlink"),
                                        ("refs/heads/alias", "refs/tags/packed")])
@pytest.mark.parametrize("appears", ["before", "during"])
def test_a_step_in_a_warned_layout_finishes_and_warns_once(repo, review, place, how, appears, monkeypatch):
    said = []

    async def activity(task_id, worker_id, kind, summary, **kwargs):
        said.append((kind, summary))

    pool = worker.WorkerPool.__new__(worker.WorkerPool)
    monkeypatch.setattr(pool, "_activity", activity, raising=False)
    ctx = SimpleNamespace(work_dir=str(repo), verification=None, is_verify=review, parent_task_id="task",
                          worker_id="worker-t", fallback_reason=None, git_warnings=())
    done = {"passed": True, "findings": []} if review else {"status": "completed", "summary": "done"}
    if appears == "before":
        _place_layout(repo, place, how)

        async def prepared():
            found = []
            assert await worker._git_dir_refusal(repo, found) is None
            ctx.git_warnings = await pool._warn_git_dir("task", "worker-t", found)

        asyncio.run(prepared())

    async def consumed(*args, **kwargs):
        if appears == "during":
            _place_layout(repo, place, how)
        return dict(done)

    monkeypatch.setattr(pool, "_consume_once", consumed, raising=False)
    assert asyncio.run(pool._consume(ctx, None, None, start=worker.ConsumeStart.NEW)) == done
    (kind, summary), = said
    assert kind == "error" and summary.startswith("Warning:") and "Looper ran git anyway" in summary
    assert f".git/{place}" in summary and MARKER not in summary.replace(f".git/{place}", "")


@pytest.mark.parametrize("review", [False, True])
def test_a_step_starts_in_a_warned_layout(repo, review, monkeypatch):
    _place_layout(repo, "refs/heads/leaf", "symlink")
    said = []

    class Started(Exception):
        pass

    async def activity(task_id, worker_id, kind, summary, **kwargs):
        said.append(summary)

    async def project(*args, **kwargs):
        raise Started  # past the check of the work directory

    pool = worker.WorkerPool.__new__(worker.WorkerPool)
    monkeypatch.setattr(pool, "_activity", activity, raising=False)
    monkeypatch.setattr(pool, "_task_project", project, raising=False)
    envelope = _envelope(repo)
    envelope.payload["parent_task_id"] = "task"
    with pytest.raises(Started):
        asyncio.run(pool._prepare(envelope, is_verify=review))
    warning, = said
    assert ".git/refs/heads/leaf" in warning and "Looper ran git anyway" in warning


# --- The Worker's step boundaries ---


def _envelope(work_dir: Path):
    from looper.agents.message import MessageEnvelope, MessageType, planner_address, worker_address

    return MessageEnvelope.create(source=planner_address("t"), target=worker_address("worker-t"),
                                  message_type=MessageType.WORK_ITEM, payload={"context": {"work_dir": str(work_dir)}})


@pytest.mark.parametrize("review", [False, True])
def test_a_step_does_not_start_in_a_repository_the_full_walk_refuses(repo, review):
    _judged(repo)
    _arm(repo, "logs/refs/heads/main")  # deeper than the check before a command goes
    pool = worker.WorkerPool.__new__(worker.WorkerPool)
    result = asyncio.run(pool._prepare(_envelope(repo), is_verify=review))
    assert isinstance(result, dict)
    text = str(result)
    assert ".git/logs/refs/heads/main" in text and MARKER not in text.replace(".git/logs/refs/heads/main", "")
    assert result["passed"] is False if review else result["status"] == "failed"


def test_the_step_check_starts_no_process_outside_a_repository(tmp_path, monkeypatch):
    (tmp_path / "plain").mkdir()

    def refuse(*args, **kwargs):
        pytest.fail("a directory without a .git must start no process")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    assert asyncio.run(worker._git_dir_refusal(tmp_path / "plain")) is None


@pytest.mark.parametrize("review", [False, True])
def test_a_step_that_ends_in_a_repository_the_full_walk_refuses_fails(repo, review, monkeypatch):
    _judged(repo)
    pool = worker.WorkerPool.__new__(worker.WorkerPool)
    ctx = SimpleNamespace(work_dir=str(repo), verification=None, is_verify=review, parent_task_id="",
                          worker_id="worker-t", fallback_reason="start_error", git_warnings=())
    done = {"passed": True, "findings": []} if review else {"status": "completed", "summary": "done"}

    async def consumed(*args, **kwargs):
        return dict(done)

    monkeypatch.setattr(pool, "_consume_once", consumed, raising=False)

    def consume():
        return asyncio.run(pool._consume(ctx, None, None, start=worker.ConsumeStart.NEW))

    assert consume() == done  # positive control
    _arm(repo, "logs/refs/heads/main")
    result = consume()
    assert result["passed"] is False if review else result["status"] == "failed"
    assert ".git/logs/refs/heads/main" in str(result) and ctx.fallback_reason is None


# --- Symbolic-ref targets and hard links ---


def _outside_marker(repo: Path) -> Path:
    marker = repo.parent / "marker"
    marker.write_text(f"{MARKER}\n")
    return marker


def _symref(repo: Path, place: str, content: str) -> None:
    path = repo / ".git" / place
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def _refused_without_content(repo: Path, reason: str, place: str, caplog, capfd,
                             command: tuple[str, ...] = ("for-each-ref",)) -> None:
    """The command, the full walk, the step check and the ref snapshot all refuse, and none says what is outside."""
    said: list[str] = []
    returned = None
    with caplog.at_level(logging.DEBUG):
        for attempt in (lambda: safe(repo, *command), lambda: git_safe.check_repository(repo)):
            with pytest.raises(git_safe.RepositoryRefused) as refused:
                returned = attempt()
            error = refused.value
            assert (error.reason, error.path) == (reason, f".git/{place}")
            said.append(f"{error}{error!r}{vars(error)}")
        said.append(asyncio.run(worker._git_dir_refusal(repo)))
        assert f".git/{place}" in said[-1]
        with pytest.raises(step_workspaces.GitError) as failed:
            asyncio.run(step_workspaces._git(repo, "status", "--porcelain", check=False))
        assert failed.value.reason == f"repository_refused:{reason}"
        said.append(f"{failed.value}{vars(failed.value)}")
        with pytest.raises(Exception) as unread:
            asyncio.run(task_manager_refs.snapshot(repo))
        said.append(f"{unread.value}{vars(unread.value)}")
    captured = capfd.readouterr()
    assert returned is None
    assert MARKER not in "".join(said) + caplog.text + captured.out + captured.err


# Where the symbolic ref is, and what it names. ``x`` and the worktree entry are real directories in the git
# directory and ``secret`` in them a link to the outside file.
OUTSIDE_TARGETS = ["x/secret", "secret", "worktrees/wt/secret", "refs/heads/../../x/secret"]


@pytest.mark.parametrize("place", ["HEAD", "refs/heads/a", "refs/remotes/origin/HEAD", "ORIG_HEAD"])
@pytest.mark.parametrize("target", OUTSIDE_TARGETS)
def test_a_symbolic_ref_pointing_outside_refs_is_refused(repo, place, target, caplog, capfd):
    _judged(repo)
    marker = _outside_marker(repo)
    (repo / ".git" / "x").mkdir()
    (repo / ".git" / "x" / "secret").symlink_to(marker)
    (repo / ".git" / "worktrees" / "wt" / "secret").symlink_to(marker)
    shutil.copy(marker, repo / ".git" / "secret")
    _symref(repo, place, f"ref: {target}\n")
    capfd.readouterr()
    _refused_without_content(repo, "ref_symref_target", place, caplog, capfd)


def test_a_chain_of_symbolic_refs_that_ends_outside_refs_is_refused(repo, caplog, capfd):
    _judged(repo)
    (repo / ".git" / "x").mkdir()
    (repo / ".git" / "x" / "secret").symlink_to(_outside_marker(repo))
    _symref(repo, "HEAD", "ref: refs/heads/a\n")
    _symref(repo, "refs/heads/a", "ref: x/secret\n")
    capfd.readouterr()
    _refused_without_content(repo, "ref_symref_target", "refs/heads/a", caplog, capfd,
                             command=("rev-parse", "HEAD"))


@pytest.mark.parametrize("content", [
    "ref:x/secret", "ref:\t \r\n x/secret \n\n", "ref: x/secret\0refs/heads/main", "ref:", "ref: refs/heads/main\0",
    "ref: x/secret" + " " * 5000, "ref: refs/heads/main" + " " * 5000 + "x",
])
def test_a_symbolic_ref_git_would_read_some_other_way_is_refused(repo, content):
    _judged(repo)
    _symref(repo, "refs/heads/odd", content)
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        safe(repo, "for-each-ref")
    assert refused.value.reason == "ref_symref_target"


@pytest.mark.parametrize("target", [
    "refs", "refs/", "refs/heads/", "/refs/heads/x", "refs//x", "refs/.x", "refs/heads/.x/y", "refs/heads/x.lock",
    "refs/heads/x.lock/y", "refs/heads/x.", "refs/heads/a..b", "refs/heads/a@{1}", "refs/heads/a\\b",
    "refs/heads/a b", "refs/heads/a~", "refs/heads/a^", "refs/heads/a:b", "refs/heads/a?", "refs/heads/a*",
    "refs/heads/a[", "refs/heads/a\x01", "refs/heads/a\x7f", "refs/heads/a\nb", "REFS/heads/x", "config", "head",
    "orig_head", "MERGE_MSG", "FOO-HEAD", "main-worktree/HEAD", "../HEAD", "/etc/hosts", "",
])
def test_a_target_that_is_no_ref_name_is_not_allowed(target):
    assert not ref_links._allowed_target(target)


@pytest.mark.parametrize("target", [
    "refs/heads/main", "refs/remotes/origin/main", "refs/heads/a.b-c/d@e{f}", "refs/heads/中文", "HEAD",
    "ORIG_HEAD", "FETCH_HEAD", "MERGE_HEAD", "AUTO_MERGE", "BISECT_EXPECTED_REV", "NOTES_MERGE_PARTIAL",
    "NOTES_MERGE_REF", "MERGE_AUTOSTASH",
])
def test_a_name_under_refs_or_a_root_ref_is_allowed(target):
    assert ref_links._allowed_target(target)


@pytest.mark.parametrize("place, target", [
    ("HEAD", "refs/heads/main"), ("refs/remotes/origin/HEAD", "refs/remotes/origin/main"),
    ("refs/heads/alias", "refs/heads/main"), ("worktrees/wt/HEAD", "refs/heads/main"),
    ("worktrees/wt/refs/bisect/alias", "refs/heads/main"), ("NOTES_MERGE_REF", "refs/notes/commits"),
    ("ORIG_HEAD", "HEAD"),
])
def test_the_ordinary_shapes_of_a_symbolic_ref_pass(repo, place, target):
    plain(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _symref(repo, place, f"ref: {target}\n")
    assert git_safe.check_repository(repo) is not None
    for command in (("for-each-ref",), ("rev-parse", "--verify", "-q", "refs/heads/main"), ("branch",)):
        assert safe(repo, *command).returncode == 0, command


def test_a_detached_head_and_a_worktree_git_added_pass(repo, tmp_path):
    safe(repo, "checkout", "-q", "--detach").check_returncode()
    safe(repo, "worktree", "add", "-q", "-b", "added", str(tmp_path / "added"), "HEAD").check_returncode()
    for directory in (repo, tmp_path / "added", repo.parent / "wt"):
        assert git_safe.check_repository(directory) is not None
        assert safe(directory, "commit", "-q", "--allow-empty", "-m", "c").returncode == 0, directory


def test_a_local_clone_with_hard_linked_objects_passes(repo, tmp_path):
    clone = tmp_path / "clone"
    plain(repo.parent, "clone", "-q", "--local", str(repo), str(clone))
    objects = [path for path in (clone / ".git" / "objects").rglob("*") if path.is_file()]
    assert any(path.stat().st_nlink > 1 for path in objects)  # positive control
    assert git_safe.check_repository(clone) is not None
    for command in (("log", "-1"), ("branch", "other"), ("commit", "-q", "--allow-empty", "-m", "c")):
        assert safe(clone, *command).returncode == 0, command


def _reftable(directory: Path) -> None:
    try:
        plain(directory.parent, "init", "-q", "--ref-format=reftable", "-b", "main", str(directory))
    except subprocess.CalledProcessError:
        pytest.skip("this git does not write reftable repositories (--ref-format=reftable)")
    plain(directory, "commit", "-q", "--allow-empty", "-m", directory.name)


def test_a_reftable_repository_and_its_worktree_pass(tmp_path):
    directory = tmp_path / "reftable"
    _reftable(directory)
    plain(directory, "worktree", "add", "-q", "-b", "other", str(tmp_path / "other"))
    assert (directory / ".git" / "HEAD").read_text() == "ref: refs/heads/.invalid\n"  # positive control: git's stub
    for place in (directory, tmp_path / "other"):
        assert git_safe.check_repository(place) is not None
        assert safe(place, "commit", "-q", "--allow-empty", "-m", "c").returncode == 0
        assert safe(place, "branch").returncode == 0
        for command in (("worktree", "list", "--porcelain"), ("log", "--all", "-1")):
            assert safe(place, *command).returncode == 0, command


@pytest.mark.parametrize("shape", ["directory-link", "table-link", "list-link", "table-hardlink"])
def test_another_worktrees_reftable_is_checked_before_a_command_that_reads_its_head(tmp_path, shape):
    directory, other = tmp_path / "repo", tmp_path / "other"
    _reftable(directory)
    _reftable(other)
    plain(directory, "worktree", "add", "-q", "--detach", str(tmp_path / "wt"), "HEAD")
    plain(other, "worktree", "add", "-q", "-b", "elsewhere-branch", str(tmp_path / "owt"), "HEAD")
    _judged(directory)
    place = directory / ".git" / "worktrees" / "wt" / "reftable"
    source = other / ".git" / "worktrees" / "owt" / "reftable"
    shutil.rmtree(place)
    if shape == "directory-link":
        place.symlink_to(source)
        refused_at = [""]
    else:
        place.mkdir()
        tables = sorted(path.name for path in source.iterdir() if path.name != "tables.list")
        assert tables  # control: there is a table besides the list
        shared = ["tables.list"] if shape == "list-link" else tables
        for path in source.iterdir():
            if path.name not in shared:
                shutil.copy(path, place / path.name)
            elif shape == "table-hardlink":
                os.link(path, place / path.name)
            else:
                (place / path.name).symlink_to(path)
        refused_at = [f"/{name}" for name in shared]
    # Positive control: git reads the other repository's worktree through it.
    assert "refs/heads/elsewhere-branch" in plain(directory, "worktree", "list", "--porcelain")
    assert safe(directory, "for-each-ref").returncode == 0  # control: not read for every command
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        safe(directory, "worktree", "list", "--porcelain")
    assert refused.value.reason == ("ref_hardlink" if shape == "table-hardlink" else "ref_symlink")
    assert refused.value.path in [f".git/worktrees/wt/reftable{name}" for name in refused_at]


def _two_reftables(tmp_path: Path) -> tuple[Path, Path]:
    """A reftable repository with a linked worktree ``wt``, and another one whose branch names must not show."""
    directory, other = tmp_path / "repo", tmp_path / "other"
    _reftable(directory)
    _reftable(other)
    plain(directory, "worktree", "add", "-q", "--detach", str(tmp_path / "wt"), "HEAD")
    plain(other, "worktree", "add", "-q", "-b", "elsewhere-branch", str(tmp_path / "owt"), "HEAD")
    plain(other, "branch", "elsewhere-shared")
    _judged(directory)
    return directory, other


def _list_refused(attempt, reason: str, place: str) -> None:
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        attempt()
    assert (refused.value.reason, refused.value.path) == (reason, place)
    assert "elsewhere" not in f"{refused.value}{vars(refused.value)}"


@pytest.mark.parametrize("shape", ["nested-link", "nested-hardlink", "parent-path"])
def test_a_linked_worktrees_table_list_may_not_lead_below_or_out_of_its_directory(tmp_path, shape):
    directory, other = _two_reftables(tmp_path)
    place = directory / ".git" / "worktrees" / "wt" / "reftable"
    source = other / ".git" / "worktrees" / "owt" / "reftable"
    tables = (source / "tables.list").read_text().split()
    assert tables
    prefix = "sub/"
    if shape == "parent-path":
        prefix = os.path.relpath(source, place) + "/"
        assert prefix.startswith("../") and not any(path.is_symlink() for path in place.iterdir())
    else:
        (place / "sub").mkdir()
        for name in tables:
            if shape == "nested-link":
                (place / "sub" / name).symlink_to(source / name)
            else:
                os.link(source / name, place / "sub" / name)
    (place / "tables.list").write_text("".join(f"{prefix}{name}\n" for name in tables))
    # Positive control: git reads the other repository's worktree through it.
    assert "refs/heads/elsewhere-branch" in plain(directory, "worktree", "list", "--porcelain")
    assert safe(directory, "for-each-ref").returncode == 0  # control: not read for every command
    refused_at = ".git/worktrees/wt/reftable/tables.list"
    _list_refused(lambda: safe(directory, "worktree", "list", "--porcelain"), "ref_unchecked", refused_at)
    # The full walk alone too: it also finds a link below the directory.
    found = ref_links.find(directory / ".git", ".git")
    assert found is not None and found.path.startswith(".git/worktrees/wt/reftable/")
    with pytest.raises(git_safe.RepositoryRefused):
        git_safe.check_repository(directory)


def test_the_main_table_list_may_not_lead_out_of_its_directory(tmp_path):
    directory, other = _two_reftables(tmp_path)
    place = directory / ".git" / "reftable"
    source = other / ".git" / "reftable"
    prefix = os.path.relpath(source, place)
    with open(place / "tables.list", "a") as handle:
        handle.writelines(f"{prefix}/{name}\n" for name in (source / "tables.list").read_text().split())
    # Positive control: git lists the other repository's branch as this one's.
    assert "refs/heads/elsewhere-shared" in plain(directory, "for-each-ref", "--format=%(refname)")
    refused_at = ".git/reftable/tables.list"
    for attempt in (lambda: safe(directory, "for-each-ref"), lambda: git_safe.check_repository(directory)):
        _list_refused(attempt, "ref_unchecked", refused_at)
    assert ref_links.find(directory / ".git", ".git") == ref_links.Finding(refused_at, ref_links.Kind.UNCHECKED)
    # The direct session's ref snapshot refuses instead of listing the other repository's branches.
    with pytest.raises(Exception) as unread:
        asyncio.run(task_manager_refs.snapshot(directory))
    assert refused_at in f"{unread.value}{vars(unread.value)}"
    assert "elsewhere" not in f"{unread.value}{vars(unread.value)}"


@pytest.mark.parametrize("line", ["", ".", "..", "sub/table.ref", "/table.ref", "table.ref/", "..\0x"])
def test_a_table_list_line_that_is_no_file_name_is_refused(tmp_path, line):
    directory = tmp_path / "repo"
    _reftable(directory)
    tables = directory / ".git" / "reftable" / "tables.list"
    tables.write_bytes(tables.read_bytes() + os.fsencode(line) + b"\n")
    assert ref_links.check(directory / ".git", ".git") == ref_links.Finding(
        ".git/reftable/tables.list", ref_links.Kind.UNCHECKED)


@pytest.mark.parametrize("shape", ["too-large", "directory", "fifo", "unreadable"])
def test_a_table_list_that_cannot_be_read_whole_is_refused(tmp_path, shape):
    directory = tmp_path / "repo"
    _reftable(directory)
    tables = directory / ".git" / "reftable" / "tables.list"
    if shape == "too-large":
        tables.write_text("t\n" * (ref_links._TABLE_LIST_LIMIT // 2 + 1))
    elif shape == "unreadable":
        if os.geteuid() == 0:
            pytest.skip("root reads every file")
        tables.chmod(0)
    else:
        tables.unlink()
        tables.mkdir() if shape == "directory" else os.mkfifo(tables)
    assert ref_links.check(directory / ".git", ".git") == ref_links.Finding(
        ".git/reftable/tables.list", ref_links.Kind.UNCHECKED)


def test_the_table_lists_git_writes_pass(tmp_path):
    directory = tmp_path / "repo"
    _reftable(directory)
    main = directory / ".git" / "reftable" / "tables.list"
    linked = directory / ".git" / "worktrees" / "wt" / "reftable" / "tables.list"

    def passes() -> None:
        assert ref_links.check(directory / ".git", ".git", worktree_heads=True) is None
        assert ref_links.find(directory / ".git", ".git") is None
        for command in (("for-each-ref",), ("worktree", "list", "--porcelain")):
            assert safe(directory, *command).returncode == 0, command

    passes()  # fresh
    plain(directory, "worktree", "add", "-q", "--detach", str(tmp_path / "wt"), "HEAD")
    passes()
    longest = 0
    for number in range(40):  # git compacts the stack as it grows
        safe(directory, "branch", f"b{number}").check_returncode()
        safe(tmp_path / "wt", "commit", "-q", "--allow-empty", "-m", str(number)).check_returncode()
        longest = max(longest, len(main.read_text().split()))
    assert longest > 1 and linked.read_text()
    passes()
    plain(directory, "pack-refs", "--all")
    assert len(main.read_text().split()) == 1  # control: compacted
    passes()
    # A list longer than a loose ref may be (no compaction) is still read whole.
    for number in range(120):
        subprocess.run(["git", "-C", str(directory), "update-ref", f"refs/heads/n{number}", "HEAD"], check=True,
                       env={**_ENV, "GIT_TEST_REFTABLE_AUTOCOMPACTION": "false"}, timeout=30)
    assert main.stat().st_size > ref_links._REF_LIMIT
    passes()


# --- What another worktree's ``commondir`` names ---

COMMONDIR = ".git/worktrees/wt/commondir"


def _commondir_repositories(tmp_path: Path, ref_format: str) -> tuple[Path, Path, str]:
    """A repository with a linked worktree ``wt`` on a branch, and another repository with a branch of that name:
    the two directories and the other branch's commit."""
    directory, other = tmp_path / "repo", tmp_path / "other"
    for place in (directory, other):
        if ref_format == "reftable":
            _reftable(place)
        else:
            plain(tmp_path, "init", "-q", "-b", "main", str(place))
            plain(place, "commit", "-q", "--allow-empty", "-m", place.name)
    plain(directory, "worktree", "add", "-q", "-b", "shared", str(tmp_path / "wt"))
    plain(other, "branch", "shared")
    _judged(directory)
    return directory, other, plain(other, "rev-parse", "shared")


def _commondir_refused(attempt, secret: str, reason: str = "ref_unchecked") -> None:
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        attempt()
    assert (refused.value.reason, refused.value.path) == (reason, COMMONDIR)
    assert secret not in f"{refused.value}{vars(refused.value)}"


@pytest.mark.parametrize("ref_format", ["files", "reftable"])
@pytest.mark.parametrize("spelling", ["absolute", "relative"])
def test_another_worktrees_commondir_may_not_name_another_repository(tmp_path, ref_format, spelling):
    directory, other, secret = _commondir_repositories(tmp_path, ref_format)
    commondir = directory / ".git" / "worktrees" / "wt" / "commondir"
    target = other / ".git"
    commondir.write_text(f"{target if spelling == 'absolute' else os.path.relpath(target, commondir.parent)}\n")
    assert secret in plain(directory, "worktree", "list", "--porcelain")  # positive control: git reads through it
    assert safe(directory, "for-each-ref").returncode == 0  # control: not read for every command
    for command in (("worktree", "list", "--porcelain", "-z"), ("log", "--all", "-1"), ("branch", "another")):
        git_safe._walked[str(directory / ".git")] = None  # the fixed check, not the walk after a refusal
        _commondir_refused(lambda: safe(directory, *command), secret)
    assert ref_links.check(directory / ".git", ".git", worktree_heads=True) == ref_links.Finding(
        COMMONDIR, ref_links.Kind.UNCHECKED)
    assert ref_links.find(directory / ".git", ".git") == ref_links.Finding(COMMONDIR, ref_links.Kind.UNCHECKED)
    _commondir_refused(lambda: git_safe.check_repository(directory), secret)
    _commondir_refused(lambda: safe(directory, "rev-parse", "HEAD"), secret)  # walked in full after a refusal


@pytest.mark.parametrize("ref_format", ["files", "reftable"])
def test_a_reported_file_is_not_looked_for_through_another_repositorys_refs(tmp_path, ref_format):
    directory, other, secret = _commondir_repositories(tmp_path, ref_format)
    (tmp_path / "wt" / "made.txt").write_text("x\n")
    before = reported_files.check(["made.txt"], [], work_dir=directory, since=None)
    own = plain(directory, "rev-parse", "shared")
    assert [(item.evidence, item.commit) for item in before.files] == [(reported_files.Evidence.IN_WORKTREE, own)]
    (directory / ".git" / "worktrees" / "wt" / "commondir").write_text(f"{other / '.git'}\n")
    assert secret in plain(directory, "worktree", "list", "--porcelain")  # positive control
    for walked in (True, False):  # the fixed check, and a repository still to be walked
        if walked:
            git_safe._walked[str(directory / ".git")] = None
        else:
            git_safe._walked.clear()
        found = reported_files.check(["made.txt"], [], work_dir=directory, since=None)
        assert [(item.evidence, item.commit) for item in found.files] == [(reported_files.Evidence.MISSING, "")]
        assert secret not in repr(found)


@pytest.mark.parametrize("ref_format", ["files", "reftable"])
@pytest.mark.parametrize("content", ["../..\n", "../..", "../..\r\n\n", "../../\n", "{common}\n"])
def test_a_commondir_that_names_this_repository_passes(tmp_path, ref_format, content):
    directory, _, _ = _commondir_repositories(tmp_path, ref_format)
    commondir = directory / ".git" / "worktrees" / "wt" / "commondir"
    assert commondir.read_text() == "../..\n"  # control: what git writes
    commondir.write_bytes(content.replace("{common}", str((directory / ".git").resolve())).encode())
    own = plain(directory, "rev-parse", "shared")
    assert ref_links.find(directory / ".git", ".git") is None
    assert git_safe.check_repository(directory) is not None
    listed = safe(directory, "worktree", "list", "--porcelain")
    assert listed.returncode == 0 and f"HEAD {own}\nbranch refs/heads/shared" in listed.stdout
    assert safe(directory, "branch", "another").returncode == 0
    assert safe(tmp_path / "wt", "worktree", "list").returncode == 0


@pytest.mark.parametrize("shape", ["blank-line", "no-such-place", "other-directory", "own-entry", "nul",
                                   "too-large", "too-long-a-name", "through-a-link", "directory", "fifo",
                                   "unreadable"])
def test_a_commondir_that_does_not_name_this_repository_is_refused(tmp_path, shape):
    directory, _, secret = _commondir_repositories(tmp_path, "files")
    commondir = directory / ".git" / "worktrees" / "wt" / "commondir"
    contents = {"blank-line": b"\n", "no-such-place": b"../../nowhere\n", "other-directory": b"../../refs\n",
                "own-entry": b".\n", "nul": b"../..\0elsewhere\n",
                "too-large": b"../.." + b"\n" * ref_links._REF_LIMIT,  # names this repository, but is not read whole
                "too-long-a-name": b"x" * 2000 + b"\n"}
    if shape in contents:
        commondir.write_bytes(contents[shape])
    elif shape == "through-a-link":  # it leads here now; what a link leads to is not for the check to rely on
        (tmp_path / "alias").symlink_to(directory / ".git")
        commondir.write_text(f"{tmp_path / 'alias'}\n")
    elif shape == "unreadable":
        if os.geteuid() == 0:
            pytest.skip("root reads every file")
        commondir.chmod(0)
    else:
        commondir.unlink()
        commondir.mkdir() if shape == "directory" else os.mkfifo(commondir)
    _commondir_refused(lambda: safe(directory, "worktree", "list", "--porcelain"), secret)
    git_safe._walked.clear()
    _commondir_refused(lambda: git_safe.check_repository(directory), secret)
    assert ref_links.find(directory / ".git", ".git") == ref_links.Finding(COMMONDIR, ref_links.Kind.UNCHECKED)


def test_a_moved_repository_with_a_stale_absolute_commondir_is_refused(tmp_path):
    directory, _, secret = _commondir_repositories(tmp_path, "files")
    commondir = directory / ".git" / "worktrees" / "wt" / "commondir"
    commondir.write_text(f"{(directory / '.git').resolve()}\n")
    moved = tmp_path / "moved"
    directory.rename(moved)
    with pytest.raises(subprocess.CalledProcessError):  # control: git cannot list the worktrees either
        plain(moved, "worktree", "list", "--porcelain")
    _commondir_refused(lambda: git_safe.check_repository(moved), secret)


def test_the_commondir_of_a_submodules_worktree_names_the_submodules_repository(repo, tmp_path):
    plain(repo / "module", "worktree", "add", "-q", "--detach", str(tmp_path / "mwt"), "HEAD")
    assert git_safe.check_repository(repo) is not None
    commondir = repo / ".git" / "modules" / "module" / "worktrees" / "mwt" / "commondir"
    commondir.write_text(f"{repo / '.git'}\n")  # the superproject is another repository to the submodule
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        git_safe.check_repository(repo)
    assert (refused.value.reason, refused.value.path) == (
        "ref_unchecked", ".git/modules/module/worktrees/mwt/commondir")


# --- What git leaves behind for a moment while it writes ---


def _accepted(directory: Path) -> None:
    """Both looks, the check before a command that reads other worktrees and the full walk, refuse nothing."""
    assert ref_links.check(directory / ".git", ".git", worktree_heads=True) is None
    assert ref_links.check(directory / ".git", ".git", worktree_heads=True, log_tree=True) is None
    assert ref_links.find(directory / ".git", ".git") is None
    git_safe._walked[str(directory / ".git")] = None
    git_safe.check_repository(directory, args=("worktree", "list"))
    git_safe.check_repository(directory)


@pytest.mark.parametrize("ref_format", ["files", "reftable"])
@pytest.mark.parametrize("state", ["no-commondir", "empty-commondir", "directory-only", "no-files-yet"])
def test_a_worktree_entry_being_added_or_removed_is_accepted(tmp_path, ref_format, state):
    directory, _, _ = _commondir_repositories(tmp_path, ref_format)
    entry = directory / ".git" / "worktrees" / "wt"
    if state == "no-commondir":
        (entry / "commondir").unlink()
        listed = plain(directory, "worktree", "list", "--porcelain")  # control: git still lists the worktrees
        assert str(tmp_path / "wt") in listed
    elif state == "empty-commondir":
        (entry / "commondir").write_bytes(b"")
        with pytest.raises(subprocess.CalledProcessError):  # control: git reads nothing through it and fails
            plain(directory, "worktree", "list", "--porcelain")
    else:
        shutil.rmtree(entry)
        entry.mkdir()
        if state == "no-files-yet":
            (entry / "locked").write_text("initializing\n")
            (entry / "gitdir").write_text(f"{tmp_path / 'wt' / '.git'}\n")
    _accepted(directory)


def _entry_without_commondir(tmp_path: Path, ref_format: str = "files") -> tuple[Path, Path]:
    directory, _, _ = _commondir_repositories(tmp_path, ref_format)
    entry = directory / ".git" / "worktrees" / "wt"
    (entry / "commondir").unlink()
    return directory, entry


@pytest.mark.parametrize("place, reason", [
    ("packed-refs", "ref_symlink"), ("refs/heads/x", "ref_symlink"), ("refs/remotes/o/x", "ref_symlink"),
    ("packed-refs", "ref_hardlink"), ("refs/heads/x", "ref_hardlink"), ("refs/heads/x", "ref_symref_target"),
])
def test_an_entry_without_commondir_is_checked_as_the_common_directory(tmp_path, place, reason):
    directory, entry = _entry_without_commondir(tmp_path)
    _accepted(directory)  # control: clean, it passes
    planted = entry / place
    if reason == "ref_symlink":
        link(planted, tmp_path / "outside")
    else:
        planted.parent.mkdir(parents=True, exist_ok=True)
        if reason == "ref_hardlink":
            os.link(_outside_marker(directory), planted)
        else:
            planted.write_text("ref: refs/tags/v1\n")
    refused_at = f".git/worktrees/wt/{place}"
    found = ref_links.check(directory / ".git", ".git", worktree_heads=True)
    assert found == ref_links.Finding(refused_at, ref_links.Kind(reason))
    git_safe._walked[str(directory / ".git")] = None  # the fixed check
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        safe(directory, "worktree", "list", "--porcelain")
    assert (refused.value.reason, refused.value.path) == (reason, refused_at)
    assert ref_links.find(directory / ".git", ".git") is not None


@pytest.mark.parametrize("shape", ["nested-table", "linked-table", "linked-reftable"])
def test_an_entry_without_commondir_has_its_reftable_checked(tmp_path, shape):
    directory, entry = _entry_without_commondir(tmp_path, "reftable")
    _accepted(directory)
    tables = entry / "reftable"
    if shape == "nested-table":
        (tables / "tables.list").write_text("../escape.ref\n")
        expected = ref_links.Finding(".git/worktrees/wt/reftable/tables.list", ref_links.Kind.UNCHECKED)
    elif shape == "linked-table":
        link(tables / "tables.list", tmp_path / "outside")
        expected = ref_links.Finding(".git/worktrees/wt/reftable/tables.list", ref_links.Kind.SYMLINK)
    else:
        link(tables, tmp_path / "outside")
        expected = ref_links.Finding(".git/worktrees/wt/reftable", ref_links.Kind.SYMLINK)
    assert ref_links.check(directory / ".git", ".git", worktree_heads=True) == expected


def test_an_entry_that_names_this_repository_may_lose_its_directory_while_it_is_read(tmp_path, monkeypatch):
    directory, _, _ = _commondir_repositories(tmp_path, "files")
    entry = directory / ".git" / "worktrees" / "wt"
    real = ref_links._read

    def removed_after_reading(name, parent, path, *args, **kwargs):
        data = real(name, parent, path, *args, **kwargs)
        if name == "commondir" and entry.exists():
            shutil.rmtree(entry)
        return data

    monkeypatch.setattr(ref_links, "_read", removed_after_reading)
    for look in (lambda: ref_links.check(directory / ".git", ".git", worktree_heads=True),
                 lambda: ref_links.find(directory / ".git", ".git")):
        assert look() is None and not entry.exists()
        plain(directory, "worktree", "add", "-q", "-f", str(tmp_path / f"again{len(list(tmp_path.iterdir()))}"),
              "shared")
        added = next((directory / ".git" / "worktrees").iterdir())
        added.rename(entry)


@pytest.mark.parametrize("becomes", ["a-file", "nothing"])
@pytest.mark.parametrize("look", ["check", "find"])
def test_a_ref_directory_replaced_while_it_is_walked_is_accepted(tmp_path, monkeypatch, becomes, look):
    """``refs/heads/a/b`` deleted and ``refs/heads/a`` made a branch, between the listing and the open."""
    directory = tmp_path / "repo"
    plain(tmp_path, "init", "-q", "-b", "main", str(directory))
    plain(directory, "commit", "-q", "--allow-empty", "-m", "a")
    plain(directory, "branch", "a/b")
    real = ref_links._enter
    done = []

    def replaced_first(name, parent, path):
        if name == "a" and path.endswith("refs/heads/a") and not done:
            done.append(path)
            plain(directory, "update-ref", "-d", "refs/heads/a/b")
            if becomes == "a-file":
                plain(directory, "branch", "a")
        return real(name, parent, path)

    monkeypatch.setattr(ref_links, "_enter", replaced_first)
    assert getattr(ref_links, look)(directory / ".git", ".git") is None and done


@pytest.mark.parametrize("look", ["check", "find"])
def test_a_file_replaced_by_a_ref_directory_before_it_is_opened_is_walked(tmp_path, monkeypatch, look):
    """The other direction: what the one open finds is what is judged, here a directory with a link in it."""
    directory = tmp_path / "repo"
    plain(tmp_path, "init", "-q", "-b", "main", str(directory))
    plain(directory, "commit", "-q", "--allow-empty", "-m", "a")
    target = directory / ".git" / "refs" / "heads" / "a"
    target.mkdir()
    real = ref_links.safe_read._open
    opened = []

    def was_a_file(name, flags, parent=None):
        if name == "a" and not opened:
            opened.append(name)
            target.rmdir()
            target.write_text("0" * 40 + "\n")
            descriptor = real(name, flags, parent)  # opened while it is a file
            target.unlink()
            target.mkdir()
            return descriptor
        return real(name, flags, parent)

    monkeypatch.setattr(ref_links.safe_read, "_open", was_a_file)
    assert getattr(ref_links, look)(directory / ".git", ".git") is None and opened


def test_a_directory_removed_after_it_is_opened_holds_nothing(tmp_path, monkeypatch):
    directory = tmp_path / "repo"
    plain(tmp_path, "init", "-q", "-b", "main", str(directory))
    plain(directory, "commit", "-q", "--allow-empty", "-m", "a")
    (directory / ".git" / "refs" / "heads" / "gone").mkdir()
    real = ref_links.os.scandir
    seen = []

    def removed(target):
        try:
            (directory / ".git" / "refs" / "heads" / "gone").rmdir()
        except FileNotFoundError:
            pass
        else:
            seen.append(target)
            raise FileNotFoundError  # how some systems list a removed directory; others list it as empty
        return real(target)

    monkeypatch.setattr(ref_links.os, "scandir", removed)
    assert ref_links.find(directory / ".git", ".git") is None and seen


def test_a_reflog_directory_that_became_a_file_names_no_reflog(tmp_path, monkeypatch):
    directory = tmp_path / "repo"
    plain(tmp_path, "init", "-q", "-b", "main", str(directory))
    plain(directory, "commit", "-q", "--allow-empty", "-m", "a")
    plain(directory, "branch", "a/b")
    logs = directory / ".git" / "logs" / "refs" / "heads"
    real = ref_links.os.stat
    seen = []

    def replaced_after(path, *args, **kwargs):
        found = real(path, *args, **kwargs)
        if path == "refs/heads/a" and not seen:  # the directory was seen; now it is the file of branch ``a``
            seen.append(path)
            shutil.rmtree(logs / "a")
            (logs / "a").write_text("")
        return found

    monkeypatch.setattr(ref_links.os, "stat", replaced_after)
    assert ref_links.check(directory / ".git", ".git", reflogs=("refs/heads/a/b",)) is None and seen


def test_a_table_list_that_appears_after_the_open_failed_is_accepted(tmp_path, monkeypatch):
    directory = tmp_path / "repo"
    _reftable(directory)
    tables = directory / ".git" / "reftable" / "tables.list"
    content = tables.read_bytes()
    real = ref_links._read
    seen = []

    def absent_then_written(name, parent, path, *args, **kwargs):
        if name != "tables.list" or seen:
            return real(name, parent, path, *args, **kwargs)
        tables.unlink()
        data = real(name, parent, path, *args, **kwargs)
        tables.write_bytes(content)
        seen.append(path)
        return data

    monkeypatch.setattr(ref_links, "_read", absent_then_written)
    assert ref_links.check(directory / ".git", ".git") is None and seen


@pytest.mark.parametrize("state", ["empty-lock", "written-lock", "packed-refs-lock", "loose-ref-packed-away",
                                   "empty-head"])
def test_the_lock_files_and_gaps_of_a_ref_update_are_accepted(tmp_path, state):
    directory = tmp_path / "repo"
    plain(tmp_path, "init", "-q", "-b", "main", str(directory))
    plain(directory, "commit", "-q", "--allow-empty", "-m", "a")
    plain(directory, "worktree", "add", "-q", "--detach", str(tmp_path / "wt"), "HEAD")
    git_dir = directory / ".git"
    (git_dir / "refs" / "remotes" / "origin").mkdir(parents=True)
    if state == "empty-lock":
        for place in ("refs/remotes/origin/HEAD.lock", "refs/heads/main.lock", "HEAD.lock"):
            (git_dir / place).write_bytes(b"")
    elif state == "written-lock":
        (git_dir / "refs" / "remotes" / "origin" / "HEAD.lock").write_text("ref: refs/remotes/origin/main\n")
    elif state == "packed-refs-lock":
        (git_dir / "packed-refs.lock").write_text("# pack-refs with: peeled fully-peeled sorted \n")
        (git_dir / "packed-refs.new").write_bytes(b"")
    elif state == "loose-ref-packed-away":
        plain(directory, "pack-refs", "--all", "--prune")
        assert not (git_dir / "refs" / "heads" / "main").exists()
    else:
        (git_dir / "worktrees" / "wt" / "HEAD").write_bytes(b"")
    _accepted(directory)


@pytest.mark.parametrize("cause, says", [("commondir", "does not name the git directory that holds"),
                                         ("table_list", "not a reftable table list")])
def test_a_refusal_says_which_place_does_not_conform_and_why(tmp_path, cause, says):
    directory, other, _ = _commondir_repositories(tmp_path, "reftable")
    if cause == "commondir":
        place = ".git/worktrees/wt/commondir"
        (directory / place).write_text(f"{other / '.git'}\n")
    else:
        place = ".git/worktrees/wt/reftable/tables.list"
        (directory / place).write_text("sub/x.ref\n")
    other_word = "commondir" if cause == "table_list" else "table list"
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        git_safe.check_repository(directory)
    messages = [str(refused.value), asyncio.run(worker._git_dir_refusal(directory))]
    assert (refused.value.path, refused.value.cause) == (place, cause)
    for message in messages:
        assert place in message and says in message and other_word not in message.replace(place, ""), message
    turn = asyncio.run(task_manager_refs._refuse_ref_storage(
        "task", refused.value, phase="turn", after_turn=False, message_id=None))
    why = task_manager_refs._UNCHECKED_TEXT[refused.value.cause][0]
    assert place in str(turn) and why in str(turn)


def _hard_link(repo: Path, place: str) -> None:
    path = repo / ".git" / place
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    os.link(_outside_marker(repo), path)


@pytest.mark.parametrize("place", [
    "packed-refs", "worktrees/wt/HEAD", "worktrees/wt/gitdir",
    "worktrees/wt/commondir", "logs/HEAD", "HEAD", "ORIG_HEAD", "config", "info/exclude",
])
def test_a_hard_link_where_git_reads_refs_or_its_own_files_is_refused(repo, place, caplog, capfd):
    _judged(repo)
    _hard_link(repo, place)
    capfd.readouterr()
    _refused_without_content(repo, "ref_hardlink", place, caplog, capfd)


@pytest.mark.parametrize("place", ["logs/refs/heads/sub/deep/x", "worktrees/wt/ORIG_HEAD",
                                   "worktrees/wt/refs/bisect/bad"])
def test_a_hard_link_deeper_is_refused_by_the_full_walk(repo, place):
    _hard_link(repo, place)
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        git_safe.check_repository(repo)
    assert (refused.value.reason, refused.value.path) == ("ref_hardlink", f".git/{place}")


def test_a_command_that_writes_a_reflog_refuses_it_hard_linked(repo):
    _judged(repo)
    _hard_link(repo, "logs/refs/heads/sub/deep/x")
    before = (repo.parent / "marker").read_text()
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        safe(repo, "update-ref", "refs/heads/sub/deep/x", "HEAD")
    assert refused.value.reason == "ref_hardlink" and (repo.parent / "marker").read_text() == before


@pytest.mark.parametrize("command", [
    ("checkout", "-q", "leaf"), ("switch", "-q", "leaf"), ("branch",), ("worktree", "list"),
    ("log", "--all", "-1"), ("rev-parse", "worktrees/wt/HEAD"),
])
@pytest.mark.parametrize("place, target", [("worktrees/wt/HEAD", "x/secret")])
def test_another_worktrees_head_is_read_before_a_command_that_reads_it(repo, command, place, target):
    _judged(repo)
    _symref(repo, place, f"ref: {target}\n")
    assert safe(repo, "for-each-ref").returncode == 0  # control: not read for every command
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        safe(repo, *command)
    assert (refused.value.reason, refused.value.path) == ("ref_symref_target", f".git/{place}")


@pytest.mark.parametrize("place", ["worktrees/wt/HEAD", "worktrees/wt/ORIG_HEAD", "worktrees/wt/refs/bisect/bad",
                                   "modules/module/ORIG_HEAD", "modules/module/refs/heads/odd"])
def test_the_full_walk_reads_every_worktree_and_submodule_for_targets(repo, place):
    _symref(repo, place, "ref: x/secret\n")
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        git_safe.check_repository(repo)
    assert (refused.value.reason, refused.value.path) == ("ref_symref_target", f".git/{place}")


def test_a_linked_worktrees_own_head_is_checked_before_every_command_in_it(repo):
    tree = repo.parent / "wt"
    _judged(tree)
    _symref(repo, "worktrees/wt/HEAD", "ref: x/secret\n")
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        safe(tree, "status")
    assert refused.value.reason == "ref_symref_target"


# --- ``HEAD`` and the branches it can go through name a branch ---

# What git would resolve inside the git directory of the worktree whose ``HEAD`` names it.
PER_WORKTREE_TARGETS = ["FOO_HEAD", "refs/worktree/x", "refs/bisect/bad", "refs/rewritten/x"]


def _linked_in_wt(repo: Path, target: str) -> str:
    """Link ``target`` inside the linked worktree's git directory to an outside file holding a commit id of its own."""
    other = plain(repo, "commit-tree", "-m", "other", "HEAD^{tree}")
    marker = repo.parent / "marker"
    marker.write_text(f"{other}\n")
    path = repo / ".git" / "worktrees" / "wt" / target
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(marker)
    return other


def _head_refused(repo: Path, args: tuple[str, ...], place: str) -> None:
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        safe(repo, *args)
    assert (refused.value.reason, refused.value.path) == ("ref_symref_target", f".git/{place}")
    with pytest.raises(git_safe.RepositoryRefused):
        git_safe.check_repository(repo)  # the full walk may name the link behind it first


@pytest.mark.parametrize("target", PER_WORKTREE_TARGETS)
def test_another_worktrees_head_may_not_name_a_ref_of_its_own_git_directory(repo, target):
    _judged(repo)
    other = _linked_in_wt(repo, target)
    _symref(repo, "worktrees/wt/HEAD", f"ref: {target}\n")
    assert other in plain(repo, "worktree", "list", "--porcelain")  # positive control: git reads through the link
    _head_refused(repo, ("worktree", "list", "--porcelain"), "worktrees/wt/HEAD")


@pytest.mark.parametrize("target", PER_WORKTREE_TARGETS)
def test_a_branch_may_not_lead_to_a_ref_of_a_worktrees_own_git_directory(repo, target):
    _judged(repo)
    other = _linked_in_wt(repo, target)
    _symref(repo, "refs/heads/sub/deep/hop", f"ref: {target}\n")
    _symref(repo, "worktrees/wt/HEAD", "ref: refs/heads/sub/deep/hop\n")
    assert other in plain(repo, "worktree", "list", "--porcelain")  # positive control
    _head_refused(repo, ("worktree", "list", "--porcelain"), "refs/heads/sub/deep/hop")


@pytest.mark.parametrize("place, target", [
    *((place, target) for place in ("HEAD", "worktrees/wt/HEAD", "modules/module/HEAD")
      for target in ("refs/tags/packed", "refs/remotes/origin/main", "ORIG_HEAD", "HEAD")),
    ("refs/heads/alias", "ORIG_HEAD"), ("refs/heads/alias", "HEAD"),  # under refs/ it only warns (``WARNED``)
])
def test_a_head_or_a_branch_that_names_no_branch_is_refused(repo, place, target):
    _symref(repo, place, f"ref: {target}\n")
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        git_safe.check_repository(repo)
    assert (refused.value.reason, refused.value.path) == ("ref_symref_target", f".git/{place}")
    assert "refs/heads/" in str(refused.value)


@pytest.mark.parametrize("target", ["refs/heads/main", "refs/heads/leaf", "refs/heads/unborn"])
def test_another_worktrees_head_on_a_branch_is_accepted(repo, target):
    _judged(repo)
    _symref(repo, "worktrees/wt/HEAD", f"ref: {target}\n")
    assert f"branch {target}" in safe(repo, "worktree", "list", "--porcelain").stdout
    assert git_safe.check_repository(repo) is not None


# --- Arguments that name another worktree's ref ---


@pytest.mark.parametrize("place, revision", [
    ("worktrees/wt/ORIG_HEAD", "worktrees/wt/ORIG_HEAD"),
    ("worktrees/wt/refs/bisect/bad", "worktrees/wt/refs/bisect/bad"),
    ("worktrees/wt/ORIG_HEAD", "main..worktrees/wt/ORIG_HEAD"),
    ("worktrees/wt/ORIG_HEAD", "Worktrees/wt/ORIG_HEAD"),  # the same file where names ignore case
    ("worktrees/wt/ORIG_HEAD", "main..WORKTREES/wt/ORIG_HEAD"),
])
def test_a_command_given_another_worktrees_ref_walks_everything(repo, place, revision):
    _judged(repo)
    _arm(repo, place)
    assert safe(repo, "for-each-ref").returncode == 0  # control: the check before a command does not go there
    _command_refused(repo, ("rev-parse", "--verify", "-q", revision), place)


def test_an_absolute_path_that_holds_worktrees_is_no_ref(repo, tmp_path):
    _judged(repo)
    _arm(repo, "worktrees/wt/ORIG_HEAD")  # a full walk would refuse
    added = tmp_path / "worktrees" / "added"
    safe(repo, "worktree", "add", "-q", "--detach", str(added), "HEAD").check_returncode()
    assert added.is_dir()


# --- What this process remembers about full walks, under concurrency ---


def test_a_walk_that_overlapped_a_refusal_does_not_mark_the_repository_walked(repo, monkeypatch):
    real_find = ref_links.find
    passed, go = threading.Event(), threading.Event()

    def slow_find(place, label, **kwargs):
        result = real_find(place, label, **kwargs)
        if threading.current_thread().name == "slow":
            passed.set()
            go.wait(20)
        return result

    monkeypatch.setattr(ref_links, "find", slow_find)
    outcome = []
    thread = threading.Thread(target=lambda: outcome.append(git_safe.check_repository(repo)), name="slow")
    thread.start()
    try:
        assert passed.wait(20)
        _arm(repo, "logs/refs/heads/main")  # placed after the slow walk went past it
        with pytest.raises(git_safe.RepositoryRefused):
            git_safe.check_repository(repo)
    finally:
        go.set()
        thread.join(20)
    assert len(outcome) == 1  # the overlapping walk itself passed
    _command_refused(repo, ("for-each-ref",), "logs/refs/heads/main")


def _found(number: int) -> git_safe.Inspection:
    directory = f"/nonexistent/looper-{number}"
    return git_safe.Inspection(git_dir=directory, common=directory)


def _refusing_odd_numbers(monkeypatch) -> None:
    def check(place, label, **_):
        return ref_links.Finding(".git/x", ref_links.Kind.SYMLINK) if int(place.rsplit("-", 1)[1]) % 2 else None

    monkeypatch.setattr(ref_links, "check", check)
    monkeypatch.setattr(ref_links, "find", lambda place, label, **_: None)


def test_every_change_of_the_walked_repositories_is_made_under_the_lock(monkeypatch):
    unlocked: list[str] = []

    class Watched(dict):
        def _seen(self, name):
            if not git_safe._memo_lock.locked():
                unlocked.append(name)

        def __setitem__(self, key, value):
            self._seen("set")
            super().__setitem__(key, value)

        def pop(self, *args):
            self._seen("pop")
            return super().pop(*args)

    walked = Watched()
    monkeypatch.setattr(git_safe, "_walked", walked)
    monkeypatch.setattr(git_safe, "MEMO_LIMIT", 2)
    _refusing_odd_numbers(monkeypatch)
    for number in (0, 2, 4):  # the third evicts
        git_safe._refuse_ref_links("d", _found(number), None)
    with pytest.raises(git_safe.RepositoryRefused):
        git_safe._refuse_ref_links("d", _found(1), None)
    assert list(walked) == [_found(2).common, _found(4).common] and unlocked == []


def test_more_repositories_than_are_remembered_can_be_judged_at_once(monkeypatch):
    _refusing_odd_numbers(monkeypatch)
    failures: list[BaseException] = []

    def judge(start: int) -> None:
        for number in range(start, start + 3 * git_safe.MEMO_LIMIT):
            try:
                git_safe._refuse_ref_links("d", _found(number), None)
            except git_safe.RepositoryRefused:
                pass
            except BaseException as exc:  # reported by the test body
                failures.append(exc)
                return

    threads = [threading.Thread(target=judge, args=(start * 7,)) for start in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert failures == [] and not any(thread.is_alive() for thread in threads)
    assert 0 < len(git_safe._walked) <= git_safe.MEMO_LIMIT
