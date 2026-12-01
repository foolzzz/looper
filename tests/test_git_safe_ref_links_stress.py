"""The link check refuses nothing while ordinary git writes rewrite the directories it reads.

Four threads write one throwaway repository with plain git (commits, refs, tags, branches, checkouts, linked
worktrees added, removed and pruned, ``pack-refs``, ``gc --auto``, fetches) while two threads check it: the check
before a command, the full walk, and read commands through ``git_safe``. A refusal is a failure; no ``git_safe``
check is retried.

CI runs a short, bounded round per ref format. A long manual round, ``<n>`` seconds of checking per format:

    LOOPER_REF_STRESS_SECONDS=<n> python -m pytest tests/test_git_safe_ref_links_stress.py -s
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
import traceback
from collections import Counter
from pathlib import Path

import pytest

from looper.agents import git_safe, ref_links

_ENV = {"PATH": os.environ.get("PATH", ""), "HOME": "/nonexistent", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0", "GIT_EDITOR": "true",
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
LONG_SECONDS = float(os.environ.get("LOOPER_REF_STRESS_SECONDS", "0"))
# The short round: each checking thread does this many rounds; on a slow machine it stops after SHORT_SECONDS.
SHORT_ROUNDS, SHORT_SECONDS = 25, 15.0
_READS = (("for-each-ref",), ("branch", "--list"), ("log", "--all", "-1", "--format=%H"),
          ("worktree", "list", "--porcelain"))


def _run(directory: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(directory), *args], env=_ENV, capture_output=True,
                          stdin=subprocess.DEVNULL, timeout=60)


def _git(directory: Path, *args: str) -> int:
    return _run(directory, *args).returncode


def _repository(tmp_path: Path, ref_format: str) -> Path:
    upstream, repo = tmp_path / "upstream", tmp_path / "repo"
    for directory in (upstream, repo):
        assert _git(tmp_path, "init", "-q", "-b", "main", f"--ref-format={ref_format}", str(directory)) == 0
        (directory / "a.txt").write_text("a\n")
        assert _git(directory, "add", "-A") == 0 and _git(directory, "commit", "-q", "-m", "a") == 0
    # Every fetch keeps its pack and the limits are low, so ``gc --auto``, in the foreground, repacks and prunes while
    # the checks run.
    for key, value in (("fetch.unpackLimit", "1"), ("gc.auto", "1"), ("gc.autoPackLimit", "2"), ("gc.autoDetach", "false"),
                       ("maintenance.autoDetach", "false"), ("gc.worktreePruneExpire", "now")):
        assert _git(repo, "config", key, value) == 0
    assert _git(repo, "remote", "add", "origin", str(upstream)) == 0
    assert _git(repo, "fetch", "-q", "origin") == 0
    assert _git(repo, "worktree", "add", "-q", "-b", "kept", str(tmp_path / "kept")) == 0
    return repo


def _writers(tmp_path: Path, repo: Path, collected: Counter):
    """The writing threads' steps: functions of the cycle's number that yield each command's exit code. ``collected``
    counts the times ``gc --auto`` found work."""
    upstream, kept = tmp_path / "upstream", tmp_path / "kept"

    def commits(i: int):
        (repo / "b.txt").write_text(f"{i}\n")
        yield _git(repo, "add", "b.txt")
        yield _git(repo, "commit", "-q", "-m", f"c{i}")
        yield _git(repo, "tag", f"t{i}")
        yield _git(repo, "tag", "-a", "-m", "m", f"v/{i}")
        yield _git(repo, "tag", "-d", f"t{i}", f"v/{i}")

    def refs(i: int):
        # A ref's file becomes a directory of the same name and back, loose and packed.
        yield _git(repo, "update-ref", "refs/heads/df/x/y", "HEAD")
        yield _git(repo, "branch", f"side/{i}")
        yield _git(repo, "pack-refs", "--all")
        yield _git(repo, "update-ref", "-d", "refs/heads/df/x/y")
        yield _git(repo, "update-ref", "refs/heads/df", "HEAD")
        yield _git(repo, "branch", "-m", f"side/{i}", f"moved/{i}/deep")
        yield _git(repo, "update-ref", "-d", "refs/heads/df")
        yield _git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        yield _git(repo, "branch", "-D", f"moved/{i}/deep")
        yield _git(repo, "symbolic-ref", "-d", "refs/remotes/origin/HEAD")

    def worktrees(i: int):
        added = tmp_path / f"w{i}"
        yield _git(repo, "worktree", "add", "-q", "-b", f"wt/{i}", str(added))
        yield _git(added, "switch", "-q", "-c", f"wt-switch/{i}")
        yield _git(added, "checkout", "-q", "--detach")
        yield _git(kept, "checkout", "-q", "-B", f"kept-{i % 3}")
        if i % 2:
            yield _git(repo, "worktree", "remove", "--force", str(added))
        else:
            if added.exists():  # a failed ``worktree add`` leaves no directory
                shutil.rmtree(added)
            yield _git(repo, "worktree", "prune")
        yield _git(repo, "branch", "-D", f"wt/{i}", f"wt-switch/{i}")

    def transfers(i: int):
        yield _git(upstream, "branch", f"up/{i}")
        (upstream / "a.txt").write_text(f"{i}\n")
        yield _git(upstream, "commit", "-q", "-a", "-m", f"u{i}")
        yield _git(repo, "fetch", "-q", "--prune", "origin")
        gc = _run(repo, "gc", "--auto")
        collected["gc"] += b"Auto packing" in gc.stderr
        yield gc.returncode
        yield _git(upstream, "branch", "-D", f"up/{i}")

    return commits, refs, worktrees, transfers


@pytest.mark.parametrize("ref_format", ["files", "reftable"])
def test_nothing_is_refused_while_git_writes_the_repository(tmp_path, monkeypatch, ref_format):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    git_safe._memo.clear()
    git_safe._walked.clear()
    if ref_format == "reftable" and _git(tmp_path, "init", "-q", "--ref-format=reftable", str(tmp_path / "probe")):
        pytest.skip("this git does not write reftable repositories (--ref-format=reftable)")
    repo = _repository(tmp_path, ref_format)
    common = os.path.realpath(repo / ".git")
    done = threading.Event()
    checks, written, refused, errors = Counter(), Counter(), Counter(), []

    def writing(steps):
        cycle = 0
        try:
            while not done.is_set() or cycle == 0:
                for code in steps(cycle):
                    # A step may lose a lock to another thread: git's own failure, and the repository goes on.
                    written["ok" if code == 0 else "failed"] += 1
                cycle += 1
                written[steps.__name__] += 1
        except BaseException:  # reported by the test's own thread
            errors.append(f"writer {steps.__name__}, cycle {cycle}:\n{traceback.format_exc()}")

    def judge(kind: str, finding: ref_links.Finding | None) -> None:
        checks[kind] += 1
        if finding is not None:
            refused[(kind, finding.kind.value, str(finding.cause), finding.path)] += 1

    def checking(offset: int):
        end = time.monotonic() + (LONG_SECONDS or SHORT_SECONDS)
        turn = offset
        try:
            while time.monotonic() < end and (LONG_SECONDS or turn - offset < SHORT_ROUNDS):
                judge("command", ref_links.check(common, ".git", worktree_heads=True))
                judge("command+logs", ref_links.check(common, ".git", worktree_heads=True, log_tree=True))
                judge("walk", ref_links.find(common, ".git"))
                kind = "git_safe walk" if turn % 5 == 4 else "git_safe read"
                try:
                    if kind == "git_safe walk":
                        git_safe.check_repository(repo)
                    else:
                        git_safe.run(repo, *_READS[turn % len(_READS)], capture_output=True, timeout=60,
                                     stdin=subprocess.DEVNULL)
                except git_safe.RepositoryRefused as exc:
                    refused[(kind, exc.reason, str(exc.cause), str(exc.path))] += 1
                checks[kind] += 1
                turn += 1
        except BaseException:
            errors.append(f"checker {offset}, turn {turn}:\n{traceback.format_exc()}")

    writers = [threading.Thread(target=writing, args=(steps,)) for steps in _writers(tmp_path, repo, written)]
    checkers = [threading.Thread(target=checking, args=(offset,)) for offset in (0, 2)]
    started = time.monotonic()
    for thread in (*writers, *checkers):
        thread.start()
    for thread in checkers:
        thread.join()
    done.set()
    for thread in writers:
        thread.join()
    print(f"\n{ref_format}: {time.monotonic() - started:.1f}s checks={sum(checks.values())} {dict(checks)} "
          f"writes={dict(written)} refusals={sum(refused.values())}")
    assert not errors, "\n".join(errors)
    assert not refused, refused.most_common(20)
    assert all(written[name] for name in ("commits", "refs", "worktrees", "transfers", "gc")) and written["ok"]
    # The writers left an ordinary repository behind, and it passes.
    assert ref_links.find(common, ".git") is None


def test_the_worktree_writer_carries_on_when_its_add_fails(tmp_path):
    repo = _repository(tmp_path, "files")
    assert _git(repo, "branch", "wt/0") == 0  # the cycle's ``worktree add -b wt/0`` fails, so no directory appears
    worktrees = _writers(tmp_path, repo, Counter())[2]
    codes = list(worktrees(0))
    assert codes[0] != 0 and not (tmp_path / "w0").exists()
