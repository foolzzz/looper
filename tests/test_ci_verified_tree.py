"""The "verified tree" rule for release pull requests (scripts/ci_verified_tree.py, python-tests.yml).

The git side runs against real throwaway repositories; only the GitHub API is a stand-in.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("ci_verified_tree", ROOT / "scripts" / "ci_verified_tree.py")
cvt = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = cvt  # dataclasses resolves annotations through sys.modules
spec.loader.exec_module(cvt)

PYPROJECT = '[project]\nname = "x"\nversion = "1.0.0"\ndependencies = ["a"]\n\n[tool.other]\nversion = "9.9.9"\n'
ROOT_SHA = ""
INIT = '"""doc"""\n\n__all__ = ["__version__"]\n\n__version__ = "1.0.0"\n'


def sh(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@users.noreply.github.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@users.noreply.github.com"}
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          env=env).stdout.strip()


def write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def commit(repo: Path, message: str, **files: str) -> str:
    for rel, text in files.items():
        write(repo, rel.replace("@@", "/"), text)
    sh(repo, "add", "-A")
    sh(repo, "commit", "-q", "-m", message)
    return sh(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    sh(root, "init", "-q", "-b", "main")
    commit(root, "base", **{"pyproject.toml": PYPROJECT, "looper@@__init__.py": INIT, "CHANGELOG.md": "# c\n",
                            "looper@@code.py": "x = 1\n"})
    monkeypatch.chdir(root)
    global ROOT_SHA
    ROOT_SHA = sh(root, "rev-list", "--max-parents=0", "HEAD")  # an ancestor of every test commit
    return root


def set_origin_main(repo: Path, sha: str) -> None:
    sh(repo, "update-ref", "refs/remotes/origin/main", sha)


def release_commit(repo: Path, version: str = "1.0.1", **extra: str) -> str:
    files = {"pyproject.toml": PYPROJECT.replace('version = "1.0.0"', f'version = "{version}"', 1),
             "looper@@__init__.py": INIT.replace('"1.0.0"', f'"{version}"'),
             "CHANGELOG.md": "# c\n\n## v1\n", f"docs@@releases@@v{version}.md": "notes\n", **extra}
    return commit(repo, "release", **files)


def green_jobs(skipped_test_step: bool = False, failed: int | None = None, shards: int = 8,
               total: int | None = None, summary: str | None = "success") -> list[dict]:
    """Shard jobs named like the workflow's matrix: ``shards`` of them, each saying "i/total" (default: shards)."""
    total = shards if total is None else total
    jobs = [{"name": "Changes", "conclusion": "success", "steps": []}]
    for shard in range(1, shards + 1):
        test_step = "skipped" if skipped_test_step else "success"
        jobs.append({"name": f"Agent system tests (shard {shard}/{total})",
                     "conclusion": "failure" if shard == failed else "success",
                     "steps": [{"name": "Run the tests", "conclusion": test_step}]})
    if summary is not None:
        jobs.append({"name": "Agent system tests", "conclusion": summary, "steps": []})
    return jobs


NO_RECORD = object()  # a run whose shard jobs wrote no tested-tree annotation (every run before the record existed)


def tree_note(tree: str) -> dict:
    """The annotation python-tests.yml writes after the checkout (recorded shape: title + message)."""
    return {"title": "tested-tree", "message": f"tested-tree {tree}", "annotation_level": "notice", "path": ".github"}


def tree_of(sha: str) -> str:
    try:
        return sh(Path.cwd(), "rev-parse", f"{sha}^{{tree}}")
    except subprocess.CalledProcessError:
        return "e" * 40


class FakeGitHub:
    def __init__(self) -> None:
        self.runs: dict[str, list[dict]] = {}
        self.jobs_by_run: dict[int, list[dict]] = {}
        self.notes_by_job: dict[int, list[dict]] = {}
        self.pulls: dict[str, list[dict]] = {}
        self.next_id = 100

    def add_run(self, sha: str, jobs: list[dict] | None = None, *, event: str = "workflow_dispatch",
                conclusion: str = "success", run_sha: str | None = None, repo_name: str = "o/r",
                pull_requests: list[dict] | None = None, tested_tree: Any = None) -> int:
        """``tested_tree``: the tree the shards recorded (default: the tree of ``sha``), or NO_RECORD."""
        self.next_id += 1
        run_id = self.next_id
        self.runs.setdefault(sha, []).append({
            "id": run_id, "html_url": f"https://example.invalid/runs/{run_id}", "event": event,
            "conclusion": conclusion, "status": "completed", "head_sha": run_sha or sha,
            "head_repository": {"full_name": repo_name},
            # GitHub returns an empty array for the runs of merged pull requests (recorded real shape).
            "pull_requests": pull_requests or []})
        jobs = jobs if jobs is not None else green_jobs()
        recorded = tree_of(sha) if tested_tree is None else tested_tree
        for job in jobs:
            self.next_id += 1
            job.setdefault("id", self.next_id)
            if recorded is not NO_RECORD and job["name"].startswith("Agent system tests (shard"):
                self.notes_by_job[job["id"]] = [tree_note(recorded)]
        self.jobs_by_run[run_id] = jobs
        return run_id

    def annotations(self, job_id):
        return self.notes_by_job.get(job_id, [])

    def runs_on_sha(self, sha):
        return self.runs.get(sha, [])

    def jobs(self, run_id):
        return self.jobs_by_run[run_id]

    def pulls_of_commit(self, sha):
        return self.pulls.get(sha, [])


