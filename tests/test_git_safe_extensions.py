"""``git_safe`` refuses a repository format extension (``extensions.*``) that is not on its accepted list."""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from looper.agents import git_safe, task_manager_refs
from looper.agents.tiers import worker
from tests.test_git_safe_ref_links import _isolated, _two_reftables, plain, repo, safe  # noqa: F401  (fixtures)

REASON = "repository_extension"
SECRET = "VALUE_5e1f"


def _append(config: Path, body: str) -> None:
    with open(config, "a") as handle:
        handle.write(body)


def _opens(directory: Path) -> bool:
    """Whether the installed git opens the repository at all (it refuses extensions it cannot serve itself)."""
    return subprocess.run(["git", "-C", str(directory), "rev-parse", "--git-dir"], capture_output=True, timeout=30,
                          env={"PATH": os.environ["PATH"], "GIT_CONFIG_GLOBAL": os.devnull,
                               "GIT_CONFIG_NOSYSTEM": "1"}).returncode == 0


def _answer(*entries: tuple[str, str, str | None]) -> str:
    """The config probe's output for ``(scope, key, value)`` entries; a None value is a key written without one."""
    return "".join(f"{scope}\0file:config\0{key}{'' if value is None else chr(10) + value}\0"
                   for scope, key, value in entries)


@pytest.mark.parametrize("key, value", [
    ("refstorage", "files"), ("refstorage", "reftable"), ("objectformat", "sha1"), ("objectformat", "sha256"),
    ("worktreeconfig", "true"), ("worktreeconfig", "false"), ("worktreeconfig", "Yes"), ("worktreeconfig", None),
    ("preciousobjects", "true"), ("preciousobjects", ""), ("relativeworktrees", "true"),
    ("relativeworktrees", "0"), ("partialclone", "origin"), ("partialclone", "up-stream_2.x"),
])
def test_an_accepted_extension_and_value_pass(key, value):
    git_safe._refuse_extensions("d", _answer(("local", f"extensions.{key}", value)))


@pytest.mark.parametrize("key, value", [
    ("refstorage", f"files:///{SECRET}"), ("refstorage", f"reftable://../{SECRET}"), ("refstorage", "files://"),
    ("refstorage", "Files"), ("refstorage", "reftable "), ("refstorage", "files\n"), ("refstorage", ""),
    ("refstorage", None), ("refstorage", SECRET),
    ("objectformat", f"sha256:{SECRET}"), ("objectformat", ""), ("objectformat", None),
    ("worktreeconfig", SECRET), ("preciousobjects", SECRET), ("relativeworktrees", SECRET),
    ("partialclone", f"/{SECRET}"), ("partialclone", f"../{SECRET}"), ("partialclone", f"https://{SECRET}"),
    ("partialclone", f"host:{SECRET}"), ("partialclone", ".."), ("partialclone", f"-{SECRET}"),
    ("partialclone", ""), ("partialclone", None),
    ("noop", "true"), ("noop-v1", "true"), ("compatobjectformat", "sha256"), ("submodulepathconfig", "true"),
    ("futurething", SECRET), ("some.futurething", SECRET), ("refstorage.sub", "files"),
])
def test_anything_else_is_refused_without_saying_the_value(key, value):
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        git_safe._refuse_extensions("d", _answer(("local", f"extensions.{key}", value)))
    assert (refused.value.reason, refused.value.path) == (REASON, f"extensions.{key}")
    assert SECRET not in f"{refused.value}{vars(refused.value)}"


@pytest.mark.parametrize("scope", ["local", "worktree"])
def test_every_entry_of_the_repository_is_judged_not_only_the_last(scope):
    entries = ((scope, "extensions.refstorage", f"files:///{SECRET}"), ("local", "extensions.refstorage", "files"))
    with pytest.raises(git_safe.RepositoryRefused):
        git_safe._refuse_extensions("d", _answer(*entries))


def test_the_operators_own_configuration_and_other_keys_are_not_judged():
    git_safe._refuse_extensions("d", _answer(
        ("global", "extensions.futurething", "x"), ("system", "extensions.futurething", "x"),
        ("command", "extensions.futurething", "x"), ("local", "filter.x.clean", "y")))


def test_the_name_of_a_refused_key_is_printable_and_bounded():
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        git_safe._refuse_extensions("d", _answer(("local", "extensions.a‮b" + "k" * 900 + ".x", "1")))
    assert "‮" not in str(refused.value) and len(refused.value.path) <= 200


# --- With real git ---

# A repository of format 0, as ``git init`` makes it: git ignores an extension it does not know.
_UNKNOWN = f"[extensions]\n\tfutureThing = {SECRET}\n"


def _refused(attempt, key: str = "extensions.futurething") -> None:
    with pytest.raises(git_safe.RepositoryRefused) as refused:
        attempt()
    assert (refused.value.reason, refused.value.path) == (REASON, key)
    assert SECRET not in f"{refused.value}{vars(refused.value)}"


