#!/usr/bin/env python3
"""Decide whether a release pull request may reuse a green full test run (the "verified tree").

A release PR (head ref ``codex/release-*``) that differs from its cut -- the main commit it was
created from -- only by release files carries the same code as the cut. When the cut's tree has
already passed the full ``python-tests`` run, re-running the shards proves nothing new.

``detect`` prints ``verified_tree=true|false`` (plus ``verified_summary``) to ``$GITHUB_OUTPUT``
and never raises: any doubt or API failure yields ``false``, which keeps today's full behaviour.
``check-version`` is the version-consistency check that keeps running on the verified path.

Evidence that the cut's code tree is verified (either one):
  (a) a completed, successful, full python-tests run on the cut sha itself (push or dispatch);
  (b) such a run on the head commit H of a pull request merged into the cut, where
      ``git rev-parse <cut>^{tree}`` == ``git rev-parse <H>^{tree}`` (tree objects, never names).
      The run's recorded tree must equal the cut's tree (see below). A pull_request run tests H merged with the
      base branch tip of that moment, so (b) holds only when the two are the same tree by construction: the PR is merged into the default branch (merged_at set, its merge
      commit is the cut, its head is from this repository), the cut is a two-parent merge ``cut^2 == H``, and
      ``cut^1`` is an ancestor of H (H already contained main when it merged); the run is from this repository
      too. An open PR whose head is the cut itself, a fork PR or a PR into another base is never evidence.
  Both kinds of run must come from this repository (``head_repository``).
"A full run" means: every ``Agent system tests (shard i/N)`` job (N read from the run's own job names) succeeded
AND its ``Run the tests`` step succeeded (a docs-only or verified-tree run succeeds with that step skipped: not
evidence) AND the job recorded the tree it actually checked out: python-tests.yml writes a ``tested-tree``
notice annotation (``tested-tree <tree id>``) right after the checkout, read back through the check-run
annotations API. Every shard's record must equal the cut's tree; a run without the record is not evidence (a
pull_request run tests H merged with *that* pull request's base, so a run with the right head sha can still have
tested other code).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from typing import Any, Callable, Protocol

WORKFLOW = "python-tests.yml"
RESULT_JOB = "Agent system tests"
SHARD_JOB = re.compile(r"^Agent system tests \(shard (\d+)/(\d+)\)$")
TEST_STEP = "Run the tests"
# The shard job's record of the tree it checked out: a notice annotation written by python-tests.yml.
TREE_TITLE = "tested-tree"
TREE_RECORD = re.compile(r"^tested-tree ([0-9a-f]{40}|[0-9a-f]{64})$")
RELEASE_BRANCH = re.compile(r"^codex/release-v(\d+\.\d+\.\d+)")
# Files a release PR may change. Everything else makes the PR carry unverified code.
RELEASE_FILES = ("CHANGELOG.md", "pyproject.toml", "looper/__init__.py")
RELEASE_PREFIX = "docs/releases/"
PYPROJECT_VERSION = re.compile(r'^version = "\d+\.\d+\.\d+"$')
INIT_VERSION = re.compile(r'^__version__ = "\d+\.\d+\.\d+"$')


class Git(Protocol):
    def merge_base(self, ref: str, head: str) -> str: ...
    def changed_files(self, base: str, head: str) -> list[str]: ...
    def diff_lines(self, base: str, head: str, path: str) -> list[str]: ...
    def tree(self, sha: str) -> str | None: ...
    def parents(self, sha: str) -> list[str]: ...
    def is_ancestor(self, ancestor: str, descendant: str) -> bool: ...
    def show(self, sha: str, path: str) -> str: ...


class GitHub(Protocol):
    def runs_on_sha(self, sha: str) -> list[dict[str, Any]]: ...
    def jobs(self, run_id: int) -> list[dict[str, Any]]: ...
    def annotations(self, job_id: int) -> list[dict[str, Any]]: ...
    def pulls_of_commit(self, sha: str) -> list[dict[str, Any]]: ...


@dataclass(frozen=True)
class Verdict:
    verified: bool
    reason: str
    cut: str = ""
    run_url: str = ""
    run_sha: str = ""
    cut_tree: str = ""
    run_tree: str = ""

    def summary(self) -> str:
        if not self.verified:
            return f"not verified: {self.reason}"
        return (f"cut {self.cut} (tree {self.cut_tree}); full green run {self.run_url} on {self.run_sha} "
                f"(tree {self.run_tree}); {self.reason}")


def only_release_files(changed: list[str]) -> list[str]:
    """Paths in ``changed`` that a release PR may not touch."""
    return [p for p in changed if p not in RELEASE_FILES and not p.startswith(RELEASE_PREFIX)]


def _only_version_line(lines: list[str], pattern: re.Pattern[str]) -> bool:
    # ``git diff -U0`` body lines: exactly one removed and one added line, both the version string.
    # Only lines after the first hunk header count: file headers also start with +++ / ---.
    start = next((i for i, l in enumerate(lines) if l.startswith("@@")), len(lines))
    body = [l for l in lines[start:] if l.startswith(("+", "-"))]
    removed = [l[1:] for l in body if l[0] == "-"]
    added = [l[1:] for l in body if l[0] == "+"]
    return (len(removed) == 1 and len(added) == 1 and removed != added
            and pattern.match(removed[0]) is not None and pattern.match(added[0]) is not None)


def version_only(git: Git, cut: str, head: str, changed: list[str]) -> str | None:
    """None when pyproject.toml / looper/__init__.py changed only their version string, else the reason."""
    if "pyproject.toml" in changed:
        if not _only_version_line(git.diff_lines(cut, head, "pyproject.toml"), PYPROJECT_VERSION):
            return "pyproject.toml changed more than the version line"
        # The changed line must be [project].version, not a look-alike elsewhere in the file.
        old, new = (tomllib.loads(git.show(sha, "pyproject.toml")) for sha in (cut, head))
        for doc in (old, new):
            doc.get("project", {}).pop("version", None)
        if old != new:
            return "pyproject.toml changed outside [project].version"
    if "looper/__init__.py" in changed:
        if not _only_version_line(git.diff_lines(cut, head, "looper/__init__.py"), INIT_VERSION):
            return "looper/__init__.py changed more than the version line"
    return None


def recorded_tree(gh: GitHub, job: dict[str, Any]) -> str | None:
    """The tree id a job recorded in its ``tested-tree`` annotation; None when absent, malformed or ambiguous."""
    if not isinstance(job.get("id"), int):
        return None
    trees = set()
    for note in gh.annotations(job["id"]):
        if note.get("title") != TREE_TITLE:
            continue
        match = TREE_RECORD.match(str(note.get("message", "")))
        if not match:
            return None
        trees.add(match[1])
    return trees.pop() if len(trees) == 1 else None


def full_green(gh: GitHub, run: dict[str, Any], tree: str) -> bool:
    """True when the run is a complete, green python-tests run that tested ``tree``: the shard count N is read from
    the run's own "(shard i/N)" job names (hosted runs split in 8, pool-routed runs in fewer), every index 1..N is
    present once with one common N (a repeated name counts only when every copy is green), every shard job and its
    test step succeeded (not skipped as docs-only / verified), each shard recorded exactly ``tree`` as the tree it
    checked out, and every result job succeeded."""
    if run.get("status") != "completed" or run.get("conclusion") != "success" or not tree:
        return False
    seen: dict[int, bool] = {}
    totals: set[int] = set()
    result_ok = True
    result_seen = False
    for job in gh.jobs(run["id"]):
        name = job.get("name", "")
        if name == RESULT_JOB:
            result_ok = result_ok and job.get("conclusion") == "success"
            result_seen = True
            continue
        match = SHARD_JOB.match(name)
        if not match:
            continue
        shard, total = int(match[1]), int(match[2])
        totals.add(total)
        steps = {s.get("name"): s.get("conclusion") for s in job.get("steps", [])}
        ok = (job.get("conclusion") == "success" and steps.get(TEST_STEP) == "success"
              and recorded_tree(gh, job) == tree)
        seen[shard] = seen.get(shard, True) and ok
    if len(totals) != 1 or not result_seen or not result_ok:
        return False
    (total,) = totals
    return total >= 1 and sorted(seen) == list(range(1, total + 1)) and all(seen.values())


def _repo_of(run_or_side: dict[str, Any], key: str) -> str | None:
    return ((run_or_side.get(key) or {}).get("full_name"))


def merged_pull_evidence(git: Git, pull: dict[str, Any], cut: str, repo: str) -> str | None:
    """The PR head sha when ``pull`` is a pull request merged into the default branch as the two-parent merge
    ``cut`` whose second parent is the PR head and whose first parent the head already contained; else None."""
    base = pull.get("base") or {}
    head = pull.get("head") or {}
    sha = head.get("sha")
    if not sha or not pull.get("merged_at") or pull.get("merge_commit_sha") != cut:
        return None
    if base.get("ref") != (base.get("repo") or {}).get("default_branch") or _repo_of(base, "repo") != repo:
        return None
    if _repo_of(head, "repo") != repo:  # a fork's PR head is not this repository's code
        return None
    parents = git.parents(cut)
    if len(parents) != 2 or parents[1] != sha or not git.is_ancestor(parents[0], sha):
        return None
    return sha


def find_evidence(git: Git, gh: GitHub, cut: str, repo: str = "") -> Verdict:
    cut_tree = git.tree(cut)
    if cut_tree is None:
        return Verdict(False, f"cut {cut} has no tree", cut=cut)
    for run in gh.runs_on_sha(cut):
        if (run.get("head_sha") == cut and run.get("event") in ("push", "workflow_dispatch")
                and _repo_of(run, "head_repository") == repo and full_green(gh, run, cut_tree)):
            return Verdict(True, "evidence (a): full green run on the cut sha", cut, run["html_url"], cut,
                           cut_tree, cut_tree)
    for pull in gh.pulls_of_commit(cut):
        head = merged_pull_evidence(git, pull, cut, repo)
        if head is None:
            continue
        head_tree = git.tree(head)
        if head_tree != cut_tree:  # compares tree objects; a different tree is a different code state
            continue
        for run in gh.runs_on_sha(head):
            if (run.get("head_sha") == head and run.get("event") == "pull_request"
                    and _repo_of(run, "head_repository") == repo and full_green(gh, run, cut_tree)):
                # Not bound by run.pull_requests (empty for the runs of merged PRs) nor by the head sha alone (another
                # PR with another base can share it): full_green requires the run's recorded tree == the cut's tree.
                return Verdict(True, f"evidence (b): pull request #{pull.get('number')} head has the cut's tree",
                               cut, run["html_url"], head, cut_tree, head_tree)
    return Verdict(False, "no full green python-tests run on the cut sha or on a merged PR head with the cut's tree",
                   cut=cut, cut_tree=cut_tree)


def decide(git: Git, gh: GitHub, *, event: str, head_ref: str, head_sha: str, main_ref: str = "origin/main",
           repo: str = "") -> Verdict:
    if event != "pull_request" or not head_ref.startswith("codex/release-"):
        return Verdict(False, "not a codex/release-* pull request")
    cut = git.merge_base(main_ref, head_sha)
    changed = git.changed_files(cut, head_sha)
    if not changed:
        return Verdict(False, "no changes against the cut", cut=cut)
    extra = only_release_files(changed)
    if extra:
        return Verdict(False, f"changes outside the release files: {', '.join(extra[:5])}", cut=cut)
    problem = version_only(git, cut, head_sha, changed)
    if problem:
        return Verdict(False, problem, cut=cut)
    return find_evidence(git, gh, cut, repo)


# ---- real implementations -------------------------------------------------------------------

def _run(args: list[str]) -> str:
    return subprocess.run(args, check=True, capture_output=True, text=True, timeout=120).stdout


class LocalGit:
    def merge_base(self, ref: str, head: str) -> str:
        return _run(["git", "merge-base", ref, head]).strip()

    def changed_files(self, base: str, head: str) -> list[str]:
        # No rename detection: a moved file counts as a delete plus an add of non-release paths.
        out = _run(["git", "diff", "--no-renames", "--name-only", "-z", base, head])
        return [p for p in out.split("\0") if p]

    def diff_lines(self, base: str, head: str, path: str) -> list[str]:
        return _run(["git", "diff", "--no-renames", "-U0", base, head, "--", path]).splitlines()

    def tree(self, sha: str) -> str | None:
        try:
            return _run(["git", "rev-parse", "--verify", "--quiet", f"{sha}^{{tree}}"]).strip() or None
        except subprocess.CalledProcessError:
            # A PR head that main's history does not contain: fetch it by sha, then retry once.
            try:
                _run(["git", "fetch", "--no-tags", "origin", sha])
                return _run(["git", "rev-parse", "--verify", "--quiet", f"{sha}^{{tree}}"]).strip() or None
            except subprocess.CalledProcessError:
                return None

    def parents(self, sha: str) -> list[str]:
        return _run(["git", "rev-list", "--parents", "-n", "1", sha]).split()[1:]

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        return subprocess.run(["git", "merge-base", "--is-ancestor", ancestor, descendant],
                              capture_output=True, timeout=120).returncode == 0

    def show(self, sha: str, path: str) -> str:
        return _run(["git", "show", f"{sha}:{path}"])


class GhCli:
    def __init__(self, repo: str) -> None:
        self.repo = repo

    def _api(self, path: str) -> Any:
        return json.loads(_run(["gh", "api", f"repos/{self.repo}/{path}"]))

    def runs_on_sha(self, sha: str) -> list[dict[str, Any]]:
        return self._api(f"actions/workflows/{WORKFLOW}/runs?head_sha={sha}&status=completed&per_page=100")["workflow_runs"]

    def jobs(self, run_id: int) -> list[dict[str, Any]]:
        return self._api(f"actions/runs/{run_id}/jobs?filter=latest&per_page=100")["jobs"]

    def annotations(self, job_id: int) -> list[dict[str, Any]]:
        # A job's id is its check run's id.
        return self._api(f"check-runs/{job_id}/annotations?per_page=100")

    def pulls_of_commit(self, sha: str) -> list[dict[str, Any]]:
        return self._api(f"commits/{sha}/pulls?per_page=100")


def _emit(path: str | None, verdict: Verdict) -> None:
    lines = [f"verified_tree={'true' if verdict.verified else 'false'}",
             f"verified_run={verdict.run_url}",
             f"verified_summary={verdict.summary()}"]
    lines = [" ".join(line.split()) for line in lines]  # one line per key: a path with a newline cannot add keys
    print("\n".join(lines))
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if verdict.verified and summary:  # the job summary names the cut and the run that stands in for the shards
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(f"### Verified tree\n\nShard test steps are skipped: {verdict.summary()}\n")


def detect_main(environ: dict[str, str] | None = None, git: Git | None = None, gh: GitHub | None = None) -> Verdict:
    env = os.environ if environ is None else environ
    try:
        verdict = decide(git or LocalGit(), gh or GhCli(env["GITHUB_REPOSITORY"]),
                         event=env.get("GITHUB_EVENT_NAME", ""), head_ref=env.get("HEAD_REF", ""),
                         head_sha=env.get("HEAD_SHA", ""), main_ref=f"origin/{env.get('BASE_REF') or 'main'}",
                         repo=env["GITHUB_REPOSITORY"])
    except Exception as exc:  # fail closed: any doubt keeps the full test run
        verdict = Verdict(False, f"detection failed ({type(exc).__name__}); running the full tests")
    _emit(env.get("GITHUB_OUTPUT"), verdict)
    return verdict


def check_version(read: Callable[[str], str], branch: str, exists: Callable[[str], bool]) -> list[str]:
    """Problems with a release's version agreement; empty when consistent.

    pyproject version == looper.__version__ == docs/releases/v<version>.md == the branch name's version.
    """
    problems = []
    project = tomllib.loads(read("pyproject.toml"))["project"]["version"]
    match = re.search(r'^__version__ = "([^"]+)"$', read("looper/__init__.py"), re.M)
    package = match[1] if match else None
    named = RELEASE_BRANCH.match(branch)
    if package != project:
        problems.append(f"pyproject version {project} != looper.__version__ {package}")
    if not exists(f"docs/releases/v{project}.md"):
        problems.append(f"docs/releases/v{project}.md is missing")
    if not named:
        problems.append(f"branch {branch!r} is not codex/release-vX.Y.Z")
    elif named[1] != project:
        problems.append(f"branch version {named[1]} != pyproject version {project}")
    return problems


def check_version_main(environ: dict[str, str] | None = None) -> int:
    env = os.environ if environ is None else environ
    def read(path: str) -> str:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    problems = check_version(read, env.get("HEAD_REF", ""), os.path.isfile)
    for problem in problems:
        print(f"::error::{problem}")
    print("version consistency: " + ("FAILED" if problems else "ok"))
    return 1 if problems else 0


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "detect":
        detect_main()
    elif command == "check-version":
        sys.exit(check_version_main())
    else:
        sys.exit("usage: ci_verified_tree.py detect|check-version")