def decide(repo: Path, gh: FakeGitHub, head: str, *, ref: str = "codex/release-v1.0.1", event: str = "pull_request"):
    return cvt.decide(cvt.LocalGit(), gh, event=event, head_ref=ref, head_sha=head, repo="o/r")


def main_with_release(repo: Path, **extra: str) -> tuple[str, str]:
    cut = sh(repo, "rev-parse", "HEAD")
    set_origin_main(repo, cut)
    sh(repo, "checkout", "-q", "-b", "release")
    return cut, release_commit(repo, **extra)


# ---- evidence (a): a full green run on the cut sha ------------------------------------------

def test_release_files_only_with_green_cut_run_is_verified(repo):
    cut, head = main_with_release(repo)
    gh = FakeGitHub()
    run_id = gh.add_run(cut)
    verdict = decide(repo, gh, head)
    assert verdict.verified and verdict.cut == cut and verdict.run_url.endswith(f"/{run_id}")
    assert cut in verdict.summary() and verdict.run_url in verdict.summary()
    assert sh(repo, "rev-parse", f"{cut}^{{tree}}") in verdict.summary()


def test_extra_code_file_is_not_verified(repo):
    cut, head = main_with_release(repo, **{"looper@@code2": "y = 2\n"})
    gh = FakeGitHub()
    gh.add_run(cut)
    verdict = decide(repo, gh, head)
    assert not verdict.verified and "looper/code2" in verdict.reason


def test_changed_existing_code_file_is_not_verified(repo):
    cut, head = main_with_release(repo, **{"looper@@code.py": "x = 2\n"})
    gh = FakeGitHub()
    gh.add_run(cut)
    assert not decide(repo, gh, head).verified


@pytest.mark.parametrize("pyproject", [
    PYPROJECT.replace('version = "1.0.0"', 'version = "1.0.1"').replace('["a"]', '["a", "b"]'),  # + a dependency
    PYPROJECT.replace('version = "1.0.0"', 'version = "1.0.1"') + "\n[tool.more]\nx = 1\n",
    PYPROJECT.replace('version = "9.9.9"', 'version = "9.9.8"'),  # a look-alike version line in another table
    PYPROJECT.replace('version = "1.0.0"', 'version = "1.0.1"').replace('version = "9.9.9"', 'version = "9.9.8"'),
])
def test_pyproject_change_beyond_the_version_line_is_not_verified(repo, pyproject):
    cut = sh(repo, "rev-parse", "HEAD")
    set_origin_main(repo, cut)
    sh(repo, "checkout", "-q", "-b", "release")
    head = commit(repo, "release", **{"pyproject.toml": pyproject, "looper@@__init__.py": INIT.replace('"1.0.0"', '"1.0.1"')})
    gh = FakeGitHub()
    gh.add_run(cut)
    verdict = decide(repo, gh, head)
    assert not verdict.verified and "pyproject.toml" in verdict.reason


def test_init_change_beyond_the_version_line_is_not_verified(repo):
    cut = sh(repo, "rev-parse", "HEAD")
    set_origin_main(repo, cut)
    sh(repo, "checkout", "-q", "-b", "release")
    head = commit(repo, "release", **{"looper@@__init__.py": INIT.replace('"1.0.0"', '"1.0.1"') + "import os\n"})
    gh = FakeGitHub()
    gh.add_run(cut)
    verdict = decide(repo, gh, head)
    assert not verdict.verified and "looper/__init__.py" in verdict.reason


def test_a_dashes_line_inside_pyproject_is_not_hidden_from_the_hunk_check(repo):
    # A removed line that starts with "--" must count as a change, not as a diff file header.
    cut = sh(repo, "rev-parse", "HEAD")
    set_origin_main(repo, cut)
    sh(repo, "checkout", "-q", "-b", "release")
    base = PYPROJECT + "-- note\n"
    commit(repo, "more", **{"pyproject.toml": base})
    cut = sh(repo, "rev-parse", "HEAD")
    set_origin_main(repo, cut)
    head = commit(repo, "release", **{"pyproject.toml": base.replace('version = "1.0.0"', 'version = "1.0.1"').replace("-- note\n", "")})
    gh = FakeGitHub()
    gh.add_run(cut)
    assert not decide(repo, gh, head).verified


@pytest.mark.parametrize("case", ["no_run", "docs_only", "failed_shard", "seven_shards", "other_sha", "failed_run",
                                  "pr_event_on_cut"])
def test_cut_without_full_green_evidence_is_not_verified(repo, case):
    cut, head = main_with_release(repo)
    gh = FakeGitHub()
    if case == "docs_only":
        gh.add_run(cut, green_jobs(skipped_test_step=True))  # shards "succeed" with the test step skipped
    elif case == "failed_shard":
        gh.add_run(cut, green_jobs(failed=3), conclusion="failure")
    elif case == "seven_shards":
        gh.add_run(cut, green_jobs(shards=7, total=8))
    elif case == "other_sha":
        gh.add_run(cut, run_sha="0" * 40)  # the API hands back a run that ran on another commit
    elif case == "failed_run":
        gh.add_run(cut, conclusion="failure")
    elif case == "pr_event_on_cut":
        gh.add_run(cut, event="pull_request")  # (a) accepts push/dispatch only
    assert not decide(repo, gh, head).verified


@pytest.mark.parametrize("shards,total", [(8, 8), (4, 4), (1, 1), (2, 2)])
def test_expected_shard_count_comes_from_the_run_itself(repo, shards, total):
    """Hosted runs split in 8, pool-routed runs in per_run (4 by default): both are complete runs."""
    cut, head = main_with_release(repo)
    gh = FakeGitHub()
    gh.add_run(cut, green_jobs(shards=shards, total=total))
    assert decide(repo, gh, head).verified