@pytest.mark.parametrize("source", ["config", "config.worktree", "include"])
def test_run_spawn_and_the_full_check_refuse_it_from_every_repository_file(repo, source):
    assert safe(repo, "for-each-ref").returncode == 0  # the accepted answer is remembered first
    config = repo / ".git" / "config"
    if source == "config":
        _append(config, _UNKNOWN)
    elif source == "config.worktree":
        plain(repo, "config", "extensions.worktreeConfig", "true")
        (repo / ".git" / "config.worktree").write_text(_UNKNOWN)
    else:
        (repo / ".git" / "more").write_text(_UNKNOWN)
        _append(config, "[include]\n\tpath = more\n")
    assert _opens(repo)  # positive control: git itself goes on
    _refused(lambda: safe(repo, "for-each-ref"))
    _refused(lambda: git_safe.check_repository(repo))
    _refused(lambda: asyncio.run(git_safe.spawn(repo, "for-each-ref")))
    with git_safe.cached():
        _refused(lambda: safe(repo, "for-each-ref"))


@pytest.mark.parametrize("where", ["wt", "module"])
def test_a_linked_worktree_and_a_checked_out_submodule_are_judged_too(repo, where):
    config = repo / ".git" / ("config" if where == "wt" else "modules/module/config")
    _append(config, _UNKNOWN)
    directory = repo.parent / "wt" if where == "wt" else repo
    assert _opens(directory)
    _refused(lambda: safe(directory, "for-each-ref"))


def test_the_operators_global_configuration_is_not_refused(repo, tmp_path, monkeypatch):
    mine = tmp_path / "gitconfig"
    mine.write_text(_UNKNOWN)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(mine))
    assert safe(repo, "for-each-ref").returncode == 0


@pytest.mark.parametrize("options, key", [
    (("--ref-format=reftable",), "refStorage"), (("--object-format=sha256",), "objectFormat")])
def test_a_repository_git_made_with_an_extension_passes(tmp_path, options, key):
    directory = tmp_path / "made"
    try:
        plain(tmp_path, "init", "-q", *options, str(directory))
    except subprocess.CalledProcessError:
        pytest.skip(f"this git does not write {options[0]} repositories")
    plain(directory, "commit", "-q", "--allow-empty", "-m", "c")
    assert plain(directory, "config", "--get", f"extensions.{key}")  # positive control
    assert git_safe.check_repository(directory) is not None
    assert safe(directory, "for-each-ref").returncode == 0


def test_a_repository_with_the_other_accepted_extensions_passes(repo):
    plain(repo, "config", "core.repositoryformatversion", "1")
    for key, value in (("worktreeConfig", "true"), ("preciousObjects", "true"), ("partialClone", "origin")):
        plain(repo, "config", f"extensions.{key}", value)
    assert git_safe.check_repository(repo) is not None
    assert safe(repo, "commit", "-q", "--allow-empty", "-m", "c").returncode == 0


def test_a_repository_with_relative_worktrees_passes(repo, tmp_path):
    try:
        plain(repo, "worktree", "add", "-q", "--relative-paths", "--detach", str(tmp_path / "relative"))
    except subprocess.CalledProcessError:
        pytest.skip("this git does not write relative worktree links")
    assert plain(repo, "config", "--get", "extensions.relativeWorktrees") == "true"
    assert git_safe.check_repository(repo) is not None
    assert safe(repo, "worktree", "list", "--porcelain").returncode == 0


@pytest.mark.parametrize("backend", ["files", "reftable"])
def test_a_ref_storage_value_with_more_than_a_format_name_is_refused_before_refs_are_read(tmp_path, backend):
    directory, other = _two_reftables(tmp_path)
    if backend == "files":
        directory, other = tmp_path / "f", tmp_path / "g"
        for place in (directory, other):
            plain(tmp_path, "init", "-q", "-b", "main", str(place))
            plain(place, "commit", "-q", "--allow-empty", "-m", place.name)
        plain(other, "branch", "elsewhere-shared")
    plain(directory, "config", "core.repositoryformatversion", "1")
    plain(directory, "config", "extensions.refStorage", f"{backend}://{other}/.git")
    if not _opens(directory):
        pytest.skip("this git accepts only a format name there")
    assert "elsewhere" in plain(directory, "for-each-ref", "--format=%(refname)")  # positive control
    for attempt in (lambda: safe(directory, "for-each-ref"), lambda: git_safe.check_repository(directory)):
        with pytest.raises(git_safe.RepositoryRefused) as refused:
            attempt()
        assert (refused.value.reason, refused.value.path) == (REASON, "extensions.refstorage")
        assert "elsewhere" not in f"{refused.value}{vars(refused.value)}" and str(other) not in str(refused.value)
    with pytest.raises(Exception) as unread:
        asyncio.run(task_manager_refs.snapshot(directory))
    assert "extensions.refstorage" in str(unread.value) and "elsewhere" not in f"{unread.value}{vars(unread.value)}"


def test_the_ref_storage_environment_variable_does_not_reach_git():
    assert "GIT_REFERENCE_BACKEND" not in git_safe.environment(environ={"GIT_REFERENCE_BACKEND": "files:///x"})


def test_a_worker_step_says_which_extension_refuses_it(repo):
    _append(repo / ".git" / "config", _UNKNOWN)
    said = asyncio.run(worker._git_dir_refusal(repo))
    assert said is not None and "extensions.futurething" in said and "extension" in said and SECRET not in said