@pytest.mark.parametrize("jobs", [
    green_jobs(shards=3, total=4),  # a shard is missing
    green_jobs(shards=7, total=8),
    green_jobs(shards=0, total=4),  # no shard job at all
    green_jobs(failed=2, shards=4),
    green_jobs(skipped_test_step=True, shards=4),
    green_jobs(shards=4, total=0),
    green_jobs(shards=5, total=4),  # an index above the total
    green_jobs(shards=4, summary=None),  # no result job
    green_jobs(shards=4, summary="failure"),
    green_jobs(shards=4, summary="skipped"),
], ids=["missing_4", "missing_8", "no_shards", "failed", "skipped_step", "total_zero", "index_over_total",
        "no_summary", "summary_red", "summary_skipped"])
def test_incomplete_or_inconsistent_shard_sets_are_not_green(repo, jobs):
    cut, head = main_with_release(repo)
    gh = FakeGitHub()
    gh.add_run(cut, jobs)
    assert not decide(repo, gh, head).verified


def test_mixed_shard_totals_in_one_run_are_not_green(repo):
    cut, head = main_with_release(repo)
    mixed = green_jobs(shards=4, total=4)
    mixed[-2]["name"] = "Agent system tests (shard 4/8)"  # same indices 1..4, but one job disagrees on the total
    gh = FakeGitHub()
    gh.add_run(cut, mixed)
    assert not decide(repo, gh, head).verified
    both = green_jobs(shards=4, total=4)[:-1] + green_jobs(shards=8, total=8)[1:]  # a 4-run and an 8-run mixed
    gh2 = FakeGitHub()
    gh2.add_run(cut, both)
    assert not decide(repo, gh2, head).verified


def test_failed_shard_with_run_marked_success_is_still_rejected(repo):
    cut, head = main_with_release(repo)
    gh = FakeGitHub()
    gh.add_run(cut, green_jobs(failed=2))
    assert not decide(repo, gh, head).verified


@pytest.mark.parametrize("ref,event", [("codex/ci-fix", "pull_request"), ("release/v1.0.1", "pull_request"),
                                       ("codex/release-v1.0.1", "push"), ("codex/release-v1.0.1", "workflow_dispatch")])
def test_non_release_branch_or_event_is_not_verified(repo, ref, event):
    cut, head = main_with_release(repo)
    gh = FakeGitHub()
    gh.add_run(cut)
    assert not decide(repo, gh, head, ref=ref, event=event).verified


def test_empty_diff_is_not_verified(repo):
    cut = sh(repo, "rev-parse", "HEAD")
    set_origin_main(repo, cut)
    gh = FakeGitHub()
    gh.add_run(cut)
    assert not decide(repo, gh, cut).verified


def test_cut_is_the_merge_base_when_main_moved_on(repo):
    cut = sh(repo, "rev-parse", "HEAD")
    sh(repo, "checkout", "-q", "-b", "release")
    head = release_commit(repo)
    sh(repo, "checkout", "-q", "main")
    newer = commit(repo, "main moved", **{"looper@@new": "z = 1\n"})
    set_origin_main(repo, newer)
    gh = FakeGitHub()
    gh.add_run(cut)  # green on the fork point, not on main's tip
    verdict = decide(repo, gh, head)
    assert verdict.verified and verdict.cut == cut


# ---- evidence (b): a PR head whose tree equals the cut's tree --------------------------------

def merge_pr(repo: Path, *, main_moves_first: bool) -> tuple[str, str]:
    """A PR branch merged with --no-ff; returns (merge commit = cut, PR head)."""
    sh(repo, "checkout", "-q", "-b", "pr")
    pr_head = commit(repo, "feature", **{"looper@@feature": "f = 1\n"})
    sh(repo, "checkout", "-q", "main")
    if main_moves_first:
        commit(repo, "other work", **{"looper@@other": "o = 1\n"})
    sh(repo, "merge", "-q", "--no-ff", "-m", "Merge pull request #7", "pr")
    return sh(repo, "rev-parse", "HEAD"), pr_head


def pr_entry(cut: str, pr_head: str, **override: Any) -> dict:
    """The "pull requests of a commit" answer for a PR merged into main as ``cut`` (all fields the guard reads)."""
    entry = {"number": 7, "merged_at": "2026-12-01T00:00:00Z", "merge_commit_sha": cut,
             "head": {"sha": pr_head, "repo": {"full_name": "o/r"}},
             "base": {"ref": "main", "repo": {"full_name": "o/r", "default_branch": "main"}}}
    entry.update(override)
    return entry


def release_on(repo: Path, cut: str) -> str:
    set_origin_main(repo, cut)
    sh(repo, "checkout", "-q", "-b", "release")
    return release_commit(repo)


def test_pr_head_with_the_cuts_tree_and_green_run_is_verified(repo):
    cut, pr_head = merge_pr(repo, main_moves_first=False)
    assert sh(repo, "rev-parse", f"{cut}^{{tree}}") == sh(repo, "rev-parse", f"{pr_head}^{{tree}}")
    head = release_on(repo, cut)
    gh = FakeGitHub()
    gh.pulls[cut] = [pr_entry(cut, pr_head)]
    run_id = gh.add_run(pr_head, event="pull_request")
    verdict = decide(repo, gh, head)
    assert verdict.verified and verdict.run_sha == pr_head and verdict.run_url.endswith(f"/{run_id}")
    assert "evidence (b)" in verdict.reason and verdict.cut_tree == verdict.run_tree


def test_pr_head_whose_tree_differs_by_one_file_is_not_verified(repo):
    cut, pr_head = merge_pr(repo, main_moves_first=True)  # main gained a file the PR's CI never saw
    assert sh(repo, "rev-parse", f"{cut}^{{tree}}") != sh(repo, "rev-parse", f"{pr_head}^{{tree}}")
    head = release_on(repo, cut)
    gh = FakeGitHub()
    gh.pulls[cut] = [pr_entry(cut, pr_head)]
    gh.add_run(pr_head, event="pull_request")
    assert not decide(repo, gh, head).verified


def test_green_run_on_a_pr_head_outside_the_cuts_history_is_not_verified(repo):
    cut, pr_head = merge_pr(repo, main_moves_first=False)
    head = release_on(repo, cut)
    sh(repo, "checkout", "-q", "-b", "stranger", "main~1")
    stranger = commit(repo, "same tree, other history", **{"looper@@feature": "f = 1\n"})
    assert sh(repo, "rev-parse", f"{cut}^{{tree}}") == sh(repo, "rev-parse", f"{stranger}^{{tree}}")
    gh = FakeGitHub()
    gh.add_run(stranger, event="pull_request")  # equal tree, but not a PR merged into the cut
    gh.pulls[cut] = []
    assert not decide(repo, gh, head).verified


def test_pr_run_that_was_docs_only_is_not_evidence(repo):
    cut, pr_head = merge_pr(repo, main_moves_first=False)
    head = release_on(repo, cut)
    gh = FakeGitHub()
    gh.pulls[cut] = [pr_entry(cut, pr_head)]
    gh.add_run(pr_head, green_jobs(skipped_test_step=True), event="pull_request")
    assert not decide(repo, gh, head).verified


def test_pr_run_on_another_commit_is_not_evidence(repo):
    cut, pr_head = merge_pr(repo, main_moves_first=False)
    head = release_on(repo, cut)
    gh = FakeGitHub()
    gh.pulls[cut] = [pr_entry(cut, pr_head)]
    gh.add_run(pr_head, event="pull_request", run_sha="1" * 40)
    assert not decide(repo, gh, head).verified


def test_pr_head_missing_locally_cannot_be_compared_and_is_not_verified(repo):
    cut, _ = merge_pr(repo, main_moves_first=False)
    head = release_on(repo, cut)
    gh = FakeGitHub()
    gh.pulls[cut] = [pr_entry(cut, "2" * 40)]
    gh.add_run("2" * 40, event="pull_request")
    assert not decide(repo, gh, head).verified


def _evidence_b(repo, **override):
    cut, pr_head = merge_pr(repo, main_moves_first=False)
    head = release_on(repo, cut)
    gh = FakeGitHub()
    gh.pulls[cut] = [pr_entry(cut, pr_head, **override)]
    gh.add_run(pr_head, event="pull_request")
    return decide(repo, gh, head)


@pytest.mark.parametrize("override", [
    {"merged_at": None},  # an open PR whose head is the cut: its run tested the cut merged with newer main commits
    {"merge_commit_sha": "3" * 40},
    {"base": {"ref": "stack", "repo": {"full_name": "o/r", "default_branch": "main"}}},  # PR into another base
    {"base": {"ref": "main", "repo": {"full_name": "other/r", "default_branch": "main"}}},
    {"head": {"sha": None, "repo": {"full_name": "o/r"}}},
])
def test_evidence_b_rejects_a_pull_request_that_is_not_merged_into_the_default_branch_as_the_cut(repo, override):
    assert not _evidence_b(repo, **override).verified


def test_evidence_b_accepts_a_merged_pr_run_whose_pull_requests_array_is_empty(repo):
    # The real shape (a merged PR's run has pull_requests == []); the PR is bound by its head sha.
    cut, pr_head = merge_pr(repo, main_moves_first=False)
    head = release_on(repo, cut)
    gh = FakeGitHub()
    gh.pulls[cut] = [pr_entry(cut, pr_head)]
    run_id = gh.add_run(pr_head, event="pull_request", pull_requests=[])
    assert gh.runs[pr_head][0]["pull_requests"] == []
    verdict = decide(repo, gh, head)
    assert verdict.verified and verdict.run_url.endswith(f"/{run_id}")


def test_evidence_b_rejects_a_run_on_another_sha_than_the_merged_pr_head(repo):
    cut, pr_head = merge_pr(repo, main_moves_first=False)
    gh = FakeGitHub()
    gh.pulls[cut] = [pr_entry(cut, pr_head)]
    gh.add_run(pr_head, event="pull_request", run_sha="4" * 40)
    assert not decide(repo, gh, release_on(repo, cut)).verified


def test_evidence_b_rejects_a_run_that_is_not_a_pull_request_event(repo):
    cut, pr_head = merge_pr(repo, main_moves_first=False)
    gh = FakeGitHub()
    gh.pulls[cut] = [pr_entry(cut, pr_head)]
    gh.add_run(pr_head, event="schedule")
    assert not decide(repo, gh, release_on(repo, cut)).verified


def test_a_duplicated_result_job_must_be_green_every_time():
    gh = FakeGitHub()
    jobs = green_jobs() + [{"name": "Agent system tests", "conclusion": "failure", "steps": []}]
    gh.add_run("a" * 40, jobs, tested_tree="b" * 40)
    assert not cvt.full_green(gh, gh.runs["a" * 40][0], "b" * 40)
    ok_first = [{"name": "Agent system tests", "conclusion": "success", "steps": []}] + green_jobs()[:-1]
    ok_first.append({"name": "Agent system tests", "conclusion": "failure", "steps": []})
    gh.add_run("c" * 40, ok_first, tested_tree="b" * 40)  # the failed copy last: an overwrite would also say False
    assert not cvt.full_green(gh, gh.runs["c" * 40][0], "b" * 40)
    gh.add_run("d" * 40, [{"name": "Agent system tests", "conclusion": "failure", "steps": []}] + green_jobs(),
               tested_tree="b" * 40)  # the failed copy first, the green one last: only an AND rejects it
    assert not cvt.full_green(gh, gh.runs["d" * 40][0], "b" * 40)


def test_evidence_b_rejects_a_fork_pull_request(repo):
    cut, pr_head = merge_pr(repo, main_moves_first=False)
    gh = FakeGitHub()
    gh.pulls[cut] = [pr_entry(cut, pr_head, head={"sha": pr_head, "repo": {"full_name": "fork/r"}})]
    gh.add_run(pr_head, event="pull_request")
    assert not decide(repo, gh, release_on(repo, cut)).verified


def test_evidence_b_rejects_a_run_from_another_repository(repo):
    cut, pr_head = merge_pr(repo, main_moves_first=False)
    gh = FakeGitHub()
    gh.pulls[cut] = [pr_entry(cut, pr_head)]
    gh.add_run(pr_head, event="pull_request", repo_name="fork/r")
    assert not decide(repo, gh, release_on(repo, cut)).verified


def test_evidence_a_rejects_a_run_from_another_repository(repo):
    cut, head = main_with_release(repo)
    gh = FakeGitHub()
    gh.add_run(cut, repo_name="fork/r")
    assert not decide(repo, gh, head).verified


def test_evidence_b_rejects_a_cut_that_is_not_a_merge_of_the_pr_head(repo):
    # Squash-like cut: one parent. The tree equals the PR head's tree, but the run is not tied to the cut by history.
    sh(repo, "checkout", "-q", "-b", "pr")
    pr_head = commit(repo, "feature", **{"looper@@feature": "f = 1\n"})
    sh(repo, "checkout", "-q", "main")
    cut = commit(repo, "squashed", **{"looper@@feature": "f = 1\n"})
    assert sh(repo, "rev-parse", f"{cut}^{{tree}}") == sh(repo, "rev-parse", f"{pr_head}^{{tree}}")
    gh = FakeGitHub()
    gh.pulls[cut] = [pr_entry(cut, pr_head)]
    gh.add_run(pr_head, event="pull_request")
    assert not decide(repo, gh, release_on(repo, cut)).verified


def test_evidence_b_rejects_a_merge_whose_second_parent_is_not_the_pr_head(repo):
    cut, pr_head = merge_pr(repo, main_moves_first=False)
    sh(repo, "checkout", "-q", "-b", "later", pr_head)
    sh(repo, "commit", "-q", "--allow-empty", "-m", "empty")  # same tree as the PR head, contains main, but not cut^2
    later = sh(repo, "rev-parse", "HEAD")
    assert sh(repo, "rev-parse", f"{cut}^{{tree}}") == sh(repo, "rev-parse", f"{later}^{{tree}}")
    gh = FakeGitHub()
    gh.pulls[cut] = [pr_entry(cut, later)]  # the API names a head that is not cut^2
    gh.add_run(later, event="pull_request")
    sh(repo, "checkout", "-q", "main")
    assert not decide(repo, gh, release_on(repo, cut)).verified


def test_evidence_b_rejects_a_pr_head_that_did_not_contain_main_when_it_merged(repo):
    # The PR carries the same file main gained meanwhile, without main's commit: the merge is clean and the trees are
    # equal, but the run's merge ref was built from main's tip of that moment, not from the PR head alone.
    sh(repo, "checkout", "-q", "-b", "pr")
    pr_head = commit(repo, "feature", **{"looper@@feature": "f = 1\n", "looper@@other": "o = 1\n"})
    sh(repo, "checkout", "-q", "main")
    commit(repo, "other work", **{"looper@@other": "o = 1\n"})
    sh(repo, "merge", "-q", "--no-ff", "-m", "Merge pull request #7", "pr")
    cut = sh(repo, "rev-parse", "HEAD")
    assert sh(repo, "rev-parse", f"{cut}^{{tree}}") == sh(repo, "rev-parse", f"{pr_head}^{{tree}}")
    assert subprocess.run(["git", "merge-base", "--is-ancestor", f"{cut}^1", pr_head]).returncode != 0
    gh = FakeGitHub()
    gh.pulls[cut] = [pr_entry(cut, pr_head)]
    gh.add_run(pr_head, event="pull_request")
    assert not decide(repo, gh, release_on(repo, cut)).verified


# ---- entry point: fail closed, outputs ------------------------------------------------------

def test_cut_is_taken_against_the_pull_requests_base_branch(repo, tmp_path):
    cut = sh(repo, "rev-parse", "HEAD")
    sh(repo, "update-ref", "refs/remotes/origin/stack", cut)
    sh(repo, "checkout", "-q", "-b", "release")
    head = release_commit(repo)
    out = tmp_path / "out"
    gh = FakeGitHub()
    gh.add_run(cut)
    env = {"GITHUB_REPOSITORY": "o/r", "GITHUB_EVENT_NAME": "pull_request", "HEAD_REF": "codex/release-v1.0.1",
           "HEAD_SHA": head, "BASE_REF": "stack", "GITHUB_OUTPUT": str(out)}
    verdict = cvt.detect_main(env, git=cvt.LocalGit(), gh=gh)  # origin/main does not exist in this repo
    assert verdict.verified and verdict.cut == cut


def test_verified_run_writes_the_job_summary(repo, tmp_path, monkeypatch):
    cut, head = main_with_release(repo)
    gh = FakeGitHub()
    gh.add_run(cut)
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    env = {"GITHUB_REPOSITORY": "o/r", "GITHUB_EVENT_NAME": "pull_request", "HEAD_REF": "codex/release-v1.0.1",
           "HEAD_SHA": head, "GITHUB_OUTPUT": str(tmp_path / "out")}
    assert cvt.detect_main(env, git=cvt.LocalGit(), gh=gh).verified
    text = summary.read_text()
    assert cut in text and "https://example.invalid/runs/" in text and "Verified tree" in text


def test_detect_fails_closed_and_writes_one_line_per_key(repo, tmp_path):
    out = tmp_path / "out"
    env = {"GITHUB_REPOSITORY": "o/r", "GITHUB_EVENT_NAME": "pull_request", "HEAD_REF": "codex/release-v1.0.1",
           "HEAD_SHA": "f" * 40, "GITHUB_OUTPUT": str(out)}

    class Boom:
        def runs_on_sha(self, sha):
            raise RuntimeError("api down\nverified_tree=true")

    set_origin_main(repo, sh(repo, "rev-parse", "HEAD"))
    verdict = cvt.detect_main(env, git=cvt.LocalGit(), gh=Boom())
    assert not verdict.verified
    lines = out.read_text().splitlines()
    assert lines[0] == "verified_tree=false" and [l.split("=")[0] for l in lines] == [
        "verified_tree", "verified_run", "verified_summary"]


def test_hostile_path_cannot_inject_an_output_key(repo, tmp_path):
    cut = sh(repo, "rev-parse", "HEAD")
    set_origin_main(repo, cut)
    sh(repo, "checkout", "-q", "-b", "release")
    head = commit(repo, "x", **{"evil\nverified_tree=true": "1\n"})
    out = tmp_path / "out"
    env = {"GITHUB_REPOSITORY": "o/r", "GITHUB_EVENT_NAME": "pull_request", "HEAD_REF": "codex/release-v1.0.1",
           "HEAD_SHA": head, "GITHUB_OUTPUT": str(out)}
    cvt.detect_main(env, git=cvt.LocalGit(), gh=FakeGitHub())
    assert out.read_text().splitlines()[0] == "verified_tree=false"
    assert [l for l in out.read_text().splitlines() if l.startswith("verified_tree=")] == ["verified_tree=false"]


# ---- version consistency --------------------------------------------------------------------

def vfiles(pyproject_version="1.0.1", init_version="1.0.1"):
    return {"pyproject.toml": PYPROJECT.replace('version = "1.0.0"', f'version = "{pyproject_version}"', 1),
            "looper/__init__.py": INIT.replace('"1.0.0"', f'"{init_version}"')}


def test_check_version_consistent():
    files = vfiles()
    assert cvt.check_version(files.__getitem__, "codex/release-v1.0.1", lambda p: p == "docs/releases/v1.0.1.md") == []


@pytest.mark.parametrize("files,branch,notes,fragment", [
    (vfiles(init_version="1.0.2"), "codex/release-v1.0.1", "docs/releases/v1.0.1.md", "looper.__version__"),
    (vfiles(), "codex/release-v1.0.1", "docs/releases/v1.0.2.md", "missing"),
    (vfiles(), "codex/release-v1.0.2", "docs/releases/v1.0.1.md", "branch version"),
    (vfiles(), "main", "docs/releases/v1.0.1.md", "not codex/release"),
])
def test_check_version_reports_each_disagreement(files, branch, notes, fragment):
    problems = cvt.check_version(files.__getitem__, branch, lambda p: p == notes)
    assert problems and any(fragment in p for p in problems)


# ---- the workflow wiring --------------------------------------------------------------------

@pytest.fixture(scope="module")
def workflow() -> dict[str, Any]:
    return yaml.safe_load((ROOT / ".github/workflows/python-tests.yml").read_text(encoding="utf-8"))


def test_changes_job_exposes_the_verified_outputs_with_read_only_permissions(workflow):
    job = workflow["jobs"]["changes"]
    assert {"verified_tree", "verified_run", "verified_summary", "skip_tests"} <= set(job["outputs"])
    assert job["outputs"]["skip_tests"] == (
        "${{ steps.filter.outputs.docs_only == 'true' || steps.verified.outputs.verified_tree == 'true' }}")
    assert job["steps"][-1]["id"] == "filter"  # tests/test_ci_shards.py runs the docs filter as the last step
    assert job["permissions"] == {"contents": "read", "actions": "read", "pull-requests": "read", "checks": "read"}
    assert workflow["permissions"] == {"contents": "read"}  # only the detector job widens it


def test_verified_tree_creates_no_shard_pool_or_partition_jobs(workflow):
    jobs = workflow["jobs"]
    # The pool shards (and the watchdog that watches them) are not even scheduled: a queued pool job would hold the run.
    assert "needs.changes.outputs.verified_tree != 'true'" in jobs["agent-system"]["if"]
    assert "needs.changes.outputs.verified_tree != 'true'" in jobs["pool-watchdog"]["if"]
    assert "skip_tests != 'true'" in jobs["shard-partition"]["if"]
    # Every step that installs or runs tests is guarded by the shared condition (docs-only keeps its shards).
    steps = jobs["agent-system"]["steps"]
    guarded = [s for s in steps if "skip_tests != 'true'" in str(s.get("if", ""))]
    assert any(s.get("name") == "Run the tests" for s in guarded)
    assert any(s.get("uses", "").startswith("actions/checkout") for s in guarded)


def test_result_job_requires_skipped_shards_and_green_release_jobs_on_a_verified_tree(workflow):
    jobs = workflow["jobs"]
    for name in ("release-docs-gate", "release-wheel-smoke"):
        assert jobs[name]["if"] == "needs.changes.outputs.verified_tree == 'true'"
        assert name in jobs["agent-system-result"]["needs"]
    # A skipped release job is fine only because its own condition is the verified-tree output; a failure is red.
    step, = jobs["agent-system-result"]["steps"]
    assert {"RELEASE_DOCS_RESULT", "RELEASE_WHEEL_RESULT", "VERIFIED_TREE", "VERIFIED_SUMMARY"} <= set(step["env"])
    assert '"$RELEASE_DOCS_RESULT" "$RELEASE_WHEEL_RESULT"' in step["run"]
    run = step["run"]
    verified = run.split('if [ "$VERIFIED_TREE" = true ]; then', 1)[1].split("else", 1)
    assert 'test "$SHARDS_RESULT" = skipped' in verified[0]
    assert 'test "$RELEASE_DOCS_RESULT" = success' in verified[0] and 'test "$RELEASE_WHEEL_RESULT" = success' in verified[0]
    assert 'test "$SHARDS_RESULT" = success' in verified[1].split("fi", 1)[0]  # every other path needs green shards
    assert "check-version" in yaml.dump(jobs["release-docs-gate"])
    # The release-specific jobs that already ran on release branches are untouched.
    for name in ("bridge-schema-pg18", "provenance"):
        assert "codex/release-" in jobs[name]["if"]
    assert "docs_only" not in yaml.dump({k: jobs[k] for k in ("release-docs-gate", "release-wheel-smoke")})


def test_verified_run_is_never_taken_as_evidence_for_the_next_release(workflow):
    # A verified-tree run skips "Run the tests"; full_green requires that step to have succeeded.
    assert any(s.get("name") == cvt.TEST_STEP for s in workflow["jobs"]["agent-system"]["steps"])


# ---- the version string cannot change tested behaviour ----------------------------------------

VERSION_READERS = {
    # file -> why reading looper.__version__ there is display or metadata only
    "looper/loopercli.py": "prints the version / skill-install marker text",
    "looper/cli.py": "--version output and the version payload",
    "looper/components.py": "records the version in the component manifest next to the hashes",
    "looper/agents/kept_run.py": "sent to the keeper in the initialize handshake (a string, validated as str)",
    "looper/agents/overview.py": "a field of the overview payload",
    "looper/agents/config_transfer.py": "the exported config's about block",
    "looper/agents/mcp_server.py": "MCP serverInfo.version",
    "looper/agents/api_v1.py": "whoami payload and the OpenAPI info.version",
    "looper/agents/v1_domains/status.py": "a field of the status payload",
    "looper/agents/runtimes/runner/bridge.py": "runner handshake field",
    "looper/agents/llmrec/proxy.py": "the gateway's user-agent string",
    "looper/agents/keeper/process.py": "keeper state's keeper_version field",
}


def test_only_display_and_metadata_sites_read_the_version():
    readers = {p.relative_to(ROOT).as_posix() for p in (ROOT / "looper").rglob("*.py")
               if "__version__" in p.read_text(encoding="utf-8")} - {"looper/__init__.py"}
    assert readers == set(VERSION_READERS), (
        "a new reader of looper.__version__ must be reviewed: it makes the version a tested input, and then "
        "release PRs can no longer reuse a cut's test run")


def test_no_test_or_runtime_code_hardcodes_the_current_version():
    version = re.search(r'^__version__ = "([^"]+)"$', (ROOT / "looper/__init__.py").read_text(), re.M)[1]
    own = {"tests/test_ci_verified_tree.py"}
    hits = [p.relative_to(ROOT).as_posix() for base in ("looper", "tests", "scripts", "examples")
            for p in (ROOT / base).rglob("*") if p.suffix in {".py", ".sh", ".toml", ".json"} and p.is_file()
            and p.relative_to(ROOT).as_posix() not in own | {"looper/__init__.py"}
            and re.search(rf"(?<![\d.]){re.escape(version)}(?![\d.])", p.read_text(encoding="utf-8", errors="ignore"))]
    assert hits == []


def test_pyproject_version_is_not_read_at_runtime():
    # Nothing under looper/ reads [project].version from pyproject.toml or installed metadata of "looper".
    for path in (ROOT / "looper").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"""metadata\.version\(\s*["']looper["']""", text), path
        assert not re.search(r"""\[["']project["']\]\s*\[["']version["']\]""", text), path


# ---- the recorded tree: a run counts only for the tree it actually tested -------------------

def _b_setup(repo):
    cut, pr_head = merge_pr(repo, main_moves_first=False)
    head = release_on(repo, cut)
    gh = FakeGitHub()
    gh.pulls[cut] = [pr_entry(cut, pr_head)]
    return cut, pr_head, head, gh


def test_a_pr_run_of_another_pull_request_with_another_base_cannot_be_borrowed(repo):
    """H also heads a stacked PR (base = a stack branch). Its run has H's sha, event pull_request and is green, but it
    tested H merged with the stack tip: another tree. Closed or merged, its pull_requests array is empty, so only the
    recorded tree tells it from the merged PR's own run."""
    cut, pr_head, head, gh = _b_setup(repo)
    sh(repo, "checkout", "-q", "-b", "stack-tip", pr_head)
    stack_tip = commit(repo, "the stack's own code", **{"looper@@stacked.py": "s = 1\n"})
    stack_merge_tree = sh(repo, "rev-parse", f"{stack_tip}^{{tree}}")
    assert stack_merge_tree != sh(repo, "rev-parse", f"{cut}^{{tree}}")
    gh.add_run(pr_head, event="pull_request", pull_requests=[], tested_tree=stack_merge_tree)
    sh(repo, "checkout", "-q", "release")
    verdict = decide(repo, gh, head)
    assert not verdict.verified and "no full green" in verdict.reason


def test_the_stacked_borrow_is_refused_even_when_a_good_run_follows_a_bad_one(repo):
    cut, pr_head, head, gh = _b_setup(repo)
    gh.add_run(pr_head, event="pull_request", tested_tree="9" * 40)
    run_id = gh.add_run(pr_head, event="pull_request")  # the merged PR's own run: recorded tree == the cut's
    verdict = decide(repo, gh, head)
    assert verdict.verified and verdict.run_url.endswith(f"/{run_id}")


def test_a_run_without_the_tree_record_is_not_evidence_for_a_nor_b(repo):
    cut, pr_head, head, gh = _b_setup(repo)
    gh.add_run(pr_head, event="pull_request", tested_tree=NO_RECORD)
    gh.add_run(cut, tested_tree=NO_RECORD)
    assert not decide(repo, gh, head).verified


def test_evidence_a_requires_the_recorded_tree_to_equal_the_cuts_tree(repo):
    cut, head = main_with_release(repo)
    gh = FakeGitHub()
    gh.add_run(cut, tested_tree="9" * 40)
    assert not decide(repo, gh, head).verified
    gh.add_run(cut)  # the same cut with a correct record
    assert decide(repo, gh, head).verified


def test_every_shard_must_record_the_tree_not_only_the_first(repo):
    cut, head = main_with_release(repo)
    gh = FakeGitHub()
    run_id = gh.add_run(cut)
    for job in gh.jobs_by_run[run_id]:
        if job["name"].endswith("(shard 5/8)"):
            gh.notes_by_job[job["id"]] = [tree_note("9" * 40)]  # one shard tested something else
    assert not decide(repo, gh, head).verified
    run_id = gh.add_run(cut)
    for job in gh.jobs_by_run[run_id]:
        if job["name"].endswith("(shard 8/8)"):
            gh.notes_by_job[job["id"]] = []  # one shard has no record
    assert not decide(repo, gh, head).verified


@pytest.mark.parametrize("notes", [
    [],
    [{"title": "other", "message": "tested-tree TREE"}],  # not the record's title
    [{"title": "tested-tree", "message": "tested-tree not-a-tree"}],
    [{"title": "tested-tree", "message": "tested-tree TREE and more"}],
    [{"title": "tested-tree", "message": "TREE"}],
    [{"title": "tested-tree", "message": "tested-tree TREE"}, {"title": "tested-tree", "message": "tested-tree " + "9" * 40}],
    [{"title": "tested-tree", "message": "tested-tree TREE"}, {"title": "tested-tree", "message": "garbage"}],
], ids=["none", "other_title", "not_a_tree", "trailing_text", "no_prefix", "two_different_trees", "one_garbage"])
def test_a_missing_or_ambiguous_tree_record_is_not_a_record(repo, notes):
    cut, head = main_with_release(repo)
    tree = sh(repo, "rev-parse", f"{cut}^{{tree}}")
    gh = FakeGitHub()
    run_id = gh.add_run(cut)
    for job in gh.jobs_by_run[run_id]:
        if job["name"].startswith("Agent system tests (shard"):
            gh.notes_by_job[job["id"]] = [{**n, "message": n["message"].replace("TREE", tree)} for n in notes]
    assert not decide(repo, gh, head).verified


def test_the_same_tree_recorded_twice_is_one_record(repo):
    cut, head = main_with_release(repo)
    gh = FakeGitHub()
    run_id = gh.add_run(cut)
    for job in gh.jobs_by_run[run_id]:
        gh.notes_by_job[job["id"]] = gh.notes_by_job.get(job["id"], []) * 2
    assert decide(repo, gh, head).verified


def test_the_annotation_is_read_from_the_job_s_check_run(monkeypatch):
    seen: list[list[str]] = []
    monkeypatch.setattr(cvt, "_run", lambda args: (seen.append(args), "[]")[1])
    assert cvt.GhCli("o/r").annotations(4242) == []
    assert seen[0][:2] == ["gh", "api"] and seen[0][2].startswith("repos/o/r/check-runs/4242/annotations")


def test_the_shard_job_records_the_tree_right_after_the_checkout_and_the_detector_may_read_it(workflow):
    steps = workflow["jobs"]["agent-system"]["steps"]
    names = [s.get("name") for s in steps]
    checkout = next(i for i, s in enumerate(steps) if s.get("uses", "").startswith("actions/checkout"))
    record = names.index("Record the tested tree")
    assert record == checkout + 1 and names.index("Run the tests") > record
    step = steps[record]
    assert step["if"] == "needs.changes.outputs.skip_tests != 'true'"
    # the title and message prefix the verifier matches, and the tree of the checked-out commit
    assert cvt.TREE_TITLE in step["run"] and "tested-tree $(git rev-parse 'HEAD^{tree}')" in step["run"]
    assert workflow["jobs"]["changes"]["permissions"]["checks"] == "read"
